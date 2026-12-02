"""Capture native logical database exports in the source spool."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from katchup.capture_fs import CaptureError
from katchup.config import Database, DatabaseCreate, DatabaseEndpoint
from katchup.credentials import memory_options
from katchup.manifest import ComponentResult, Payload
from katchup.snapshot import utc_now

if TYPE_CHECKING:
    from katchup.capture import ComponentWork

_VERSION = rb"([0-9][a-zA-Z0-9.+:_~() -]*)"


@dataclass(frozen=True)
class _Client:
    container: str | None
    lock_fd: int

    def run(self, *args: str, stdin=None, stdout=subprocess.PIPE, variables=None, option_fd=None) -> bytes:
        settings = {"LC_ALL": "C", **(variables or {})}
        command = list(args)
        if self.container is not None:
            # Some Podman configurations force remote mode despite --remote=false.
            # --syslog is a local-only flag, so those clients fail before connecting.
            command = ["podman", "--remote=false", "--syslog=false", "exec"]
            if stdin is not None:
                command.append("--interactive")
            for key, value in settings.items():
                command.extend(("--env", f"{key}={value}"))
            command.extend(("--", self.container, *args))
        env = {**os.environ, **settings}
        inherited = (self.lock_fd,)
        if option_fd is not None:
            inherited += (option_fd,)
            env.pop("MYSQL_PWD", None)
        try:
            result = subprocess.run(
                command, env=env,
                stdin=stdin if stdin is not None else subprocess.DEVNULL,
                stdout=stdout, stderr=subprocess.DEVNULL, pass_fds=inherited, check=False,
            )
        except OSError:
            raise CaptureError(f"could not start {args[0]} in its execution context") from None
        if result.returncode:
            # Clients and Podman can echo connection information on stderr.
            raise CaptureError(f"{args[0]} failed with exit status {result.returncode}")
        return result.stdout or b""

    def check_credentials(self, path: PurePosixPath) -> None:
        try:
            if self.container is None:
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
                    mode = os.fstat(stream.fileno()).st_mode
            else:
                mode = int(self.run("stat", "-Lc", "%f", "--", str(path)), 16)
                self.run("test", "-r", str(path))
        except (OSError, CaptureError, ValueError):
            raise CaptureError("could not read the capture credential file in the client context") from None
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise CaptureError("the capture credential file must be regular and private (0600 or stricter)")


@dataclass(frozen=True)
class _Export:
    partial: Path
    started_at: str
    finished_at: str


def _export(
    client: _Client, directory: Path, name: str, args: list[str], *, variables=None, option_fd=None,
) -> _Export:
    partial = directory / f".{name}.partial"
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        started_at = utc_now()
        client.run(*args, stdout=stream, variables=variables, option_fd=option_fd)
        finished_at = utc_now()
        os.fsync(stream.fileno())
    return _Export(partial, started_at, finished_at)


def _version(output: bytes, prefix: bytes, client: str) -> str:
    pattern = re.compile(prefix + _VERSION, re.MULTILINE)
    match = pattern.search(output)
    if match is None:
        raise CaptureError(f"could not read {client} version from export")
    return match[1].decode("ascii").strip()


def _tail(path: Path) -> bytes:
    with path.open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
        return stream.read()


def _connection(endpoint: DatabaseEndpoint, user_option: str) -> list[str]:
    return [
        f"--{key}={value}" for key, value in (
            ("host", endpoint.host), ("port", endpoint.port), (user_option, endpoint.user),
        ) if value is not None
    ]


def _mariadb(
    client: _Client, directory: Path, create: DatabaseCreate, credential: bytes | None,
) -> ComponentResult:
    endpoint = create.endpoint
    args = ["mariadb-dump"]
    if endpoint.credentials is not None:
        # The native client requires the option file flag before all other options.
        args.append(f"--defaults-file={endpoint.credentials.path}")
    args.extend(_connection(endpoint, "user"))
    if endpoint.host and endpoint.host.startswith("/"):
        args.extend(("--host=localhost", "--protocol=socket", f"--socket={endpoint.host}"))
    elif endpoint.host is not None or endpoint.port is not None:
        args.append("--protocol=tcp")
    args.extend((
        "--single-transaction", "--quick", "--skip-lock-tables", "--skip-force",
        "--skip-compact", "--comments", "--dump-date",
        "--routines" if create.routines else "--skip-routines",
        "--events" if create.events else "--skip-events",
        "--", endpoint.database,
    ))
    name = "database.sql"
    if credential is None:
        export = _export(client, directory, name, args)
    else:
        with memory_options(credential) as (path, fd):
            args.insert(1, f"--defaults-file={path}")
            export = _export(client, directory, name, args, option_fd=fd)
    footer = rb"(?:^|\n)-- Dump completed on \d{4}-\d\d-\d\d +\d\d:\d\d:\d\d\n\Z"
    if re.search(footer, _tail(export.partial)) is None:
        raise CaptureError("MariaDB SQL export is missing its completion marker")
    with export.partial.open("rb") as stream:
        header = stream.read(4096)
    version = _version(
        header, rb"^-- MariaDB dump [0-9.]+(?:\s+Distrib |-(?=[0-9]))", "mariadb-dump",
    )
    server = _version(header, rb"^-- Server version[ \t]+", "MariaDB server")
    export.partial.rename(directory / name)
    return ComponentResult(
        "mariadb-sql-v1", (Payload(name, "file"),),
        tools={"mariadb-dump": version},
        selection={"database": endpoint.database},
        details={
            "engine": "mariadb", "server_version": server, "routines": create.routines,
            "events": create.events,
        },
        started_at=export.started_at, finished_at=export.finished_at,
    )


def _postgres_versions(client: _Client, path: Path) -> tuple[str, str]:
    with path.open("rb", buffering=0) as stream, tempfile.TemporaryFile(dir=path.parent) as listing:
        if stream.read(5) != b"PGDMP":
            raise CaptureError("PostgreSQL export is missing its custom archive header")
        stream.seek(0)
        client.run("pg_restore", "--list", stdin=stream, stdout=listing)
        listing.seek(0)
        header = listing.read(4096)
        stream.seek(0)
        # Listing the TOC alone can succeed for a truncated archive. Render the
        # SQL to a sink in the client context so pg_restore reads the data too.
        client.run("pg_restore", "--exit-on-error", "--file=/dev/null", stdin=stream)
    return (
        _version(header, rb"^;\s+Dumped by pg_dump version:\s+", "pg_dump"),
        _version(header, rb"^;\s+Dumped from database version:\s+", "PostgreSQL server"),
    )


def _check_globals(path: Path) -> None:
    with path.open("rb") as stream:
        header = stream.read(4096)
    restrict = re.search(rb"^\\restrict ([a-zA-Z0-9]+)$", header, re.MULTILINE)
    footer = rb"--\n-- PostgreSQL database cluster dump complete\n--"
    if restrict is not None:
        closing = rb"\\unrestrict " + restrict[1]
        footer = rb"(?:" + closing + rb"\n+" + footer + rb"|" + footer + rb"\n+" + closing + rb")"
    if re.search(rb"(?:^|\n)" + footer + rb"\n{2}\Z", _tail(path)) is None:
        raise CaptureError("PostgreSQL globals export is missing its completion marker")


def _postgresql(client: _Client, directory: Path, create: DatabaseCreate) -> ComponentResult:
    endpoint = create.endpoint
    variables = {}
    if endpoint.credentials is not None:
        variables.update(PGPASSFILE=str(endpoint.credentials.path), PGPASSWORD="")
    connection = [*_connection(endpoint, "username"), "--no-password"]
    name = "database.dump"
    export = _export(client, directory, name, [
        "pg_dump", "--format=custom", *connection, f"--dbname={endpoint.database}",
    ], variables=variables)
    version, server = _postgres_versions(client, export.partial)
    exports = {name: export}
    tools = {"pg_dump": version}
    details = {"engine": "postgresql", "server_version": server}
    if create.globals:
        globals_name = "globals.sql"
        version_output = client.run("pg_dumpall", "--version")
        tools["pg_dumpall"] = _version(version_output, rb"^pg_dumpall \(PostgreSQL\) ", "pg_dumpall")
        globals_export = _export(client, directory, globals_name, [
            "pg_dumpall", "--globals-only", "--no-role-passwords", *connection,
            f"--database={endpoint.database}",
        ], variables=variables)
        _check_globals(globals_export.partial)
        exports[globals_name] = globals_export
        details["globals"] = {
            "format": "postgresql-globals-sql-v1", "path": globals_name,
            "started_at": globals_export.started_at, "finished_at": globals_export.finished_at,
        }
    for filename, saved in exports.items():
        saved.partial.rename(directory / filename)
    return ComponentResult(
        "postgresql-custom-v1", tuple(Payload(filename, "file") for filename in exports),
        tools=tools, selection={"database": endpoint.database}, details=details,
        started_at=export.started_at, finished_at=export.finished_at,
    )


def capture_database(work: ComponentWork, database: Database) -> ComponentResult:
    create = database.create
    endpoint = create.endpoint
    client = _Client(endpoint.container, work.lock_fd)
    if endpoint.credentials is not None:
        if endpoint.credentials.scope != endpoint.scope:
            raise CaptureError("capture credential scope must match the client execution context")
        client.check_credentials(endpoint.credentials.path)
    if database.engine == "mariadb":
        if create.collector_credentials and work.credential is None:
            raise CaptureError("collector credentials require a credential-enabled SSH backup request")
        return _mariadb(client, work.directory, create, work.credential)
    if database.engine == "postgresql":
        return _postgresql(client, work.directory, create)
    raise CaptureError("unsupported database capture engine")

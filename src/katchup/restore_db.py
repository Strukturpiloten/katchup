"""Import saved logical archives with restore-specific connection settings."""

import os
import stat
import subprocess
from pathlib import Path

from katchup.capture_fs import CaptureError
from katchup.config import Database
from katchup.manifest import Component

_PG_ENV = {
    "PGDATABASE", "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGPASSFILE",
    "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGCLIENTENCODING", "PGTARGETSESSIONATTRS",
}
_CHECK_MARIADB = """
WITH account AS (
    SELECT CURRENT_USER() AS full_name, SUBSTRING_INDEX(CURRENT_USER(), '@', -1) AS host
), principals AS (
    SELECT CONCAT(QUOTE(LEFT(full_name, CHAR_LENGTH(full_name) - CHAR_LENGTH(host) - 1)),
                  '@', QUOTE(host)) AS grantee FROM account
    UNION SELECT CONCAT(QUOTE(ROLE_NAME), '@', QUOTE('')) FROM information_schema.ENABLED_ROLES
), privileges AS (
    SELECT PRIVILEGE_TYPE FROM information_schema.USER_PRIVILEGES JOIN principals USING (GRANTEE)
    UNION SELECT PRIVILEGE_TYPE FROM information_schema.SCHEMA_PRIVILEGES JOIN principals USING (GRANTEE)
        WHERE TABLE_SCHEMA = DATABASE()
)
SELECT CASE
    WHEN EXISTS (
        SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()
        UNION ALL SELECT 1 FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = DATABASE()
        UNION ALL SELECT 1 FROM information_schema.EVENTS WHERE EVENT_SCHEMA = DATABASE()
    ) THEN 'populated'
    WHEN (SELECT COUNT(*) FROM privileges WHERE PRIVILEGE_TYPE IN ('SELECT', 'EXECUTE', 'EVENT')) = 3
        THEN 'empty'
    ELSE 'unverified'
END
"""
_CHECK_POSTGRES = """
SELECT EXISTS (
    SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema')
        AND nspname !~ '^pg_'
    UNION ALL
    SELECT 1 FROM pg_depend
        WHERE refclassid = 'pg_namespace'::regclass AND refobjid = to_regnamespace('public')
    UNION ALL SELECT 1 FROM pg_extension WHERE extname != 'plpgsql'
    UNION ALL SELECT 1 FROM pg_largeobject_metadata
    UNION ALL SELECT 1 FROM pg_publication
    UNION ALL SELECT 1 FROM pg_subscription WHERE subdbid = (SELECT oid FROM pg_database
        WHERE datname = current_database())
    UNION ALL SELECT 1 FROM pg_foreign_server
)
"""


def _quote(value: str, delimiter: str) -> str:
    return delimiter + value.replace(delimiter, delimiter * 2) + delimiter


class DatabaseRestore:
    def __init__(self, run: Path, component: Component, config: Database):
        self.endpoint = config.restore.endpoint
        self.engine = config.engine
        self.mode = config.restore.mode
        self.method = config.restore.method
        self.postgres = self.engine == "postgresql"
        expected = ("postgresql-custom-v1", "pg_restore") if self.postgres else (
            "mariadb-sql-v1", "mariadb",
        )
        if (component["format"], self.method) != expected or component["details"].get("engine") != self.engine:
            raise CaptureError("saved database format is incompatible with the configured restore method")
        if not self.endpoint.host or not self.endpoint.user:
            raise CaptureError("configure restore.host and restore.user explicitly for the database")
        if self.postgres and "," in self.endpoint.host:
            raise CaptureError("configure one PostgreSQL restore host")
        protected = {"postgres", "template0", "template1"} if self.postgres else {
            "information_schema", "mysql", "performance_schema", "sys",
        }
        if self.endpoint.database.lower() in protected:
            raise CaptureError("a system database cannot be a restore target")
        files = {Path(artifact["path"]).name: run / artifact["path"]
                 for artifact in component["artifacts"] if artifact["type"] == "file"}
        name = "database.dump" if self.postgres else "database.sql"
        if name not in files:
            raise CaptureError(f"saved database artifact {name} is missing")
        self.archive = files[name]
        self.globals = files.get("globals.sql") if self.postgres else None
        selection = component.get("selection")
        self.original = selection.get("database") if isinstance(selection, dict) else None
        if not isinstance(self.original, str) or not self.original:
            raise CaptureError("saved database name is missing")
        self.credentials = self.endpoint.credentials
        self.port = self.endpoint.port or (5432 if self.postgres else 3306)

    def report(self) -> dict:
        database = self.endpoint.database
        destination = {
            "engine": self.engine, "database": database, "container": self.endpoint.container,
            "host": self.endpoint.host, "port": self.port, "user": self.endpoint.user,
            "credentials": self.credentials.scope if self.credentials else None,
        }
        if not self.postgres and self.endpoint.host.startswith("/"):
            destination["port"] = None
        result = {
            "destination": destination, "source_database": self.original, "mode": self.mode,
            "writes": [{"action": "import", "archive": str(self.archive)}],
            "deletions": [{"action": "drop and recreate database", "database": database}]
            if self.mode == "replace" else [],
        }
        if self.postgres:
            result["object_metadata"] = "Preserve saved PostgreSQL object ownership and grants."
        if self.globals:
            result["manual_artifacts"] = [str(self.globals)]
        return result

    def _run(self, *args: str, archive=None) -> bytes:
        settings = {"LC_ALL": "C"}
        ignored = _PG_ENV if self.postgres else {"MYSQL_PWD", "MYSQL_GROUP_SUFFIX"}
        if self.postgres:
            settings["PGPASSFILE"] = str(self.credentials.path) if self.credentials else "/dev/null"
            if args[0] == "psql":
                settings["PGOPTIONS"] = "-c search_path=pg_catalog"
        environment = {key: value for key, value in os.environ.items() if key not in ignored}
        command = list(args)
        if self.endpoint.container:
            command = ["podman", "--remote=false", "--syslog=false", "exec"]
            if archive is not None:
                command.append("--interactive")
            command.extend(("--", self.endpoint.container, "env"))
            for key in sorted(ignored):
                command.extend(("-u", key))
            command.extend(f"{key}={value}" for key, value in settings.items())
            command.extend(args)
        try:
            result = subprocess.run(
                command, stdin=archive if archive is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={**environment, **settings},
                check=False,
            )
        except OSError:
            raise CaptureError(f"could not start {args[0]} in the restore context") from None
        if result.returncode:
            raise CaptureError(f"{args[0]} failed with exit status {result.returncode}")
        return result.stdout

    def _check_credentials(self) -> None:
        if self.credentials is None:
            return
        path = self.credentials.path
        try:
            if self.endpoint.container:
                mode = int(self._run("stat", "-Lc", "%f", "--", str(path)), 16)
                self._run("test", "-r", str(path))
            else:
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
                    mode = os.fstat(file.fileno()).st_mode
        except (CaptureError, OSError, ValueError):
            raise CaptureError("could not read the restore credential file in the client context") from None
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise CaptureError("the restore credential file must be regular and private (0600 or stricter)")

    def _postgres(self, database: str) -> list[str]:
        return [
            f"--host={self.endpoint.host}", f"--username={self.endpoint.user}", f"--port={self.port}",
            "--no-password", f"--dbname={database}",
        ]

    def _psql(self, database: str, query: str) -> str:
        return self._run("psql", *self._postgres(database), "--no-psqlrc",
                         "--no-align", "--tuples-only", "--set=ON_ERROR_STOP=1",
                         f"--command={query}").decode().strip()

    def _mariadb(self, *, database: str | None = None) -> list[str]:
        defaults = f"--defaults-file={self.credentials.path}" if self.credentials else "--no-defaults"
        host = self.endpoint.host
        if host.startswith("/"):
            connection = ["--host=localhost", "--protocol=socket", f"--socket={host}"]
        else:
            connection = [f"--host={host}", "--protocol=tcp", f"--port={self.port}"]
        return ["mariadb", defaults, *connection, f"--user={self.endpoint.user}",
                "--batch", "--skip-column-names", "--skip-force", "--skip-reconnect",
                *([f"--database={database}"] if database is not None else [])]

    def _apply_postgres(self) -> None:
        database = self.endpoint.database
        with self.archive.open("rb") as archive:
            self._run("pg_restore", "--exit-on-error", "--file=/dev/null", archive=archive)
            archive.seek(0)
            if self.mode == "require-empty":
                if self._psql(database, _CHECK_POSTGRES) != "f":
                    raise CaptureError("PostgreSQL restore requires an empty target database")
            else:
                # Check that the account can recreate the database before dropping it.
                can_create = self._psql(
                    "template1", "SELECT rolsuper OR rolcreatedb FROM pg_roles WHERE rolname = current_user",
                )
                if can_create != "t":
                    raise CaptureError("PostgreSQL replace requires permission to create databases")
                name = _quote(database, '"')
                self._psql("template1", f"DROP DATABASE {name}")
                self._psql("template1", f"CREATE DATABASE {name} TEMPLATE template0")
            self._run("pg_restore", *self._postgres(database), "--single-transaction", archive=archive)

    def _apply_mariadb(self) -> None:
        database = self.endpoint.database
        client = self._mariadb(database=database)
        if self.mode == "require-empty":
            state = self._run(*client, f"--execute={_CHECK_MARIADB}").strip()
            if state == b"populated":
                raise CaptureError("MariaDB restore requires an empty target database")
            if state != b"empty":
                raise CaptureError("MariaDB restore needs SELECT, EXECUTE, and EVENT across the target database")
        else:
            name = _quote(database, "`")
            # Check existence using the intended database and check CREATE
            # privileges with an idempotent statement before issuing DROP.
            self._run(*client, f"--execute=CREATE DATABASE IF NOT EXISTS {name}")
            self._run(*self._mariadb(), f"--execute=DROP DATABASE {name}; CREATE DATABASE {name}")
        with self.archive.open("rb") as archive:
            self._run(*client, "--binary-mode", archive=archive)

    def apply(self) -> None:
        self._check_credentials()
        if self.postgres:
            self._apply_postgres()
        else:
            self._apply_mariadb()

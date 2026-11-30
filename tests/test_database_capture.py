"""Exercise database components through the installed source capture command."""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest

from katchup.manifest import verify_artifact

CLI = Path(sys.executable).with_name("katchup")
SELECTOR = "demo/site"
PASSWORD = "synthetic-db-password"
DATABASE = "example_db"
CONTAINER_SECRET = "/tmp/katchup-test.creds"


def configure(tmp_path, engine, create):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({
        "version": 1, "host_files": ["demo.yaml"],
        "storage": {"backend": "btrfs", "path": str(tmp_path / "collector")},
    }))
    (tmp_path / "demo.yaml").write_text(json.dumps({
        "version": 1, "ssh_alias": "example.invalid", "spool": str(tmp_path / "spool"),
        "sources": {"site": {"databases": {
            "fixture": {
                "engine": engine, "create": {"database": DATABASE, **create},
                "restore": {"credentials": {"scope": "host", "path": "/example/restore-secret"}},
            }
        }}},
    }))
    return config


def command(*args, payload=None, check=True):
    return subprocess.run(args, input=payload, capture_output=True, check=check, timeout=45)


def capture(config, *, check=True):
    result = command(CLI, "--config", config, "capture", SELECTOR, "--output", "json", check=False)
    if check:
        assert result.returncode == 0, result.stderr.decode()
    return result


def listing(config):
    result = command(CLI, "--config", config, "capture-spool", "list", SELECTOR, "--output", "json")
    assert PASSWORD.encode() not in result.stdout
    assert b"restore-secret" not in result.stdout and b"katchup-test.creds" not in result.stdout
    return json.loads(result.stdout)


def published(config, expected_format, engine):
    run, = listing(config)["runs"]
    component, = run["manifest"]["components"]
    assert component["format"] == expected_format
    assert component["details"]["engine"] == engine
    assert component["details"]["server_version"]
    assert component["selection"] == {"database": DATABASE}
    assert run["manifest"]["started_at"] <= component["started_at"] <= component["finished_at"]
    assert component["finished_at"] <= run["manifest"]["finished_at"]
    payloads = {}
    for artifact in component["artifacts"]:
        path = Path(run["path"]) / artifact["path"]
        assert path.stat().st_mode & 0o777 == 0o600
        verify_artifact(Path(run["path"]), artifact)
        payloads[path.name] = path.read_bytes()
    return component, payloads


def executable(tmp_path, name, program, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    file = bin_dir / name
    file.write_text(f"#!{sys.executable}\n{program}")
    file.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


@pytest.mark.parametrize(("exit_code", "footer", "diagnostic"), [
    (7, "-- Dump completed on 2026-01-01 00:00:00\n", b"exit status 7"),
    (0, "", b"missing its completion marker"),
    (0, "-- Dump completed on 2026-01-01 00:00:00", b"missing its completion marker"),
])
def test_unfinished_sql_stays_partial(tmp_path, monkeypatch, exit_code, footer, diagnostic):
    executable(tmp_path, "mariadb-dump", f"""
import sys
assert '--single-transaction' in sys.argv and '--quick' in sys.argv
assert '--skip-routines' in sys.argv and '--skip-events' in sys.argv
assert all({PASSWORD!r} not in arg and 'restore-secret' not in arg for arg in sys.argv)
print('-- MariaDB dump 10.19  Distrib 11.8.1-MariaDB')
print('-- Server version\t11.8.1-MariaDB')
print('CREATE TABLE fixture (id INT)')
sys.stdout.write({footer!r})
print({PASSWORD!r}, file=sys.stderr)
raise SystemExit({exit_code})
""", monkeypatch)
    secret = tmp_path / "katchup-test.creds"
    secret.write_text(f"[client]\npassword={PASSWORD}\n")
    secret.chmod(0o600)
    config = configure(tmp_path, "mariadb", {"credentials": {"scope": "host", "path": str(secret)}})
    failed = capture(config, check=False)
    assert failed.returncode == 1
    assert diagnostic in failed.stderr
    assert PASSWORD.encode() not in failed.stderr and os.fsencode(secret) not in failed.stderr
    state = listing(config)
    assert state["partial"] == 1 and state["runs"] == []


@pytest.mark.parametrize("requested", [False, True])
def test_export_keeps_lock_after_parent_sigkill(tmp_path, monkeypatch, requested):
    started = tmp_path / "export-started"
    released = tmp_path / "release-export"
    executable(tmp_path, "mariadb-dump", f"""
from pathlib import Path
from time import monotonic, sleep

print('-- MariaDB dump 10.19  Distrib 11.8.1-MariaDB')
print('-- Server version\t11.8.1-MariaDB', flush=True)
try:
    Path({str(started)!r}).touch(exist_ok=False)
except FileExistsError:
    pass
else:
    deadline = monotonic() + 15
    while not Path({str(released)!r}).exists() and monotonic() < deadline:
        sleep(0.01)
print('-- Dump completed on 2026-01-01 00:00:00')
""", monkeypatch)
    config = configure(tmp_path, "mariadb", {})
    request_id = "1" * 32
    arguments = (
        ("capture-spool", "request", SELECTOR, request_id) if requested else ("capture", SELECTOR)
    )
    with subprocess.Popen([CLI, "--config", config, *arguments]) as process:
        try:
            deadline = monotonic() + 5
            while not started.exists() and process.poll() is None and monotonic() < deadline:
                sleep(0.01)
            assert started.is_file()
            spool = tmp_path / "spool" / SELECTOR / "partial"
            active, = spool.iterdir()
            dump = active / "components" / "databases" / "fixture" / ".database.sql.partial"
            initial = dump.read_bytes()
            if requested:
                concurrent = command(CLI, "--config", config, *arguments, "--output", "json")
                assert json.loads(concurrent.stdout)["status"] == "busy"
            process.kill()
            assert process.wait(timeout=5) == -signal.SIGKILL

            blocked = command(CLI, "--config", config, *arguments, "--output", "json", check=False)
            if requested:
                assert json.loads(blocked.stdout)["status"] == "busy"
            else:
                assert blocked.returncode == 1 and b"already running" in blocked.stderr
            assert list(spool.iterdir()) == [active]
            assert dump.read_bytes() == initial
            assert listing(config)["runs"] == []
        finally:
            if process.poll() is None:
                process.kill()
            released.touch()

    deadline = monotonic() + 5
    while monotonic() < deadline:
        retry = command(CLI, "--config", config, *arguments, "--output", "json", check=False)
        if retry.returncode == 0:
            result = json.loads(retry.stdout)
            if requested and result["status"] == "busy":
                sleep(0.05)
                continue
            if requested:
                assert result["status"] == "ready" and result["run_id"] == active.name
            else:
                assert result["recovered_partial"] == 1
            break
        assert b"already running" in retry.stderr
        sleep(0.05)
    else:
        pytest.fail("source lock did not release after the export ended")
    published(config, "mariadb-sql-v1", "mariadb")


@pytest.mark.skipif(
    os.getenv("KATCHUP_DATABASE_INTEGRATION") != "1",
    reason="requires opt-in and locally available PostgreSQL and MariaDB Podman images",
)
class TestNativeDatabaseCapture:
    @staticmethod
    @contextmanager
    def server(image, environment, port, data_directory):
        name = f"katchup-db-test-{uuid4().hex}"
        command(
            "podman", "run", "--pull=never", "--rm", "--detach", "--name", name,
            "--publish", f"127.0.0.1::{port}", "--tmpfs", data_directory,
            *(arg for key, value in environment.items() for arg in ("--env", f"{key}={value}")),
            image,
        )
        try:
            yield name
        finally:
            command("podman", "rm", "--force", "--volumes", name)

    @staticmethod
    def exec(container, *args, payload=None, check=True):
        flags = ("--interactive",) if payload is not None else ()
        return command("podman", "exec", *flags, container, *args, payload=payload, check=check)

    @staticmethod
    def wait_ready(connect):
        deadline = monotonic() + 60
        while monotonic() < deadline:
            result = connect()
            if result.returncode == 0:
                return
            sleep(0.25)
        pytest.fail(f"disposable database did not become ready: {result.stderr.decode()}")

    def write_secret(self, container, data):
        self.exec(container, "sh", "-c", 'umask 077; cat > "$1"', "sh", CONTAINER_SECRET, payload=data)

    @staticmethod
    def port(container, port):
        result = command("podman", "port", container, port)
        return int(result.stdout.strip().rsplit(b":", 1)[1])

    @pytest.mark.parametrize("scope", ["host", "container"])
    def test_mariadb_dump_and_import(self, tmp_path, monkeypatch, scope):
        if scope == "host" and not shutil.which("mariadb-dump"):
            pytest.skip("requires the host mariadb-dump client")
        with self.server("docker.io/library/mariadb:11.8", {
            "MARIADB_ROOT_PASSWORD": PASSWORD, "MARIADB_DATABASE": DATABASE,
        }, "3306", "/var/lib/mysql") as container:
            data = f"[client]\npassword={PASSWORD}\n".encode()
            self.write_secret(container, data)
            client = ("mariadb", f"--defaults-file={CONTAINER_SECRET}", "--host=127.0.0.1", "--user=root")
            self.wait_ready(lambda: self.exec(container, *client, "-e", "SELECT 1", check=False))
            self.exec(container, *client, DATABASE, payload=b"""
CREATE TABLE notes (id INT PRIMARY KEY, body VARCHAR(40)) ENGINE=InnoDB;
INSERT INTO notes VALUES (1, 'synthetic row');
CREATE PROCEDURE fixture_routine() SELECT 1;
CREATE EVENT fixture_event ON SCHEDULE EVERY 1 DAY DISABLE DO SELECT 1;
CREATE DATABASE restored_fixture;
""")
            create = {"host": "127.0.0.1", "user": "root", "routines": True, "events": True}
            if scope == "host":
                secret = tmp_path / "katchup-test.creds"
                secret.write_bytes(data)
                secret.chmod(0o600)
                create["port"] = self.port(container, "3306")
            else:
                secret = CONTAINER_SECRET
                create["container"] = container
            create["credentials"] = {"scope": scope, "path": str(secret)}
            config = configure(tmp_path, "mariadb", create)
            with monkeypatch.context() as environment:
                if scope == "container":
                    environment.setenv("CONTAINER_HOST", f"unix://{tmp_path}/absent-podman.sock")
                    assert command("podman", "inspect", container, check=False).returncode != 0
                capture(config)
            component, dumps = published(config, "mariadb-sql-v1", "mariadb")
            assert component["tools"]["mariadb-dump"]
            dump = dumps["database.sql"]
            assert b"fixture_routine" in dump and b"fixture_event" in dump
            self.exec(container, *client, "restored_fixture", payload=dump)
            result = self.exec(container, *client, "-N", "restored_fixture", "-e", "SELECT body FROM notes")
            assert result.stdout == b"synthetic row\n"

    @pytest.mark.parametrize("scope", ["host", "container"])
    def test_postgresql_archive_and_globals(self, tmp_path, monkeypatch, scope):
        if scope == "host" and not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore", "pg_dumpall")):
            pytest.skip("requires host PostgreSQL tools compatible with the test image")
        with self.server("docker.io/library/postgres:18", {
            "POSTGRES_PASSWORD": PASSWORD, "POSTGRES_DB": DATABASE,
        }, "5432", "/var/lib/postgresql") as container:
            self.write_secret(container, f"127.0.0.1:*:*:postgres:{PASSWORD}\n".encode())
            psql = (
                "env", f"PGPASSFILE={CONTAINER_SECRET}", "psql",
                "-X", "-w", "-h", "127.0.0.1", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
            )
            self.wait_ready(lambda: self.exec(container, *psql, "-d", DATABASE, "-c", "SELECT 1", check=False))
            self.exec(container, *psql, "-d", DATABASE, payload=b"""
CREATE TABLE notes (id int PRIMARY KEY, body text);
INSERT INTO notes VALUES (1, 'synthetic row');
INSERT INTO notes SELECT i, md5(i::text) FROM generate_series(2, 2000) AS i;
CREATE ROLE fixture_role;
CREATE DATABASE restored_fixture;
""")
            create = {"host": "127.0.0.1", "user": "postgres", "globals": True}
            if scope == "host":
                secret = tmp_path / "katchup-test.creds"
                secret.write_text(f"127.0.0.1:*:*:postgres:{PASSWORD}\n")
                secret.chmod(0o600)
                create["port"] = self.port(container, "5432")
            else:
                secret = CONTAINER_SECRET
                create["container"] = container
            create["credentials"] = {"scope": scope, "path": str(secret)}
            config = configure(tmp_path, "postgresql", create)
            if scope == "container":
                with socket.socket(socket.AF_UNIX) as remote, monkeypatch.context() as environment:
                    address = tmp_path / "remote.sock"
                    remote.bind(str(address))
                    remote.listen()
                    remote.setblocking(False)
                    podman_config = tmp_path / "containers-override.conf"
                    podman_config.write_text(
                        '[engine]\nremote = true\nactive_service = "fixture"\n'
                        '[engine.service_destinations.fixture]\n'
                        f'uri = "unix://{address}"\n'
                    )
                    environment.delenv("CONTAINER_HOST", raising=False)
                    environment.delenv("CONTAINER_CONNECTION", raising=False)
                    environment.setenv("CONTAINERS_CONF_OVERRIDE", str(podman_config))
                    blocked = capture(config, check=False)
                    assert blocked.returncode == 1
                    assert listing(config)["runs"] == []
                    with pytest.raises(BlockingIOError):
                        remote.accept()
            capture(config)
            component, dumps = published(config, "postgresql-custom-v1", "postgresql")
            assert component["tools"]["pg_dump"] and component["tools"]["pg_dumpall"]
            assert component["details"]["globals"]["format"] == "postgresql-globals-sql-v1"
            assert b"CREATE ROLE fixture_role;" in dumps["globals.sql"]
            assert b"SCRAM-SHA-256" not in dumps["globals.sql"]
            self.exec(
                container, "env", f"PGPASSFILE={CONTAINER_SECRET}", "pg_restore",
                "--exit-on-error", "-w", "-h", "127.0.0.1", "-U", "postgres",
                "-d", "restored_fixture", payload=dumps["database.dump"],
            )
            result = self.exec(
                container, *psql, "-At", "-d", "restored_fixture",
                "-c", "SELECT body FROM notes WHERE id = 1",
            )
            assert result.stdout == b"synthetic row\n"

            if scope == "container":
                # Leave the TOC intact while removing half the compressed data.
                # Exercise the real pg_restore verifier against the damaged stream.
                executable(tmp_path, "podman", f"""
import subprocess
import sys
command = [{shutil.which("podman")!r}, *sys.argv[1:]]
if 'pg_dump' in command:
    dump = subprocess.check_output(command)
    sys.stdout.buffer.write(dump[:len(dump) // 2])
else:
    raise SystemExit(subprocess.call(command))
""", monkeypatch)
                failed = capture(config, check=False)
                assert failed.returncode == 1 and b"pg_restore failed" in failed.stderr
                state = listing(config)
                assert state["partial"] == 1 and len(state["runs"]) == 1

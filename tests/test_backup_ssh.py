"""Installed CLI tests using disposable OpenSSH keys, source data and Btrfs history."""

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from test_capture import CLI
from test_capture_request_ssh import ssh, wait_for

pytestmark = pytest.mark.skipif(
    os.getenv("KATCHUP_TEST_SSH") != "1" or os.geteuid() == 0 or not os.getenv("KATCHUP_TEST_BTRFS_DIR"),
    reason="requires opt-in OpenSSH and a disposable Btrfs directory",
)

FIRST, SECOND, THIRD = "zz/zeta", "zz/alpha", "aa/omega"


@pytest.fixture
def ssh_environment(tmp_path):
    remote_bin = tmp_path / "remote-bin"
    remote_bin.mkdir()
    (remote_bin / "katchup").symlink_to(CLI)
    return {
        "PATH": f"{remote_bin}:/usr/bin:/bin:/usr/sbin",
        "KATCHUP_CONFIG": str(tmp_path / "source-config.yaml"),
    }


class ManagedSite:
    def __init__(self, path, ssh, storage):
        self.path = path
        self.ssh = ssh
        self.storage = storage
        self.config = path / "collector-config.yaml"
        self.source_config = path / "source-config.yaml"
        self.spool = path / "spool"
        self.data = path / "data"
        self.data.write_bytes(b"fixture contents")
        for config, storage_path in ((self.config, storage), (self.source_config, path / "unused-storage")):
            config.write_text(json.dumps({
                "version": 1, "host_files": ["zz.yaml", "aa.yaml"],
                "storage": {"backend": "btrfs", "path": str(storage_path)},
            }))
        source = {"files": {"doc": {"path": str(self.data)}}}
        for name, sources in (("zz", {"zeta": source, "alpha": source}), ("aa", {"omega": source})):
            (path / f"{name}.yaml").write_text(json.dumps({
                "version": 1, "ssh_alias": "managed-fixture", "spool": str(self.spool), "sources": sources,
            }))

        # Route the configured alias to the disposable server without reading or
        # modifying the host account's client configuration. The shim can drop
        # a request before dispatch or withhold an acknowledgement response.
        local_bin = path / "local-bin"
        local_bin.mkdir()
        client = local_bin / "ssh"
        base = ssh("true")
        options = [option for option in base[1:base.index("--")] if option != "-n"]
        target = base[-2]
        client.write_text(f"""#!{sys.executable}
import os
import shlex
import subprocess
import sys
from pathlib import Path

root = Path({str(path)!r})
args = sys.argv[1:]
alias = args.index("managed-fixture")
fields = args[alias + 1:]
if len(fields) == 1:
    fields = shlex.split(fields[0])
event = " ".join(fields[2:5]) if fields[0] == "katchup" else "rsync"
with (root / "events").open("a") as log:
    print(event, file=log)
args[alias] = {target!r}
command = [{shutil.which("ssh")!r}, *{options!r}, *args]
drop = root / "drop-dispatch"
if event.startswith("request ") and drop.exists():
    drop.unlink()
    raise SystemExit(255)
drop = root / "drop-credential-dispatch"
if event.startswith("request-v1 ") and drop.exists():
    drop.unlink()
    raise SystemExit(1)
drop = root / "drop-ack"
if event.startswith("ack ") and drop.exists():
    drop.unlink()
    result = subprocess.run(command, stdout=subprocess.DEVNULL)
    raise SystemExit(result.returncode or 255)
os.execv(command[0], command)
""")
        client.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{local_bin}:{os.environ['PATH']}:/usr/sbin"}

    def command(self, *args):
        return (CLI, "--config", self.config, "backup", *args, "--output", "json")

    def run(self, *args, code=0):
        result = subprocess.run(self.command(*args), env=self.env, capture_output=True, text=True, timeout=30)
        if result.returncode != code:
            pytest.fail(f"backup exited {result.returncode}\n{result.stderr}{result.stdout}")
        return json.loads(result.stdout)

    def remote(self, *args):
        result = subprocess.run(self.ssh("katchup", *args, "--output", "json"), capture_output=True,
                                text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def events(self):
        log = self.path / "events"
        return log.read_text().splitlines() if log.exists() else []

    def assert_snapshot(self, selector, run_id):
        path = self.storage / "history" / selector / "published" / run_id / "snapshot"
        result = subprocess.check_output(["btrfs", "property", "get", "-ts", path, "ro"],
                                         env=self.env, text=True)
        assert result.strip() == "ro=true"
        manifest = json.loads((path / "manifest.json").read_text())
        assert manifest["run_id"] == run_id and manifest["selector"] == selector
        return path


@pytest.fixture
def managed(tmp_path, ssh):
    btrfs = shutil.which("btrfs", path=os.environ["PATH"] + ":/usr/sbin")
    assert btrfs
    with tempfile.TemporaryDirectory(dir=os.environ["KATCHUP_TEST_BTRFS_DIR"]) as directory:
        storage = Path(directory) / "collector"
        yield ManagedSite(tmp_path, ssh, storage)
        candidates = [
            *storage.glob("history/*/*/published/*/snapshot"), *storage.glob("history/*/*/partial/*/snapshot"),
            *storage.glob("history/*/*/partial/*"),
        ]
        for path in candidates:
            if path.stat().st_ino == 256:
                subprocess.run([btrfs, "property", "set", "-ts", path, "ro", "false"], check=True)
                subprocess.run([btrfs, "subvolume", "delete", "--commit-after", path], check=True)


def test_order_backlog_and_disconnect_before_dispatch(managed):
    old = [managed.remote("capture", FIRST)["run_id"] for _ in range(3)]
    (managed.path / "drop-dispatch").touch()
    report = managed.run()
    assert [row["selector"] for row in report["sources"]] == [FIRST, SECOND, THIRD]
    assert all(row["status"] == "completed" for row in report["sources"])
    row = report["sources"][0]
    assert set(row["collections"][0]["acknowledged"]) == set(old)
    events = managed.events()
    first_request = f"request {FIRST} {row['request_id']}"
    assert events[:3] == [first_request, f"status {FIRST} {row['request_id']}", first_request]
    assert events.count(first_request) == 3  # pre-dispatch loss, backlog, then capture
    handoffs = [
        (event.split()[0], event.split()[1])
        for event in events if event.startswith(("request ", "ack "))
    ]
    assert handoffs[-5:] == [
        ("ack", FIRST), ("request", SECOND), ("ack", SECOND), ("request", THIRD), ("ack", THIRD),
    ]
    for row in report["sources"]:
        name, run_id = row["selector"], row["run_id"]
        managed.assert_snapshot(name, run_id)
        assert managed.remote("capture-spool", "list", name)["runs"] == []


def test_restart_resumes_active_request_and_blocks_other_selectors(managed):
    host = managed.path / "zz.yaml"
    config = json.loads(host.read_text())
    config["sources"]["alpha"]["databases"] = {"doc": {"engine": "mariadb", "create": {"database": "fixture"}}}
    host.write_text(json.dumps(config))
    marker = managed.path / "capturing"
    release = managed.path / "release"
    dump = managed.path / "remote-bin/mariadb-dump"
    dump.write_text(f"""#!{sys.executable}
from pathlib import Path
from time import monotonic, sleep

print("-- MariaDB dump 10.19  Distrib 11.8.1-MariaDB")
print("-- Server version\t11.8.1-MariaDB", flush=True)
Path({str(marker)!r}).touch()
deadline = monotonic() + 30
while not Path({str(release)!r}).exists():
    if monotonic() >= deadline:
        raise SystemExit(1)
    sleep(0.02)
print("-- Dump completed on 2026-01-01 00:00:00")
""")
    dump.chmod(0o700)

    with subprocess.Popen(managed.command(), env=managed.env, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as collector:
        try:
            wait_for(marker.exists)
            seq = managed.storage / ".backup/sequence.json"
            request_id = json.loads(seq.read_text())["capture"]["request_id"]
            rejected = subprocess.run(managed.command(THIRD), env=managed.env, capture_output=True,
                                      text=True, timeout=5)
            assert rejected.returncode == 1 and "another backup is already running" in rejected.stderr
            os.killpg(collector.pid, signal.SIGKILL)
            collector.communicate(timeout=5)

            assert managed.remote("capture-spool", "status", SECOND, request_id)["status"] == "busy"
            previous_events = managed.events()
            report = managed.run(THIRD, code=1)
            row, = report["sources"]
            assert (row["status"], row["selector"], row["request_id"]) == ("pending", SECOND, request_id)
            assert previous_events[-1] == f"request {SECOND} {request_id}"
            assert managed.events() == previous_events
        finally:
            release.touch()
            if collector.poll() is None:
                os.killpg(collector.pid, signal.SIGKILL)
            collector.communicate(timeout=5)

    report = managed.run()
    assert [row["selector"] for row in report["sources"]] == [SECOND, THIRD]
    assert report["sources"][0]["request_id"] == request_id
    assert managed.events().count(f"request {SECOND} {request_id}") == 1
    for selector in (FIRST, SECOND, THIRD):
        assert len(tuple((managed.spool / selector / "requests").iterdir())) == 1


def test_resume_interrupted_transfer_and_lost_ack(managed):
    managed.data.write_bytes(os.urandom(2 * 1024 * 1024))
    with subprocess.Popen(managed.command(FIRST, "--bwlimit", "128"), env=managed.env, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as collector:
        try:
            history = managed.storage / "history" / FIRST
            wait_for(lambda: any(file.name.startswith(".data.") and file.stat().st_size
                                 for file in (history / "partial").rglob("*")))
            os.killpg(collector.pid, signal.SIGTERM)
            _, stderr = collector.communicate(timeout=10)
            assert collector.returncode == 130, stderr
        finally:
            if collector.poll() is None:
                os.killpg(collector.pid, signal.SIGKILL)
            collector.communicate(timeout=5)

    stage, = (history / "partial").iterdir()
    run_id = stage.name
    source = managed.remote("capture-spool", "list", FIRST)
    assert [run["manifest"]["run_id"] for run in source["runs"]] == [run_id]
    assert not list((history / "published").iterdir())
    (managed.path / "drop-ack").touch()
    report = managed.run(FIRST, code=1)
    row, = report["sources"]
    assert row["status"] == "pending" and row["run_id"] == run_id
    snapshot = managed.assert_snapshot(FIRST, run_id)
    artifact, = json.loads((snapshot / "manifest.json").read_text())["components"][0]["artifacts"]
    assert (snapshot / artifact["path"] / managed.data.relative_to("/")).read_bytes() == managed.data.read_bytes()
    assert not (history / "acknowledged" / run_id).exists()
    assert managed.remote("capture-spool", "status", FIRST, row["request_id"])["status"] == "acknowledged"

    report = managed.run(FIRST)
    row, = report["sources"]
    assert row["status"] == "completed" and row["run_id"] == run_id
    assert managed.assert_snapshot(FIRST, run_id) == snapshot
    assert managed.events().count(f"request {FIRST} {row['request_id']}") == 1
    assert managed.events().count(f"ack {FIRST} {run_id}") == 2
    assert managed.events().count("rsync") == 2


def test_confirmed_capture_error_still_runs_other_sources(managed):
    path = managed.path / "zz.yaml"
    config = json.loads(path.read_text())
    config["sources"]["zeta"]["files"]["doc"]["path"] = str(managed.path / "absent")
    path.write_text(json.dumps(config))
    report = managed.run(code=1)
    assert [(row["selector"], row["status"]) for row in report["sources"]] == [
        (FIRST, "failed"), (SECOND, "completed"), (THIRD, "completed"),
    ]
    assert not report["remaining"]


@pytest.mark.parametrize("disconnect", [False, True])
def test_credential_request_failure_before_challenge_advances_sequence(managed, disconnect):
    host_path = managed.path / "zz.yaml"
    host = json.loads(host_path.read_text())
    del host["sources"]["alpha"]
    host["sources"]["zeta"]["databases"] = {
        "catalog": {
            "engine": "mariadb",
            "create": {"database": "fixture", "credentials": {"scope": "collector"}},
        },
    }
    host["spool"] = str(managed.path / "absent-parent" / "spool")
    host_path.write_text(json.dumps(host))
    if disconnect:
        (managed.path / "drop-credential-dispatch").touch()

    report = managed.run(code=1)
    assert [(row["selector"], row["status"]) for row in report["sources"]] == [
        (FIRST, "failed"), (THIRD, "completed"),
    ]
    assert not report["remaining"]
    first, third = report["sources"]
    assert "exited with status 1" in first["error"] and "absent-parent" not in first["error"]
    request = f"request-v1 {FIRST} {first['request_id']}"
    status = f"status {FIRST} {first['request_id']}"
    expected = [request, status] * (2 if disconnect else 1)
    assert managed.events()[:len(expected) + 1] == [*expected, f"request {THIRD} {third['request_id']}"]
    managed.assert_snapshot(THIRD, third["run_id"])


@pytest.fixture
def mariadb(tmp_path):
    server, installer, client, dump = (
        shutil.which(name, path=os.defpath + ":/usr/sbin") for name in
        ("mariadbd", "mariadb-install-db", "mariadb", "mariadb-dump")
    )
    assert all((server, installer, client, dump)), "the credential integration requires native MariaDB"
    # MariaDB's socket path has a short OS limit, independent of pytest's base directory.
    with tempfile.TemporaryDirectory(prefix="katchup-mdb-") as directory:
        root = Path(directory)
        env = {"HOME": directory, "XDG_CONFIG_HOME": directory, "PATH": "/usr/bin:/bin:/usr/sbin"}
        socket = root / "db.sock"
        data = root / "data"
        subprocess.run(
            [installer, "--no-defaults", "--skip-test-db", "--auth-root-authentication-method=normal",
             f"--datadir={data}"], env=env, check=True, capture_output=True, timeout=30,
        )
        log = tmp_path / "mariadb.log"
        with log.open("wb") as stream, subprocess.Popen(
            [server, "--no-defaults", "--skip-networking", f"--datadir={data}", f"--socket={socket}",
             f"--pid-file={root / 'pid'}"], env=env, stderr=stream,
        ) as process:
            connect = [client, "--no-defaults", "--protocol=socket", f"--socket={socket}", "-u", "root"]

            def execute(sql):
                return subprocess.run(connect, input=sql, env=env, capture_output=True, text=True, timeout=5)

            try:
                wait_for(lambda: process.poll() is not None or not execute("SELECT 1").returncode)
                assert process.poll() is None, log.read_text()
                yield socket, dump, execute
            finally:
                process.terminate()
                process.wait(timeout=10)


@pytest.mark.skipif(os.getenv("KATCHUP_TEST_COLLECTOR_MARIADB") != "1", reason="requires disposable MariaDB")
def test_native_collector_credentials(managed, mariadb):
    socket, native_dump, execute = mariadb
    path = managed.path
    host_path = path / "zz.yaml"
    host = json.loads(host_path.read_text())
    source = host["sources"]["zeta"]
    source["databases"] = {}
    secrets = []
    bindings = {}

    def sql_literal(value):
        return "'" + value.replace("'", "''") + "'"

    def login_literal(value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    for db in ("site_one", "site_two"):
        user = f'{db} #;\'"\\$'
        password = f' {db} synthetic #;"\'\\$()= '
        account = sql_literal(user) + "@'localhost'"
        setup = execute(
            "SET sql_mode='NO_BACKSLASH_ESCAPES';"
            f"CREATE DATABASE {db}; CREATE TABLE {db}.fixture (value VARCHAR(30));"
            f"INSERT INTO {db}.fixture VALUES ('fixture-{db}');"
            f"CREATE USER {account} IDENTIFIED BY {sql_literal(password)};"
            f"GRANT SELECT, SHOW VIEW, TRIGGER ON {db}.* TO {account};"
        )
        assert setup.returncode == 0, setup.stderr
        credential = path / f"{db}.cnf"
        credential.write_text(f"[client]\nuser={login_literal(user)}\npassword={login_literal(password)}\n")
        credential.chmod(0o600)
        bindings[db] = str(credential)
        contents = credential.read_bytes()
        secrets.extend((user.encode(), password.encode(), contents, base64.b64encode(contents)))
        source["databases"][db] = {
            "engine": "mariadb",
            "create": {"database": db, "host": str(socket), "credentials": {"scope": "collector"}},
        }
    # Fill the spool through the installed legacy host credentials flow.
    legacy_login = path / "legacy-source.cnf"
    legacy_login.write_bytes(Path(bindings["site_one"]).read_bytes())
    legacy_login.chmod(0o600)
    legacy_host = json.loads(host_path.read_text())
    legacy_host["sources"]["zeta"]["databases"] = {
        "site_one": {
            "engine": "mariadb",
            "create": {
                **source["databases"]["site_one"]["create"],
                "credentials": {"scope": "host", "path": str(legacy_login)},
            },
        },
    }
    host_path.write_text(json.dumps(legacy_host))
    old = [managed.remote("capture", FIRST)["run_id"] for _ in range(3)]
    legacy_sql = managed.spool / FIRST / "ready" / old[0] / "components/databases/site_one/database.sql"
    assert "fixture-site_one" in legacy_sql.read_text()
    legacy_login.unlink()
    host_path.write_text(json.dumps(host))

    config = json.loads(managed.config.read_text())
    config["collector_credentials"] = {FIRST: bindings}
    managed.config.write_text(json.dumps(config))
    for credential in bindings.values():
        Path(credential).chmod(0o000)
    events = managed.events()
    previews = managed.run(FIRST, "--dry-run")
    assert previews["dry_run"] and all(value not in str(previews) for value in bindings.values())
    inventory = subprocess.check_output(
        [CLI, "--config", managed.config, "inventory", "--output", "json"], env=managed.env, text=True,
    )
    assert "site_one" in inventory and all(value not in inventory for value in bindings.values())
    assert managed.events() == events
    for credential in bindings.values():
        Path(credential).chmod(0o600)

    # When installed side versions/configuration disagree, no native client
    # runs. Legacy request/status remain available on the upgraded source.
    legacy = subprocess.run(
        managed.ssh("katchup", "capture-spool", "request", FIRST, "8" * 32, "--max-pending", "4"),
        capture_output=True, text=True, timeout=10,
    )
    assert legacy.returncode == 1 and "credential-enabled SSH backup request" in legacy.stderr

    dump = path / "remote-bin/mariadb-dump"
    marker = path / "dump-started"
    release = path / "release-mariadb"
    dump.write_text(f"""#!{sys.executable}
import os
import sys
from pathlib import Path
from time import monotonic, sleep

root = Path({str(path)!r})
defaults, = [a for a in sys.argv if a.startswith("--defaults-file=")]
assert defaults.startswith("--defaults-file=/proc/self/fd/")
fd_path = defaults.split("=", 1)[1]
assert os.readlink(fd_path).startswith("/memfd:katchup-mariadb-login")
assert "MYSQL_PWD" not in os.environ
assert not any("synthetic #" in value for value in [*sys.argv, *os.environ.values()])
(root / "dump-started").write_text(str(os.getppid()))
deadline = monotonic() + 30
while not (root / "release-mariadb").exists():
    if monotonic() >= deadline:
        raise SystemExit(1)
    sleep(0.02)
os.execv({native_dump!r}, [{native_dump!r}, *sys.argv[1:]])
""")
    dump.chmod(0o700)

    with subprocess.Popen(managed.command(FIRST), env=managed.env, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as collector:
        try:
            wait_for(lambda: marker.exists() and marker.read_text())
            request_id = json.loads((managed.storage / ".backup/sequence.json").read_text())["capture"]["request_id"]
            state = managed.remote("capture-spool", "status", FIRST, request_id)
            assert state["status"] == "busy"
            partial = managed.spool / FIRST / "partial"
            attempt, = partial.iterdir()
            os.killpg(collector.pid, signal.SIGKILL)
            collector.communicate(timeout=5)
            subprocess.run(managed.ssh("kill", "-KILL", marker.read_text()), check=True, timeout=5)
            assert managed.remote("capture-spool", "status", FIRST, request_id)["status"] == "busy"
        finally:
            release.touch()
            if collector.poll() is None:
                os.killpg(collector.pid, signal.SIGKILL)
            collector.communicate(timeout=5)

    wait_for(lambda: managed.remote("capture-spool", "status", FIRST, request_id)["status"] == "interrupted")
    (path / "drop-ack").touch()
    row, = managed.run(FIRST, code=1)["sources"]
    assert (row["status"], row["request_id"], row["run_id"]) == ("pending", request_id, attempt.name)
    snapshot = managed.assert_snapshot(FIRST, attempt.name)
    for db in bindings:
        sql = (snapshot / "components/databases" / db / "database.sql").read_text()
        assert f"fixture-{db}" in sql and "-- Dump completed on " in sql
        imported = execute(f"CREATE DATABASE restore_{db}; USE restore_{db};\n{sql}")
        assert imported.returncode == 0, imported.stderr
        restored = execute(f"SELECT value FROM restore_{db}.fixture")
        assert restored.returncode == 0 and restored.stdout.splitlines() == ["value", f"fixture-{db}"]
    assert set(old) <= {
        event.split()[2] for event in managed.events() if event.startswith(f"ack {FIRST} ")
    }
    assert managed.events().count(f"request-v1 {FIRST} {request_id}") == 3  # backlog, killed, retry
    for credential in bindings.values():
        Path(credential).unlink()
    row, = managed.run(FIRST)["sources"]
    assert row["status"] == "completed" and row["run_id"] == attempt.name
    assert managed.remote("capture-spool", "status", FIRST, request_id)["status"] == "acknowledged"
    assert not list((managed.spool / FIRST / "partial").iterdir())

    failed = managed.run(FIRST, code=1)["sources"][0]
    assert failed["status"] == "pending" and "could not read the collector credential file" in failed["error"]
    assert not list((managed.spool / FIRST / "partial").iterdir())
    for db, credential in bindings.items():
        file = Path(credential)
        user = f'{db} #;\'"\\$'
        file.write_text(f"[client]\nuser={login_literal(user)}\npassword=incorrect-synthetic-login\n")
        file.chmod(0o600)
    rejected = managed.run(FIRST, code=1)["sources"][0]
    assert (rejected["status"], rejected["request_id"]) == ("failed", failed["request_id"])
    assert "exited with status 1" in rejected["error"] and "incorrect-synthetic-login" not in rejected["error"]
    assert not list((managed.spool / FIRST / "ready").iterdir())
    for credential in bindings.values():
        Path(credential).unlink()
    secrets.append(b"incorrect-synthetic-login")
    for root in (path, managed.storage):
        for file in root.rglob("*"):
            if file.is_file() and not file.is_symlink() and file != path / "mariadb.log":
                contents = file.read_bytes()
                assert not any(secret in contents for secret in secrets), file


@pytest.mark.parametrize("legacy", [False, True])
def test_incompatible_source_rejects_credential_request(managed, legacy):
    if legacy:
        if not (old_cli := os.getenv("KATCHUP_TEST_LEGACY_CLI")):
            pytest.skip("requires installed pre-protocol Katchup")
        launcher = managed.path / "remote-bin/katchup"
        launcher.unlink()
        launcher.symlink_to(Path(old_cli))
    host_path = managed.path / "zz.yaml"
    host = json.loads(host_path.read_text())
    # Opt in on the collector only.
    collector_hosts = managed.path / "collector-hosts"
    collector_hosts.mkdir()
    host["sources"]["zeta"]["databases"] = {
        "catalog": {"engine": "mariadb", "create": {"database": "fixture",
                                                 "credentials": {"scope": "collector"}}},
    }
    (collector_hosts / "zz.yaml").write_text(json.dumps(host))
    config = json.loads(managed.config.read_text())
    config["host_files"][0] = "collector-hosts/zz.yaml"
    config["collector_credentials"] = {FIRST: {"catalog": str(managed.path / "absent-login.cnf")}}
    managed.config.write_text(json.dumps(config))

    row, = managed.run(FIRST, code=1)["sources"]
    expected = "did not accept the credential protocol" if legacy else "has no database components"
    assert row["status"] == "pending" and expected in row["error"]
    assert managed.events() == [f"request-v1 {FIRST} {row['request_id']}"]
    assert managed.remote("capture-spool", "status", FIRST, row["request_id"])["status"] == "unknown"


@pytest.mark.skipif(
    os.getenv("KATCHUP_TEST_SYSTEMD") != "1",
    reason="requires opt-in and a disposable systemd user manager",
)
def test_scheduled_backup_reads_yaml_on_every_run(managed):
    env = managed.env.copy()
    env.pop("XDG_CONFIG_HOME", None)
    units = Path.home() / ".config/systemd/user"
    service = units / "katchup-backup.service"
    timer = units / "katchup-backup.timer"
    overrides = units / f"{service.name}.d"
    override = overrides / "tools.conf"
    assert not any(path.exists() or path.is_symlink() for path in (service, timer, overrides))

    def run(*command):
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, f"{command}\n{result.stderr}{result.stdout}"
        return result.stdout.strip()

    def systemctl(*args):
        return run("systemctl", "--user", *args)

    def assert_completed(selectors):
        systemctl("start", service.name)
        assert systemctl("show", "-p", "Result", "--value", service.name) == "success"
        for selector in selectors:
            published = managed.storage / "history" / selector / "published"
            snapshots = list(published.iterdir())
            assert snapshots
            for entry in snapshots:
                managed.assert_snapshot(selector, entry.name)
            assert managed.remote("capture-spool", "list", selector)["runs"] == []

    config = managed.path / r'collector %n ${HOME} "quoted" \ config.yaml'
    managed.config.rename(config)
    launcher = managed.path / r'backup [env=prod] %n ${HOME} "quoted" \ launcher' / "katchup"
    launcher.parent.mkdir()
    launcher.symlink_to(CLI)
    zone = "Europe/Berlin"
    future = datetime.now(ZoneInfo(zone)) + timedelta(days=2)
    command = (launcher, "--config", config, "schedule", "install", "--on-calendar",
               f"{future:%Y-%m-%d %H:%M:%S} {zone}", "--enable")
    try:
        assert "Next elapse:" in run(*command, "--dry-run")
        assert not service.exists() and not timer.exists()
        overrides.mkdir(parents=True)
        # Match the configured SSH alias to the loopback fixture and make
        # Btrfs tools available independently of the caller's shell PATH.
        tools = f'{managed.path / "local-bin"}:/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin'
        override.write_text(f"[Service]\nEnvironment=PATH={tools}\n")
        run(*command)
        run("systemd-analyze", "--user", "verify", service, timer)
        assert systemctl("is-enabled", timer.name) == "enabled"
        assert systemctl("is-active", timer.name) == "active"
        assert systemctl("show", "-p", "NextElapseUSecRealtime", "--value", timer.name)
        before = [(path.read_bytes(), path.stat().st_ino) for path in (service, timer)]
        run(*command)
        assert [(path.read_bytes(), path.stat().st_ino) for path in (service, timer)] == before

        assert_completed((FIRST, SECOND, THIRD))
        extra = "aa/new-site"
        path = managed.path / "aa.yaml"
        host = json.loads(path.read_text())
        host["sources"]["new-site"] = host["sources"]["omega"]
        path.write_text(json.dumps(host))
        assert_completed((FIRST, SECOND, THIRD, extra))
        assert [(path.read_bytes(), path.stat().st_ino) for path in (service, timer)] == before

        systemctl("disable", "--now", timer.name)
        assert systemctl("show", "-p", "ActiveState", "--value", timer.name) == "inactive"
        assert systemctl("show", "-p", "UnitFileState", "--value", timer.name) == "disabled"
    finally:
        if timer.exists():
            systemctl("disable", "--now", timer.name)
        if service.exists():
            systemctl("stop", service.name)
        override.unlink(missing_ok=True)
        if overrides.exists():
            overrides.rmdir()
        service.unlink(missing_ok=True)
        timer.unlink(missing_ok=True)
        systemctl("daemon-reload")

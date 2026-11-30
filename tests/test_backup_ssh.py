"""Installed CLI tests using disposable OpenSSH keys, source data and Btrfs history."""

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

import errno
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest
from typer.testing import CliRunner

from katchup import storage, transport
from katchup.capture import capture_source
from katchup.capture_fs import CaptureError
from katchup.cli import app
from katchup.collector import collect_source
from katchup.config import Retention, load_config
from katchup.manifest import digest
from katchup.spool import SourceSpool

SELECTOR = "demo/site"


@pytest.fixture
def backend(monkeypatch):
    real_path = os.environ.get("KATCHUP_TEST_BTRFS_DIR")
    if real_path:
        yield Path(real_path)
        return
    subvolumes = {}

    def fake_btrfs(*args, pass_fds):
        if args[:2] in (("filesystem", "sync"), ("subvolume", "sync")):
            return ""
        if args[:2] == ("subvolume", "create"):
            args[-1].mkdir()
            subvolumes[args[-1].stat().st_ino] = False
        elif args[:3] == ("subvolume", "snapshot", "-r"):
            subprocess.run(["cp", "-a", args[-2], args[-1]], check=True)
            subvolumes[args[-1].stat().st_ino] = True
        elif args[:3] == ("subvolume", "delete", "--commit-after"):
            del subvolumes[args[-1].stat().st_ino]
            shutil.rmtree(args[-1])
        elif args[:3] == ("property", "set", "-ts") and args[-2:] == ("ro", "false"):
            subvolumes[args[3].stat().st_ino] = False
        else:
            pytest.fail(f"unexpected Btrfs call {args}")
        return ""

    def fake_subvolume(self, path, *, readonly):
        if not path.exists():
            return False
        if readonly is not None:
            assert subvolumes[path.stat().st_ino] == readonly
        return True

    monkeypatch.setattr(storage.SourceHistory, "_subvolume", fake_subvolume)
    monkeypatch.setattr(storage, "btrfs_filesystem_id", lambda fd: "test")
    monkeypatch.setattr(storage, "btrfs", fake_btrfs)
    yield None


@pytest.fixture
def site(tmp_path, backend, monkeypatch):
    source = tmp_path / "files"
    source.mkdir()
    root = backend / tmp_path.name if backend else tmp_path
    if backend:
        root.mkdir()
    spool = tmp_path / "spool"
    local = root / "collector"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"version: 1\nhost_files: [demo.yaml]\nstorage: {{backend: btrfs, path: {local}}}\n"
        "retention: {daily: 6, weekly: 0, monthly: 0}\n"
    )
    host_config = tmp_path / "demo.yaml"
    host_config.write_text(
        f"version: 1\nssh_alias: source-demo\nspool: {spool}\nsources:\n"
        f"  site:\n    retention: {{daily: 2}}\n    files:\n      site: {{path: {source}}}\n"
    )
    config = load_config(config_path)
    history = storage.BtrfsStorage(local)
    remote = SourceSpool(config, SELECTOR)
    return Site(source, config_path, config, host_config, history, remote, monkeypatch)


class Site:
    def __init__(self, source, config_path, config, host_config, history, remote, monkeypatch):
        self.source = source
        self.config_path = config_path
        self.config = config
        self.host_config = host_config
        self.history = history
        self.remote = remote
        self.calls = []
        self.before_pull = lambda run, destination: None
        self.before_ack = lambda run_id: None
        self.after_ack = lambda run_id: None
        self.after_pull = lambda run, destination: None
        monkeypatch.setattr(transport, "_run", self.command)

    def capture(self, capture_date=None, contents=b"synthetic payload"):
        data = self.source / "data"
        data.write_bytes(contents)
        os.setxattr(data, "user.example", b"value")
        os.utime(data, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
        link = self.source / "hardlink"
        link.unlink(missing_ok=True)
        link.hardlink_to(data)
        symlink = self.source / "symlink"
        symlink.unlink(missing_ok=True)
        symlink.symlink_to("data")
        run = capture_source(self.config, SELECTOR).run
        if capture_date is not None:
            manifest = run.manifest
            manifest["started_at"] = manifest["finished_at"] = capture_date.isoformat()
            (run.path / "manifest.json").write_text(json.dumps(manifest))
        return run.manifest["run_id"]

    def command(self, command, action, alias, lock_fd):
        assert alias == "source-demo"
        self.calls.append((command, action))
        if command[0] == "ssh":
            options = set(command)
            assert {
                "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oPreferredAuthentications=publickey",
                "-oPasswordAuthentication=no", "-oKbdInteractiveAuthentication=no", "-oControlPath=none",
            } <= options
            fields = command[-1].split()
            if fields[2] == "list":
                return json.dumps({
                    "selector": SELECTOR,
                    "runs": [
                        {"manifest": run.manifest, "path": str(run.path), "manifest_sha256": run.manifest_sha256}
                        for run in self.remote.list_ready()
                    ],
                })
            assert fields[:4] == ["katchup", "capture-spool", "ack", SELECTOR]
            run_id, checksum = fields[4:6]
            self.before_ack(run_id)
            self.remote.acknowledge(run_id, checksum)
            self.after_ack(run_id)
            return json.dumps({"selector": SELECTOR, "run_id": run_id, "acknowledged": True})
        assert command[0] == "rsync"
        source = command[-2].removeprefix("source-demo:")
        destination = Path(command[-1])
        self.before_pull(Path(source), destination)
        result = subprocess.run([*command[:command.index("-e")], "--", source, command[-1]], capture_output=True)
        if result.returncode != 0:
            raise CaptureError(result.stderr.decode())
        self.after_pull(Path(source), destination)
        return ""

    def cli(self, *args):
        return CliRunner().invoke(app, ["--config", str(self.config_path), "collect", *args, "--output", "json"])

    def report(self, *args):
        return CliRunner().invoke(app, ["--config", str(self.config_path), *args])

    def pulls(self):
        return [command for command, _ in self.calls if command[0] == "rsync"]

    @property
    def state(self):
        return self.history.history / SELECTOR


def test_interrupted_transfer_reuses_staging_and_preserves_previous_point(site):
    prior_id = site.capture()
    assert site.cli().exit_code == 0
    run_id = site.capture(contents=b"another payload")

    def interrupted(remote, destination):
        assert remote.name == run_id
        data = destination / "partial-transfer"
        data.write_bytes(b"interrupted transfer")
        raise CaptureError("transfer interrupted")

    site.before_pull = interrupted
    failed = site.cli(SELECTOR, "--bwlimit", "400")
    assert failed.exit_code == 1
    assert "transfer interrupted" in failed.stdout
    assert [run.run_id for run in site.history.list_runs()] == [prior_id]
    partial = site.state / "partial" / run_id
    inode = partial.stat().st_ino
    assert (partial / "partial-transfer").exists()
    assert [run.path.name for run in site.remote.list_ready()] == [run_id]

    def resuming(remote, destination):
        assert remote.name == run_id and destination == partial
        assert destination.stat().st_ino == inode

    site.before_pull = resuming
    success = site.cli(SELECTOR, "--bwlimit", "400")
    assert success.exit_code == 0, success.output
    assert json.loads(success.stdout)["sources"][0]["published"] == [run_id]
    first, second = site.pulls()[-2:]
    assert first == second
    assert {"--partial", "--checksum", "--bwlimit=400"} <= set(second)
    assert not partial.exists()
    assert site.remote.list_ready() == ()


def test_local_enospc_leaves_partial_and_source_ready(site):
    prior = site.capture()
    assert site.cli().exit_code == 0
    run_id = site.capture()

    def no_space(*args):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    site.before_pull = no_space
    result = site.cli()
    assert result.exit_code == 1 and "No space left on device" in result.stdout
    assert [run.run_id for run in site.history.list_runs()] == [prior]
    assert [run.path.name for run in site.remote.list_ready()] == [run_id]
    assert (site.state / "partial" / run_id).exists()
    site.before_pull = lambda *args: None
    assert site.cli().exit_code == 0


def test_lost_ack_after_remote_cleanup_survives_restart(site):
    run_id = site.capture()

    def ack_arrives_then_connection_drops(ack_id):
        assert ack_id == run_id
        raise CaptureError("connection closed after remote acknowledgement")

    site.after_ack = ack_arrives_then_connection_drops
    assert site.cli().exit_code == 1
    assert site.remote.list_ready() == ()
    with site.history.open_run(SELECTOR, run_id) as run:
        snapshot = run.path
        inode = snapshot.stat().st_ino
        assert run.manifest_sha256 == digest((snapshot / "manifest.json").read_bytes())
    assert not (site.state / "acknowledged" / run_id).exists()

    site.after_ack = lambda run_id: None
    retry = site.cli()
    assert retry.exit_code == 0, retry.output
    assert json.loads(retry.stdout)["sources"][0] == {
        "selector": SELECTOR, "ok": True, "published": [], "acknowledged": [run_id], "pruned": [],
    }
    assert len(site.pulls()) == 1 and snapshot.stat().st_ino == inode


def test_backups_show_retired_local_history_and_remote_unknowns(site, monkeypatch):
    older = site.capture(datetime(2025, 1, 1, tzinfo=UTC))
    newer = site.capture(datetime(2025, 1, 2, tzinfo=UTC))
    assert site.cli().exit_code == 0

    pending = site.capture(datetime(2025, 1, 3, tzinfo=UTC))

    def remote_calls(command, action, alias, lock_fd):
        assert command[0] == "ssh" and " list " in command[-1]
        return site.command(command, action, alias, lock_fd)

    monkeypatch.setattr(transport, "_run", remote_calls)
    result = site.report("backups", SELECTOR, "--remote", "--output", "json")
    assert result.exit_code == 0, result.output
    source = json.loads(result.stdout)["sources"][0]
    assert source["configured"] is True
    assert [run["run_id"] for run in source["runs"]] == [newer, older]
    assert source["runs"][0]["captured_at"] == "2025-01-02T00:00:00+00:00"
    assert [(part["kind"], part["name"]) for part in source["runs"][0]["components"]] == [("files", "site")]
    assert source["remote"] == {
        "state": "known", "pending": [{"run_id": pending, "captured_at": "2025-01-03T00:00:00+00:00"}],
        "error": None,
    }

    def unreachable(*args):
        raise CaptureError("synthetic host unreachable")

    monkeypatch.setattr(transport, "_run", unreachable)
    result = site.report("backups", "--remote", "--output", "json")
    assert result.exit_code == 0, result.output
    unreachable_source = json.loads(result.stdout)["sources"][0]
    assert unreachable_source["runs"] == source["runs"]
    assert unreachable_source["remote"] == {
        "state": "unknown", "pending": None, "error": "synthetic host unreachable",
    }
    text_report = site.report("backups", "--remote")
    assert "Remote queue unknown" in text_report.stdout
    assert newer in text_report.stdout

    site.config_path.write_text(site.config_path.read_text().replace("[demo.yaml]", "[]"))
    result = site.report("backups", "--output", "json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "version": 1, "sources": [{
            "selector": SELECTOR, "configured": False, "runs": source["runs"],
            "remote": {"state": "retired", "pending": None, "error": None},
        }],
    }
    assert "(retired)" in site.report("backups", SELECTOR).stdout


def test_status_reports_failures_and_pending_work_until_retry_succeeds(site):
    initial = site.capture(datetime(2025, 1, 1, tzinfo=UTC))
    assert site.cli().exit_code == 0
    acknowledged_at = datetime(2025, 2, 1, tzinfo=UTC)
    os.utime(site.state / "acknowledged" / initial, (acknowledged_at.timestamp(),) * 2)
    published = site.capture(datetime(2025, 1, 2, tzinfo=UTC))
    unfinished = site.capture(datetime(2025, 1, 3, tzinfo=UTC))

    def fail_ack(run_id):
        assert run_id == published
        raise CaptureError("synthetic acknowledgement failure")

    site.before_ack = fail_ack
    assert site.cli().exit_code == 1
    with site.history.source(SELECTOR) as history:
        history.staging(unfinished)

    call_count = len(site.calls)
    offline = site.report("status", "--output", "json")
    assert offline.exit_code == 0, offline.output
    assert len(site.calls) == call_count
    status = json.loads(offline.stdout)["sources"][0]
    assert status["local_state"] == "known"
    assert status["last_successful_collection"] == acknowledged_at.isoformat()
    assert status["last_failure"]["error"] == "synthetic acknowledgement failure"
    assert datetime.fromisoformat(status["last_failure"]["failed_at"]).utcoffset() is not None
    assert status["pending_transfers"] == [unfinished]
    assert status["pending_acknowledgements"] == [published]
    assert status["remote"] == {"state": "not_checked", "pending": None, "error": None}

    remote = site.report("status", SELECTOR, "--remote", "--output", "json")
    assert remote.exit_code == 0, remote.output
    assert len(site.calls) == call_count + 1
    assert [run["run_id"] for run in json.loads(remote.stdout)["sources"][0]["remote"]["pending"]] == [unfinished]

    site.before_ack = lambda run_id: None
    assert site.cli().exit_code == 0
    retried = site.report("status", SELECTOR, "--remote", "--output", "json")
    assert retried.exit_code == 0, retried.output
    status = json.loads(retried.stdout)["sources"][0]
    assert status["last_successful_collection"] > acknowledged_at.isoformat()
    assert status["last_failure"] is None
    assert status["pending_transfers"] == status["pending_acknowledgements"] == []
    assert status["remote"] == {"state": "known", "pending": [], "error": None}


@pytest.mark.parametrize("check_remote", [False, True])
def test_status_reports_busy_source_and_continues(site, monkeypatch, check_remote):
    site.host_config.write_text(site.host_config.read_text() + (
        "  spare:\n    files:\n      assets: {path: /srv/example-assets}\n"
    ))
    remote_calls = []

    def list_spare(command, action, alias, lock_fd):
        assert lock_fd is None
        assert command[-1].split()[3] == "demo/spare"
        remote_calls.append(alias)
        return '{"selector": "demo/spare", "runs": []}'

    monkeypatch.setattr(transport, "_run", list_spare)
    args = ("--remote",) if check_remote else ()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with site.history.source(SELECTOR, create=True):
            result = pool.submit(site.report, "status", *args, "--output", "json").result(timeout=5)
            rendered = pool.submit(site.report, "status", SELECTOR).result(timeout=5)

    assert result.exit_code == 0, result.output
    assert "Source history is busy" in rendered.stdout
    assert "None recorded" not in rendered.stdout
    busy, spare = json.loads(result.stdout)["sources"]
    assert busy == {
        "selector": SELECTOR, "configured": True, "local_state": "busy",
        "last_successful_collection": None, "pending_transfers": None,
        "pending_acknowledgements": None, "last_failure": None,
        "remote": {
            "state": "unknown" if check_remote else "not_checked",
            "pending": None, "error": "source history is busy" if check_remote else None,
        },
    }
    assert spare["selector"] == "demo/spare"
    assert spare["local_state"] == "known"
    assert spare["pending_transfers"] == []
    assert remote_calls == (["source-demo"] if check_remote else [])


def test_remote_status_reconciles_with_collection_during_ssh_query(site, monkeypatch):
    newer = site.capture(datetime(2025, 1, 2, tzinfo=UTC))
    assert site.cli().exit_code == 0
    older = site.capture(datetime(2025, 1, 1, tzinfo=UTC))
    host, _ = site.config.source(SELECTOR)

    def status_query(command, action, alias, lock_fd):
        response = site.command(command, action, alias, lock_fd)
        if lock_fd is None:
            collected = collect_source(site.history, transport.SSHTransport(host, SELECTOR), Retention(1, 0, 0))
            assert collected.published == collected.pruned == (older,)
        return response

    monkeypatch.setattr(transport, "_run", status_query)
    result = site.report("status", SELECTOR, "--remote", "--output", "json")
    assert result.exit_code == 0, result.output
    status = json.loads(result.stdout)["sources"][0]
    assert status["local_state"] == "known"
    assert status["remote"] == {"state": "known", "pending": [], "error": None}
    assert [run.run_id for run in site.history.list_runs()] == [newer]


@pytest.mark.parametrize("fail_sync", [1, 2])
def test_sync_failure_before_or_after_publication_rename_never_acknowledges(site, monkeypatch, fail_sync):
    run_id = site.capture()
    sync = storage.SourceHistory.sync
    count = 0

    def fail(history):
        nonlocal count
        count += 1
        if count == fail_sync:
            raise OSError(errno.EIO, "synthetic publication sync failure")
        sync(history)

    monkeypatch.setattr(storage.SourceHistory, "sync", fail)
    rejected = site.cli()
    assert rejected.exit_code == 1 and "publication sync failure" in rejected.stdout
    assert [run.path.name for run in site.remote.list_ready()] == [run_id]
    assert not any("spool ack" in action for _, action in site.calls)
    container = (site.state / "partial" / f".snapshot-{run_id}" if fail_sync == 1
                 else site.state / "published" / run_id)
    original = subvolume_identity(container / "snapshot")
    recovered = site.cli()
    assert recovered.exit_code == 0, recovered.output
    with site.history.open_run(SELECTOR, run_id) as run:
        assert subvolume_identity(run.path) == original
    assert site.remote.list_ready() == ()


def subvolume_identity(path):
    if os.environ.get("KATCHUP_TEST_BTRFS_DIR"):
        return subprocess.check_output(["btrfs", "inspect-internal", "rootid", path], text=True).strip()
    return path.stat().st_ino


@pytest.mark.parametrize("damage", ["manifest", "data", "missing", "extra"])
def test_verification_rejects_corrupt_or_incomplete_run(site, damage):
    run_id = site.capture()

    def corrupt(remote, destination):
        tree = destination / "components/files/site/tree"
        payload = tree / site.source.relative_to("/") / "data"
        if damage == "manifest":
            with (destination / "manifest.json").open("ab") as stream:
                stream.write(b" ")
        elif damage == "data":
            payload.write_bytes(b"changed synthetic payload")
        elif damage == "missing":
            payload.unlink()
        else:
            (destination / "not-declared").touch()

    site.after_pull = corrupt
    failed = site.cli()
    assert failed.exit_code == 1, failed.output
    assert site.history.list_runs() == ()
    assert [run.path.name for run in site.remote.list_ready()] == [run_id]
    site.after_pull = lambda *args: None
    success = site.cli()
    assert success.exit_code == 0, success.output


def test_overlapping_collectors_only_publish_once(site):
    run_id = site.capture()
    pulling, release = Event(), Event()

    def overlap(*args):
        pulling.set()
        assert release.wait(10)

    site.before_pull = overlap
    host, source = site.config.source(SELECTOR)
    with ThreadPoolExecutor(max_workers=2) as pool:
        def collect():
            return collect_source(site.history, transport.SSHTransport(host, SELECTOR), source.retention)

        first = pool.submit(collect)
        assert pulling.wait(10)
        second = pool.submit(collect)
        release.set()
        assert first.result().published == (run_id,)
        assert second.result().published == ()
    assert len(site.pulls()) == 1


def test_retention_uses_capture_calendar_and_preserves_partials_and_unconfigured_history(site):
    dates = [(1, 11), (1, 12), (2, 1), (2, 21), (2, 22), (3, 4), (3, 5), (3, 5)]
    # Publish out of capture-time order and initially keep every occupied day.
    ids = []
    duplicates = []
    host, _ = site.config.source(SELECTOR)
    for hour, (month, day) in reversed(list(enumerate(dates))):
        ids.insert(0, site.capture(datetime(2025, month, day, hour, tzinfo=UTC)))
        result = collect_source(site.history, transport.SSHTransport(host, SELECTOR), Retention(100, 100, 100))
        duplicates.extend(result.pruned)
    assert duplicates == [ids[6]]

    # Preserve an unacknowledged published run and a separate interrupted run.
    pending = ids[2]
    (site.state / "acknowledged" / pending).unlink()
    partial_id = site.capture()
    with site.history.source(SELECTOR) as history:
        partial = history.staging(partial_id)
        pruned = history.prune(Retention(daily=2, weekly=2, monthly=3))
    assert set(pruned) == {ids[0], ids[3]}
    assert partial.is_dir()
    with site.history.source(SELECTOR) as history:
        assert history.receipt(ids[0]) is not None
        with pytest.raises(CaptureError, match="already collected and pruned"):
            history.publish(ids[0], history.receipt(ids[0]))

    site.host_config.write_text("version: 1\nssh_alias: source-demo\nspool: /var/example\nsources: {}\n")
    assert json.loads(site.cli().stdout) == {"ok": True, "sources": []}
    assert [run.run_id for run in site.history.list_runs()] == [ids[i] for i in (7, 5, 4, 2, 1)]


def test_source_retention_override_applies_to_cli(site):
    ids = []
    for day in range(1, 4):
        ids.append(site.capture(datetime(2025, 1, day, tzinfo=UTC)))
        result = site.cli()
        assert result.exit_code == 0, result.output
    assert site.config.source(SELECTOR)[1].retention == Retention(2, 0, 0)
    assert [run.run_id for run in site.history.list_runs()] == ids[:0:-1]


@pytest.mark.parametrize("interrupt_before_delete", [True, False])
def test_prune_resumes_after_interruption(site, monkeypatch, interrupt_before_delete):
    site.host_config.write_text(site.host_config.read_text().replace("daily: 2", "daily: 1"))
    prior = site.capture(datetime(2025, 1, 1, tzinfo=UTC))
    assert site.cli().exit_code == 0
    newest = site.capture(datetime(2025, 1, 2, tzinfo=UTC))
    command = storage.SourceHistory._btrfs
    cleanup = []
    interrupted = False

    def interrupt(history, *args):
        nonlocal interrupted
        if args[:2] == ("subvolume", "sync"):
            cleanup.append(args)
        fail_on = ("subvolume", "delete", "--commit-after") if interrupt_before_delete else ("subvolume", "sync")
        if not interrupted and args[:len(fail_on)] == fail_on:
            if not interrupt_before_delete or args[-1].name == "snapshot":
                interrupted = True
                raise CaptureError("synthetic interruption during retention")
        return command(history, *args)

    monkeypatch.setattr(storage.SourceHistory, "_btrfs", interrupt)
    failed = site.cli()
    assert failed.exit_code == 1 and "interruption during retention" in failed.stdout
    assert [run.run_id for run in site.history.list_runs()] == [newest]
    retired = site.state / "partial" / f".pruned-{prior}"
    assert retired.is_dir() and (retired / "snapshot").exists() == interrupt_before_delete

    recovered = site.cli()
    assert recovered.exit_code == 0, recovered.output
    assert len(cleanup) == (1 if interrupt_before_delete else 2) and not retired.exists()
    assert [run.run_id for run in site.history.list_runs()] == [newest]


@pytest.mark.skipif(
    not os.environ.get("KATCHUP_TEST_LOOP_MOUNTS") or not os.environ.get("KATCHUP_TEST_BTRFS_DIR"),
    reason="requires a private mount namespace and disposable loop-mounted Btrfs",
)
def test_rsync_runs_out_of_space_on_disposable_btrfs(site, tmp_path):
    with collector_loop(site, tmp_path, size_mib=160) as (image, mount):
        prior = site.capture()
        initial = site.cli()
        assert initial.exit_code == 0, initial.output
        run_id = site.capture(contents=os.urandom(161 * 1024 * 1024))
        failed = site.cli()
        assert failed.exit_code == 1 and "No space left on device" in failed.stdout
        assert [run.run_id for run in site.history.list_runs()] == [prior]
        assert [run.path.name for run in site.remote.list_ready()] == [run_id]
        assert (site.state / "partial" / run_id).is_dir()
        with image.open("r+b") as stream:
            stream.truncate(420 * 1024 * 1024)
        device = subprocess.check_output(
            ["findmnt", "--noheadings", "--output", "SOURCE", "--target", mount], text=True
        ).strip()
        assert device.startswith("/dev/loop")
        subprocess.run(["losetup", "--set-capacity", device], check=True)
        subprocess.run(["btrfs", "filesystem", "resize", "max", mount], check=True)
        recovered = site.cli()
        assert recovered.exit_code == 0, recovered.output
        assert site.history.list_runs()[0].run_id == run_id
        assert site.remote.list_ready() == ()


@contextmanager
def collector_loop(site, tmp_path, *, size_mib):
    image = tmp_path / "collector.img"
    with image.open("wb") as stream:
        stream.truncate(size_mib * 1024 * 1024)
    subprocess.run(["mkfs.btrfs", "-q", "--mixed", "-m", "single", "-d", "single", image], check=True)
    mount = tmp_path / "collector-mount"
    mount.mkdir()
    subprocess.run(["mount", "-t", "btrfs", "-o", "loop", image, mount], check=True)
    try:
        local = mount / "collector"
        site.config_path.write_text(site.config_path.read_text().replace(str(site.history.root), str(local)))
        site.history = storage.BtrfsStorage(local)
        yield image, mount
    finally:
        subprocess.run(["umount", mount], check=True)


@pytest.mark.parametrize("interrupted", [False, True], ids=["same-batch", "restart"])
def test_retention_makes_room_for_queued_runs(site, tmp_path, monkeypatch, interrupted):
    real = os.environ.get("KATCHUP_TEST_BTRFS_DIR") and os.environ.get("KATCHUP_TEST_LOOP_MOUNTS")
    filesystem = collector_loop(site, tmp_path, size_mib=512) if real else nullcontext()
    # Two runs fit with space for Btrfs metadata, while three exceed the image size.
    payload_size = 180 * 1024 * 1024 if real else 512
    with filesystem as location:
        site.host_config.write_text(site.host_config.read_text().replace("daily: 2", "daily: 1"))
        prior = site.capture(datetime(2025, 1, 1, tzinfo=UTC), os.urandom(payload_size))
        baseline = site.cli()
        assert baseline.exit_code == 0, baseline.output
        first = site.capture(datetime(2025, 1, 2, tzinfo=UTC), os.urandom(payload_size))
        second = site.capture(datetime(2025, 1, 3, tzinfo=UTC), os.urandom(payload_size))

        def capacity(remote, destination):
            if remote.name != second:
                return
            assert (site.state / "published" / first).is_dir()
            if not real and (site.state / "published" / prior).exists():
                raise OSError(errno.ENOSPC, "synthetic capacity for two runs")

        site.before_pull = capacity
        if interrupted:
            prune = storage.SourceHistory.prune
            stopped = False

            def break_after_ack(history, policy):
                nonlocal stopped
                if history.receipt(first) is not None and not stopped:
                    stopped = True
                    raise OSError(errno.EIO, "synthetic interruption before retention")
                return prune(history, policy)

            monkeypatch.setattr(storage.SourceHistory, "prune", break_after_ack)
            failure = site.cli()
            assert failure.exit_code == 1 and "interruption before retention" in failure.stdout
            assert [run.run_id for run in site.history.list_runs()] == [first, prior]
            assert [run.path.name for run in site.remote.list_ready()] == [second]

        success = site.cli()
        if success.exit_code != 0 and location is not None:
            _, mount = location
            pytest.fail(success.output + subprocess.check_output(["btrfs", "filesystem", "usage", mount], text=True))
        assert success.exit_code == 0, success.output
        report = json.loads(success.stdout)["sources"][0]
        assert report["pruned"] == [prior, first]
        assert [run.run_id for run in site.history.list_runs()] == [second]
        assert site.remote.list_ready() == ()

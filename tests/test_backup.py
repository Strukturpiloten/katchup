import json
import shlex
from dataclasses import asdict, replace

import pytest
from typer.testing import CliRunner

from katchup import backup, backup_journal, transport
from katchup.backup_journal import BackupJournal, BackupSequence, PendingCapture
from katchup.capture import capture_request
from katchup.capture_fs import CaptureError
from katchup.cli import app
from katchup.transport import RemoteCommandError

from test_collection import SELECTOR, backend, site


def run_backup(site):
    return CliRunner().invoke(app, ["--config", str(site.config_path), "backup", "--output", "json"])


def invoke(site):
    result = run_backup(site)
    assert result.stdout, result.exception or result.stderr
    return result.exit_code, json.loads(result.stdout)


def test_unresolved_request_is_journaled_and_replayed_with_the_same_id(site, monkeypatch):
    (site.source / "page").write_text("capture contents")
    attempts = []
    outage = True
    monkeypatch.setattr(backup, "_RECONCILE_SECONDS", 0.03)
    monkeypatch.setattr(backup, "_POLL_SECONDS", 0.002)

    def command(args, action, alias, lock_fd, *, timeout=None):
        if args[0] == "ssh":
            fields = shlex.split(args[-1])
            if fields[2] == "request":
                request_id = fields[4]
                journal = json.loads((site.history.root / ".backup/sequence.json").read_text())
                assert journal["capture"]["request_id"] == request_id
                attempts.append(request_id)
                if outage:
                    raise RemoteCommandError("connection dropped before dispatch", 255)
                return json.dumps(asdict(capture_request(site.config, SELECTOR, request_id)))
            if fields[2] == "status":
                assert 0 < timeout <= 0.03
                if outage:
                    raise CaptureError("connection still down")
                return json.dumps(asdict(site.remote.request_status(fields[4])))
        return site.command(args, action, alias, lock_fd)

    monkeypatch.setattr(transport, "_run", command)
    code, report = invoke(site)
    assert code == 1 and not report["ok"]
    row, = report["sources"]
    assert row["status"] == "pending" and row["request_id"] == attempts[0]
    assert "connection still down" in row["error"]
    assert report["remaining"] == [SELECTOR]
    assert not site.remote.list_ready()

    outage = False
    code, report = invoke(site)
    row, = report["sources"]
    assert code == 0 and row["status"] == "completed"
    assert row["request_id"] == attempts[0] == attempts[1]
    assert site.remote.request_status(attempts[0]).status == "acknowledged"


def test_request_manifest_digest_must_match_before_pull_or_ack(site, monkeypatch):
    (site.source / "page").write_text("capture contents")

    def command(args, action, alias, lock_fd, *, timeout=None):
        if args[0] == "ssh":
            fields = shlex.split(args[-1])
            if fields[2] == "request":
                result = capture_request(site.config, SELECTOR, fields[4])
                return json.dumps(asdict(replace(result, manifest_sha256="0" * 64)))
        return site.command(args, action, alias, lock_fd)

    monkeypatch.setattr(transport, "_run", command)
    code, report = invoke(site)
    row, = report["sources"]
    assert code == 1 and row["status"] == "pending"
    assert "manifest digest mismatch" in row["error"]
    assert len(site.remote.list_ready()) == 1
    assert not site.history.list_runs()
    assert not site.pulls()


def test_retry_syncs_visible_request_and_ancestry_before_ssh(site, monkeypatch):
    (site.source / "page").write_text("capture contents")
    root = site.history.root
    directory = root / ".backup"
    journal_path = directory / "sequence.json"
    events = []
    fail_after_rename = True
    fail_ancestor = False
    sync = backup_journal.fsync_directory

    def sync_directory(path):
        nonlocal fail_after_rename
        if fail_after_rename and path == directory and journal_path.exists():
            if json.loads(journal_path.read_text())["capture"] is not None:
                fail_after_rename = False
                raise OSError("sync failed after the request journal rename")
        if fail_ancestor and path == root.parent:
            raise OSError("ancestor sync failed")
        sync(path)
        events.append(("sync", path))

    def command(args, action, alias, lock_fd, *, timeout=None):
        if args[0] == "ssh":
            fields = shlex.split(args[-1])
            events.append((fields[2], fields[4] if len(fields) > 4 else None))
            if fields[2] == "status":
                return json.dumps(asdict(site.remote.request_status(fields[4])))
            if fields[2] == "request":
                return json.dumps(asdict(capture_request(site.config, SELECTOR, fields[4])))
        return site.command(args, action, alias, lock_fd)

    monkeypatch.setattr(backup_journal, "fsync_directory", sync_directory)
    monkeypatch.setattr(transport, "_run", command)

    code, report = invoke(site)
    row, = report["sources"]
    assert code == 1 and row["status"] == "pending"
    assert "sync failed after the request journal rename" in row["error"]
    request_id = row["request_id"]
    assert json.loads(journal_path.read_text())["capture"]["request_id"] == request_id
    assert all(action == "sync" for action, _ in events)

    events.clear()
    fail_ancestor = True
    result = run_backup(site)
    assert result.exit_code == 1 and "ancestor sync failed" in " ".join(result.stderr.split())
    assert events == [("sync", directory), ("sync", root)]

    events.clear()
    fail_ancestor = False
    code, report = invoke(site)
    row, = report["sources"]
    assert code == 0 and row["status"] == "completed" and row["request_id"] == request_id
    assert events[:5] == [
        ("sync", directory), ("sync", root), ("sync", root.parent),
        ("status", request_id), ("request", request_id),
    ]


def test_backup_completes_when_unrelated_ready_and_unacknowledged_runs_fail(site, monkeypatch):
    def before_ack(run_id):
        if run_id == unacknowledged:
            raise CaptureError("unrelated acknowledgement failed")

    def before_pull(path, _destination):
        if path.name == unreadable:
            raise CaptureError("unrelated payload is unreadable")

    unacknowledged = site.capture()
    site.before_ack = before_ack
    assert site.cli().exit_code == 1
    site.calls.clear()
    unreadable = site.capture()
    site.before_pull = before_pull

    def command(args, action, alias, lock_fd, *, timeout=None):
        if args[0] == "ssh":
            fields = shlex.split(args[-1])
            if fields[2] == "request":
                return json.dumps(asdict(capture_request(site.config, SELECTOR, fields[4])))
        return site.command(args, action, alias, lock_fd)

    monkeypatch.setattr(transport, "_run", command)
    code, report = invoke(site)
    row, = report["sources"]
    assert code == 0 and row["status"] == "completed"
    assert row["collections"][0]["acknowledged"] == [row["run_id"]]
    assert {run.path.name for run in site.remote.list_ready()} == {unreadable, unacknowledged}
    pull, = site.pulls()
    assert pull[-2].endswith(f"/{row['run_id']}/")
    assert site.remote.request_status(row["request_id"]).status == "acknowledged"


def test_recovery_with_a_local_receipt_requires_no_ssh(site, monkeypatch):
    (site.source / "page").write_text("capture contents")
    request = capture_request(site.config, SELECTOR, "a" * 32)
    assert site.cli().exit_code == 0
    host, _ = site.config.source(SELECTOR)
    capture = PendingCapture(request.request_id, host.ssh_alias, str(host.spool),
                             request.run_id, request.manifest_sha256)
    with site.history.backup_lock() as (directory, _):
        BackupJournal(directory).save(BackupSequence((SELECTOR,), single=False, capture=capture))

    def command(*_args, **_kwargs):
        pytest.fail("SSH started for a run with a matching local receipt")

    monkeypatch.setattr(transport, "_run", command)
    code, report = invoke(site)
    row, = report["sources"]
    assert code == 0 and row["status"] == "completed" and row["run_id"] == request.run_id
    assert not (directory / "sequence.json").exists()

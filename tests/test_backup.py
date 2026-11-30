import json
import shlex
from dataclasses import asdict, replace

from typer.testing import CliRunner

from katchup import backup, transport
from katchup.capture import capture_request
from katchup.capture_fs import CaptureError
from katchup.cli import app
from katchup.transport import RemoteCommandError

from test_collection import SELECTOR, backend, site


def invoke(site):
    result = CliRunner().invoke(app, ["--config", str(site.config_path), "backup", "--output", "json"])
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

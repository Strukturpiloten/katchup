import re
from pathlib import Path

import pytest

from katchup.capture import capture_request, capture_source
from katchup.capture_fs import CaptureError
from katchup.config import load_config
from katchup.spool import SourceSpool

from test_capture import SELECTOR, configure, execute

REQUEST_ID = "a" * 32
OTHER_ID = "b" * 32


@pytest.fixture
def capture_config(tmp_path):
    page = tmp_path / "page"
    page.write_text("original page")
    files = {"page": {"path": str(page)}}
    return configure(tmp_path, files=files, other_sources={"other": {"files": files}})


def test_request_cli_replays_completion_even_with_full_backlog(capture_config):
    def command(action, request_id=REQUEST_ID, *options, selector=SELECTOR):
        return execute(capture_config, "capture-spool", action, selector, request_id,
                       "--output", "json", *options)

    empty = {"selector": SELECTOR, "request_id": REQUEST_ID, "status": "unknown",
             "run_id": None, "manifest_sha256": None}
    assert command("status") == empty
    assert not (capture_config.parent / "spool").exists()
    invalid = execute(capture_config, "capture-spool", "request", SELECTOR, "../bad", check=False)
    assert invalid.returncode == 1
    assert "32 lowercase hexadecimal" in invalid.stderr

    first = command("request", REQUEST_ID, "--max-pending", "1")
    assert first["status"] == "ready" and first["request_id"] == REQUEST_ID
    assert re.fullmatch(r"[a-f0-9]{32}", first["run_id"])
    assert re.fullmatch(r"[a-f0-9]{64}", first["manifest_sha256"])
    assert command("status") == first
    assert command("request", REQUEST_ID, "--max-pending", "1") == first
    assert command("request", OTHER_ID, "--max-pending", "1") == {
        **empty, "request_id": OTHER_ID, "status": "backlog_full",
    }

    # The same request ID on a different selector is a separate capture.
    assert command("status", selector="demo/other")["status"] == "unknown"
    assert command("request", selector="demo/other")["run_id"] != first["run_id"]
    spool = SourceSpool(load_config(capture_config), SELECTOR)
    assert [run.manifest["run_id"] for run in spool.list_ready()] == [first["run_id"]]

    execute(capture_config, "capture-spool", "ack", SELECTOR, first["run_id"],
            first["manifest_sha256"], "--output", "json")
    acknowledged = {**first, "status": "acknowledged"}
    assert command("status") == acknowledged
    assert command("request") == acknowledged
    assert not spool.list_ready()
    assert command("request", OTHER_ID, "--max-pending", "1")["status"] == "ready"


@pytest.mark.parametrize(("boundary", "after_rename", "status"), [
    ("requests", False, "unknown"),
    ("requests", True, "interrupted"),
    ("partial", False, "interrupted"),
    ("partial", True, "ready"),
])
def test_lost_request_response_at_spool_rename(capture_config, monkeypatch, boundary,
                                                after_rename, status):
    config = load_config(capture_config)
    spool = SourceSpool(config, SELECTOR)
    rename = Path.rename
    attempted = []

    def interrupt(path, target):
        if path.parent == spool.path / boundary:
            attempted.append(target)
            if after_rename:
                rename(path, target)
            raise OSError("injected termination at rename")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt)
        with pytest.raises(OSError, match="injected termination"):
            capture_request(config, SELECTOR, REQUEST_ID)

    observed = spool.request_status(REQUEST_ID)
    assert observed.status == status
    if status == "ready":
        (capture_config.parent / "page").write_text("changed after ready")
    result = capture_request(config, SELECTOR, REQUEST_ID)
    assert result.status == "ready"
    ready, = spool.list_ready()
    assert ready.manifest["run_id"] == result.run_id
    assert ready.manifest_sha256 == result.manifest_sha256
    assert not spool.count_partial()
    if status == "ready":
        assert observed == result
    if boundary == "partial":
        assert ready.path == attempted[0]


def test_replay_during_incomplete_acknowledgement(capture_config, monkeypatch):
    config = load_config(capture_config)
    spool = SourceSpool(config, SELECTOR)
    result = capture_request(config, SELECTOR, REQUEST_ID)
    rename = Path.rename

    def interrupt(path, target):
        rename(path, target)
        raise OSError("injected termination after receipt rename")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt)
        with pytest.raises(OSError, match="injected termination"):
            spool.acknowledge(result.run_id, result.manifest_sha256)

    replay = capture_request(config, SELECTOR, REQUEST_ID)
    assert replay.status == "acknowledged"
    assert (replay.run_id, replay.manifest_sha256) == (result.run_id, result.manifest_sha256)
    assert spool.request_status(REQUEST_ID) == replay
    receipt = spool.acknowledged / result.run_id
    assert (receipt / "components").is_dir()
    spool.acknowledge(result.run_id, result.manifest_sha256)
    assert list(receipt.iterdir()) == [receipt / "manifest.json"]
    assert not spool.list_ready()


def test_local_capture_can_clean_abandoned_request_and_fill_backlog(capture_config):
    config = load_config(capture_config)
    spool = SourceSpool(config, SELECTOR)
    source = capture_config.parent / "page"
    contents = source.read_text()
    source.unlink()
    with pytest.raises(CaptureError, match="files/page"):
        capture_request(config, SELECTOR, REQUEST_ID)
    assert spool.request_status(REQUEST_ID).status == "interrupted"
    abandoned, = spool.partial.iterdir()

    source.write_text(contents)
    local = capture_source(config, SELECTOR, max_pending=1)
    assert local.recovered_partial == 1 and not abandoned.exists()
    assert capture_request(config, SELECTOR, REQUEST_ID, max_pending=1).status == "backlog_full"
    assert spool.request_status(REQUEST_ID).status == "interrupted"
    spool.acknowledge(local.run.manifest["run_id"], local.run.manifest_sha256)
    result = capture_request(config, SELECTOR, REQUEST_ID, max_pending=1)
    assert result.status == "ready" and result.run_id == abandoned.name

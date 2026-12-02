import os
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


@pytest.mark.skipif(os.geteuid() == 0, reason="directory search permissions require an unprivileged user")
def test_request_cli_below_search_only_directories(tmp_path):
    home = tmp_path / "home"
    intermediate = home / "group"
    tenant = intermediate / "tenant"
    parent = tenant / "search-only"
    selected_dir = parent / "assets"
    selected_dir.mkdir(parents=True)
    tenant.chmod(0o700)
    selected_file = parent / "page"
    selected_file.write_text("synthetic page")
    (selected_dir / "image").write_text("synthetic asset")
    config = configure(tenant, files={
        "doc": {"path": str(parent), "include": [selected_file.name, selected_dir.name]},
    })

    def command(action, *args):
        return execute(config, "capture-spool", action, SELECTOR, *args, "--output", "json")

    restricted = (home, intermediate, parent)
    try:
        for directory in restricted:
            directory.chmod(0o111)
        assert command("status", REQUEST_ID)["status"] == "unknown"
        assert not (tenant / "spool").exists()
        _, source = load_config(config).source(SELECTOR)
        selection = source.files["doc"].selection
        assert [selection.inspect_root(root).st_ino for root in selection.roots] == [
            selected_dir.stat().st_ino, selected_file.stat().st_ino,
        ]

        first = command("request", REQUEST_ID)
        assert first["status"] == "ready"
        run = tenant / "spool" / SELECTOR / "ready" / first["run_id"]
        tree = run / "components/files/doc/tree" / parent.relative_to("/")
        assert (tree / "page").read_text() == "synthetic page"
        assert (tree / "assets/image").read_text() == "synthetic asset"
        assert command("status", REQUEST_ID) == first

        # An existing spool also works when its immediate parent only permits search.
        tenant.chmod(0o111)
        selected_file.write_text("changed after capture")
        assert command("request", REQUEST_ID) == first
        assert (tree / "page").read_text() == "synthetic page"
        receipt = command("ack", first["run_id"], first["manifest_sha256"])
        assert receipt["acknowledged"] and command("status", REQUEST_ID)["status"] == "acknowledged"
    finally:
        tenant.chmod(0o700)
        for directory in restricted:
            directory.chmod(0o700)


@pytest.mark.parametrize("symlink", [False, True])
def test_request_cli_rejects_non_private_spool(tmp_path, symlink):
    tenant = tmp_path / "tenant"
    tenant.mkdir()
    content = tmp_path / "page"
    content.write_text("synthetic page")
    config = configure(tenant, files={"doc": {"path": str(content)}})
    spool = tenant / "spool"
    if symlink:
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o700)
        spool.symlink_to(target, target_is_directory=True)
    else:
        spool.mkdir()
        spool.chmod(0o755)
    try:
        tenant.chmod(0o111)
        for action in ("status", "request"):
            result = execute(config, "capture-spool", action, SELECTOR, REQUEST_ID, check=False)
            assert result.returncode == 1
            assert ("Not a directory" if symlink else "mode 0700") in result.stderr
        assert not (spool / "demo").exists()
    finally:
        tenant.chmod(0o700)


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

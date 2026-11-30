import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep

import pytest
from typer.testing import CliRunner

from katchup.capture import capture_source
from katchup.capture_fs import CaptureError
from katchup.cli import app
from katchup.config import load_config
from katchup.manifest import ComponentResult, Payload, digest, verify_artifact
from katchup.spool import SourceSpool

SELECTOR = "demo/site"
CLI = Path(sys.executable).with_name("katchup")


def configure(root, *, files, databases=None, volumes=None, capture=None):
    global_config = root / "config.yaml"
    global_config.write_text(json.dumps({
        "version": 1, "host_files": ["demo.yaml"],
        "storage": {"backend": "btrfs", "path": str(root / "collector")},
    }))
    source = {"files": files}
    if databases:
        source["databases"] = databases
    if volumes:
        source["volumes"] = volumes
    if capture:
        source["capture"] = capture
    (root / "demo.yaml").write_text(json.dumps({
        "version": 1, "ssh_alias": "synthetic-collector-offline.invalid",
        "spool": str(root / "spool"), "sources": {"site": source},
    }))
    return global_config


def execute(config, *args, check=True):
    result = subprocess.run(
        [CLI, "--config", config, *args], capture_output=True, text=True, timeout=20
    )
    if check:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    return result


def test_real_cli_stages_verifies_and_acknowledges(tmp_path):
    live = tmp_path / "fixture"
    live.mkdir()
    (live / "page").write_text("first version")
    (live / "secret").write_text("excluded fixture")
    (live / "line\nbreak").write_text("literal filename")
    (live / "link").symlink_to("secret")
    os.link(live / "page", live / "hardlink")
    os.setxattr(live / "page", "user.fixture", b"metadata")
    config = configure(tmp_path, files={"doc": {"path": str(live), "exclude": ["secret"]}})

    first = execute(config, "capture", SELECTOR, "--output", "json")
    (live / "page").write_text("second version")
    second = execute(config, "capture", SELECTOR, "--output", "json")
    assert first["run_id"] != second["run_id"]
    blocked = execute(config, "capture", SELECTOR, "--max-pending", "2", check=False)
    assert blocked.returncode == 1
    assert "2 unacknowledged ready runs" in blocked.stderr
    listing = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    runs = {run["manifest"]["run_id"]: run for run in listing["runs"]}
    assert listing["pending_ready"] == 2 and not listing["partial"]
    for info, expected in ((first, "first version"), (second, "second version")):
        run = runs[info["run_id"]]
        path = Path(run["path"])
        assert path.stat().st_mode & 0o777 == 0o700
        assert digest((path / "manifest.json").read_bytes()) == info["manifest_sha256"]
        component = run["manifest"]["components"][0]
        artifact, = component["artifacts"]
        tree = path / artifact["path"] / live.relative_to("/")
        assert component["selection"]["exclusions"] == [str(live / "secret")]
        assert component["started_at"] <= component["finished_at"]
        assert (tree / "page").read_text() == expected
        assert (tree / "page").stat().st_ino == (tree / "hardlink").stat().st_ino
        assert (tree / "link").readlink() == Path("secret")
        assert os.getxattr(tree / "page", "user.fixture") == b"metadata"
        assert not (tree / "secret").exists()
        assert (tree / "line\nbreak").is_file()
        verify_artifact(path, artifact)

    first_path = Path(runs[first["run_id"]]["path"])
    artifact, = runs[first["run_id"]]["manifest"]["components"][0]["artifacts"]
    (first_path / artifact["path"] / live.relative_to("/") / "page").write_text("damaged transfer")
    with pytest.raises(CaptureError, match="verification failed"):
        verify_artifact(first_path, artifact)
    bad = execute(config, "capture-spool", "ack", SELECTOR, first["run_id"], "0" * 64, check=False)
    assert bad.returncode == 1
    assert first_path.exists()
    for _ in range(2):
        assert execute(
            config, "capture-spool", "ack", SELECTOR, first["run_id"],
            first["manifest_sha256"], "--output", "json",
        )["acknowledged"]
    assert not first_path.exists()
    assert Path(runs[second["run_id"]]["path"]).is_dir()
    assert execute(config, "capture", SELECTOR, "--max-pending", "2", "--output", "json")[
        "pending_ready"
    ] == 2


def test_failed_component_and_recovery_do_not_publish_partial_run(tmp_path):
    selected = tmp_path / "first"
    selected.write_text("complete component")
    missing = tmp_path / "second"
    config = configure(tmp_path, files={"first": {"path": str(selected)}, "second": {"path": str(missing)}})
    failure = execute(config, "capture", SELECTOR, check=False)
    assert failure.returncode == 1 and "files/second" in failure.stderr
    listing = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    assert listing["partial"] == 1 and not listing["runs"]
    missing.write_text("another component")
    retry = execute(config, "capture", SELECTOR, "--output", "json")
    assert retry["pending_ready"] == retry["recovered_partial"] == 1


def test_no_follow_selected_path_ancestors(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "fixture").write_text("outside")
    alias = tmp_path / "alias"
    alias.symlink_to(outside)
    config = configure(tmp_path, files={"file": {"path": str(alias / "fixture")}})
    failure = execute(config, "capture", SELECTOR, check=False)
    assert failure.returncode == 1 and "files/file" in failure.stderr


def test_enospc_preserves_previous_publication(tmp_path, monkeypatch):
    from katchup import capture_fs

    selected = tmp_path / "fixture"
    selected.write_text("fixture")
    config = configure(tmp_path, files={"file": {"path": str(selected)}})
    previous = execute(config, "capture", SELECTOR, "--output", "json")

    def full_disk(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(capture_fs, "_copy_data", full_disk)
    failure = CliRunner().invoke(app, ["--config", str(config), "capture", SELECTOR])
    assert failure.exit_code == 1 and "No space left on device" in failure.stderr
    listing = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    assert listing["partial"] == 1
    assert [run["manifest"]["run_id"] for run in listing["runs"]] == [previous["run_id"]]


def test_contributors_finish_before_publication(tmp_path):
    mount = tmp_path / "volume"
    mount.mkdir()
    (mount / "fixture").write_text("volume fixture")
    config = load_config(configure(
        tmp_path, files={},
        databases={"demo-db": {"engine": "postgresql", "create": {
            "database": "example", "credentials": {"scope": "host", "path": "/invented/private-reference"},
        }}},
        volumes={"demo-vol": {"engine": "podman", "name": "example", "create": {"method": "filesystem"}}},
    ))
    order = []

    def database(work, cfg):
        order.append("database")
        assert not SourceSpool(config, SELECTOR).list_ready()
        (work.directory / "db.dump").write_bytes(b"synthetic database fixture")
        return ComponentResult("demo-export-v1", (Payload("db.dump", "file"),), details={"engine": cfg.engine})

    def volume(work, cfg):
        from katchup.selection import resolve_selection

        order.append("volume")
        assert not SourceSpool(config, SELECTOR).list_ready()
        payload = work.capture_tree(resolve_selection(mount), cfg.create.capture)
        return replace(payload, details={**payload.details, "engine": cfg.engine, "volume": cfg.name})

    result = capture_source(config, SELECTOR, database_capture=database, volume_capture=volume)
    assert order == ["database", "volume"]
    assert "private-reference" not in (result.run.path / "manifest.json").read_text()
    for component in result.run.manifest["components"]:
        for artifact in component["artifacts"]:
            verify_artifact(result.run.path, artifact)


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_interrupted_cli_releases_source_lock(tmp_path, stop_signal):
    selected = tmp_path / "fixture"
    selected.write_text("fixture")
    config = configure(tmp_path, files={"file": {"path": str(selected)}})
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "blocked-in-copy"
    # Pause normal CLI execution at the start of copying real fixture data.
    (hooks / "sitecustomize.py").write_text(
        "from pathlib import Path\nfrom time import sleep\n"
        "import katchup.capture_fs\n"
        f"def pause(*_):\n    Path({str(marker)!r}).touch()\n    sleep(20)\n"
        "katchup.capture_fs._copy_data = pause\n"
    )
    with subprocess.Popen(
        [CLI, "--config", config, "capture", SELECTOR],
        env={**os.environ, "PYTHONPATH": str(hooks)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = monotonic() + 5
            while not marker.exists() and process.poll() is None and monotonic() < deadline:
                sleep(0.01)
            assert marker.is_file()
            duplicate = execute(config, "capture", SELECTOR, check=False)
            assert duplicate.returncode == 1 and "already running" in duplicate.stderr
            process.send_signal(stop_signal)
            _, stderr = process.communicate(timeout=5)
            assert process.returncode == (130 if stop_signal == signal.SIGTERM else -signal.SIGKILL), stderr
        finally:
            if process.poll() is None:
                process.kill()
    listing = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    assert listing["partial"] == 1 and not listing["runs"]
    retry = execute(config, "capture", SELECTOR, "--output", "json")
    assert retry["pending_ready"] == retry["recovered_partial"] == 1


@pytest.mark.skipif(
    not os.environ.get("KATCHUP_TEST_BTRFS_DIR"),
    reason="requires a disposable writable Btrfs directory and snapshot deletion permission",
)
def test_real_btrfs_cli_reuses_read_only_snapshot_and_checks_nested_subvolumes(monkeypatch):
    btrfs = shutil.which("btrfs")
    assert btrfs
    with tempfile.TemporaryDirectory(dir=os.environ["KATCHUP_TEST_BTRFS_DIR"]) as name:
        root = Path(name)
        live = root / "live"
        nested = live / "nested"
        subprocess.run([btrfs, "subvolume", "create", live], check=True)
        try:
            subprocess.run([btrfs, "subvolume", "create", nested], check=True)
            (live / "first").write_text("stable first")
            (live / "second").write_text("stable second")
            (live / "excluded").write_text("unselected")
            (nested / "nested-file").write_text("separate subvolume")
            policy = {"backend": "btrfs", "subvolume": str(live)}
            config = configure(root, files={"whole": {"path": str(live)}}, capture=policy)
            boundary = execute(config, "capture", SELECTOR, check=False)
            assert boundary.returncode == 1 and "subvolume boundary" in boundary.stderr

            # Observe the real read-only snapshot after creation and change the live source.
            tools = root / "tools"
            tools.mkdir()
            trace = root / "snapshots.txt"
            wrapper = tools / "btrfs"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\nfrom pathlib import Path\n"
                f"tool, args = {btrfs!r}, sys.argv[1:]\n"
                """subprocess.run([tool, *args], check=True, close_fds=False)
if args[:3] == ["subvolume", "snapshot", "-r"]:
    status = subprocess.check_output([tool, "property", "get", "-ts", args[-1], "ro"], text=True)
    assert status.strip() == "ro=true"
"""
                f"    with Path({str(trace)!r}).open('a') as stream:\n"
                "        stream.write(args[-1] + '\\n')\n"
                f"    Path({str(live / 'second')!r}).write_text('changed after the snapshot')\n"
            )
            wrapper.chmod(0o700)
            monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
            config = configure(root, files={
                "first": {"path": str(live / "first")},
                "second": {"path": str(live / "second")},
                "nested": {"path": str(nested), "create": {"capture": {
                    "backend": "btrfs", "subvolume": str(nested),
                }}},
            }, capture=policy)
            execute(config, "capture", SELECTOR, "--output", "json")
            run, = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")["runs"]
            assert len(trace.read_text().splitlines()) == 2
            assert not (Path(run["path"]) / ".snapshots").exists()
            components = {item["name"]: item for item in run["manifest"]["components"]}
            assert components["first"]["started_at"] == components["second"]["started_at"]
            assert components["first"]["finished_at"] == components["second"]["finished_at"]
            for key, entry, expected in [
                ("first", live / "first", "stable first"),
                ("second", live / "second", "stable second"),
                ("nested", nested / "nested-file", "separate subvolume"),
            ]:
                artifact, = components[key]["artifacts"]
                assert (Path(run["path"]) / artifact["path"] / entry.relative_to("/")).read_text() == expected
                assert not (Path(run["path"]) / artifact["path"] / live.relative_to("/") / "excluded").exists()
        finally:
            subprocess.run(
                [btrfs, "subvolume", "delete", *([nested] if nested.exists() else []), live],
                check=True,
            )


@pytest.mark.skipif(
    not os.environ.get("KATCHUP_TEST_PRIVATE_MOUNTS"),
    reason="requires a disposable private mount namespace with mount permission",
)
def test_real_cli_checks_bind_mounts_and_stages_from_tmpfs(tmp_path):
    ordinary_fs = tmp_path / "ordinary"
    ordinary_fs.mkdir()
    subprocess.run(["mount", "-t", "tmpfs", "-o", "size=8m", "tmpfs", ordinary_fs], check=True)
    try:
        original = ordinary_fs / "original"
        original.mkdir()
        (original / "fixture").write_text("ordinary filesystem fixture")
        selected = ordinary_fs / "selected"
        selected.mkdir()
        mount = selected / "mount"
        mount.mkdir()
        subprocess.run(["mount", "--bind", original, mount], check=True)
        try:
            config = configure(tmp_path, files={"tree": {"path": str(selected)}})
            result = execute(config, "capture", SELECTOR, check=False)
            assert result.returncode == 1 and "mount boundary" in result.stderr
            config = configure(tmp_path, files={"tree": {"path": str(mount)}})
            assert execute(config, "capture", SELECTOR, "--output", "json")["pending_ready"] == 1
        finally:
            subprocess.run(["umount", mount], check=True)
    finally:
        subprocess.run(["umount", ordinary_fs], check=True)


@pytest.mark.skipif(
    not os.environ.get("KATCHUP_TEST_PRIVATE_MOUNTS"),
    reason="requires a disposable private mount namespace with mount permission",
)
def test_real_cli_survives_a_full_spool_filesystem(tmp_path):
    selected = tmp_path / "data"
    selected.write_text("initial file")
    config = configure(tmp_path, files={"tree": {"path": str(selected)}})
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    subprocess.run(
        ["mount", "-t", "tmpfs", "-o", "size=128k,mode=0700", "tmpfs", spool], check=True
    )
    try:
        previous = execute(config, "capture", SELECTOR, "--output", "json")
        selected.write_bytes(b"x" * (1024 * 1024))
        failure = execute(config, "capture", SELECTOR, check=False)
        assert failure.returncode == 1 and "No space left on device" in failure.stderr
        listing = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
        assert listing["partial"] == 1
        run, = listing["runs"]
        assert run["manifest"]["run_id"] == previous["run_id"]
        for artifact in run["manifest"]["components"][0]["artifacts"]:
            verify_artifact(Path(run["path"]), artifact)
        selected.write_text("fits again")
        assert execute(config, "capture", SELECTOR, "--output", "json")["recovered_partial"] == 1
    finally:
        subprocess.run(["umount", spool], check=True)

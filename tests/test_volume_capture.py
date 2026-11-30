import hashlib
import json
import os
import stat
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

from katchup.manifest import verify_artifact

from test_capture import SELECTOR, configure, execute


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    volume = tmp_path / "mounted"
    volume.mkdir()
    file = volume / "file"
    file.write_text("synthetic volume contents")
    file.chmod(0o640)
    os.link(file, volume / "hardlink")
    (volume / "symlink").symlink_to("../../synthetic-outside")
    os.setxattr(file, "user.fixture", b"value")
    tools = tmp_path / "bin"
    tools.mkdir()
    trace = tmp_path / "commands"
    stub = textwrap.dedent(r"""
        import json, os, pathlib, subprocess, sys

        path = pathlib.Path(os.environ["FIXTURE_VOLUME"])
        name = pathlib.Path(sys.argv[0]).name
        command = sys.argv[1:]
        with open(os.environ["FIXTURE_TRACE"], "a") as log:
            print(json.dumps([name, *command]), file=log)
        if name == "podman":
            assert command.pop(0) == "--remote=false"
        if command == ["--version"]:
            print("Docker version 28.0" if name == "docker" else "podman version 6.2")
        elif command == ["volume", "inspect", "--", "synthetic-volume"]:
            print(json.dumps([{
                "Name": "synthetic-volume", "CreatedAt": "2026-01-01T00:00:00Z",
                "Driver": os.environ.get("FIXTURE_DRIVER", "local"),
                "Mountpoint": str(path) if name == "podman" else "/unavailable/daemon/_data",
                "Options": json.loads(os.environ.get("FIXTURE_OPTIONS", "null")),
                "Scope": "local"
            }]))
        elif command[:1] == ["unshare"]:
            if "uid_map" in command[3]:
                print(f"0 {os.getuid()} 1\n1 100000 65536\n\n0 {os.getgid()} 1\n1 200000 65536")
            else:
                sys.exit(subprocess.call(command[1:]))
        elif command == ["volume", "export", "--", "synthetic-volume"]:
            mode = os.environ.get("FIXTURE_EXPORT")
            if mode == "short":
                sys.stdout.buffer.write(bytes(512))
            else:
                subprocess.run(["tar", "-cf", "-", "-C", path, "."], check=True)
            if mode == "error":
                print("sensitive synthetic diagnostic", file=sys.stderr)
                sys.exit(22)
        elif name == "docker" and command[0] == "run":
            idx = command.index("--entrypoint")
            assert command[idx+2] == os.environ.get("FIXTURE_IMAGE", "debian:bookworm-slim")
            args = command[idx+3:]
            assert command[idx+1] == "/bin/sh"
            args = [arg.replace("/volume", str(path)) for arg in args]
            if "stat -f" in args[1] and os.environ.get("FIXTURE_FS"):
                args[1] = args[1].replace(f"stat -f -c %T {path}", "printf '%s\\n' nfs")
            sys.exit(subprocess.call([command[idx+1], *args]))
        else:
            raise AssertionError(command)
    """)
    for name in ("podman", "docker"):
        executable = tools / name
        executable.write_text(f"#!{sys.executable}\n{stub}")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("FIXTURE_VOLUME", str(volume))
    monkeypatch.setenv("FIXTURE_TRACE", str(trace))
    return volume, trace


def _config(root, engine, method, **create):
    return configure(root, files={}, volumes={"documents": {
        "engine": engine, "name": "synthetic-volume", "create": {"method": method, **create},
        "restore": {"name": "synthetic-restore"},
    }})


def _artifact(config):
    spool = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    run, = spool["runs"]
    component, = run["manifest"]["components"]
    artifact, = component["artifacts"]
    path = Path(run["path"])
    verify_artifact(path, artifact)
    return component, path / artifact["path"]


def test_podman_native_archive_and_mapping(tmp_path, runtime):
    config = _config(tmp_path, "podman", "podman-export")
    plan = execute(config, "plan", SELECTOR, "--check-volumes", "--output", "json")
    volume, = plan["volumes"]
    assert volume["available_methods"] == ["podman-export", "filesystem"]
    assert volume["runtime"]["mountpoint"] == str(runtime[0])
    assert volume["restore_volume"] == "synthetic-restore"

    report = execute(config, "capture", SELECTOR, "--output", "json")
    assert "can span writes" in report["warnings"][0]
    component, archive = _artifact(config)
    assert component["format"] == "podman-volume-tar-v1"
    assert component["details"]["volume"] == "synthetic-volume"
    assert component["details"]["ownership"]["id_space"] == "podman-user-namespace"
    assert archive.stat().st_mode & 0o777 == 0o600
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == component["artifacts"][0]["sha256"]
    with tarfile.open(archive) as tar:
        assert tar.extractfile("./file").read() == b"synthetic volume contents"


@pytest.mark.parametrize("mode, diagnostic", [("short", "incomplete"), ("error", "exit status 22")])
def test_bad_native_export_never_becomes_ready(tmp_path, runtime, monkeypatch, mode, diagnostic):
    monkeypatch.setenv("FIXTURE_EXPORT", mode)
    config = _config(tmp_path, "podman", "podman-export")
    failed = execute(config, "capture", SELECTOR, check=False)
    assert failed.returncode == 1
    assert diagnostic in " ".join(failed.stderr.split())
    assert "sensitive synthetic diagnostic" not in failed.stderr
    spool = execute(config, "capture-spool", "list", SELECTOR, "--output", "json")
    assert spool["runs"] == [] and spool["partial"] == 1


@pytest.mark.parametrize("engine", ["podman", "docker"])
def test_staged_volume_tree_preserves_contents_links_and_metadata(tmp_path, runtime, monkeypatch, engine):
    create = {}
    if engine == "docker":
        monkeypatch.setenv("FIXTURE_IMAGE", "synthetic/helper:test")
        create["helper_image"] = "synthetic/helper:test"
    config = _config(tmp_path, engine, "filesystem", **create)
    plan = execute(config, "plan", SELECTOR, "--check-volumes", "--output", "json")
    volume, = plan["volumes"]
    assert volume["runtime"]["ownership"]["id_space"] == (
        "host" if engine == "podman" else "docker-helper"
    )
    execute(config, "capture", SELECTOR, "--output", "json")
    component, artifact = _artifact(config)
    tree = artifact / component["details"]["volume_root"]
    assert component["format"] == "filesystem-tree-v1"
    assert component["details"]["backend"] == "staging"
    assert (tree / "file").read_text() == "synthetic volume contents"
    assert stat.S_IMODE((tree / "file").stat().st_mode) == 0o640
    assert (tree / "file").stat().st_uid == (runtime[0] / "file").stat().st_uid
    assert (tree / "file").stat().st_gid == (runtime[0] / "file").stat().st_gid
    assert (tree / "file").stat().st_ino == (tree / "hardlink").stat().st_ino
    assert os.getxattr(tree / "file", "user.fixture") == b"value"
    assert os.readlink(tree / "symlink") == "../../synthetic-outside"
    if engine == "docker":
        commands = [json.loads(line) for line in runtime[1].read_text().splitlines()]
        helpers = [args for args in commands if args[:2] == ["docker", "run"]]
        assert helpers
        for args in helpers:
            assert "--pull=never" in args and "--network=none" in args and "--read-only" in args
            assert args[args.index("--mount") + 1] == (
                "type=volume,src=synthetic-volume,dst=/volume,readonly,volume-nocopy"
            )


@pytest.mark.parametrize(("variable", "value", "expected"), [
    ("FIXTURE_DRIVER", "synthetic-plugin", "unsupported podman volume driver"),
    ("FIXTURE_OPTIONS", '{"device":"/synthetic/other","o":"bind"}', "configure bind mounts"),
    ("FIXTURE_VOLUME", "/unavailable/synthetic-volume", "No such file"),
])
def test_checked_plan_rejects_unsupported_or_missing_podman_storage(
    tmp_path, runtime, monkeypatch, variable, value, expected,
):
    monkeypatch.setenv(variable, value)
    config = _config(tmp_path, "podman", "filesystem")
    execute(config, "plan", SELECTOR, "--output", "json")
    assert not runtime[1].exists()
    failed = execute(config, "plan", SELECTOR, "--check-volumes", check=False)
    assert failed.returncode == 1
    assert expected in " ".join(failed.stderr.split())


def test_checked_plan_rejects_unsupported_docker_filesystem(tmp_path, runtime, monkeypatch):
    monkeypatch.setenv("FIXTURE_FS", "nfs")
    config = _config(tmp_path, "docker", "filesystem")
    failed = execute(config, "plan", SELECTOR, "--check-volumes", check=False)
    assert failed.returncode == 1
    assert "unsupported volume filesystem 'nfs'" in " ".join(failed.stderr.split())


def test_docker_unsupported_file_type_cannot_be_published(tmp_path, runtime):
    os.mkfifo(runtime[0] / "fixture-fifo")
    config = _config(tmp_path, "docker", "filesystem")
    plan = execute(config, "plan", SELECTOR, "--check-volumes", check=False)
    assert plan.returncode == 1 and "accessibility check" in " ".join(plan.stderr.split())
    capture = execute(config, "capture", SELECTOR, check=False)
    assert capture.returncode == 1 and "unsupported tar stream" in " ".join(capture.stderr.split())
    assert execute(config, "capture-spool", "list", SELECTOR, "--output", "json")["runs"] == []


@pytest.mark.parametrize("engine", ["podman", "docker"])
def test_no_live_fallback_for_requested_snapshot(tmp_path, runtime, engine):
    config = _config(tmp_path, engine, "filesystem", capture={
        "backend": "btrfs", "subvolume": str(tmp_path / "wrong-boundary"),
    })
    failure = execute(config, "capture", SELECTOR, check=False)
    assert failure.returncode == 1
    expected = "staging backend" if engine == "docker" else "configured Btrfs subvolume"
    assert expected in " ".join(failure.stderr.split())
    if engine == "podman":
        assert execute(config, "capture-spool", "list", SELECTOR, "--output", "json")["runs"] == []

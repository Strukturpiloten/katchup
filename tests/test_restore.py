import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from katchup import restore_db, restore_tree, restore_volume, storage
from katchup.capture import capture_source
from katchup.capture_fs import CaptureError
from katchup.capture_volume import _VolumeStorage
from katchup.cli import app
from katchup.config import load_config
from katchup.manifest import ComponentResult, Payload
from test_capture import SELECTOR, configure


@pytest.fixture
def publish(tmp_path, monkeypatch):
    # Exercise storage discovery, locking and manifest reads with only the
    # Btrfs-specific checks substituted. Payloads come from the real capturer.
    monkeypatch.setattr(storage, "btrfs_filesystem_id", lambda fd: "test")
    monkeypatch.setattr(storage.SourceHistory, "_subvolume",
                        lambda self, path, *, readonly: readonly and path.is_dir())

    def make(config, **contributors):
        run = capture_source(load_config(config), SELECTOR, **contributors).run
        run_id = run.manifest["run_id"]
        source_history = tmp_path / "collector/history/demo/site"
        snapshot = source_history / f"published/{run_id}/snapshot"
        snapshot.parent.mkdir(parents=True, mode=0o700)
        for path in (tmp_path / "collector", source_history.parent.parent,
                     source_history.parent, source_history, snapshot.parent.parent):
            path.chmod(0o700)
        for name in ("partial", "acknowledged"):
            (source_history / name).mkdir(mode=0o700, exist_ok=True)
        subprocess.run(["cp", "-a", run.path, snapshot], check=True)
        return run_id

    return make


def restore(config, run_id, *args, code=0):
    result = CliRunner().invoke(app, [
        "--config", str(config), "restore", SELECTOR, "--run", run_id, "--output", "json", *args,
    ])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.stdout)


def test_preview_and_mirror_use_saved_selection(tmp_path, publish):
    source = tmp_path / "source"
    target = tmp_path / "target"
    selected = source / "app/docs"
    destination = target / "app/docs"
    selected.mkdir(parents=True)
    destination.mkdir(parents=True)
    (selected / "page").write_text("saved")
    (selected / "link").symlink_to("page")
    (selected / "hard").hardlink_to(selected / "page")
    os.setxattr(selected / "page", "user.demo", b"saved attribute")
    (destination / "page").write_text("current")
    (destination / "removed").mkdir()
    (destination / "removed/file").write_text("obsolete")
    (destination / "retained").mkdir()
    (destination / "retained/drop").write_text("delete")
    (destination / "retained/keep").write_text("excluded")
    (target / "app/sibling").write_text("unselected")
    files = {"docs": {
        "path": str(source), "include": ["app/docs"], "exclude": ["app/docs/retained/keep"],
        "restore": {"path": str(target), "mode": "mirror"},
    }}
    config = configure(tmp_path, files=files)
    run = publish(config)
    # Editing the live capture selection cannot widen an older restore.
    del files["docs"]["include"], files["docs"]["exclude"]
    configure(tmp_path, files=files)
    preview, = restore(config, run, "--component", "files/docs")["components"]
    assert preview["status"] == "planned"
    assert preview["roots"] == [str(destination)]
    assert {item["path"] for item in preview["deletions"]} == {
        str(destination / path) for path in ("removed/file", "removed", "retained/drop")
    }
    assert (destination / "page").read_text() == "current"
    assert (destination / "removed/file").read_text() == "obsolete"
    assert not (destination / "link").exists()

    assert restore(config, run, "--apply")["components"][0]["status"] == "completed"
    assert (destination / "page").read_text() == "saved"
    assert (destination / "page").stat().st_ino == (destination / "hard").stat().st_ino
    assert (destination / "link").readlink() == Path("page")
    assert os.getxattr(destination / "page", "user.demo") == b"saved attribute"
    assert not (destination / "removed").exists()
    assert not (destination / "retained/drop").exists()
    assert (destination / "retained/keep").read_text() == "excluded"
    assert (target / "app/sibling").read_text() == "unselected"


def test_overwrite_creates_parents_and_replaces_a_link_without_following_it(tmp_path, publish):
    source = tmp_path / "source"
    source.mkdir()
    (source / "page").write_text("saved")
    outside = tmp_path / "outside"
    outside.write_text("outside")
    target = tmp_path / "new/subtree/files"
    config = configure(tmp_path, files={"docs": {
        "path": str(source), "restore": {"path": str(target)},
    }})
    run = publish(config)
    restore(config, run)
    assert not (tmp_path / "new").exists()
    target.mkdir(parents=True)
    (target / "page").symlink_to(outside)
    (target / "unrelated").write_text("untouched")
    restore(config, run, "--apply")
    assert (target / "page").read_text() == "saved" and not (target / "page").is_symlink()
    assert outside.read_text() == "outside"
    assert (target / "unrelated").read_text() == "untouched"


@pytest.mark.parametrize("child_first", [False, True])
def test_another_component_can_own_an_excluded_subtree(tmp_path, publish, child_first):
    primary = tmp_path / "source"
    child = primary / "separate"
    child.mkdir(parents=True)
    (primary / "primary").write_text("saved parent")
    (child / "secondary").write_text("saved child")
    target = tmp_path / "destination"
    files = {
        "a" if child_first else "z": {
            "path": str(child), "restore": {"path": str(target / "separate"), "mode": "mirror"},
        },
        "z" if child_first else "a": {
            "path": str(primary), "exclude": ["separate"],
            "restore": {"path": str(target), "mode": "mirror"},
        },
    }
    config = configure(tmp_path, files=files)
    run = publish(config)
    assert restore(config, run)["ok"]
    assert not target.exists()
    assert restore(config, run, "--apply")["ok"]
    assert (target / "separate/secondary").read_text() == "saved child"
    assert (target / "primary").read_text() == "saved parent"


@pytest.mark.parametrize("swap_parent", [False, True])
def test_disjoint_components_share_missing_parents(tmp_path, publish, monkeypatch, swap_parent):
    target = tmp_path / "missing/destination"
    files = {}
    for name in ("foo", "bar"):
        origin = tmp_path / name
        origin.mkdir()
        (origin / "data").write_text(name)
        files[name] = {"path": str(origin), "restore": {"path": str(target / name)}}
    config = configure(tmp_path, files=files)
    run = publish(config)
    assert restore(config, run)["ok"]
    assert not target.parent.exists()

    if swap_parent:
        first_apply = restore_tree.TreeRestore.apply
        calls = 0

        def swap_after_first(self, created_dirs):
            nonlocal calls
            first_apply(self, created_dirs)
            calls += 1
            if calls == 1:
                target.rename(tmp_path / "original_parent")
                target.mkdir()

        monkeypatch.setattr(restore_tree.TreeRestore, "apply", swap_after_first)
        _, failed = restore(config, run, "--apply", code=1)["components"]
        assert failed["status"] == "failed"
        assert "destination changed" in failed["error"]
        assert not list(target.iterdir())
    else:
        assert restore(config, run, "--apply")["ok"]
        assert (target / "foo/data").read_text() == "foo"
        assert (target / "bar/data").read_text() == "bar"


@pytest.mark.parametrize("file_in_parent", [False, True])
def test_actual_overlap_blocks_whole_restore(tmp_path, publish, file_in_parent):
    source = tmp_path / "source"
    source.mkdir()
    child = tmp_path / "child"
    child.mkdir()
    target = tmp_path / "target"
    primary = {"path": str(source), "restore": {"path": str(target)}}
    child_target = target / "child"
    if file_in_parent:
        (source / "child").touch()
        child_target /= "excluded"
        primary["exclude"] = ["child/excluded"]
    config = configure(tmp_path, files={
        "primary": primary,
        "child": {"path": str(child), "restore": {"path": str(child_target)}},
    })
    run = publish(config)
    results = restore(config, run, "--apply", code=1)["components"]
    assert {row["status"] for row in results} == {"blocked", "skipped"}
    assert not target.exists()


@pytest.mark.parametrize("mode", ["internal", "escape", "cycle"])
def test_saved_symbolic_link_chains(tmp_path, publish, mode):
    source = tmp_path / "source"
    (source / "foo").mkdir(parents=True)
    (source / "foo/a").write_text("saved")
    (source / "x").symlink_to("y")
    (source / "y").symlink_to({"internal": "foo/a", "escape": "../outside", "cycle": "x"}[mode])
    (source / "alias").symlink_to("foo")
    (source / "via-dir").symlink_to("alias/a")
    target = tmp_path / "destination"
    config = configure(tmp_path, files={"docs": {
        "path": str(source), "restore": {"path": str(target)},
    }})
    run = publish(config)
    code = 0 if mode == "internal" else 1
    report, = restore(config, run, code=code)["components"]
    assert not target.exists()
    restore(config, run, "--apply", code=code)
    if mode == "internal":
        assert (target / "x").readlink() == Path("y")
        assert (target / "x").read_text() == "saved"
        assert (target / "via-dir").read_text() == "saved"
    else:
        assert not target.exists()
        assert ("cycle" if mode == "cycle" else "unverified directory") in report["error"]


@pytest.mark.parametrize("problem", ["source-link", "destination-parent-link", "outside-base", "storage"])
def test_unsafe_restore_blocks_before_writing(tmp_path, publish, problem):
    source = tmp_path / "source"
    source.mkdir()
    (source / "page").write_text("saved")
    target = tmp_path / "unmade/tree"
    outside = tmp_path / "outside"
    outside.mkdir()
    files = {"docs": {"path": str(source)}}
    if problem == "source-link":
        (source / "link").symlink_to(outside)
    if problem == "outside-base":
        files["docs"]["include"] = [str(outside)]
    config = configure(tmp_path, files=files)
    run = publish(config)
    files["docs"].pop("include", None)
    if problem == "destination-parent-link":
        target.parent.symlink_to(outside)
    if problem == "storage":
        target = tmp_path / "collector"
    files["docs"]["restore"] = {"path": str(target), "mode": "mirror"}
    configure(tmp_path, files=files)
    outcome, = restore(config, run, "--apply", code=1)["components"]
    assert outcome["status"] == "blocked"
    assert not tuple(outside.iterdir())


def database_capture(work, config):
    postgres = config.engine == "postgresql"
    filename = "database.dump" if postgres else "database.sql"
    (work.directory / filename).write_bytes(b"invented archive")
    payloads = [Payload(filename, "file")]
    if config.create.globals:
        (work.directory / "globals.sql").write_text("synthetic globals")
        payloads.append(Payload("globals.sql", "file"))
    return ComponentResult(
        "postgresql-custom-v1" if postgres else "mariadb-sql-v1",
        tuple(payloads), selection={"database": config.create.endpoint.database},
        details={"engine": config.engine},
    )


def database(engine="mariadb", **restore):
    return {
        "engine": engine, "create": {"database": "captured_db", "host": "capture.invalid"},
        "restore": {"database": "disposable_db", "host": "restore.invalid", "user": "restore_user",
                    **restore},
    }


def test_database_preview_and_partial_apply(tmp_path, publish, monkeypatch):
    database_configs = {
        "first": database(), "second": database(database="second_db"), "third": database(database="third_db"),
    }
    config = configure(tmp_path, files={}, databases=database_configs)
    run_id = publish(config, database_capture=database_capture)
    commands = []

    def client(args, *, stdin, env, **kwargs):
        commands.append(args)
        assert "MYSQL_PWD" not in env
        assert "--host=restore.invalid" in args
        assert "--user=restore_user" in args
        assert "--no-defaults" in args
        if any(arg.startswith("--execute=") for arg in args):
            return subprocess.CompletedProcess(args, 0, b"empty\n")
        assert stdin.read() == b"invented archive"
        return subprocess.CompletedProcess(args, 8 if "--database=second_db" in args else 0, b"")

    monkeypatch.setenv("MYSQL_PWD", "ambient-fixture-secret")
    monkeypatch.setattr(restore_db.subprocess, "run", client)
    report = restore(config, run_id)
    assert not commands and all(item["status"] == "planned" for item in report["components"])
    assert report["components"][0]["destination"]["database"] == "disposable_db"
    assert report["components"][0]["writes"][0]["archive"].endswith("database.sql")
    result = restore(config, run_id, "--apply", code=1)
    assert [item["status"] for item in result["components"]] == ["completed", "failed", "skipped"]
    assert all("--database=third_db" not in args for args in commands)
    assert "exit status 8" in result["components"][1]["error"]


@pytest.mark.parametrize("mode", ["require-empty", "replace"])
def test_postgres_uses_archive_client_and_validates_destructive_mode(tmp_path, publish, monkeypatch, mode):
    reporting = database("postgresql", mode=mode)
    reporting["create"]["globals"] = True
    credentials = tmp_path / "pgpass"
    credentials.write_text("restore.invalid:5432:*:restore_user:fixture")
    credentials.chmod(0o600)
    reporting["restore"]["credentials"] = {"path": str(credentials), "scope": "host"}
    config = configure(tmp_path, files={}, databases={"reporting": reporting})
    run_id = publish(config, database_capture=database_capture)
    args_run = []

    def client(args, *, stdin, env, **kwargs):
        args_run.append(args)
        assert "PGPASSWORD" not in env and env["PGPASSFILE"] == str(credentials)
        if args[0] == "pg_restore":
            assert stdin.read() == b"invented archive"
        if any("rolcreatedb" in option or "SELECT EXISTS" in option for option in args):
            return subprocess.CompletedProcess(args, 0, b"t\n")
        return subprocess.CompletedProcess(args, 0, b"")

    monkeypatch.setenv("PGPASSWORD", "ambient-fixture-secret")
    monkeypatch.setattr(restore_db.subprocess, "run", client)
    preview, = restore(config, run_id)["components"]
    assert preview["manual_artifacts"][0].endswith("globals.sql")
    assert str(credentials) not in str(preview)
    assert "Preserve saved PostgreSQL object ownership and grants." == preview["object_metadata"]
    assert not args_run
    result, = restore(config, run_id, "--apply", code=1 if mode == "require-empty" else 0)["components"]
    if mode == "require-empty":
        assert result["status"] == "failed"
        assert len(args_run) == 2
    else:
        assert any('DROP DATABASE "disposable_db"' in arg for args in args_run for arg in args)
        assert args_run[-1][0] == "pg_restore"
        assert "--single-transaction" in args_run[-1]
        assert "--no-owner" not in args_run[-1] and "--no-privileges" not in args_run[-1]


@pytest.mark.parametrize("mode", ["require-empty", "merge"])
def test_podman_tar_imports_existing_named_volume(tmp_path, publish, monkeypatch, mode):
    def archive(work, _):
        with tarfile.open(work.directory / "volume.tar", "w") as tar:
            info = tarfile.TarInfo("./file")
            data = b"saved volume"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return ComponentResult("podman-volume-tar-v1", (Payload("volume.tar", "file"),),
                               details={"engine": "podman"})

    target = tmp_path / "runtime/destination"
    target.mkdir(parents=True)
    (target / "existing").write_text("unrelated")
    config = configure(tmp_path, files={}, volumes={"data": {
        "engine": "podman", "name": "old_volume", "create": {"method": "filesystem"},
        "restore": {"name": "disposable_volume", "mode": mode},
    }})
    run_id = publish(config, volume_capture=archive)
    imports = []

    def native_run(args, operation, *, archive):
        assert args[-5:] == ("volume", "import", "--", "disposable_volume", "-")
        with tarfile.open(fileobj=archive) as tar:
            tar.extractall(target, filter="data")
        imports.append(args)

    def inspect(volume, engine):
        assert volume.name == "disposable_volume"
        return _VolumeStorage("local", target, None)

    monkeypatch.setattr(restore_volume, "_inspect", inspect)
    monkeypatch.setattr(restore_volume, "_run", native_run)
    code = 1 if mode == "require-empty" else 0
    restore(config, run_id, code=code)
    assert not imports and not (target / "file").exists()
    row, = restore(config, run_id, "--apply", code=code)["components"]
    if mode == "require-empty":
        assert row["status"] == "blocked"
        (target / "existing").unlink()
        assert restore(config, run_id, "--apply")["ok"]
    else:
        assert (target / "existing").read_text() == "unrelated"
    assert (target / "file").read_text() == "saved volume"


def test_native_archive_refuses_symlink_traversal(tmp_path):
    path = tmp_path / "archive.tar"
    with tarfile.open(path, "w") as archive:
        link = tarfile.TarInfo("linked")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        archive.addfile(link)
        archive.addfile(tarfile.TarInfo("linked/inside"))
    with pytest.raises(CaptureError, match="non-directory"):
        restore_volume._archive_entries(path, tmp_path / "target")


def test_filesystem_volume_uses_saved_root_and_ownership(tmp_path, publish, monkeypatch):
    origin = tmp_path / "runtime/original"
    target = tmp_path / "runtime/restored"
    origin.mkdir(parents=True)
    target.mkdir()
    (origin / "data").write_text("saved")
    (target / "old").write_text("old")
    uid, gid = os.getuid(), os.getgid()
    ownership = {"uid_map": [[0, uid, 1]], "gid_map": [[0, gid, 1]]}
    config = configure(tmp_path, files={}, volumes={"data": {
        "engine": "podman", "name": "original", "create": {"method": "podman-export"},
        "restore": {"name": "disposable", "mode": "mirror"},
    }})

    def captured(work, _):
        from dataclasses import replace

        from katchup.config import Capture
        from katchup.selection import resolve_selection

        component = work.capture_tree(resolve_selection(origin), Capture("staging"))
        return replace(component, details={
            "engine": "podman", "volume_root": origin.relative_to("/").as_posix(),
            "ownership": {"id_space": "host", **ownership},
        })

    run = publish(config, volume_capture=captured)
    monkeypatch.setattr(restore_volume, "_inspect", lambda *args: _VolumeStorage("local", target, None))
    monkeypatch.setattr(restore_volume, "_podman_ids", lambda *args: ownership)
    assert restore(config, run, "--apply")["ok"]
    assert (target / "data").read_text() == "saved"
    assert not (target / "old").exists()
    assert restore_volume._translate(100_500, [[1, 100_000, 65_536]], inverse=True) == 501


def test_docker_filesystem_volume_checks_destination_ownership_space(tmp_path, publish, monkeypatch):
    target = tmp_path / "volume"
    target.mkdir()
    (target / "unchanged").touch()
    config = configure(tmp_path, files={}, volumes={"data": {
        "engine": "docker", "name": "original", "create": {"method": "filesystem"},
        "restore": {"name": "disposable", "mode": "overwrite"},
    }})

    def captured(work, _):
        tree = work.directory / "tree"
        tree.mkdir()
        (tree / "fixture").write_text("saved")
        return ComponentResult(
            "filesystem-tree-v1", (Payload("tree", "tree"),),
            selection={"base": "/", "roots": ["/"], "exclusions": []},
            details={"engine": "docker", "volume_root": ".", "ownership": {"id_space": "docker-helper"}},
        )

    run = publish(config, volume_capture=captured)
    options = ["name=rootless"]
    probe_calls = []
    fail_probe = None

    def runtime(args, operation):
        if "info" in args:
            return json.dumps(options)
        assert "run" in args and "--read-only" in args
        assert "type=volume,src=disposable,dst=/volume,readonly,volume-nocopy" in args
        assert args[-2:] == restore_volume._docker_identity(target)
        probe_calls.append(args)
        if len(probe_calls) == fail_probe:
            raise CaptureError(operation + " failed")
        return ""

    monkeypatch.setattr(restore_volume, "_inspect", lambda *args: _VolumeStorage("local", target, None))
    monkeypatch.setattr(restore_volume, "_engine", lambda *args: ("docker",))
    monkeypatch.setattr(restore_volume, "_run", runtime)
    assert restore(config, run, "--apply", code=1)["components"][0]["status"] == "blocked"
    options.clear()
    fail_probe = len(probe_calls) + 1
    assert restore(config, run, code=1)["components"][0]["status"] == "blocked"
    assert not (target / "fixture").exists()
    fail_probe = len(probe_calls) + 2
    assert restore(config, run, "--apply", code=1)["components"][0]["status"] == "failed"
    assert not (target / "fixture").exists()
    assert restore(config, run)["ok"]
    assert not (target / "fixture").exists()
    assert restore(config, run, "--apply")["ok"]
    assert (target / "fixture").read_text() == "saved"
    assert (target / "unchanged").is_file()

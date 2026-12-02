"""Capture named volumes through Podman and Docker."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tarfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, BinaryIO

from katchup.capture_fs import (
    CaptureError,
    CopyBoundary,
    TreeCopy,
    btrfs_filesystem_id,
    can_preserve_owner,
    check_private_paths,
    mount_id,
    mounted_at,
    open_directory,
    read_mounts,
)
from katchup.config import DEFAULT_DOCKER_HELPER_IMAGE, Volume
from katchup.manifest import ComponentResult, Payload
from katchup.selection import resolve_selection, source_path
from katchup.snapshot import utc_now
from katchup.spool import private_directory

if TYPE_CHECKING:
    from katchup.capture import ComponentWork

LIVE_VOLUME_WARNING = (
    "Live volume capture can span writes. A raw archive or tree of a live database "
    "does not provide database consistency."
)
_FILESYSTEMS = {"btrfs", "ext2", "ext3", "ext4", "ext2/ext3", "xfs", "zfs"}
_MAPS = "cat /proc/self/uid_map && printf '\\n' && cat /proc/self/gid_map"
_TAR_METADATA = ("--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*", "--selinux")
_DOCKER_MOUNT_CHECK = (
    "awk -v prefix=/volume/ 'index($5, prefix) == 1 { exit 1 }' /proc/self/mountinfo; "
)
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_DOCKER_ID_CHECK = (
    'set -eu; test "$(cat /proc/sys/kernel/random/boot_id)" = "$1"; '
    'test "$(stat -c %d:%i /volume)" = "$2"; shift 2; ' + _DOCKER_MOUNT_CHECK
)
_DOCKER_PROBE = (
    "tar --version | head -1; stat -f -c %T /volume; "
    "test -r /volume && test -x /volume; " + _MAPS
)
_DOCKER_WALK = (
    "set -eu; "
    "bad=$(find /volume -xdev ! -type l "
    r"\( ! -readable -o -type d ! -executable -o ! -type d ! -type f \) -print -quit); "
    'test -z "$bad"; '
    "(find /volume -xdev -printf '%U %G\\n' || printf 'walk-failed\\n') | sort -u"
)


@dataclass(frozen=True)
class _VolumeStorage:
    driver: str
    mountpoint: PurePosixPath
    created_at: str | None


def _run(
    command: tuple[str, ...], operation: str, *,
    output: BinaryIO | None = None, archive: BinaryIO | None = None, strict: bool = False,
    pass_fds: tuple[int, ...] = (),
) -> str:
    # Runtime stderr can contain driver configuration or sensitive paths.
    env = {**os.environ, "LC_ALL": "C"}
    env.pop("TAR_OPTIONS", None)
    if command[:2] == ("docker", "--host"):
        env.pop("DOCKER_CONTEXT", None)
        env.pop("DOCKER_HOST", None)
    try:
        result = subprocess.run(
            command, stdin=archive if archive is not None else subprocess.DEVNULL,
            stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, pass_fds=pass_fds,
        )
    except FileNotFoundError:
        raise CaptureError(f"{command[0]} is required for {operation}") from None
    if result.returncode != 0:
        raise CaptureError(f"{operation} failed (exit status {result.returncode})")
    if strict and result.stderr:
        raise CaptureError(f"{operation} reported warnings about data or metadata")
    return result.stdout.decode(errors="replace").strip() if output is None else ""


def _engine(volume: Volume) -> tuple[str, ...]:
    if volume.engine == "podman":
        # Podman registers --syslog only for its local CLI.
        return ("podman", "--remote=false", "--syslog=false")
    if os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT"):
        raise CaptureError("configure either DOCKER_HOST or DOCKER_CONTEXT for Docker capture")
    endpoint = _run(
        ("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"),
        "Docker context inspection",
    )
    try:
        if not endpoint.startswith("unix://") or not stat.S_ISSOCK(
            os.stat(source_path(endpoint.removeprefix("unix://"))).st_mode
        ):
            raise ValueError
    except (ValueError, OSError):
        raise CaptureError("Docker volume capture requires a local Unix socket context") from None
    return ("docker", "--host", endpoint)


def _inspect(volume: Volume, engine: tuple[str, ...]) -> _VolumeStorage:
    data = _run((*engine, "volume", "inspect", "--", volume.name),
                f"{volume.engine} volume inspection for {volume.name}")
    try:
        entries = json.loads(data)
        [entry] = entries
        if entry["Name"] != volume.name:
            raise ValueError
        driver = entry["Driver"]
        options = entry.get("Options")
        if driver != "local" or entry.get("Scope", "local") != "local":
            raise CaptureError(f"unsupported {volume.engine} volume driver or scope ({driver!r})")
        if options is not None and (
            not isinstance(options, dict)
            or options.keys() - ({"uid", "gid"} if volume.engine == "podman" else set())
        ):
            raise CaptureError("unsupported local volume options; configure bind mounts as file trees")
        mountpoint = source_path(entry["Mountpoint"])
        if mountpoint == PurePosixPath("/"):
            raise ValueError
        created = entry.get("CreatedAt")
        if created is not None and not isinstance(created, str):
            raise ValueError
    except (TypeError, ValueError, KeyError, AttributeError):
        raise CaptureError(f"invalid {volume.engine} volume inspection data for {volume.name}") from None
    return _VolumeStorage(driver, mountpoint, created)


def _id_maps(value: str) -> dict:
    try:
        groups = value.strip().split("\n\n")
        uid, gid = [[list(map(int, line.split())) for line in group.splitlines()] for group in groups]
        if not uid or not gid or any(
            len(row) != 3 or min(row) < 0 or row[2] == 0 for row in uid + gid
        ):
            raise ValueError
    except ValueError:
        raise CaptureError("invalid runtime UID/GID maps") from None
    return {"uid_map": uid, "gid_map": gid}


def _podman_ids(engine: tuple[str, ...]) -> dict:
    if os.geteuid() == 0:
        value = Path("/proc/self/uid_map").read_text() + "\n" + Path("/proc/self/gid_map").read_text()
    else:
        value = _run((*engine, "unshare", "sh", "-c", _MAPS),
                     "Podman rootless ownership discovery")
    return _id_maps(value)


def _docker(
    volume: Volume, engine: tuple[str, ...], script: str, identity: tuple[str, str],
) -> tuple[str, ...]:
    return (
        *engine, "run", "--rm", "--pull=never", "--network=none", "--read-only",
        "--user=0:0", "--userns=host", "--cap-drop=ALL", "--cap-add=DAC_OVERRIDE",
        "--security-opt=no-new-privileges", "--env=TAR_OPTIONS=", "--env=LC_ALL=C",
        "--mount", f"type=volume,src={volume.name},dst=/volume,readonly,volume-nocopy",
        "--entrypoint", "/bin/sh", volume.create.helper_image or DEFAULT_DOCKER_HELPER_IMAGE,
        "-c", _DOCKER_ID_CHECK + script, "volume", *identity,
    )


def _docker_identity(path: PurePosixPath) -> tuple[str, str]:
    try:
        with open_directory(path) as fd:
            info = os.fstat(fd)
    except OSError as exc:
        raise CaptureError(f"cannot verify Docker mountpoint on the source host at {path}: {exc.strerror}") from None
    return (_BOOT_ID.read_text().strip(), f"{info.st_dev}:{info.st_ino}")


def _docker_probe(
    volume: Volume, engine: tuple[str, ...], identity: tuple[str, str], *, planning: bool,
) -> tuple[str, dict, dict[str, str]]:
    report = _run(
        _docker(volume, engine, _DOCKER_PROBE, identity),
        "Docker mounted view identity and access check (local storage and helper image required)",
    )
    lines = report.split("\n", 2)
    if len(lines) != 3 or "GNU tar" not in lines[0]:
        raise CaptureError("Docker helper image must provide GNU tar, stat and a POSIX shell")
    version = _run(("tar", "--version"), "host GNU tar version check").split("\n", 1)[0]
    if "GNU tar" not in version:
        raise CaptureError("Docker filesystem capture requires GNU tar on the source host")
    _check_filesystem(lines[1])
    if planning:
        owners = _run(
            _docker(volume, engine, _DOCKER_WALK, identity), "Docker mounted view accessibility check",
        )
        for row in owners.splitlines():
            uid, sep, gid = row.partition(" ")
            if not sep or not uid.isdecimal() or not gid.isdecimal():
                raise CaptureError("could not inspect ownership in the Docker mounted view")
            if not can_preserve_owner(int(uid), int(gid)):
                raise CaptureError(f"capture account cannot preserve Docker UID/GID {uid}:{gid}")
    return lines[1], _id_maps(lines[2]), {"helper_tar": lines[0], "host_tar": version}


def _check_filesystem(kind: str) -> None:
    if kind not in _FILESYSTEMS:
        raise CaptureError(f"unsupported volume filesystem {kind!r}")


def _podman_tree(
    volume: Volume, path: PurePosixPath, *,
    plan_spool: PurePosixPath | None = None,
) -> str:
    policy = volume.create.capture
    assert policy is not None
    mounts = read_mounts()
    point = mounted_at(path, mounts)
    fs = mounts[point].kind
    _check_filesystem(fs)
    with open_directory(path) as fd:
        info = os.fstat(fd)
        if not can_preserve_owner(info.st_uid, info.st_gid):
            raise CaptureError(f"capture account cannot preserve UID/GID {info.st_uid}:{info.st_gid} at {path}")
        if mount_id(fd) != mounts[point].mount_id:
            raise CaptureError("volume mount changed during discovery")
        if policy.backend == "btrfs":
            root = policy.subvolume
            if fs != "btrfs" or root is None or not path.is_relative_to(root):
                raise CaptureError("volume mountpoint must be in the configured Btrfs subvolume")
            with open_directory(root) as boundary:
                boundary_info = os.fstat(boundary)
                if (boundary_info.st_ino != 256 or info.st_dev != boundary_info.st_dev
                        or mount_id(fd) != mount_id(boundary)):
                    raise CaptureError("volume mountpoint crosses the configured Btrfs subvolume boundary")
                if plan_spool is not None:
                    _check_snapshot_destination(boundary, policy.scratch, plan_spool)
        if plan_spool is not None:
            selection = resolve_selection(path)
            copier = TreeCopy(selection, mounts, check_owners=True)
            copier.visit(path, fd, ".", None, CopyBoundary(
                point, mount_id(fd), info.st_dev if policy.backend == "btrfs" else None,
            ))
    return fs


def _check_snapshot_destination(
    boundary: int, scratch: PurePosixPath | None, spool: PurePosixPath,
) -> None:
    if shutil.which("btrfs") is None:
        raise CaptureError("btrfs executable is required for snapshot capture")
    if scratch is not None:
        private_directory(Path(scratch), create=False)
        destination = scratch
    else:
        destination = Path(spool)
        while not destination.exists():
            destination = destination.parent
    with open_directory(destination) as fd:
        if btrfs_filesystem_id(fd) != btrfs_filesystem_id(boundary):
            raise CaptureError("snapshot destination is on another filesystem; configure capture.scratch")
    if not os.access(destination, os.W_OK | os.X_OK):
        raise CaptureError(f"capture account cannot write snapshots at {destination}")


def _probe(
    volume: Volume, engine: tuple[str, ...], storage: _VolumeStorage, *,
    plan_spool: PurePosixPath | None = None, docker_identity: tuple[str, str] | None = None,
) -> tuple[dict, dict[str, str]]:
    version = _run((*engine, "--version"), f"{volume.engine} version check")
    if volume.engine == "docker" and not version.startswith("Docker version "):
        raise CaptureError("Docker filesystem capture requires the Docker CLI")
    tools = {volume.engine: version}
    path = storage.mountpoint
    if volume.engine == "docker":
        policy = volume.create.capture
        if volume.create.method != "filesystem" or policy is None or policy.backend != "staging":
            raise CaptureError("Docker filesystem capture requires the staging backend")
        assert docker_identity is not None
        fs, maps, tar_versions = _docker_probe(
            volume, engine, docker_identity, planning=plan_spool is not None,
        )
        tools.update(tar_versions)
        id_space = "docker-helper"
    else:
        maps = _podman_ids(engine)
        if volume.create.method == "podman-export":
            mounts = read_mounts()
            fs = mounts[mounted_at(path, mounts)].kind
            _check_filesystem(fs)
            if any(point != path and point.is_relative_to(path) for point in mounts):
                raise CaptureError("Podman native export volume contains a nested mount")
            with open_directory(path.parent, readable=False) as parent:
                if not stat.S_ISDIR(os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode):
                    raise CaptureError("Podman volume mountpoint must be a directory without symlinks")
            if os.geteuid() == 0:
                with open_directory(path):
                    pass
            else:
                _run(
                    (*engine, "unshare", "sh", "-c",
                     'test -d "$1" && test -r "$1" && test -x "$1"', "probe", str(path)),
                    "Podman native export storage access check",
                )
            id_space = "podman-user-namespace"
        else:
            fs = _podman_tree(volume, path, plan_spool=plan_spool)
            id_space = "host"
    details = {
        "engine": volume.engine, "volume": volume.name, "driver": storage.driver,
        "mountpoint": str(path), "filesystem": fs, "created_at": storage.created_at,
        "method": volume.create.method, "ownership": {"id_space": id_space, **maps},
    }
    return details, tools


def inspect_volume(
    volume: Volume, spool: PurePosixPath, scratch_roots: tuple[PurePosixPath, ...],
) -> dict:
    """Resolve and validate a volume on the source machine without copying it."""
    try:
        engine = _engine(volume)
        storage = _inspect(volume, engine)
        check_private_paths(resolve_selection(storage.mountpoint), read_mounts(), spool, scratch_roots)
        identity = _docker_identity(storage.mountpoint) if volume.engine == "docker" else None
        details, _ = _probe(volume, engine, storage, plan_spool=spool, docker_identity=identity)
    except PermissionError:
        raise CaptureError("capture account cannot access volume storage or preserve its ownership") from None
    return details


def volume_warning(volume: Volume) -> str | None:
    policy = volume.create.capture
    return None if policy is not None and policy.backend == "btrfs" else LIVE_VOLUME_WARNING


def _validate_tar(archive: BinaryIO, *, tree: bool = False) -> None:
    """Require a complete tar stream. Mounted views allow only ordinary tree entries."""
    entries: dict[PurePosixPath, tarfile.TarInfo] = {}
    try:
        size = archive.seek(0, os.SEEK_END)
        if size < 1024 or size % 512:
            raise ValueError
        archive.seek(-1024, os.SEEK_END)
        if archive.read(1024) != bytes(1024):
            raise ValueError
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:", stream=True) as tar:
            for item in tar:
                if tree:
                    path = PurePosixPath(item.name)
                    if path.is_absolute() or ".." in path.parts or path in entries or not (
                        item.isdir() or item.isreg() or item.issym() or item.islnk()
                    ):
                        raise ValueError
                    entries[path] = item
            if tar.offset > size - 1024:
                raise ValueError
            archive.seek(tar.offset)
            if archive.read(1024) != bytes(1024):
                raise ValueError
    except (tarfile.TarError, ValueError, OverflowError, UnicodeError):
        raise CaptureError("volume command produced an incomplete or unsupported tar stream") from None
    finally:
        archive.seek(0)
    if tree:
        root = entries.get(PurePosixPath("."))
        if root is None or not root.isdir():
            raise CaptureError("Docker volume tar is missing its root directory")
        for path, item in entries.items():
            for parent in path.parents:
                if parent not in entries or not entries[parent].isdir():
                    raise CaptureError("Docker volume tar contains an entry outside its directory tree")
            if item.islnk():
                target = entries.get(PurePosixPath(item.linkname))
                if target is None or not target.isreg():
                    raise CaptureError("Docker volume tar contains an invalid hard link")
            if not can_preserve_owner(item.uid, item.gid):
                raise CaptureError(f"capture account cannot preserve Docker UID/GID {item.uid}:{item.gid}")


def capture_volume(work: ComponentWork, volume: Volume) -> ComponentResult:
    engine = _engine(volume)
    storage = _inspect(volume, engine)
    selection = resolve_selection(storage.mountpoint)
    work.check_private_paths(selection)
    identity = _docker_identity(storage.mountpoint) if volume.engine == "docker" else None
    details, tools = _probe(volume, engine, storage, docker_identity=identity)
    details.update(consistency="live", warning=volume_warning(volume))
    started = utc_now()
    if volume.create.method == "podman-export":
        path = work.directory / "volume.tar"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w+b") as archive:
            _run((*engine, "volume", "export", "--", volume.name),
                 "Podman native volume export", output=archive, pass_fds=(work.lock_fd,))
            _validate_tar(archive)
        result = ComponentResult("podman-volume-tar-v1", (Payload(path.name, "file"),))
    elif volume.engine == "docker":
        assert identity is not None
        # tar reads the descriptor directly, so validation must rewind it without buffering.
        with TemporaryFile(dir=work.directory, buffering=0) as archive:
            _run(
                (*_docker(volume, engine, 'exec tar "$@"', identity),
                 "--create", "--file=-", "--one-file-system", "--warning=xdev",
                 *_TAR_METADATA, "--directory=/volume", "."),
                "Docker mounted volume read", output=archive, strict=True, pass_fds=(work.lock_fd,),
            )
            _validate_tar(archive, tree=True)
            target = work.directory / "tree"
            target.mkdir(mode=0o700)
            _run(
                ("tar", "--extract", "--file=-", "--same-owner", "--same-permissions",
                 *_TAR_METADATA, f"--directory={target}"),
                "Docker mounted volume tree extraction", archive=archive, strict=True,
                pass_fds=(work.lock_fd,),
            )
        details.update(backend="staging", subvolume=None, volume_root=".")
        result = ComponentResult(
            "filesystem-tree-v1", (Payload("tree", "tree"),),
            selection={"base": "/", "roots": ["/"], "exclusions": []},
        )
    else:
        policy = volume.create.capture
        assert policy is not None
        try:
            result = work.capture_tree(selection, policy)
        except PermissionError:
            raise CaptureError(
                "capture account cannot read the volume tree or preserve its metadata; "
                "consider Podman native export for rootless volumes with mapped owners"
            ) from None
        if policy.backend == "btrfs":
            details["consistency"] = "snapshot"
        details["volume_root"] = storage.mountpoint.relative_to("/").as_posix()
    if _inspect(volume, engine) != storage:
        raise CaptureError("volume identity changed during capture")
    return replace(
        result, details={**result.details, **details}, tools={**result.tools, **tools},
        started_at=result.started_at or started, finished_at=result.finished_at or utc_now(),
    )

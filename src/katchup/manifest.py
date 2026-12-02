"""Version 1 capture manifests and payload integrity checks."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal, TypedDict

from katchup.capture_fs import CaptureError, open_directory


class Artifact(TypedDict):
    path: str
    type: Literal["file", "tree"]
    size: int
    sha256: str
    inventory: str | None


class Component(TypedDict):
    kind: Literal["files", "databases", "volumes"]
    name: str
    format: str
    started_at: str
    finished_at: str
    selection: dict | None
    tools: dict[str, str]
    details: dict
    artifacts: list[Artifact]


class Manifest(TypedDict):
    version: int
    selector: str
    run_id: str
    started_at: str
    finished_at: str
    components: list[Component]


@dataclass(frozen=True)
class Payload:
    path: str
    type: Literal["file", "tree"]
    synthetic_dirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComponentResult:
    """Returned by a contributor after it has closed all payload files."""

    format: str
    payloads: tuple[Payload, ...]
    tools: dict[str, str] = field(default_factory=dict)
    selection: dict | None = None
    details: dict = field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None


def fsync_directory(path: Path) -> None:
    with open_directory(path) as fd:
        os.fsync(fd)


def write_json(path: Path, value: object) -> bytes:
    data = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode()
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return data


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise CaptureError(f"invalid run-relative payload path {value!r}")
    return path


def _file_hash(path: Path, *, sync: bool) -> tuple[int, str]:
    with open_directory(path.parent, readable=False) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with open(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CaptureError(f"expected a regular file at {path}")
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            if sync:
                os.fsync(fd)
            return info.st_size, checksum


def _tree(path: Path, *, sync: bool, synthetic_dirs: set[str]) -> list[dict]:
    entries = []
    links = {}

    def visit(item: Path) -> None:
        info = item.lstat()
        relative = item.relative_to(path).as_posix()
        entry = {"path": relative, "metadata": None}
        if not (stat.S_ISDIR(info.st_mode) and relative in synthetic_dirs):
            entry["metadata"] = {
                "mode": stat.S_IMODE(info.st_mode),
                "uid": info.st_uid,
                "gid": info.st_gid,
                "mtime_ns": info.st_mtime_ns,
                "xattrs": {
                    name: digest(os.getxattr(item, name, follow_symlinks=False))
                    for name in sorted(os.listxattr(item, follow_symlinks=False))
                },
            }
        entries.append(entry)
        if stat.S_ISDIR(info.st_mode):
            entry["type"] = "directory"
            for child in sorted(item.iterdir()):
                visit(child)
            if sync:
                fsync_directory(item)
        elif stat.S_ISLNK(info.st_mode):
            entry.update(type="symlink", target=os.readlink(item))
        elif stat.S_ISREG(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if info.st_nlink > 1 and key in links:
                entry.update(type="hardlink", target=links[key])
            else:
                size, checksum = _file_hash(item, sync=sync)
                entry.update(type="file", size=size, sha256=checksum)
                if info.st_nlink > 1:
                    links[key] = entry["path"]
        else:
            raise CaptureError(f"unsupported payload file type at {item}")

    with open_directory(path):
        visit(path)
    return entries


def describe_payloads(
    run: Path, directory: Path, inventory_dir: Path, payloads: tuple[Payload, ...]
) -> list[Artifact]:
    """Seal contributor output, including every tree entry's integrity information."""
    paths = [_relative(item.path) for item in payloads]
    if not paths or len(set(paths)) != len(paths) or any(
        set(paths).intersection(path.parents) for path in paths
    ):
        raise CaptureError("expected distinct, non-overlapping component payloads")

    def check_layout(parent: Path) -> None:
        for entry in parent.iterdir():
            relative = entry.relative_to(directory)
            if relative not in paths:
                if not any(path.is_relative_to(relative) for path in paths):
                    raise CaptureError(f"undeclared component output {relative}")
                with open_directory(entry):
                    check_layout(entry)
        fsync_directory(parent)

    result: list[Artifact] = []
    for index, (path, payload) in enumerate(zip(paths, payloads, strict=True)):
        item = directory / path
        inventory = None
        if payload.type == "tree":
            entries = _tree(item, sync=True, synthetic_dirs=set(payload.synthetic_dirs))
            if {entry["path"] for entry in entries if entry["metadata"] is None} != set(
                payload.synthetic_dirs
            ):
                raise CaptureError("synthetic payload paths must be directories")
            size = sum(entry.get("size", 0) for entry in entries)
            inventory_dir.mkdir(parents=True, exist_ok=True)
            inventory_path = inventory_dir / f"{index}.json"
            checksum = digest(write_json(inventory_path, entries))
            inventory = inventory_path.relative_to(run).as_posix()
        elif payload.type == "file":
            size, checksum = _file_hash(item, sync=True)
        else:
            raise CaptureError(f"unsupported payload type {payload.type!r}")
        result.append(
            {"path": item.relative_to(run).as_posix(), "type": payload.type, "size": size,
             "sha256": checksum, "inventory": inventory}
        )
    check_layout(directory)
    return result


def verify_artifact(run: Path, artifact: Artifact) -> None:
    """Check a pulled payload's content, paths, links, and restore metadata."""
    run = run.absolute()
    path = run / _relative(artifact["path"])
    if artifact["type"] == "file":
        size, checksum = _file_hash(path, sync=False)
        if (size, checksum) == (artifact["size"], artifact["sha256"]):
            return
    elif artifact["type"] == "tree" and artifact["inventory"] is not None:
        inventory = run / _relative(artifact["inventory"])
        with open_directory(inventory.parent, readable=False) as parent:
            fd = os.open(inventory.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with open(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise CaptureError("expected a regular tree inventory file")
                data = stream.read()
        if digest(data) == artifact["sha256"]:
            expected = json.loads(data)
            synthetic_dirs = {entry["path"] for entry in expected if entry["metadata"] is None}
            actual = _tree(path, sync=False, synthetic_dirs=synthetic_dirs)
            if (
                sum(entry.get("size", 0) for entry in actual) == artifact["size"]
                and actual == expected
            ):
                return
    raise CaptureError(f"payload verification failed for {artifact['path']}")

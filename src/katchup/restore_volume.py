"""Restore existing named volumes using the retained artifact format."""

import os
import tarfile
from dataclasses import replace
from pathlib import Path, PurePosixPath

from katchup.capture_fs import CaptureError
from katchup.capture_volume import (
    _docker,
    _docker_identity,
    _engine,
    _inspect,
    _podman_ids,
    _run,
    _validate_tar,
)
from katchup.config import Volume
from katchup.manifest import Component
from katchup.restore_tree import Destination, TreeRestore, _kind, safe_link, saved_selection
from katchup.selection import resolve_selection, source_path


def _archive_entries(archive: Path, target: Path) -> dict[Path, str]:
    entries = {target: "directory"}
    seen = set()
    links = {}
    try:
        with archive.open("rb") as stream:
            _validate_tar(stream)
            with tarfile.open(fileobj=stream, mode="r:", stream=True) as tar:
                for item in tar:
                    relative = PurePosixPath(item.name)
                    path = target / relative
                    if (relative.is_absolute() or ".." in relative.parts or path in seen
                            or (path == target and not item.isdir())):
                        raise CaptureError("invalid Podman archive entry path")
                    seen.add(path)
                    if item.isdir():
                        kind = "directory"
                    elif item.isreg() and item.issparse() is False:
                        kind = "file"
                    elif item.issym() or item.islnk():
                        kind = "symlink" if item.issym() else "hardlink"
                        links[path] = item.linkname
                    else:
                        raise CaptureError(f"unsupported Podman archive entry at {path}")
                    entries[path] = kind
    except (tarfile.TarError, ValueError, OverflowError) as exc:
        raise CaptureError("could not read Podman archive") from exc
    for path in seen:
        for parent in path.parents:
            if not parent.is_relative_to(target):
                break
            # Native tar streams may omit directory records for implicit parents.
            if entries.setdefault(parent, "directory") != "directory":
                raise CaptureError(f"Podman archive traverses a non-directory at {parent}")
    symlinks = {path: link for path, link in links.items() if entries[path] == "symlink"}
    for path, link in links.items():
        if entries[path] == "symlink":
            safe_link(path, symlinks, entries)
        else:
            relative = PurePosixPath(link)
            if relative.is_absolute() or ".." in relative.parts or entries.get(target / relative) != "file":
                raise CaptureError(f"unsafe Podman archive hard link at {path}")
    return entries


def _translate(value: int, maps: list, *, inverse: bool) -> int:
    for inside, outside, length in maps:
        start, end = (outside, inside) if inverse else (inside, outside)
        if start <= value < start + length:
            return end + value - start
    raise CaptureError(f"volume ownership ID {value} is outside its namespace mapping")


def _ownership(component: Component, engine: tuple[str, ...]):
    ownership = component["details"].get("ownership", {})
    space = ownership.get("id_space")
    if component["details"]["engine"] == "podman" and space == "host":
        origin = ownership
        destination = _podman_ids(engine)
    elif component["details"]["engine"] == "docker" and space == "docker-helper":
        # The capture helper runs with --userns=host. Restrict the direct host
        # writer to a daemon whose volume uses that same ownership space.
        security = _run((*engine, "info", "--format", "{{json .SecurityOptions}}"),
                        "Docker ownership inspection")
        if "name=rootless" in security or "name=userns" in security:
            raise CaptureError("Docker filesystem restore requires a rootful daemon without userns remapping")
        return None
    else:
        raise CaptureError("unsupported saved volume ownership space")

    def owner(uid: int, gid: int) -> tuple[int, int]:
        try:
            translated = []
            for value, key in ((uid, "uid_map"), (gid, "gid_map")):
                original_id = _translate(value, origin[key], inverse=True)
                translated.append(_translate(original_id, destination[key], inverse=False))
            return translated[0], translated[1]
        except (KeyError, TypeError, ValueError):
            raise CaptureError("invalid saved volume ownership mapping") from None

    return owner


class VolumeRestore:
    def __init__(self, run: Path, component: Component, volume: Volume, private: Path):
        if component["details"].get("engine") != volume.engine:
            raise CaptureError("saved volume engine differs from the configured restore engine")
        self.mode = volume.restore.mode
        self.native = component["format"] == "podman-volume-tar-v1"
        artifact, = component["artifacts"]
        if self.native:
            valid = volume.engine == "podman" and self.mode in {"merge", "require-empty"}
            valid = valid and artifact["type"] == "file"
        else:
            valid = component["format"] == "filesystem-tree-v1" and artifact["type"] == "tree"
            valid = valid and self.mode in {"overwrite", "mirror", "require-empty"}
        if not valid:
            raise CaptureError("saved volume format is incompatible with the restore engine or mode")
        self.volume = replace(volume, name=volume.restore.name)
        self.engine = _engine(self.volume)
        self.storage = _inspect(self.volume, self.engine)
        self.target = Path(self.storage.mountpoint)
        self.docker_identity = self._check_docker_view() if volume.engine == "docker" else None
        self.archive = run / artifact["path"]
        if self.native:
            self.backend = Destination(resolve_selection(self.target), private)
            self.entries = _archive_entries(self.archive, self.target)
            self.changes = self._inspect_native()
        else:
            saved = saved_selection(component["selection"])
            root = component["details"].get("volume_root")
            if root != saved.base.relative_to("/").as_posix() or saved.roots != (saved.base,) or saved.exclusions:
                raise CaptureError("invalid saved filesystem volume boundary")
            self.backend = TreeRestore(
                run, artifact, saved, self.target, self.mode, private,
                owner=_ownership(component, self.engine),
            )

    def _check_docker_view(self) -> tuple[str, str]:
        identity = _docker_identity(self.target)
        _run(_docker(self.volume, self.engine, "true", identity),
             "Docker mounted view identity check (local storage and helper image required)")
        if _docker_identity(self.target) != identity:
            raise CaptureError("Docker destination volume identity changed during inspection")
        return identity

    def _inspect_native(self) -> list[dict]:
        with self.backend.directory(self.target) as fd:
            if self.mode == "require-empty" and os.listdir(fd):
                raise CaptureError(f"restore volume is not empty at {self.target}")
        changes = []
        for path, kind in sorted(self.entries.items()):
            info = self.backend.inspect(path)
            if info is not None and (
                _kind(info) != ("directory" if kind == "directory" else "file") or (
                    _kind(info) == "file" and info.st_nlink > 1
                )
            ):
                raise CaptureError(f"unsafe existing destination for Podman import at {path}")
            changes.append({"path": str(path), "action": "create" if info is None else "update"})
        return changes

    def report(self) -> dict:
        changes = {"writes": self.changes, "deletions": []} if self.native else self.backend.report()
        return {
            "destination": {"engine": self.volume.engine, "name": self.volume.name, "path": str(self.target)},
            "mode": self.mode, **changes,
        }

    def apply(self, created_dirs: dict[Path, os.stat_result]) -> None:
        if _inspect(self.volume, self.engine) != self.storage:
            raise CaptureError("destination volume identity changed after planning")
        if self.docker_identity is not None and self._check_docker_view() != self.docker_identity:
            raise CaptureError("Docker destination volume identity changed after planning")
        if self.native:
            self._inspect_native()
            with self.archive.open("rb") as stream:
                _run((*self.engine, "volume", "import", "--", self.volume.name, "-"),
                     f"Podman native volume import into {self.volume.name}", archive=stream)
        else:
            if self.mode == "require-empty":
                with self.backend.destination.directory(self.target) as fd:
                    if os.listdir(fd):
                        raise CaptureError(f"restore volume is not empty at {self.target}")
            self.backend.apply(created_dirs)

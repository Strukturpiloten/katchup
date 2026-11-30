"""Plan and write trees using the saved selection and no-follow lookups."""

import json
import os
import stat
import struct
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

from katchup.capture_fs import (
    DIRECTORY,
    CaptureError,
    _copy_data,
    _copy_xattrs,
    can_preserve_owner,
    check_private_overlap,
    inode,
    mount_id,
    open_directory,
    read_mounts,
)
from katchup.manifest import Artifact
from katchup.run_verification import read_regular
from katchup.selection import PathSelection, resolve_selection, source_path

ROOT = Path("/")


def saved_selection(value: dict | None) -> PathSelection:
    try:
        if not isinstance(value, dict):
            raise ValueError
        base = source_path(value["base"])
        roots, exclusions = value["roots"], value["exclusions"]
        if not isinstance(roots, list) or not isinstance(exclusions, list):
            raise ValueError
        roots = tuple(source_path(path) for path in roots)
        exclusions = tuple(source_path(path) for path in exclusions)
        selection = resolve_selection(base, roots, exclusions) if roots else PathSelection(
            base, (), exclusions,
        )
        if set(selection.roots) != set(roots):
            raise ValueError
        return selection
    except (KeyError, TypeError, ValueError):
        raise CaptureError("invalid saved filesystem selection") from None


def safe_link(
    path: Path, links: dict[Path, str], entries: dict[Path, str], parents: set[Path] | None = None,
) -> None:
    """Resolve saved relative links against only the saved entries."""
    remaining = 40  # Linux's traversal limit for a single lookup.

    def resolve(link: Path, active: set[Path]) -> Path:
        nonlocal remaining
        if link in active:
            raise CaptureError(f"symbolic link cycle at {path}")
        if not remaining:
            raise CaptureError(f"too many symbolic links at {path}")
        remaining -= 1
        target = links[link]
        if not target or PurePosixPath(target).is_absolute():
            raise CaptureError(f"unsafe symbolic link at {link}")
        active.add(link)
        current = link.parent
        parts = PurePosixPath(target).parts
        if target.endswith("/"):
            parts = (*parts, ".")
        for part in parts:
            if entries.get(current) != "directory" and (parents is None or current not in parents):
                raise CaptureError(f"symbolic link traverses an unverified directory at {path}")
            if part == "..":
                current = current.parent
            elif part != ".":
                current /= part
            if entries.get(current) == "symlink":
                current = resolve(current, active)
        active.remove(link)
        if entries.get(current) not in {"directory", "file", "hardlink"}:
            raise CaptureError(f"symbolic link points outside the restored entries at {path}")
        return current

    resolve(path, set())


def _overlaps_exclusion(path: Path, selection: PathSelection) -> bool:
    return any(exclusion.is_relative_to(path) for exclusion in selection.exclusions)


def _kind(info: os.stat_result) -> str:
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    return "special"


@dataclass(frozen=True)
class Change:
    path: Path
    existing: os.stat_result | None

    def report(self, action: str) -> dict:
        return {"path": str(self.path), "action": action}


class Destination:
    """Pin parent directories and check mount identity during destination I/O."""

    def __init__(self, selection: PathSelection, private: Path):
        self.selection = selection
        self.mounts = read_mounts()
        self.created_dirs: dict[Path, os.stat_result] = {}
        check_private_overlap(selection, private, self.mounts, "collector storage")
        for root in selection.roots:
            if root == ROOT:
                raise CaptureError("the filesystem root cannot be a restore target")
            if any(point != root and point.is_relative_to(root) and selection.contains(point)
                   for point in self.mounts):
                raise CaptureError(f"restore target contains a mount below {root}")

    @contextmanager
    def directory(self, path: Path) -> Iterator[int]:
        with open_directory(path) as fd:
            self.check_mount(fd, path)
            created = self.created_dirs.get(path)
            if created is not None and inode(os.fstat(fd)) != inode(created):
                raise CaptureError(f"restore destination changed at {path}")
            yield fd

    def check_mount(self, fd: int, path: Path) -> None:
        expected = next(self.mounts[parent].mount_id for parent in (path, *path.parents)
                        if parent in self.mounts)
        if mount_id(fd) != expected:
            raise CaptureError(f"mount changed at restore destination {path}")

    def inspect(self, path: Path) -> os.stat_result | None:
        try:
            with self.directory(path.parent) as parent:
                return self.lookup(parent, path)
        except FileNotFoundError:
            return None

    def lookup(self, parent: int, path: Path) -> os.stat_result | None:
        try:
            fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return None
        try:
            self.check_mount(fd, path)
            info = os.fstat(fd)
            if path in self.mounts and not stat.S_ISDIR(info.st_mode):
                raise CaptureError(f"restore target has a file mount at {path}")
            # A selected root or an ancestor leading to one can be its own
            # subvolume. Descendants inside a selected tree stay on that root's device.
            if (path not in self.mounts and stat.S_ISDIR(info.st_mode)
                    and info.st_dev != os.fstat(parent).st_dev
                    and not any(root.is_relative_to(path) for root in self.selection.roots)):
                raise CaptureError(f"restore target crosses a filesystem boundary at {path}")
            return info
        finally:
            os.close(fd)

    def recheck(self, parent: int, change: Change) -> None:
        current = self.lookup(parent, change.path)
        expected = change.existing
        if (current is None) != (expected is None) or (
            current is not None and expected is not None and inode(current) != inode(expected)
        ):
            raise CaptureError(f"restore destination changed at {change.path}")


@dataclass(frozen=True)
class Entry:
    source: Path
    type: str
    owner: tuple[int, int] | None
    target: Path | str | None


class TreeRestore:
    def __init__(
        self, run: Path, artifact: Artifact, saved: PathSelection, target: Path, mode: str,
        private: Path, *, owner: Callable[[int, int], tuple[int, int]] | None = None,
    ):
        def mapped(path: PurePosixPath) -> Path:
            return Path(path) if target == saved.base else target / path.relative_to(saved.base)

        if target != saved.base and saved.outside(saved.base):
            raise CaptureError("cannot remap saved roots outside the saved base")
        selection = PathSelection(
            target, tuple(map(mapped, saved.roots)),
            tuple(mapped(path) for path in saved.exclusions
                  if any(path.is_relative_to(root) for root in saved.roots)),
        )
        self.destination = Destination(selection, private)
        self.owner = owner
        self.entries: dict[Path, Entry] = {}
        tree = run / artifact["path"]
        inventory = json.loads(read_regular(run / artifact["inventory"]))
        captured = {Path("/") / row["path"]: row for row in inventory}
        if any(root not in captured for root in saved.roots):
            raise CaptureError("saved tree is missing a selected root")
        for original, row in captured.items():
            meta = row["metadata"]
            if not saved.contains(original):
                if meta is not None or row["type"] != "directory":
                    raise CaptureError("saved tree contains an entry outside its selection")
                continue
            if meta is None:
                raise CaptureError("saved tree is missing selected entry metadata")
            path = mapped(original)
            uid, gid = meta["uid"], meta["gid"]
            preserve = owner(uid, gid) if owner is not None else (uid, gid)
            kind = row["type"]
            link = row.get("target")
            if kind == "hardlink":
                linked = ROOT / link
                if not saved.contains(linked) or captured[linked]["type"] != "file":
                    raise CaptureError(f"hard link points outside the restored entries at {path}")
                link = mapped(linked)
            if kind == "directory" and _overlaps_exclusion(path, selection):
                preserve = None
            if preserve is not None and not can_preserve_owner(*preserve):
                raise CaptureError(f"restore account cannot set UID/GID {preserve[0]}:{preserve[1]} at {path}")
            self.entries[path] = Entry(tree / row["path"], kind, preserve, link)

        types = {path: entry.type for path, entry in self.entries.items()}
        links = {path: entry.target for path, entry in self.entries.items() if entry.type == "symlink"}
        if links:
            common = Path(os.path.commonpath(selection.roots))
            parents = {parent for path in types for parent in path.parents
                       if parent not in types and parent.is_relative_to(common)}
            for path in links:
                safe_link(path, links, types, parents)
        self.changes: dict[Path, Change] = {}
        for path, entry in self.entries.items():
            info = self.destination.inspect(path)
            if info is not None and (
                (_kind(info) == "directory") != (entry.type == "directory")
                or _kind(info) == "special"
            ):
                raise CaptureError(f"conflicting destination type at {path}")
            self.changes[path] = Change(path, info)
            for parent in path.parents:
                if parent in self.changes or parent in self.entries:
                    break
                if self.destination.inspect(parent) is not None:
                    break
                self.changes[parent] = Change(parent, None)
        self.deletions: list[Change] = []
        if mode == "mirror":
            for root in selection.roots:
                self._scan(root)
        if mode == "require-empty":
            with self.destination.directory(target) as fd:
                if os.listdir(fd):
                    raise CaptureError(f"restore volume is not empty at {target}")

    def _scan(self, path: Path) -> None:
        if not self.destination.selection.contains(path):
            return
        info = self.destination.inspect(path)
        if info is None:
            return
        if _kind(info) == "directory":
            with self.destination.directory(path) as fd:
                names = sorted(os.listdir(fd))
            for name in names:
                self._scan(path / name)
        if path not in self.entries and not _overlaps_exclusion(path, self.destination.selection):
            self.deletions.append(Change(path, info))

    def report(self) -> dict:
        return {
            "roots": list(map(str, self.destination.selection.roots)),
            "exclusions": list(map(str, self.destination.selection.exclusions)),
            "writes": [
                change.report("create" if change.existing is None else "update")
                for path, change in sorted(self.changes.items())
                if change.existing is None or self.entries[path].owner is not None
            ],
            "deletions": [change.report("delete") for change in self.deletions],
        }

    def apply(self, created_dirs: dict[Path, os.stat_result]) -> None:
        self.destination.created_dirs = created_dirs
        dirs = sorted(
            (path for path in self.changes if path not in self.entries
             or self.entries[path].type == "directory"), key=lambda path: (len(path.parts), path),
        )
        for path in dirs:
            change = self.changes[path]
            with self.destination.directory(path.parent) as parent:
                existing = change.existing if change.existing is not None else created_dirs.get(path)
                self.destination.recheck(parent, Change(path, existing))
                if existing is None:
                    entry = self.entries.get(path)
                    mode = 0o700 if entry is not None and entry.owner is not None else 0o755
                    os.mkdir(path.name, mode, dir_fd=parent)
                    created = self.destination.lookup(parent, path)
                    if created is None or _kind(created) != "directory":
                        raise CaptureError(f"restore destination changed at {path}")
                    created_dirs[path] = created
        for path, entry in self.entries.items():
            if entry.type in {"file", "symlink"}:
                self._write(path, entry)
        for path, entry in self.entries.items():
            if entry.type == "hardlink":
                self._write(path, entry)
        for change in self.deletions:
            path = change.path
            with self.destination.directory(path.parent) as parent:
                self.destination.recheck(parent, change)
                if _kind(change.existing) == "directory":
                    os.rmdir(path.name, dir_fd=parent)
                else:
                    os.unlink(path.name, dir_fd=parent)
        for path in reversed(dirs):
            entry = self.entries.get(path)
            if entry is not None and entry.owner is not None:
                with self.destination.directory(path) as fd:
                    _metadata(entry.source, fd, entry.owner, self.owner)

    def _write(self, path: Path, entry: Entry) -> None:
        with self.destination.directory(path.parent) as parent:
            self.destination.recheck(parent, self.changes[path])
            name = f".katchup-restore-{uuid4().hex}"
            try:
                if entry.type == "symlink":
                    os.symlink(entry.target, name, dir_fd=parent)
                    temp = Path(f"/proc/self/fd/{parent}") / name
                    _metadata(entry.source, temp, entry.owner, self.owner)
                elif entry.type == "hardlink":
                    with self.destination.directory(entry.target.parent) as linked:
                        info = self.destination.lookup(linked, entry.target)
                        if info is None or _kind(info) != "file":
                            raise CaptureError(f"hard link target changed at {entry.target}")
                        os.link(entry.target.name, name, src_dir_fd=linked, dst_dir_fd=parent,
                                follow_symlinks=False)
                else:
                    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
                    with os.fdopen(os.open(name, flags, 0o600, dir_fd=parent), "wb") as dest:
                        with entry.source.open("rb") as source:
                            _copy_data(source.fileno(), dest.fileno())
                        _metadata(entry.source, dest.fileno(), entry.owner, self.owner)
                self.destination.recheck(parent, self.changes[path])
                os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    os.unlink(name, dir_fd=parent)
                except FileNotFoundError:
                    pass


def _copy_mapped_xattrs(
    source: int, target: int, owner: Callable[[int, int], tuple[int, int]] | None,
) -> None:
    if owner is None:
        _copy_xattrs(source, target)
        return
    names = set(os.listxattr(source))
    existing = set(os.listxattr(target))
    for name in existing - names:
        os.removexattr(target, name)
    for name in sorted(names):
        value = os.getxattr(source, name)
        if name in ("system.posix_acl_access", "system.posix_acl_default"):
            header, data = value[:4], value[4:]
            entries = []
            uid, gid = os.fstat(source).st_uid, os.fstat(source).st_gid
            for tag, permissions, identity in struct.iter_unpack("<HHI", data):
                if tag == 2:  # ACL_USER
                    identity, _ = owner(identity, gid)
                if tag == 8:  # ACL_GROUP
                    _, identity = owner(uid, identity)
                entries.append(struct.pack("<HHI", tag, permissions, identity))
            value = header + b"".join(entries)
        if name == "security.capability" and len(value) == 24:
            root_id, = struct.unpack_from("<I", value, 20)
            root_id, _ = owner(root_id, os.fstat(source).st_gid)
            value = value[:20] + struct.pack("<I", root_id)
        if name not in existing or os.getxattr(target, name) != value:
            os.setxattr(target, name, value)


def _metadata(
    source: Path, target: int | Path, owner: tuple[int, int],
    map_owner: Callable[[int, int], tuple[int, int]] | None,
) -> None:
    info = source.lstat()
    if isinstance(target, int):
        existing = os.fstat(target)
        if (existing.st_uid, existing.st_gid) != owner:
            os.fchown(target, *owner)
        os.fchmod(target, stat.S_IMODE(info.st_mode))
        flags = DIRECTORY if stat.S_ISDIR(info.st_mode) else os.O_RDONLY | os.O_NOFOLLOW
        fd = os.open(source, flags)
        try:
            _copy_mapped_xattrs(fd, target, map_owner)
        finally:
            os.close(fd)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.fsync(target)
    else:
        existing = target.lstat()
        if (existing.st_uid, existing.st_gid) != owner:
            os.chown(target, *owner, follow_symlinks=False)
        _copy_xattrs(source, target)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)

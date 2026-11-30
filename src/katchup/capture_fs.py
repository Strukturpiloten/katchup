"""Copy selected filesystem entries without following source symlinks."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import shutil
import stat
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

from katchup.selection import PathSelection


class CaptureError(RuntimeError):
    """A capture or spool diagnostic suitable for an operator."""


DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FICLONE = 0x40049409  # Linux ioctl taking a source file descriptor.
# BTRFS_IOC_FS_INFO returns a 1024-byte struct with the filesystem UUID at offset 16.
_BTRFS_FS_INFO = 0x8400941F


@contextmanager
def open_directory(path: PurePosixPath, *, relative_to: int | None = None) -> Iterator[int]:
    """Pin every path component and refuse symlink parents."""
    if path.is_absolute() == (relative_to is not None) or ".." in path.parts:
        raise ValueError("invalid directory path for a no-follow lookup")
    fd = os.dup(relative_to) if relative_to is not None else os.open("/", DIRECTORY)
    try:
        for part in path.parts if relative_to is not None else path.parts[1:]:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def inode(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class Mount:
    device: str
    root: PurePosixPath
    kind: str
    mount_id: int


@dataclass(frozen=True)
class CopyBoundary:
    mountpoint: PurePosixPath
    mount_id: int
    device: int | None = None
    from_snapshot: bool = False


def read_mounts() -> dict[PurePosixPath, Mount]:
    """Include bind mounts, even when they have the same st_dev as their parent."""
    def path(value: str) -> PurePosixPath:
        return PurePosixPath(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value))

    mounts = {}
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            head, tail = line.split(" - ", 1)
            fields = head.split()
            mounts[path(fields[4])] = Mount(fields[2], path(fields[3]), tail.split()[0], int(fields[0]))
    return mounts


def mounted_at(path: PurePosixPath, mounts: dict[PurePosixPath, Mount]) -> PurePosixPath:
    return next(parent for parent in (path, *path.parents) if parent in mounts)


def mount_id(fd: int) -> int:
    with open(f"/proc/self/fdinfo/{fd}", encoding="utf-8") as stream:
        return next(int(line.split()[1]) for line in stream if line.startswith("mnt_id:"))


def btrfs_filesystem_id(fd: int) -> str | None:
    try:
        info = fcntl.ioctl(fd, _BTRFS_FS_INFO, bytes(1024))
    except OSError as exc:
        if exc.errno in (errno.ENOTTY, errno.EOPNOTSUPP):
            return None
        raise
    return info[16:32].hex()


def _btrfs_id_at_mountpoint(point: PurePosixPath) -> str | None:
    if point == PurePosixPath("/"):
        with open_directory(point) as fd:
            return btrfs_filesystem_id(fd)
    with open_directory(point.parent) as parent:
        fd = os.open(point.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            return btrfs_filesystem_id(fd)
        finally:
            os.close(fd)


def check_private_overlap(
    selection: PathSelection, private: PurePosixPath, mounts: dict[PurePosixPath, Mount], label: str
) -> None:
    # Express the private directory at each visible alias in the mounted filesystem.
    private_mount = mounted_at(private, mounts)
    mount = mounts[private_mount]
    internal = mount.root / private.relative_to(private_mount)
    for point, alias in mounts.items():
        if internal.is_relative_to(alias.root):
            path = point / internal.relative_to(alias.root)
        elif alias.root.is_relative_to(internal):
            path = point
        else:
            continue
        if not (selection.contains(path) or any(root.is_relative_to(path) for root in selection.roots)):
            continue
        same_fs = alias.device == mount.device
        if not same_fs and alias.kind == mount.kind == "btrfs":
            # A bind mount of a nested Btrfs subvolume can report a different device number.
            fsid = _btrfs_id_at_mountpoint(private_mount)
            same_fs = fsid is not None and fsid == _btrfs_id_at_mountpoint(point)
        if same_fs:
            raise CaptureError(f"selected paths overlap the private {label} at {path}")


def check_private_paths(
    selection: PathSelection, mounts: dict[PurePosixPath, Mount],
    spool: PurePosixPath, scratch_roots: Iterable[PurePosixPath],
) -> None:
    check_private_overlap(selection, spool, mounts, "spool")
    for scratch in scratch_roots:
        check_private_overlap(selection, scratch, mounts, "snapshot scratch")


def _metadata(src: int, dst: int, info: os.stat_result) -> None:
    created = os.fstat(dst)
    if (created.st_uid, created.st_gid) != (info.st_uid, info.st_gid):
        os.fchown(dst, info.st_uid, info.st_gid)
    os.fchmod(dst, stat.S_IMODE(info.st_mode))
    _copy_xattrs(src, dst)
    os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(dst)


def _copy_xattrs(src: int | Path, dst: int | Path) -> None:
    options = {} if isinstance(src, int) else {"follow_symlinks": False}
    names = set(os.listxattr(src, **options))
    existing = set(os.listxattr(dst, **options))
    for name in existing - names:
        os.removexattr(dst, name, **options)
    for name in sorted(names):
        value = os.getxattr(src, name, **options)
        if name not in existing or os.getxattr(dst, name, **options) != value:
            os.setxattr(dst, name, value, **options)


def _copy_data(src: int, dst: int) -> None:
    try:
        fcntl.ioctl(dst, FICLONE, src)
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTTY, errno.EINVAL):
            raise
        with open(src, "rb", closefd=False) as reader, open(dst, "wb", closefd=False) as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)


def can_preserve_owner(uid: int, gid: int) -> bool:
    return os.geteuid() == 0 or (
        uid == os.geteuid() and gid in {os.getegid(), *os.getgroups()}
    )


class TreeCopy:
    def __init__(
        self, selection: PathSelection, mounts: dict[PurePosixPath, Mount],
        *, check_owners: bool = False,
    ):
        self.selection = selection
        self.mounts = mounts
        self.check_owners = check_owners
        self.hardlinks: dict[tuple[int, int, int], Path] = {}

    def visit(
        self,
        path: PurePosixPath,
        parent: int,
        name: str,
        target: Path | None,
        boundary: CopyBoundary,
    ) -> None:
        if not self.selection.contains(path):
            return
        if mounted_at(path, self.mounts) != boundary.mountpoint:
            raise CaptureError(f"{path} crosses a mount boundary without a capture method")
        # O_PATH opens links themselves and can inspect any inode without opening a device.
        handle = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(handle)
            if mount_id(handle) != boundary.mount_id:
                raise CaptureError(f"{path} crosses a mount boundary without a capture method")
            if boundary.device is not None and (
                info.st_dev != boundary.device
                or (boundary.from_snapshot and stat.S_ISDIR(info.st_mode) and info.st_ino == 2)
            ):
                raise CaptureError(f"{path} crosses a Btrfs subvolume boundary without a capture method")
            if self.check_owners and not can_preserve_owner(info.st_uid, info.st_gid):
                raise CaptureError(f"capture account cannot preserve UID/GID {info.st_uid}:{info.st_gid} at {path}")
            if stat.S_ISLNK(info.st_mode):
                if target is not None:
                    self._symlink(parent, name, handle, info, target)
                return
            self._visit_entry(path, handle, info, target, boundary)
        finally:
            os.close(handle)

    def _visit_entry(
        self,
        path: PurePosixPath,
        handle: int,
        info: os.stat_result,
        target: Path | None,
        boundary: CopyBoundary,
    ) -> None:
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise CaptureError(f"{path} has an unsupported file type")
        fd = os.open(f"/proc/self/fd/{handle}", os.O_RDONLY)
        try:
            if stat.S_ISDIR(info.st_mode):
                if target is not None:
                    target.mkdir(exist_ok=True)
                with os.scandir(fd) as entries:
                    for entry in entries:
                        self.visit(
                            path / entry.name,
                            fd,
                            entry.name,
                            target / entry.name if target is not None else None,
                            boundary,
                        )
                if target is not None:
                    with open_directory(target) as dst:
                        _metadata(fd, dst, info)
            elif target is not None:
                self._file(fd, info, target)
        finally:
            os.close(fd)

    def _symlink(
        self, parent: int, name: str, handle: int, info: os.stat_result, target: Path
    ) -> None:
        target.symlink_to(os.readlink("", dir_fd=handle))
        created = target.lstat()
        if (info.st_uid, info.st_gid) != (created.st_uid, created.st_gid):
            os.chown(target, info.st_uid, info.st_gid, follow_symlinks=False)
        _copy_xattrs(Path(f"/proc/self/fd/{parent}") / name, target)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (inode(info), info.st_ctime_ns) != (inode(current), current.st_ctime_ns):
            raise CaptureError(f"source symlink changed during capture at {target}")
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)

    def _file(self, fd: int, info: os.stat_result, target: Path) -> None:
        key = (*inode(info), info.st_ctime_ns)
        if info.st_nlink > 1 and key in self.hardlinks:
            os.link(self.hardlinks[key], target)
            return
        with target.open("xb") as stream:
            _copy_data(fd, stream.fileno())
            _metadata(fd, stream.fileno(), info)
        if info.st_nlink > 1:
            self.hardlinks[key] = target

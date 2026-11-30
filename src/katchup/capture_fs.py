"""Copy selected filesystem entries without following source symlinks."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import shutil
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

from katchup.selection import PathSelection


class CaptureError(RuntimeError):
    """A capture or spool diagnostic suitable for an operator."""


DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FICLONE = 0x40049409  # Linux ioctl taking a source file descriptor.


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


def check_spool_overlap(
    selection: PathSelection, spool: PurePosixPath, mounts: dict[PurePosixPath, Mount]
) -> None:
    # Express the spool at each visible alias within the same mounted filesystem.
    spool_mount = mounted_at(spool, mounts)
    mount = mounts[spool_mount]
    internal = mount.root / spool.relative_to(spool_mount)
    for point, alias in mounts.items():
        if alias.device != mount.device:
            continue
        if internal.is_relative_to(alias.root):
            path = point / internal.relative_to(alias.root)
            if selection.contains(path) or any(root.is_relative_to(path) for root in selection.roots):
                raise CaptureError(f"selected paths overlap the private spool at {path}")
        elif alias.root.is_relative_to(internal) and (
            selection.contains(point) or any(root.is_relative_to(point) for root in selection.roots)
        ):
            raise CaptureError(f"selected paths overlap a mount of the private spool at {point}")


def _metadata(src: int, dst: int, info: os.stat_result) -> None:
    created = os.fstat(dst)
    if (created.st_uid, created.st_gid) != (info.st_uid, info.st_gid):
        os.fchown(dst, info.st_uid, info.st_gid)
    os.fchmod(dst, stat.S_IMODE(info.st_mode))
    for name in os.listxattr(src):
        os.setxattr(dst, name, os.getxattr(src, name))
    os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(dst)


def _copy_data(src: int, dst: int) -> None:
    try:
        fcntl.ioctl(dst, FICLONE, src)
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTTY, errno.EINVAL):
            raise
        with open(src, "rb", closefd=False) as reader, open(dst, "wb", closefd=False) as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)


class TreeCopy:
    def __init__(self, selection: PathSelection, mounts: dict[PurePosixPath, Mount]):
        self.selection = selection
        self.mounts = mounts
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
        if stat.S_ISLNK(info.st_mode):
            if target is not None:
                target.symlink_to(os.readlink("", dir_fd=handle))
                if (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid()):
                    os.chown(target, info.st_uid, info.st_gid, follow_symlinks=False)
                os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)
            return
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

"""Create and recover private Btrfs capture snapshots."""

import errno
import fcntl
import json
import os
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from katchup.capture_fs import CaptureError, mount_id, open_directory, read_mounts
from katchup.manifest import fsync_directory, write_json
from katchup.spool import private_directory

# BTRFS_IOC_FS_INFO returns a 1024-byte struct with the filesystem UUID at offset 16.
_FS_INFO = 0x8400941F
_JOURNAL = ".snapshot-journal"
_INLINE = ".snapshots"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def btrfs(*args: str | Path, pass_fds: tuple[int, ...]) -> str:
    try:
        result = subprocess.run(
            ("btrfs", *args), check=True, capture_output=True, text=True,
            pass_fds=pass_fds, env={**os.environ, "LC_ALL": "C"},
        )
    except FileNotFoundError:
        raise CaptureError("btrfs executable is required for snapshot capture") from None
    except subprocess.CalledProcessError as exc:
        error = exc.stderr.strip() or f"exit status {exc.returncode}"
        raise CaptureError(f"btrfs {' '.join(map(str, args))} failed: {error}") from None
    return result.stdout.strip()


def _fsid(fd: int) -> str | None:
    try:
        info = fcntl.ioctl(fd, _FS_INFO, bytes(1024))
    except OSError as exc:
        if exc.errno in (errno.ENOTTY, errno.EOPNOTSUPP):
            return None
        raise
    return info[16:32].hex()


def _scratch_name(run: Path, slot: str) -> str:
    return f".katchup-{run.name}-{slot}"


def _create_snapshot(boundary_fd: int, destination: Path, lock_fd: int) -> tuple[Path, str, str]:
    with open_directory(destination.parent) as parent:
        started_at = utc_now()
        btrfs(
            "subvolume", "snapshot", "-r", f"/proc/self/fd/{boundary_fd}",
            f"/proc/self/fd/{parent}/{destination.name}",
            pass_fds=(lock_fd, boundary_fd, parent),
        )
        finished_at = utc_now()
    return destination, started_at, finished_at


def take_snapshot(
    run: Path, index: int, boundary_fd: int, scratch: Path | None, lock_fd: int
) -> tuple[Path, str, str]:
    fsid = _fsid(boundary_fd)
    if fsid is None:
        raise CaptureError("could not identify the configured Btrfs filesystem")
    slot = str(index)
    if scratch is None:
        with open_directory(run) as fd:
            if _fsid(fd) != fsid:
                raise CaptureError(
                    "spool is on a different filesystem from the Btrfs source. "
                    "Configure capture.scratch on the source filesystem"
                )
        snapshots = run / _INLINE
        private_directory(snapshots, create=True)
        return _create_snapshot(boundary_fd, snapshots / slot, lock_fd)

    private_directory(scratch, create=False)
    with open_directory(scratch) as fd:
        if _fsid(fd) != fsid:
            raise CaptureError(f"snapshot scratch {scratch} is on a different filesystem from the source")
        journal = run / _JOURNAL
        private_directory(journal, create=True)
        intent = journal / f"{slot}.tmp"
        write_json(intent, {"root": str(scratch), "fsid": fsid, "inode": os.fstat(fd).st_ino})
        intent.rename(journal / f"{slot}.json")
        fsync_directory(journal)
        name = _scratch_name(run, slot)
        os.mkdir(name, 0o700, dir_fd=fd)
        os.fsync(fd)
    return _create_snapshot(boundary_fd, scratch / name / "snapshot", lock_fd)


def _delete_snapshots(path: Path, lock_fd: int, *, external: bool) -> None:
    private_directory(path, create=False)
    with open_directory(path) as fd:
        for mount in read_mounts():
            if mount.is_relative_to(path):
                raise CaptureError(f"refusing to remove mounted snapshot scratch at {mount}")
        for name in sorted(os.listdir(fd)):
            if (name != "snapshot" if external else not name.isdecimal()):
                raise CaptureError(f"unexpected snapshot scratch entry at {path / name}")
            with open_directory(Path(name), relative_to=fd) as subvolume:
                info = os.fstat(subvolume)
                if info.st_ino != 256 or mount_id(subvolume) != mount_id(fd):
                    raise CaptureError(f"unexpected snapshot scratch entry at {path / name}")
            item = f"/proc/self/fd/{fd}/{name}"
            if btrfs("property", "get", "-ts", item, "ro", pass_fds=(lock_fd, fd)) != "ro=true":
                raise CaptureError(f"snapshot scratch entry is writable at {path / name}")
            btrfs("subvolume", "delete", "--commit-after", item, pass_fds=(lock_fd, fd))


def remove_snapshots(run: Path, lock_fd: int) -> None:
    inline = run / _INLINE
    if inline.exists():
        _delete_snapshots(inline, lock_fd, external=False)
        inline.rmdir()

    journal = run / _JOURNAL
    if not journal.exists():
        return
    private_directory(journal, create=False)
    for intent in sorted(journal.iterdir()):
        if not intent.stem.isdecimal() or not stat.S_ISREG(intent.lstat().st_mode):
            raise CaptureError(f"unexpected snapshot journal entry at {intent}")
        if intent.suffix == ".json":
            record = json.loads(intent.read_text())
            root = Path(record["root"])
            private_directory(root, create=False)
            with open_directory(root) as fd:
                if _fsid(fd) != record["fsid"] or os.fstat(fd).st_ino != record["inode"]:
                    raise CaptureError(f"snapshot scratch identity changed at {root}")
                name = _scratch_name(run, intent.stem)
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    _delete_snapshots(root / name, lock_fd, external=True)
                    os.rmdir(name, dir_fd=fd)
                os.fsync(fd)
        elif intent.suffix != ".tmp":
            raise CaptureError(f"unexpected snapshot journal entry at {intent}")
        intent.unlink()
        fsync_directory(journal)
    journal.rmdir()

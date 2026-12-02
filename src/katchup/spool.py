"""Private source-side run state and the ready-run handoff."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator, Literal
from uuid import uuid4

from katchup.capture_fs import CaptureError, open_directory, read_mounts
from katchup.config import Config
from katchup.manifest import Manifest, digest, fsync_directory, write_json

_RUN_ID = re.compile(r"[0-9a-f]{32}")


def private_directory(path: Path, *, create: bool) -> None:
    with open_directory(path.parent, readable=False) as parent:
        if create:
            try:
                os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                # Creating an entry requires a parent descriptor that can be synced.
                with open_directory(Path("."), relative_to=parent) as fd:
                    try:
                        os.mkdir(path.name, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    else:
                        os.chmod(path.name, 0o700, dir_fd=fd, follow_symlinks=False)
                        os.fsync(fd)
        with open_directory(Path(path.name), relative_to=parent, readable=False) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise CaptureError(f"expected a directory owned by the capture account with mode 0700 at {path}")


class DirectoryBusy(CaptureError):
    """An exclusive directory lock is already held."""


@contextmanager
def directory_lock(path: Path, *, blocking: bool = False) -> Iterator[int]:
    with open_directory(path) as fd:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError:
            raise DirectoryBusy(f"another capture is already running for {path.parent.name}/{path.name}") from None
        yield fd


def remove_tree(path: Path) -> None:
    """Remove owned scratch trees, including captured read-only directories."""
    for mount in read_mounts():
        if mount.is_relative_to(path):
            raise CaptureError(f"refusing to remove a mounted path at {mount}")
    with open_directory(path.parent, readable=False) as parent:
        _allow_cleanup(parent, path.name)
    shutil.rmtree(path)


def _allow_cleanup(parent: int, name: str) -> None:
    os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
    with open_directory(PurePosixPath(name), relative_to=parent) as fd:
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    _allow_cleanup(fd, entry.name)


@dataclass(frozen=True)
class ReadyRun:
    path: Path
    manifest: Manifest
    manifest_sha256: str


@dataclass(frozen=True)
class RequestStatus:
    selector: str
    request_id: str
    status: Literal["unknown", "busy", "interrupted", "backlog_full", "ready", "acknowledged"]
    run_id: str | None = None
    manifest_sha256: str | None = None


def validate_request_id(request_id: str) -> None:
    if not _RUN_ID.fullmatch(request_id):
        raise CaptureError("request ID must be 32 lowercase hexadecimal characters")


class SourceSpool:
    def __init__(self, config: Config, selector: str):
        host, _ = config.source(selector)
        self.selector = selector
        self.root = Path(host.spool)
        self.host = self.root / selector.split("/")[0]
        self.path = self.root / selector
        self.partial = self.path / "partial"
        self.ready = self.path / "ready"
        self.acknowledged = self.path / "acknowledged"
        self.requests = self.path / "requests"

    def prepare(self) -> None:
        for directory in (self.root, self.host, self.path, self.partial, self.ready, self.acknowledged):
            private_directory(directory, create=True)

    def _exists(self) -> bool:
        for directory in (self.root, self.host, self.path, self.partial, self.ready, self.acknowledged):
            try:
                private_directory(directory, create=False)
            except FileNotFoundError:
                return False
        return True

    def list_ready(self) -> tuple[ReadyRun, ...]:
        """List published manifests and the directory rsync may read for each run."""
        if not self._exists():
            return ()
        with directory_lock(self.ready, blocking=True):
            return tuple(self._read(path) for path in sorted(self.ready.iterdir()))

    def count_partial(self) -> int:
        return len(tuple(self.partial.iterdir())) if self._exists() else 0

    def request_status(self, request_id: str) -> RequestStatus:
        """Observe a request without starting capture or removing abandoned work."""
        validate_request_id(request_id)
        if not self._exists():
            return RequestStatus(self.selector, request_id, "unknown")
        try:
            with directory_lock(self.path):
                return self.observe_request(request_id, busy=False)
        except DirectoryBusy:
            return self.observe_request(request_id, busy=True)

    def observe_request(self, request_id: str, *, busy: bool) -> RequestStatus:
        """Read the result, with the caller supplying the state of the source lock."""
        with directory_lock(self.ready, blocking=True):
            run_id = self._request_run_id(request_id)
            if run_id is not None:
                # Ack moves the same v1 manifest from ready to acknowledged.
                for directory, status in (
                    (self.acknowledged, "acknowledged"), (self.ready, "ready"),
                ):
                    path = directory / run_id
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        continue
                    run = self._read(path)
                    # The previous process may have died just after either rename.
                    self._sync_handoff()
                    return RequestStatus(self.selector, request_id, status, run_id, run.manifest_sha256)
        if busy:
            return RequestStatus(self.selector, request_id, "busy")
        status = "interrupted" if run_id is not None else "unknown"
        return RequestStatus(self.selector, request_id, status)

    def reserve_request(self, request_id: str) -> str:
        """Record one run ID before starting any work, under the source lock."""
        private_directory(self.requests, create=True)
        run_id = self._request_run_id(request_id)
        if run_id is None:
            run_id = uuid4().hex
            staging = self.requests / ".new"
            staging.unlink(missing_ok=True)
            write_json(staging, run_id)
            staging.rename(self.requests / request_id)
        # Also sync an entry left by a process that died after the rename.
        for directory in (self.requests, self.path, self.host, self.root, self.root.parent):
            fsync_directory(directory)
        return run_id

    def _request_run_id(self, request_id: str) -> str | None:
        validate_request_id(request_id)
        path = self.requests / request_id
        try:
            private_directory(self.requests, create=False)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with open(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
                raise CaptureError(f"invalid capture request record at {path}")
            try:
                run_id = json.loads(stream.read(128))
            except ValueError:
                run_id = None
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise CaptureError(f"invalid capture request record at {path}")
        return run_id

    def _sync_handoff(self) -> None:
        for directory in (self.acknowledged, self.ready, self.partial):
            fsync_directory(directory)

    def _read(self, path: Path) -> ReadyRun:
        private_directory(path, create=False)
        manifest_path = path / "manifest.json"
        fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CaptureError(f"invalid manifest at {manifest_path}")
            data = stream.read()
        try:
            manifest = json.loads(data)
        except ValueError:
            raise CaptureError(f"invalid JSON manifest at {manifest_path}") from None
        if (
            not isinstance(manifest, dict)
            or manifest.get("version") != 1
            or manifest.get("selector") != self.selector
            or manifest.get("run_id") != path.name
            or not _RUN_ID.fullmatch(path.name)
            or not isinstance(manifest.get("components"), list)
            or not isinstance(manifest.get("finished_at"), str)
        ):
            raise CaptureError(f"invalid manifest identity at {manifest_path}")
        return ReadyRun(path, manifest, digest(data))

    def acknowledge(self, run_id: str, manifest_sha256: str) -> None:
        """Release one run after durable local publication. Safe to retry."""
        if not _RUN_ID.fullmatch(run_id) or not self._exists():
            raise CaptureError(f"unknown run {run_id!r} for {self.selector}")
        with directory_lock(self.ready, blocking=True):
            ready = self.ready / run_id
            receipt = self.acknowledged / run_id
            try:
                result = self._read(receipt if receipt.exists() else ready)
            except FileNotFoundError:
                raise CaptureError(f"unknown run {run_id!r} for {self.selector}") from None
            if result.manifest_sha256 != manifest_sha256:
                raise CaptureError(f"manifest digest mismatch for {self.selector} run {run_id}")
            if result.path == ready:
                ready.rename(receipt)
            self._sync_handoff()
            for child in receipt.iterdir():
                if child.name != "manifest.json":
                    if stat.S_ISDIR(child.lstat().st_mode):
                        remove_tree(child)
                    else:
                        child.unlink()
            fsync_directory(receipt)

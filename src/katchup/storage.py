"""Local Btrfs history, shared by collection, browsing, and restore."""

import json
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

from katchup.capture_fs import CaptureError, btrfs_filesystem_id, mount_id, open_directory
from katchup.config import Retention
from katchup.manifest import Manifest, fsync_directory, write_json
from katchup.run_verification import IDENTIFIER, RUN_ID, SHA256, read_manifest, read_regular, verify_run
from katchup.snapshot import btrfs
from katchup.spool import DirectoryBusy, directory_lock, private_directory


@dataclass(frozen=True)
class RetainedRun:
    path: Path
    manifest: Manifest
    manifest_sha256: str
    captured_at: datetime

    @property
    def run_id(self) -> str:
        return self.manifest["run_id"]

    @property
    def selector(self) -> str:
        return self.manifest["selector"]


def _selector_parts(selector: str) -> tuple[str, str]:
    host, _, source = selector.partition("/")
    if not IDENTIFIER.fullmatch(host) or not IDENTIFIER.fullmatch(source):
        raise CaptureError("expected a selector of the form HOST/SOURCE")
    return host, source


def _run_id(run_id: str) -> str:
    if not RUN_ID.fullmatch(run_id):
        raise CaptureError("expected a 32-character lowercase hexadecimal run ID")
    return run_id


class BtrfsStorage:
    """Discover history from disk, independently of the configured sources."""

    def __init__(self, root: Path):
        self.root = root.absolute()
        self.history = self.root / "history"

    def _filesystem(self) -> tuple[str, int]:
        with open_directory(self.root) as fd:
            fsid = btrfs_filesystem_id(fd)
            mount = mount_id(fd)
        if fsid is None:
            raise CaptureError(f"collector storage must be on Btrfs at {self.root}")
        return fsid, mount

    @contextmanager
    def backup_lock(self) -> Iterator[tuple[Path, int]]:
        """Lock the backup sequence shared by all selectors in this storage."""
        private_directory(self.root, create=True)
        filesystem = self._filesystem()
        state = self.root / ".backup"
        private_directory(state, create=True)
        with ExitStack() as stack:
            try:
                fd = stack.enter_context(directory_lock(state))
            except DirectoryBusy:
                raise CaptureError(f"another backup is already running for {self.root}") from None
            if (btrfs_filesystem_id(fd), mount_id(fd)) != filesystem:
                raise CaptureError(f"unexpected mount in collector backup state at {state}")
            yield state, fd

    @contextmanager
    def source(
        self, selector: str, *, create: bool = False, blocking: bool = True,
    ) -> Iterator["SourceHistory"]:
        """Hold the source lock for a sequence of reads and mutations."""
        host, name = _selector_parts(selector)
        path = self.history / host / name
        private_directory(self.root, create=create)
        filesystem = self._filesystem()
        for directory in (self.history, path.parent, path):
            private_directory(directory, create=create)
        with directory_lock(path, blocking=blocking) as lock_fd:
            history = SourceHistory(path, selector, lock_fd)
            for directory in (path, history.partial, history.published, history.receipts):
                private_directory(directory, create=create)
                with open_directory(directory) as fd:
                    if (btrfs_filesystem_id(fd), mount_id(fd)) != filesystem:
                        raise CaptureError(f"unexpected mount in collector history at {directory}")
            yield history

    def list_sources(self) -> tuple[str, ...]:
        """Discover source histories even after their configuration is removed."""
        try:
            private_directory(self.root, create=False)
            self._filesystem()
            private_directory(self.history, create=False)
        except FileNotFoundError:
            return ()
        selectors = []
        for host in sorted(self.history.iterdir()):
            if IDENTIFIER.fullmatch(host.name):
                private_directory(host, create=False)
                selectors.extend(
                    f"{host.name}/{source.name}"
                    for source in sorted(host.iterdir()) if IDENTIFIER.fullmatch(source.name)
                )
        return tuple(selectors)

    def list_runs(self, selector: str | None = None) -> tuple[RetainedRun, ...]:
        """List published snapshots newest first. Unconfigured selectors still work."""
        runs = []
        for name in self.list_sources() if selector is None else (selector,):
            with self.read_source(name) as history:
                if history is not None:
                    runs.extend(history.list_runs())
        return tuple(sorted(runs, key=lambda run: (run.captured_at, run.run_id, run.selector), reverse=True))

    @contextmanager
    def read_source(self, selector: str, *, blocking: bool = True) -> Iterator["SourceHistory | None"]:
        """Lock existing history without creating any storage."""
        # A source can be new or absent, but a missing manifest inside a listed
        # run is an error and must reach the caller.
        with ExitStack() as stack:
            try:
                history = stack.enter_context(self.source(selector, blocking=blocking))
            except FileNotFoundError:
                history = None
            yield history

    @contextmanager
    def open_run(self, selector: str, run_id: str) -> Iterator[RetainedRun]:
        """Keep the selected payload available until the reader finishes."""
        _run_id(run_id)
        with self.read_source(selector) as history:
            run = history.read(run_id) if history is not None else None
            if run is None:
                raise CaptureError(f"no retained run {run_id} for {selector}")
            yield run


class SourceHistory:
    """Operations on one source, valid while its directory lock is held."""

    def __init__(self, path: Path, selector: str, lock_fd: int):
        self.partial = path / "partial"
        self.published = path / "published"
        self.receipts = path / "acknowledged"
        self.failure = path / "collection-failure.json"
        self.selector = selector
        self.lock_fd = lock_fd

    def _btrfs(self, *args: str | Path) -> str:
        return btrfs(*args, pass_fds=(self.lock_fd,))

    def _subvolume(self, path: Path, *, readonly: bool | None) -> bool:
        try:
            with open_directory(path) as fd:
                if os.fstat(fd).st_ino != 256 or mount_id(fd) != mount_id(self.lock_fd):
                    raise CaptureError(f"expected a local Btrfs subvolume at {path}")
        except FileNotFoundError:
            return False
        if readonly is not None:
            expected = "ro=true" if readonly else "ro=false"
            if self._btrfs("property", "get", "-ts", path, "ro") != expected:
                raise CaptureError(f"unexpected Btrfs read-only property at {path}")
        return True

    def read(self, run_id: str) -> RetainedRun | None:
        container = self.published / _run_id(run_id)
        try:
            private_directory(container, create=False)
        except FileNotFoundError:
            return None
        path = container / "snapshot"
        if not self._subvolume(path, readonly=True):
            raise CaptureError(f"missing published snapshot at {path}")
        manifest, checksum, captured = read_manifest(path, self.selector, run_id)
        return RetainedRun(path, manifest, checksum, captured)

    def list_runs(self) -> tuple[RetainedRun, ...]:
        runs = []
        for path in sorted(self.published.iterdir()):
            run = self.read(path.name)
            if run is None:
                raise CaptureError(f"published run disappeared at {path}")
            runs.append(run)
        return tuple(sorted(runs, key=lambda run: (run.captured_at, run.run_id), reverse=True))

    def staging(self, run_id: str) -> Path:
        path = self.partial / _run_id(run_id)
        if not self._subvolume(path, readonly=False):
            self._btrfs("subvolume", "create", path)
            fsync_directory(self.partial)
        return path

    def publish(self, run_id: str, checksum: str) -> RetainedRun:
        """Verify and durably publish one read-only snapshot for this run ID."""
        run = self.read(run_id)
        if run is not None:
            if run.manifest_sha256 != checksum:
                raise CaptureError(f"published manifest digest mismatch for {self.selector} run {run_id}")
            self.sync()
            return run
        if self.receipt(run_id) is not None:
            raise CaptureError(f"{self.selector} run {run_id} was already collected and pruned")

        path = self.partial / _run_id(run_id)
        container = self.partial / f".snapshot-{run_id}"
        private_directory(container, create=True)
        pending = container / "snapshot"
        if self._subvolume(pending, readonly=True):
            manifest, _, captured = read_manifest(pending, self.selector, run_id, checksum)
            verify_run(pending, manifest)
        else:
            if not self._subvolume(path, readonly=False):
                raise CaptureError(f"missing staging subvolume for {self.selector} run {run_id}")
            manifest, _, captured = read_manifest(path, self.selector, run_id, checksum)
            verify_run(path, manifest)
            self._btrfs("subvolume", "snapshot", "-r", path, pending)
        self.sync()
        destination = self.published / run_id
        # Btrfs rejects moving a read-only subvolume across parent directories.
        # Its writable container provides the atomic entry in the history.
        container.rename(destination)
        self.sync()
        return RetainedRun(destination / "snapshot", manifest, checksum, captured)

    def sync(self) -> None:
        self._btrfs("filesystem", "sync", self.published)

    def clear_staging(self, run_id: str) -> None:
        path = self.partial / _run_id(run_id)
        if self._subvolume(path, readonly=False):
            self._btrfs("subvolume", "delete", "--commit-after", path)

    def receipt(self, run_id: str) -> str | None:
        path = self.receipts / _run_id(run_id)
        try:
            raw = read_regular(path)
        except FileNotFoundError:
            return None
        try:
            checksum = json.loads(raw)
        except (ValueError, RecursionError):
            checksum = None
        if isinstance(checksum, str) and SHA256.fullmatch(checksum):
            return checksum
        raise CaptureError(f"invalid local acknowledgement receipt at {path}")

    def record_acknowledgement(self, run: RetainedRun) -> None:
        path = self.receipts / _run_id(run.run_id)
        temporary = self.receipts / f".{run.run_id}.tmp"
        temporary.unlink(missing_ok=True)
        write_json(temporary, run.manifest_sha256)
        temporary.rename(path)
        fsync_directory(self.receipts)

    def last_acknowledged_at(self) -> datetime | None:
        latest = None
        for path in self.receipts.iterdir():
            if RUN_ID.fullmatch(path.name):
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise CaptureError(f"expected a regular acknowledgement receipt at {path}")
                stamp = info.st_mtime
                if latest is None or stamp > latest:
                    latest = stamp
        return None if latest is None else datetime.fromtimestamp(latest, UTC)

    def partial_run_ids(self) -> tuple[str, ...]:
        return tuple(sorted(path.name for path in self.partial.iterdir() if RUN_ID.fullmatch(path.name)))

    def collection_failure(self) -> dict[str, str] | None:
        try:
            raw = read_regular(self.failure)
        except FileNotFoundError:
            return None
        try:
            record = json.loads(raw)
        except (ValueError, RecursionError):
            record = None
        if (
            isinstance(record, dict) and record.get("version") == 1
            and isinstance(record.get("failed_at"), str) and isinstance(record.get("error"), str)
        ):
            return {"failed_at": record["failed_at"], "error": record["error"]}
        raise CaptureError(f"invalid collection failure record at {self.failure}")

    def record_collection_failure(self, error: str) -> None:
        temporary = self.failure.with_suffix(".tmp")
        temporary.unlink(missing_ok=True)
        write_json(temporary, {"version": 1, "failed_at": datetime.now(UTC).isoformat(), "error": error})
        temporary.replace(self.failure)
        fsync_directory(self.failure.parent)

    def clear_collection_failure(self) -> None:
        try:
            self.failure.unlink()
        except FileNotFoundError:
            return
        fsync_directory(self.failure.parent)

    def _delete_pruned_snapshot(self, container: Path) -> None:
        run_id = _run_id(container.name.removeprefix(".pruned-"))
        receipt = self.receipt(run_id)
        if receipt is None:
            raise CaptureError(f"missing local receipt for pruned {self.selector} run {run_id}")
        private_directory(container, create=False)
        path = container / "snapshot"
        if self._subvolume(path, readonly=None):
            read_manifest(path, self.selector, run_id, receipt)
            # Commit the move out of published history before removing the
            # read-only flag. Btrfs requires a writable subvolume for
            # unprivileged deletion, and a retry can find it in either state.
            self.sync()
            self._btrfs("property", "set", "-ts", path, "ro", "false")
            self._btrfs("subvolume", "delete", "--commit-after", path)

    def prune(self, retention: Retention) -> tuple[str, ...]:
        """Apply UTC calendar buckets while preserving pending runs and the latest point."""
        expired = sorted(self.partial.glob(".pruned-*"))
        for container in expired:
            self._delete_pruned_snapshot(container)
        runs = self.list_runs()
        keep = {runs[0].run_id} if runs else set()
        days, weeks, months = set(), set(), set()
        for run in runs:
            date = run.captured_at.date()
            year, week, _ = date.isocalendar()
            for key, seen, limit in (
                (date, days, retention.daily),
                ((year, week), weeks, retention.weekly),
                ((date.year, date.month), months, retention.monthly),
            ):
                if len(seen) < limit and key not in seen:
                    seen.add(key)
                    keep.add(run.run_id)

        # A rename whose fsync failed during acknowledgement can be visible.
        # Flush the receipt directory before potentially removing its snapshot.
        fsync_directory(self.receipts)
        removed = []
        for run in runs:
            receipt = self.receipt(run.run_id)
            if receipt is not None and receipt != run.manifest_sha256:
                raise CaptureError(f"local receipt digest mismatch for {self.selector} run {run.run_id}")
            if run.run_id not in keep and receipt is not None:
                container = self.partial / f".pruned-{run.run_id}"
                run.path.parent.rename(container)
                self._delete_pruned_snapshot(container)
                expired.append(container)
                removed.append(run.run_id)
        if expired:
            # Deletion can return before the cleaner releases the extents.
            # Keep the containers until the wait finishes so a retry can resume it.
            self.sync()
            try:
                self._btrfs("subvolume", "sync", self.published)
            except CaptureError as error:
                # Older btrfs-progs can require elevated privileges to wait.
                if not str(error).endswith(": Operation not permitted"):
                    raise
            self.sync()
            for container in expired:
                container.rmdir()
            fsync_directory(self.partial)
        return tuple(removed)

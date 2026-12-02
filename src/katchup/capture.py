"""Capture source components and publish a complete run to the private spool."""

from __future__ import annotations

import os
import platform
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from uuid import uuid4

from katchup.capture_fs import (
    CaptureError,
    CopyBoundary,
    TreeCopy,
    check_private_overlap,
    check_private_paths,
    inode,
    mount_id,
    mounted_at,
    open_directory,
    read_mounts,
)
from katchup.capture_volume import capture_volume
from katchup.config import Capture, Config, Database, Host, Source, Volume
from katchup.credentials import CredentialScopeMismatch, MemoryCredentialsUnavailable
from katchup.manifest import (
    Component,
    ComponentResult,
    Manifest,
    Payload,
    describe_payloads,
    digest,
    fsync_directory,
    write_json,
)
from katchup.selection import PathSelection, resolve_selection
from katchup.snapshot import btrfs, remove_snapshots, take_snapshot, utc_now
from katchup.spool import (
    DirectoryBusy,
    ReadyRun,
    RequestStatus,
    SourceSpool,
    directory_lock,
    remove_tree,
    validate_request_id,
)

DEFAULT_MAX_PENDING = 3


@dataclass
class _Run:
    path: Path
    spool: Path
    lock_fd: int
    scratch_roots: frozenset[PurePosixPath]
    snapshots: dict[tuple[int, int], tuple[Path, str, str]] = field(default_factory=dict)
    btrfs_version: str | None = None

    def snapshot(self, boundary_fd: int, scratch: PurePosixPath | None) -> tuple[Path, str, str]:
        key = inode(os.fstat(boundary_fd))
        if key not in self.snapshots:
            self.btrfs_version = self.btrfs_version or btrfs("--version", pass_fds=(self.lock_fd,))
            self.snapshots[key] = take_snapshot(
                self.path, len(self.snapshots), boundary_fd, Path(scratch) if scratch else None,
                self.lock_fd,
            )
        return self.snapshots[key]


@dataclass(frozen=True)
class ComponentWork:
    """A contributor's private output directory and shared filesystem capture service."""

    directory: Path
    _run: _Run = field(repr=False)
    credential: bytes | None = field(default=None, repr=False)

    @property
    def lock_fd(self) -> int:
        """Source lock to pass to children that could outlive the capture process."""
        return self._run.lock_fd

    def check_private_paths(self, selection: PathSelection) -> None:
        """Exclude overlap with the spool and every source's snapshot scratch."""
        check_private_paths(selection, read_mounts(), self._run.spool, self._run.scratch_roots)

    def capture_tree(self, selection: PathSelection, policy: Capture) -> ComponentResult:
        """Capture a file selection or a resolved volume mountpoint."""
        if policy.scratch is not None and policy.scratch not in self._run.scratch_roots:
            raise CaptureError("snapshot scratch must be declared in the host's capture policies")
        started = utc_now()
        finished = None
        mounts = read_mounts()
        check_private_paths(selection, mounts, self._run.spool, self._run.scratch_roots)
        output = self.directory / "tree"
        output.mkdir()
        copier = TreeCopy(selection, mounts)

        def visit(
            root: PurePosixPath, offset: PurePosixPath, live_mount: PurePosixPath,
            *, anchor: int | None = None, device: int | None = None,
            snapshot: bool = False, check_only: bool = False,
        ) -> None:
            target = None if check_only else output.joinpath(*root.parts[1:])
            if target is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
            if snapshot and anchor is not None:
                expected_mount = mount_id(anchor)
            else:
                expected_mount = mounts[live_mount].mount_id
            with open_directory(offset.parent, relative_to=anchor, readable=False) as parent:
                copier.visit(
                    root, parent, offset.name or ".", target,
                    CopyBoundary(live_mount, expected_mount, device, snapshot),
                )

        tools = {"python": platform.python_version()}
        boundary = policy.subvolume
        if policy.backend == "btrfs" and selection.roots:
            if boundary is None or selection.outside(boundary):
                raise CaptureError("selected paths must be inside the configured Btrfs boundary")
            mount = mounted_at(boundary, mounts)
            with open_directory(boundary) as fd:
                info = os.fstat(fd)
                if mounts[mount].kind != "btrfs" or info.st_ino != 256:
                    raise CaptureError(f"configured boundary {boundary} is not a Btrfs subvolume root")
                for root in selection.roots:
                    visit(root, root.relative_to(boundary), mount, anchor=fd,
                          device=info.st_dev, check_only=True)
                snapshot_dir, started, finished = self._run.snapshot(fd, policy.scratch)
            with open_directory(snapshot_dir, readable=False) as fd:
                for root in selection.roots:
                    visit(root, root.relative_to(boundary), mount, anchor=fd,
                          device=os.fstat(fd).st_dev, snapshot=True)
            tools["btrfs"] = self._run.btrfs_version
        elif policy.backend == "staging":
            for root in selection.roots:
                visit(root, root, mounted_at(root, mounts))
        elif policy.backend != "btrfs":
            raise CaptureError(f"unsupported filesystem capture backend {policy.backend!r}")

        current = read_mounts()
        for point in mounts.keys() | current.keys():
            if mounts.get(point) != current.get(point) and (
                selection.contains(point) or any(root.is_relative_to(point) for root in selection.roots)
            ):
                raise CaptureError(f"mount topology changed during capture at {point}")
        synthetic_dirs = {
            parent.relative_to("/").as_posix()
            for root in selection.roots
            for parent in root.parents
        }
        if not selection.roots:
            synthetic_dirs.add(".")
        return ComponentResult(
            "filesystem-tree-v1",
            (Payload("tree", "tree", tuple(sorted(synthetic_dirs))),),
            tools=tools,
            selection={
                "base": str(selection.base),
                "roots": list(map(str, selection.roots)),
                "exclusions": list(map(str, selection.exclusions)),
            },
            details={"backend": policy.backend, "subvolume": str(boundary) if boundary else None},
            started_at=started,
            finished_at=finished or utc_now(),
        )


DatabaseCapture = Callable[[ComponentWork, Database], ComponentResult]
VolumeCapture = Callable[[ComponentWork, Volume], ComponentResult]
CredentialLoader = Callable[[tuple[str, ...]], dict[str, bytes]]


@dataclass(frozen=True)
class CaptureResult:
    run: ReadyRun
    pending_ready: int
    recovered_partial: int


class _BacklogFull(CaptureError):
    """A new capture would exceed the pending-ready limit."""


def capture_source(
    config: Config,
    selector: str,
    *,
    database_capture: DatabaseCapture | None = None,
    volume_capture: VolumeCapture | None = capture_volume,
    max_pending: int = DEFAULT_MAX_PENDING,
) -> CaptureResult:
    """Capture the configured source. Contributors run before ready publication."""
    host, source = config.source(selector)
    spool = SourceSpool(config, selector)
    if max_pending < 1:
        raise ValueError("pending limit must be at least 1")
    scratch_roots = _capture_scratch(host, spool)
    spool.prepare()
    with directory_lock(spool.path) as lock_fd:
        return _capture_locked(
            spool, host, source, lock_fd, scratch_roots, database_capture, volume_capture,
            max_pending,
        )


def capture_request(
    config: Config,
    selector: str,
    request_id: str,
    *,
    database_capture: DatabaseCapture | None = None,
    volume_capture: VolumeCapture | None = capture_volume,
    max_pending: int = DEFAULT_MAX_PENDING,
    load_credentials: CredentialLoader | None = None,
) -> RequestStatus:
    """Capture in the foreground or return the result of an earlier attempt."""
    validate_request_id(request_id)
    if max_pending < 1:
        raise ValueError("pending limit must be at least 1")
    host, source = config.source(selector)
    spool = SourceSpool(config, selector)
    spool.prepare()
    with ExitStack() as stack:
        try:
            lock_fd = stack.enter_context(directory_lock(spool.path))
        except DirectoryBusy:
            return spool.observe_request(request_id, busy=True)
        previous = spool.observe_request(request_id, busy=False)
        if previous.status in {"ready", "acknowledged"}:
            return previous
        try:
            result = _capture_locked(
                spool, host, source, lock_fd, _capture_scratch(host, spool),
                database_capture, volume_capture, max_pending, request_id=request_id,
                load_credentials=load_credentials,
            )
        except _BacklogFull:
            return RequestStatus(selector, request_id, "backlog_full")
        return RequestStatus(
            selector, request_id, "ready", result.run.manifest["run_id"], result.run.manifest_sha256,
        )


def _capture_scratch(host: Host, spool: SourceSpool) -> frozenset[PurePosixPath]:
    components = (
        component
        for configured_source in host.sources.values()
        for group in (configured_source.files, configured_source.volumes)
        for component in group.values()
    )
    scratch_roots = frozenset(
        policy.scratch
        for component in components
        if (policy := component.create.capture) is not None and policy.scratch is not None
    )
    if scratch_roots:
        mounts = read_mounts()
        spool_selection = resolve_selection(spool.root)
        for scratch in sorted(scratch_roots):
            try:
                check_private_overlap(spool_selection, scratch, mounts, "snapshot scratch")
            except CaptureError:
                raise CaptureError(f"snapshot scratch {scratch} overlaps the internal spool") from None
    return scratch_roots


def _capture_locked(
    spool: SourceSpool,
    host: Host,
    source: Source,
    lock_fd: int,
    scratch_roots: frozenset[PurePosixPath],
    database_capture: DatabaseCapture | None,
    volume_capture: VolumeCapture | None,
    max_pending: int,
    *,
    request_id: str | None = None,
    load_credentials: CredentialLoader | None = None,
) -> CaptureResult:
    selector = spool.selector
    partial = tuple(spool.partial.iterdir())
    for abandoned in partial:
        remove_snapshots(abandoned, lock_fd)
        remove_tree(abandoned)
    fsync_directory(spool.partial)
    ready_count = len(spool.list_ready())
    if ready_count >= max_pending:
        raise _BacklogFull(
            f"{selector} has {ready_count} unacknowledged ready runs "
            f"(limit {max_pending}); resume collection before capturing again"
        )
    if scratch_roots:
        mounts = read_mounts()
        for configured_name, configured_source in host.sources.items():
            for component_name, tree in configured_source.files.items():
                for scratch in sorted(scratch_roots):
                    try:
                        check_private_overlap(tree.selection, scratch, mounts, "snapshot scratch")
                    except CaptureError as exc:
                        host_name = selector.split("/")[0]
                        raise CaptureError(
                            f"{host_name}/{configured_name} files/{component_name}: {exc}"
                        ) from None

    expected_credentials = source.collector_components
    credentials = {}
    if expected_credentials:
        if load_credentials is None:
            raise CaptureError("collector credentials require a credential-enabled SSH backup request")
        credentials = load_credentials(expected_credentials)
    elif load_credentials is not None:
        raise CredentialScopeMismatch("no database components use collector credentials for this source")

    run_id = uuid4().hex if request_id is None else spool.reserve_request(request_id)
    path = spool.partial / run_id
    path.mkdir(mode=0o700)
    fsync_directory(spool.partial)
    run = _Run(path, spool.root, lock_fd, scratch_roots)
    started_at = utc_now()
    components: list[Component] = []

    def contribute(kind, name, provider, *args, credential=None) -> None:
        directory = path / "components" / kind / name
        directory.mkdir(parents=True, mode=0o700)
        started = utc_now()
        try:
            if provider is None:
                raise CaptureError("capture contributor is unavailable")
            result = provider(ComponentWork(directory, run, credential), *args)
            finished = utc_now()
            artifacts = describe_payloads(
                path, directory, path / "verification" / kind / name, result.payloads
            )
        except MemoryCredentialsUnavailable:
            raise
        except (CaptureError, OSError) as exc:
            raise CaptureError(f"{kind}/{name}: {exc}") from None
        components.append({
            "kind": kind, "name": name, "format": result.format,
            "started_at": result.started_at or started,
            "finished_at": result.finished_at or finished,
            "selection": result.selection, "tools": result.tools,
            "details": result.details, "artifacts": artifacts,
        })

    for name, database in source.databases.items():
        contribute("databases", name, database_capture, database, credential=credentials.pop(name, None))
    for name, tree in source.files.items():
        contribute("files", name, ComponentWork.capture_tree, tree.selection, tree.create.capture)
    for name, volume in source.volumes.items():
        contribute("volumes", name, volume_capture, volume)
    remove_snapshots(path, lock_fd)
    for parent in (path / "components", path / "verification"):
        if parent.exists():
            for kind in parent.iterdir():
                for directory in kind.iterdir():
                    fsync_directory(directory)
                fsync_directory(kind)
            fsync_directory(parent)
    manifest: Manifest = {
        "version": 1, "selector": selector, "run_id": run_id,
        "started_at": started_at, "finished_at": utc_now(), "components": components,
    }
    checksum = digest(write_json(path / "manifest.json", manifest))
    fsync_directory(path)
    with directory_lock(spool.ready, blocking=True):
        destination = spool.ready / run_id
        path.rename(destination)
        fsync_directory(spool.ready)
        fsync_directory(spool.partial)
        ready_count = len(tuple(spool.ready.iterdir()))
    return CaptureResult(ReadyRun(destination, manifest, checksum), ready_count, len(partial))

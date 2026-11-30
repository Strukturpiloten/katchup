"""Build read-only reports from configuration, local history and the ready queue."""

from dataclasses import dataclass
from typing import Literal

from katchup.capture_fs import CaptureError
from katchup.config import Config, ConfigError, Host, configured_selectors
from katchup.manifest import Component
from katchup.spool import DirectoryBusy
from katchup.storage import BtrfsStorage, SourceHistory
from katchup.transport import RemoteRun, SSHTransport


@dataclass(frozen=True)
class SourceInventory:
    selector: str
    files: list[str]
    volumes: list[str]
    databases: list[str]


@dataclass(frozen=True)
class HostInventory:
    host: str
    sources: list[SourceInventory]


@dataclass(frozen=True)
class ReadyRunSummary:
    run_id: str
    captured_at: str


@dataclass(frozen=True)
class RetainedRunSummary:
    run_id: str
    captured_at: str
    components: list[dict[str, str]]


@dataclass(frozen=True)
class RemoteQueue:
    state: Literal["not_checked", "retired", "unknown", "known"]
    pending: list[ReadyRunSummary] | None = None
    error: str | None = None


@dataclass(frozen=True)
class BackupHistory:
    selector: str
    configured: bool
    runs: list[RetainedRunSummary]
    remote: RemoteQueue


@dataclass(frozen=True)
class CollectionStatus:
    selector: str
    configured: bool
    local_state: Literal["known", "busy"]
    last_successful_collection: str | None
    pending_transfers: list[str] | None
    pending_acknowledgements: list[str] | None
    last_failure: dict[str, str] | None
    remote: RemoteQueue


def inventory_hosts(config: Config, host: str | None) -> list[HostInventory]:
    if host is not None and host not in config.hosts:
        raise ConfigError(f"unknown host {host}")
    return [
        HostInventory(host_id, [
            SourceInventory(
                f"{host_id}/{source_id}", sorted(source.files), sorted(source.volumes),
                sorted(source.databases),
            )
            for source_id, source in sorted(entry.sources.items())
        ])
        for host_id, entry in sorted(config.hosts.items()) if host is None or host == host_id
    ]


def _components(components: list[Component]) -> list[dict[str, str]]:
    return [
        {"kind": entry["kind"], "name": entry["name"], "format": entry["format"]}
        for entry in sorted(components, key=lambda entry: (entry["kind"], entry["name"]))
    ]


def _query_ready(
    host: Host | None, selector: str, check_remote: bool, lock_fd: int | None = None,
) -> tuple[RemoteRun, ...] | RemoteQueue:
    if host is None:
        return RemoteQueue("retired")
    if not check_remote:
        return RemoteQueue("not_checked")
    try:
        return SSHTransport(host, selector).list_ready(lock_fd)
    except (CaptureError, OSError) as error:
        return RemoteQueue("unknown", error=str(error))


def _remote_queue(
    ready: tuple[RemoteRun, ...] | RemoteQueue, history: SourceHistory | None,
    retained_digests: dict[str, str], *, observed_before_lock: bool = False,
) -> RemoteQueue:
    if isinstance(ready, RemoteQueue):
        return ready
    pending = []
    for run in reversed(ready):
        retained = retained_digests.get(run.run_id)
        if retained is not None:
            if retained != run.manifest_sha256:
                return RemoteQueue("unknown", error=f"manifest digest mismatch for retained run {run.run_id}")
            continue
        receipt = history.receipt(run.run_id) if history is not None else None
        if receipt is not None:
            # A concurrent collector may have published, acknowledged and
            # pruned a run since status read the remote ready list.
            if observed_before_lock and receipt == run.manifest_sha256:
                continue
            return RemoteQueue("unknown", error=f"source lists already collected and pruned run {run.run_id}")
        pending.append(ReadyRunSummary(run.run_id, run.captured_at.isoformat()))
    return RemoteQueue("known", pending=pending)


def backup_history(config: Config, selector: str | None, check_remote: bool) -> list[BackupHistory]:
    configured = configured_selectors(config)
    storage = BtrfsStorage(config.storage.path)
    selectors = (selector,) if selector is not None else sorted(
        set(storage.list_sources()).union(configured if check_remote else ())
    )
    sources = []
    for name in selectors:
        with storage.read_source(name) as history:
            runs = history.list_runs() if history is not None else ()
            host = configured.get(name)
            if selector is not None and host is None and not runs:
                raise ConfigError(f"no configured source or retained history for {selector}")
            if selector is None and not runs and (host is None or not check_remote):
                continue
            ready = _query_ready(host, name, check_remote, None if history is None else history.lock_fd)
            sources.append(BackupHistory(
                name,
                host is not None,
                [
                    RetainedRunSummary(run.run_id, run.captured_at.isoformat(), _components(run.manifest["components"]))
                    for run in runs
                ],
                _remote_queue(ready, history, {run.run_id: run.manifest_sha256 for run in runs}),
            ))
    return sources


def collection_status(config: Config, selector: str | None, check_remote: bool) -> list[CollectionStatus]:
    configured = configured_selectors(config)
    storage = BtrfsStorage(config.storage.path)
    selectors = (selector,) if selector is not None else sorted(set(storage.list_sources()).union(configured))
    sources = []
    for name in selectors:
        host = configured.get(name)
        try:
            if check_remote and host is not None:
                # Skip network work for an already busy source. Reconcile the
                # remote response against local history after the query.
                with storage.read_source(name, blocking=False):
                    pass
            ready = _query_ready(host, name, check_remote)
            with storage.read_source(name, blocking=False) as history:
                if selector is not None and host is None and history is None:
                    raise ConfigError(f"no configured source or local history for {selector}")
                sources.append(_local_status(name, host, history, ready))
        except DirectoryBusy:
            if check_remote and host is not None:
                remote = RemoteQueue("unknown", error="source history is busy")
            else:
                remote = RemoteQueue("retired" if host is None else "not_checked")
            sources.append(CollectionStatus(name, host is not None, "busy", None, None, None, None, remote))
    return sources


def _local_status(
    name: str, host: Host | None, history: SourceHistory | None, ready: tuple[RemoteRun, ...] | RemoteQueue,
) -> CollectionStatus:
    if history is None:
        return CollectionStatus(name, host is not None, "known", None, [], [], None, _remote_queue(ready, None, {}))

    retained = {run.run_id: run.manifest_sha256 for run in history.list_runs()}
    transfers = [run_id for run_id in history.partial_run_ids() if run_id not in retained]
    acknowledgements = []
    for run_id, digest in retained.items():
        receipt = history.receipt(run_id)
        if receipt is None:
            acknowledgements.append(run_id)
        elif receipt != digest:
            raise CaptureError(f"local receipt digest mismatch for {name} run {run_id}")
    last_success = history.last_acknowledged_at()
    return CollectionStatus(
        name, host is not None, "known", None if last_success is None else last_success.isoformat(),
        transfers, acknowledgements, history.collection_failure(),
        _remote_queue(ready, history, retained, observed_before_lock=True),
    )

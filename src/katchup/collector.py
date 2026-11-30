"""Collect a source while preserving a durable acknowledgement retry point."""

from dataclasses import dataclass

from katchup.capture_fs import CaptureError
from katchup.config import Retention
from katchup.storage import BtrfsStorage, RetainedRun, SourceHistory
from katchup.transport import RemoteRun, SSHTransport


@dataclass(frozen=True)
class CollectionResult:
    published: tuple[str, ...]
    acknowledged: tuple[str, ...]
    pruned: tuple[str, ...]


def collect_source(
    storage: BtrfsStorage, transport: SSHTransport, retention: Retention,
    *, expected: tuple[str, str] | None = None,
) -> CollectionResult:
    """Collect all ready runs or the specific identity of a managed capture."""
    selector = transport.selector
    with storage.source(selector, create=True) as history:
        try:
            if expected is None:
                result = _collect(history, transport, retention)
            else:
                result = _collect_requested(history, transport, retention, *expected)
        except (CaptureError, OSError, KeyboardInterrupt) as error:
            try:
                history.record_collection_failure(str(error) or "collection interrupted")
            except OSError as record_error:
                if not isinstance(error, KeyboardInterrupt):
                    raise CaptureError(f"{error}. Could not record collection failure: {record_error}") from error
            raise
        history.clear_collection_failure()
        return result


def _acknowledge(history: SourceHistory, transport: SSHTransport, run: RetainedRun) -> None:
    history.sync()
    history.clear_staging(run.run_id)
    transport.acknowledge(run.run_id, run.manifest_sha256, history.lock_fd)
    history.record_acknowledgement(run)


def _pull_and_publish(history: SourceHistory, transport: SSHTransport, run: RemoteRun) -> RetainedRun:
    staging = history.staging(run.run_id)
    transport.pull(run, staging, history.lock_fd)
    return history.publish(run.run_id, run.manifest_sha256)


def _collect_requested(
    history: SourceHistory, transport: SSHTransport, retention: Retention, run_id: str, checksum: str,
) -> CollectionResult:
    receipt = history.receipt(run_id)
    if receipt is not None:
        if receipt != checksum:
            raise CaptureError(f"local receipt digest mismatch for {history.selector} run {run_id}")
        return CollectionResult((), (), history.prune(retention))

    published = ()
    pruned = ()
    run = history.read(run_id)
    if run is None:
        remote = next((entry for entry in transport.list_ready(history.lock_fd) if entry.run_id == run_id), None)
        if remote is None:
            raise CaptureError(f"missing ready or locally collected {history.selector} run {run_id}")
        if remote.manifest_sha256 != checksum:
            raise CaptureError(f"manifest digest mismatch for {history.selector} run {run_id}")
        pruned = history.prune(retention)
        run = _pull_and_publish(history, transport, remote)
        published = (run_id,)
    elif run.manifest_sha256 != checksum:
        raise CaptureError(f"manifest digest mismatch for retained {history.selector} run {run_id}")

    _acknowledge(history, transport, run)
    return CollectionResult(published, (run_id,), pruned + history.prune(retention))


def _collect(history: SourceHistory, transport: SSHTransport, retention: Retention) -> CollectionResult:
    selector = history.selector
    ready = {run.run_id: run for run in transport.list_ready(history.lock_fd)}
    published, acknowledged = [], []

    for run in history.list_runs():
        remote = ready.pop(run.run_id, None)
        receipt = history.receipt(run.run_id)
        if (
            (remote is not None and remote.manifest_sha256 != run.manifest_sha256)
            or (receipt is not None and receipt != run.manifest_sha256)
        ):
            raise CaptureError(f"manifest digest mismatch for retained {selector} run {run.run_id}")
        if receipt is None or remote is not None:
            _acknowledge(history, transport, run)
            acknowledged.append(run.run_id)

    pruned = list(history.prune(retention))
    for remote in ready.values():
        if history.receipt(remote.run_id) is not None:
            raise CaptureError(f"source lists already collected and pruned {selector} run {remote.run_id}")
        run = _pull_and_publish(history, transport, remote)
        published.append(run.run_id)
        _acknowledge(history, transport, run)
        acknowledged.append(run.run_id)
        pruned.extend(history.prune(retention))

    return CollectionResult(tuple(published), tuple(acknowledged), tuple(pruned))

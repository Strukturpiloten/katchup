"""Collect a source while preserving a durable acknowledgement retry point."""

from dataclasses import dataclass

from katchup.capture_fs import CaptureError
from katchup.config import Retention
from katchup.storage import BtrfsStorage, RetainedRun, SourceHistory
from katchup.transport import SSHTransport


@dataclass(frozen=True)
class CollectionResult:
    published: tuple[str, ...]
    acknowledged: tuple[str, ...]
    pruned: tuple[str, ...]


def collect_source(
    storage: BtrfsStorage, transport: SSHTransport, retention: Retention,
    *, expected: tuple[str, str] | None = None,
) -> CollectionResult:
    selector = transport.selector
    with storage.source(selector, create=True) as history:
        try:
            result = _collect(history, transport, retention, expected)
        except (CaptureError, OSError, KeyboardInterrupt) as error:
            try:
                history.record_collection_failure(str(error) or "collection interrupted")
            except OSError as record_error:
                if not isinstance(error, KeyboardInterrupt):
                    raise CaptureError(f"{error}. Could not record collection failure: {record_error}") from error
            raise
        history.clear_collection_failure()
        return result


def _collect(
    history: SourceHistory, transport: SSHTransport, retention: Retention,
    expected: tuple[str, str] | None,
) -> CollectionResult:
    selector = history.selector
    ready = {run.run_id: run for run in transport.list_ready(history.lock_fd)}
    retained = history.list_runs()
    if expected is not None:
        run_id, checksum = expected
        remote = ready.get(run_id)
        local = next((run for run in retained if run.run_id == run_id), None)
        receipt = history.receipt(run_id)
        digests = [run.manifest_sha256 for run in (remote, local) if run is not None]
        if receipt is not None:
            digests.append(receipt)
        if not digests or any(digest != checksum for digest in digests):
            raise CaptureError(f"missing run or manifest digest mismatch for {selector} run {run_id}")
    published, acknowledged = [], []

    def acknowledge(run: RetainedRun) -> None:
        history.sync()
        history.clear_staging(run.run_id)
        transport.acknowledge(run.run_id, run.manifest_sha256, history.lock_fd)
        history.record_acknowledgement(run)
        acknowledged.append(run.run_id)

    for run in retained:
        remote = ready.pop(run.run_id, None)
        receipt = history.receipt(run.run_id)
        if (
            (remote is not None and remote.manifest_sha256 != run.manifest_sha256)
            or (receipt is not None and receipt != run.manifest_sha256)
        ):
            raise CaptureError(f"manifest digest mismatch for retained {selector} run {run.run_id}")
        if receipt is None or remote is not None:
            acknowledge(run)

    pruned = list(history.prune(retention))
    for remote in ready.values():
        if history.receipt(remote.run_id) is not None:
            raise CaptureError(f"source lists already collected and pruned {selector} run {remote.run_id}")
        staging = history.staging(remote.run_id)
        transport.pull(remote, staging, history.lock_fd)
        run = history.publish(remote.run_id, remote.manifest_sha256)
        published.append(run.run_id)
        acknowledge(run)
        pruned.extend(history.prune(retention))

    if expected is not None and history.receipt(run_id) != checksum:
        raise CaptureError(f"missing local acknowledgement for {selector} run {run_id}")
    return CollectionResult(tuple(published), tuple(acknowledged), tuple(pruned))

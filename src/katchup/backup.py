"""Run configured backups sequentially, including recovery after a disconnect."""

from dataclasses import dataclass, replace
from time import monotonic, sleep
from typing import Callable, Literal
from uuid import uuid4

from katchup.backup_journal import BackupJournal, BackupSequence, PendingCapture
from katchup.capture_fs import CaptureError
from katchup.collector import CollectionResult, collect_source
from katchup.config import Config, ConfigError
from katchup.credentials import CredentialRequestError
from katchup.spool import RequestStatus
from katchup.storage import BtrfsStorage
from katchup.transport import RemoteCommandError, SSHTransport

_RECONCILE_SECONDS = 60
_POLL_SECONDS = 2
_COMPLETED = ("ready", "acknowledged")


class CaptureFailed(CaptureError):
    """A foreground capture reported failure and no request writer is active."""


@dataclass(frozen=True)
class BackupOutcome:
    selector: str
    status: Literal["completed", "failed", "pending"]
    request_id: str | None = None
    run_id: str | None = None
    error: str | None = None
    collections: tuple[CollectionResult, ...] = ()


@dataclass(frozen=True)
class BackupReport:
    ok: bool
    sources: tuple[BackupOutcome, ...]
    remaining: tuple[str, ...]
    previous_failures: int


def _observe(
    transport: SSHTransport, request_id: str, lock_fd: int, reason: str,
) -> RequestStatus:
    deadline = monotonic() + _RECONCILE_SECONDS
    detail = reason
    while (remaining := deadline - monotonic()) > 0:
        try:
            status = transport.capture_status(request_id, lock_fd, timeout=remaining)
        except (CaptureError, OSError) as error:
            detail = str(error)
        else:
            if status.status != "busy":
                return status
            detail = "the source still reports a capture in progress"
        sleep(max(0, min(_POLL_SECONDS, deadline - monotonic())))
    raise CaptureError(f"capture request {request_id} is unresolved. {detail}")


def _capture(
    transport: SSHTransport, request_id: str, lock_fd: int, *, resumed: bool, drain: Callable[[], None],
    request: Callable[[], RequestStatus],
) -> RequestStatus:
    if resumed:
        status = _observe(transport, request_id, lock_fd, "resuming an earlier request")
        if status.status in _COMPLETED:
            return status

    replayed = drained = False
    # Foreground work can take as long as it needs. Each reconciliation is
    # time bounded, and only one replay is allowed before leaving it pending.
    while True:
        try:
            status = request()
        except CredentialRequestError:
            raise
        except (CaptureError, OSError) as error:
            detail = str(error)
            status = _observe(transport, request_id, lock_fd, detail)
            if (
                status.status in ("unknown", "interrupted")
                and isinstance(error, RemoteCommandError) and error.returncode == 1
            ):
                # The source CLI reports its own capture/configuration errors
                # as exit 1. The SSH exit status or status query alone cannot
                # tell us that a failed request has no active writer.
                raise CaptureFailed(detail) from error
        else:
            detail = f"the source reports {status.status}"
            if status.status == "busy":
                status = _observe(transport, request_id, lock_fd, "the source reported a busy capture")
            elif status.status == "backlog_full":
                if drained:
                    raise CaptureError(f"capture request {request_id} is pending. The ready spool filled again.")
                drain()
                drained = True
                continue
        if status.status in _COMPLETED:
            return status
        if replayed:
            raise CaptureError(f"capture request {request_id} needs another invocation. {detail}")
        replayed = True


def backup_selectors(config: Config, selector: str | None) -> tuple[str, ...]:
    """Select a fresh backup sequence in configuration declaration order."""
    if selector is not None:
        config.source(selector)
        return (selector,)
    return tuple(f"{name}/{source}" for name, host in config.hosts.items() for source in host.sources)


def run_backups(config: Config, selector: str | None, bandwidth_limit: int | None = None) -> BackupReport:
    """Take a collector-wide lock, resume its journal, and run the selected queue."""
    configured = backup_selectors(config, selector)
    storage = BtrfsStorage(config.storage.path)
    with storage.backup_lock() as (directory, lock_fd):
        journal = BackupJournal(directory)
        journal.sync()
        sequence = journal.load()
        if sequence is None:
            sequence = BackupSequence(configured, selector is not None)
            if sequence.remaining:
                journal.save(sequence)
        elif selector is not None and selector != sequence.remaining[0]:
            current = sequence.remaining[0]
            capture = sequence.capture
            message = f"Resume {current} with katchup backup or katchup backup {current} before starting {selector}."
            row = BackupOutcome(
                current, "pending", capture.request_id if capture else None,
                capture.run_id if capture else None, message,
            )
            return BackupReport(False, (row,), sequence.remaining, sequence.failures)
        elif sequence.single and selector is None:
            current = sequence.remaining[0]
            sequence = replace(sequence, remaining=(current, *(name for name in configured if name != current)), single=False)
            journal.save(sequence)

        rows = []
        previous_failures = sequence.failures
        while sequence.remaining:
            sequence, row = _backup_one(config, storage, journal, sequence, lock_fd, bandwidth_limit)
            rows.append(row)
            if row.status == "pending":
                break
            sequence = BackupSequence(
                sequence.remaining[1:], sequence.single, sequence.failures + (row.status == "failed"),
            )
            journal.save(sequence)
            if selector is not None:
                break
        return BackupReport(
            not sequence.failures and all(row.status == "completed" for row in rows),
            tuple(rows), sequence.remaining, previous_failures,
        )


def _backup_one(
    config: Config, storage: BtrfsStorage, journal: BackupJournal, sequence: BackupSequence,
    lock_fd: int, bandwidth_limit: int | None,
) -> tuple[BackupSequence, BackupOutcome]:
    name = sequence.remaining[0]
    pending = sequence.capture
    collections: list[CollectionResult] = []
    try:
        host, source = config.source(name)
        endpoint = (host.ssh_alias, str(host.spool))
        resumed = pending is not None
        if pending is None:
            pending = PendingCapture(uuid4().hex, *endpoint)
            sequence = replace(sequence, capture=pending)
            journal.save(sequence)
        elif endpoint != (pending.ssh_alias, pending.spool):
            raise CaptureError(f"restore the SSH alias and spool path for {name} to reconcile its journaled request")

        transport = SSHTransport(host, name, bandwidth_limit)
        retention = source.retention or config.retention

        if pending.run_id is None:
            components = source.collector_components

            def request() -> RequestStatus:
                if components:
                    return transport.request_with_credentials(
                        pending.request_id, lock_fd, components, config.collector_credentials.get(name, {}),
                    )
                return transport.request_capture(pending.request_id, lock_fd)

            result = _capture(
                transport, pending.request_id, lock_fd, resumed=resumed,
                drain=lambda: collections.append(collect_source(storage, transport, retention)),
                request=request,
            )
            pending = replace(pending, run_id=result.run_id, manifest_sha256=result.manifest_sha256)
            sequence = replace(sequence, capture=pending)
            journal.save(sequence)
        assert pending.run_id is not None and pending.manifest_sha256 is not None
        collections.append(
            collect_source(storage, transport, retention, expected=(pending.run_id, pending.manifest_sha256))
        )
    except CaptureFailed as error:
        row = BackupOutcome(name, "failed", pending.request_id, error=str(error), collections=tuple(collections))
    except (ConfigError, CaptureError, OSError) as error:
        if pending is None:
            row = BackupOutcome(name, "failed", error=str(error))
        else:
            row = BackupOutcome(name, "pending", pending.request_id, pending.run_id, str(error), tuple(collections))
    else:
        row = BackupOutcome(name, "completed", pending.request_id, pending.run_id, collections=tuple(collections))
    return sequence, row

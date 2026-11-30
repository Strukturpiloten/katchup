"""Durable cursor and request identity for the collector's backup sequence."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from katchup.capture_fs import CaptureError
from katchup.manifest import fsync_directory, write_json
from katchup.run_verification import IDENTIFIER, RUN_ID, SHA256, read_regular


@dataclass(frozen=True)
class PendingCapture:
    request_id: str
    ssh_alias: str
    spool: str
    run_id: str | None = None
    manifest_sha256: str | None = None


@dataclass(frozen=True)
class BackupSequence:
    remaining: tuple[str, ...]
    single: bool
    failures: int = 0
    capture: PendingCapture | None = None


def _selector(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return len(parts) == 2 and all(IDENTIFIER.fullmatch(part) for part in parts)


def _pending(value: dict) -> PendingCapture:
    capture = PendingCapture(**value)
    if not (
        isinstance(capture.request_id, str) and RUN_ID.fullmatch(capture.request_id)
        and isinstance(capture.ssh_alias, str) and capture.ssh_alias
        and isinstance(capture.spool, str) and capture.spool.startswith("/")
        and (
            (capture.run_id is None and capture.manifest_sha256 is None)
            or (
                isinstance(capture.run_id, str) and RUN_ID.fullmatch(capture.run_id)
                and isinstance(capture.manifest_sha256, str) and SHA256.fullmatch(capture.manifest_sha256)
            )
        )
    ):
        raise ValueError
    return capture


class BackupJournal:
    """Access the sequence journal while the caller holds the backup lock."""

    def __init__(self, directory: Path):
        self.path = directory / "sequence.json"

    def sync(self) -> None:
        # A previous invocation can leave a newly renamed journal or newly
        # created directory visible even when the directory sync failed.
        state = self.path.parent
        for directory in (state, state.parent, state.parent.parent):
            try:
                fsync_directory(directory)
            except OSError as error:
                raise CaptureError(f"could not sync backup journal directory {directory}: {error}") from error

    def load(self) -> BackupSequence | None:
        try:
            raw = read_regular(self.path)
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
                raise ValueError
            remaining, single, failures, capture = (
                data[key] for key in ("remaining", "single", "failures", "capture")
            )
            if not (
                isinstance(remaining, list) and remaining and all(_selector(name) for name in remaining)
                and len(set(remaining)) == len(remaining)
                and type(single) is bool and type(failures) is int and failures >= 0
                and (not single or len(remaining) == 1)
            ):
                raise ValueError
            return BackupSequence(tuple(remaining), single, failures, _pending(capture) if capture is not None else None)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise CaptureError(f"invalid backup sequence journal at {self.path}") from None

    def save(self, sequence: BackupSequence) -> None:
        if sequence.remaining:
            temporary = self.path.with_suffix(".tmp")
            temporary.unlink(missing_ok=True)
            write_json(temporary, {"version": 1, **asdict(sequence)})
            temporary.replace(self.path)
        else:
            self.path.unlink(missing_ok=True)
        fsync_directory(self.path.parent)

"""Transfer a constrained MariaDB login inside one SSH capture request."""

import base64
import json
import os
import re
import select
import stat
from contextlib import contextmanager
from enum import StrEnum
from pathlib import PurePosixPath
from time import monotonic

from katchup.capture_fs import CaptureError

MAX_LOGIN = 4096
MAX_FRAME = 128 * 1024
REQUEST_ACTION = "request-v1"
CHALLENGE_KEY = "credential_components"
MEMORY_ERROR = "collector credentials require Linux memfd and accessible /proc/self/fd"
_LOGIN_FORMAT = "expected a MariaDB [client] login file with exactly one user and one password"
_LOGIN_LINE = re.compile(rb"(user|password)[ \t]*=[ \t]*\S.*")


class CredentialRequestError(CaptureError):
    """The collector could not negotiate or supply credentials for this attempt."""


class CredentialScopeMismatch(CaptureError):
    """The source is configured to run without collector credentials."""


class CredentialExchangeError(CaptureError):
    """The source did not receive a valid credential frame."""


class MemoryCredentialsUnavailable(CaptureError):
    """There is no usable in-memory option file in this execution context."""


class CredentialFailure(StrEnum):
    CAPTURE = "capture_failed"
    SCOPE = "scope_mismatch"
    EXCHANGE = "exchange_incomplete"
    MEMORY = "memory_unavailable"


def validate_login(data: bytes) -> bytes:
    """Keep only login options and let MariaDB interpret their values natively."""
    if len(data) > MAX_LOGIN or re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", data):
        raise CaptureError(_LOGIN_FORMAT)
    options = {}
    group = False
    for raw in data.replace(b"\r\n", b"\n").split(b"\n"):
        if b"\r" in raw or len(raw) > 1024:
            raise CaptureError(_LOGIN_FORMAT)
        line = raw.strip(b" \t")
        if not line or line.startswith((b"#", b";")):
            continue
        if line == b"[client]" and not group:
            group = True
            continue
        match = _LOGIN_LINE.fullmatch(line)
        if not group or match is None or match[1] in options:
            raise CaptureError(_LOGIN_FORMAT)
        options[match[1]] = line
    if options.keys() != {b"user", b"password"}:
        raise CaptureError(_LOGIN_FORMAT)
    return b"\n".join((b"[client]", *options.values(), b""))


def load_login(path: PurePosixPath) -> bytes:
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & ~0o600
            ):
                raise CaptureError(
                    "collector credential file must be regular, owned by this account and mode 0600 or stricter"
                )
            return validate_login(stream.read(MAX_LOGIN + 1))
    except OSError:
        raise CaptureError("could not read the collector credential file (symlinks are refused)") from None


def encode_frame(value: object) -> bytes:
    data = json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n"
    if len(data) > MAX_FRAME:
        raise CaptureError("collector credential protocol frame is too large")
    return data


def challenge(selector: str, request_id: str, components: tuple[str, ...]) -> dict:
    return {"selector": selector, "request_id": request_id, CHALLENGE_KEY: list(components)}


def failure_frame(selector: str, request_id: str, failure: CredentialFailure) -> dict[str, str]:
    return {"selector": selector, "request_id": request_id, "error": failure.value}


def read_frame(fd: int, timeout: float | None = None) -> bytes | None:
    """Read one bounded line from an unbuffered protocol pipe, or None on clean EOF."""
    deadline = None if timeout is None else monotonic() + timeout
    data = bytearray()
    while True:
        remaining = None if deadline is None else max(0, deadline - monotonic())
        if not select.select([fd], [], [], remaining)[0]:
            raise CaptureError("timed out waiting for the collector credential protocol")
        chunk = os.read(fd, min(65536, MAX_FRAME - len(data)))
        if not chunk and not data:
            return None
        data.extend(chunk)
        if data.endswith(b"\n") and data.count(b"\n") == 1:
            return bytes(data)
        if not chunk or b"\n" in data or len(data) == MAX_FRAME:
            raise CaptureError("invalid collector credential protocol frame")


def encode_logins(logins: list[bytes]) -> bytes:
    return encode_frame([base64.b64encode(login).decode("ascii") for login in logins])


def read_logins(fd: int, components: tuple[str, ...]) -> dict[str, bytes]:
    frame = read_frame(fd, 30)
    try:
        data = json.loads(frame if frame is not None else b"null")
        if not isinstance(data, list) or len(data) != len(components):
            raise ValueError
        return {
            name: validate_login(base64.b64decode(value, validate=True))
            for name, value in zip(components, data, strict=True)
        }
    except (ValueError, TypeError, RecursionError):
        raise CaptureError("invalid collector credential payload") from None


@contextmanager
def memory_options(login: bytes):
    """Keep the native options in an anonymous Linux file inherited by the dump."""
    try:
        fd = os.memfd_create("katchup-mariadb-login", os.MFD_CLOEXEC)
    except (AttributeError, OSError):
        raise MemoryCredentialsUnavailable(MEMORY_ERROR) from None
    with os.fdopen(fd, "wb") as stream:
        path = f"/proc/self/fd/{fd}"
        try:
            os.fchmod(fd, 0o400)
            os.stat(path)
            stream.write(login)
            stream.flush()
            stream.seek(0)
        except OSError:
            raise MemoryCredentialsUnavailable(MEMORY_ERROR) from None
        yield path, fd

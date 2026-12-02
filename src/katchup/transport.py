"""Read and acknowledge the source spool through a verified SSH connection."""

import json
import os
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from katchup.capture_fs import CaptureError
from katchup.config import Host
from katchup.credentials import (
    CHALLENGE_KEY, MEMORY_ERROR, REQUEST_ACTION, CredentialFailure, CredentialRequestError,
    challenge, encode_logins, failure_frame, load_login, read_frame,
)
from katchup.run_verification import RUN_ID, SHA256, manifest_identity
from katchup.spool import RequestStatus

_SSH = (
    "ssh", "-T",
    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oNoHostAuthenticationForLocalhost=no",
    "-oVerifyHostKeyDNS=no", "-oUpdateHostKeys=no",
    "-oPreferredAuthentications=publickey", "-oPubkeyAuthentication=yes",
    "-oPasswordAuthentication=no", "-oKbdInteractiveAuthentication=no",
    "-oControlPath=none", "-oClearAllForwardings=yes", "-oForwardAgent=no",
    "-oPermitLocalCommand=no", "-oForkAfterAuthentication=no",
    "-oConnectTimeout=15", "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
)


@dataclass(frozen=True)
class RemoteRun:
    run_id: str
    manifest_sha256: str
    captured_at: datetime
    path: PurePosixPath


class RemoteCommandError(CaptureError):
    def __init__(self, message: str, returncode: int):
        super().__init__(message)
        self.returncode = returncode


def _run(
    command: tuple[str, ...], action: str, alias: str, lock_fd: int | None,
    *, timeout: float | None = None,
) -> str:
    env = {**os.environ, "LC_ALL": "C"}
    for key in ("RSYNC_OLD_ARGS", "RSYNC_ICONV", "RSYNC_PARTIAL_DIR"):
        env.pop(key, None)
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace",
            check=True, stdin=subprocess.DEVNULL, env=env,
            pass_fds=() if lock_fd is None else (lock_fd,), timeout=timeout,
        )
    except FileNotFoundError:
        raise CaptureError(f"{command[0]} is required for collection") from None
    except subprocess.TimeoutExpired:
        raise CaptureError(f"{action} via {alias}: timed out") from None
    except subprocess.CalledProcessError as error:
        diagnostic = error.stderr.strip() or f"exit status {error.returncode}"
        if "Host key verification failed" in diagnostic or "HOST IDENTIFICATION HAS CHANGED" in diagnostic:
            diagnostic = f"SSH host key verification failed. {diagnostic}"
        elif "Permission denied (publickey" in diagnostic:
            diagnostic = f"SSH public-key authentication failed. {diagnostic}"
        raise RemoteCommandError(f"{action} via {alias}: {diagnostic}", error.returncode) from None
    return result.stdout


def _remote_path(path: PurePosixPath) -> str:
    # With -s the remote rsync, rather than a shell, expands source wildcards.
    value = str(path)
    if any(char in value for char in "*?["):
        value = "".join(f"\\{char}" if char in "\\*?[" else char for char in value)
    return value + "/"


class SSHTransport:
    def __init__(self, host: Host, selector: str, bandwidth_limit: int | None = None):
        self.alias = host.ssh_alias
        self.selector = selector
        self.ready = host.spool / selector / "ready"
        self.bandwidth_limit = bandwidth_limit

    def _command(self, action: str, *args: str) -> str:
        return shlex.join(("katchup", "capture-spool", action, self.selector, *args, "--output", "json"))

    def _spool(
        self, action: str, lock_fd: int | None, *args: str, timeout: float | None = None,
    ) -> object:
        command = self._command(action, *args)
        options = {} if timeout is None else {"timeout": timeout}
        output = _run(
            (*_SSH, "--", self.alias, command), f"spool {action} for {self.selector}", self.alias,
            lock_fd, **options,
        )
        try:
            return json.loads(output)
        except (ValueError, RecursionError):
            raise CaptureError(f"invalid spool {action} response for {self.selector} via {self.alias}") from None

    def _parse_status(self, result: object, action: str, request_id: str) -> RequestStatus:
        if (
            isinstance(result, dict) and result.get("selector") == self.selector
            and result.get("request_id") == request_id
            and {"status", "run_id", "manifest_sha256"} <= result.keys()
        ):
            status, run_id, checksum = (result.get(key) for key in ("status", "run_id", "manifest_sha256"))
            if status in ("ready", "acknowledged"):
                if (
                    isinstance(run_id, str) and RUN_ID.fullmatch(run_id)
                    and isinstance(checksum, str) and SHA256.fullmatch(checksum)
                ):
                    return RequestStatus(self.selector, request_id, status, run_id, checksum)
            else:
                transient = ("unknown", "busy", "interrupted") if action == "status" else ("busy", "backlog_full")
                if status in transient and run_id is None and checksum is None:
                    return RequestStatus(self.selector, request_id, status)
        raise CaptureError(f"invalid spool {action} response for {self.selector} request {request_id}")

    def request_capture(self, request_id: str, lock_fd: int) -> RequestStatus:
        result = self._spool("request", lock_fd, request_id)
        return self._parse_status(result, "request", request_id)

    def request_with_credentials(
        self, request_id: str, lock_fd: int, components: tuple[str, ...],
        bindings: Mapping[str, PurePosixPath],
    ) -> RequestStatus:
        command = (*_SSH, "-oStdinNull=no", "--", self.alias, self._command(REQUEST_ACTION, request_id))
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                pass_fds=(lock_fd,), env={**os.environ, "LC_ALL": "C"},
            )
        except FileNotFoundError:
            raise CredentialRequestError("ssh is required for collection") from None
        with process:
            try:
                # The source sends one frame before it reads stdin. An older
                # CLI can exit here without ever receiving a credential.
                frame = read_frame(process.stdout.fileno())
                response = self._credential_response(frame)
                payload = None
                if isinstance(response, dict) and CHALLENGE_KEY in response:
                    if response != challenge(self.selector, request_id, components):
                        raise CredentialRequestError(
                            f"collector credential components disagree with the source for {self.selector}"
                        )
                    logins = []
                    for name in components:
                        if name not in bindings:
                            raise CredentialRequestError(
                                f"{self.selector} databases/{name} has no collector credential binding"
                            )
                        try:
                            logins.append(load_login(bindings[name]))
                        except CaptureError as error:
                            raise CredentialRequestError(f"{self.selector} databases/{name}: {error}") from None
                    payload = encode_logins(logins)
                output, _ = process.communicate(input=payload)
                if payload is not None:
                    response = self._credential_response(output)
                if process.returncode:
                    self._credential_failure(
                        request_id, response, process.returncode, negotiated=payload is not None,
                    )
                return self._parse_status(response, "request", request_id)
            finally:
                if process.poll() is None:
                    process.kill()

    def _credential_response(self, data: bytes | None) -> object:
        if not data:
            return None
        try:
            return json.loads(data)
        except (ValueError, RecursionError):
            raise CaptureError(f"invalid credential protocol response from {self.alias}") from None

    def _credential_failure(
        self, request_id: str, response: object, returncode: int, *, negotiated: bool,
    ) -> None:
        frames = {failure: failure_frame(self.selector, request_id, failure) for failure in CredentialFailure}
        if not negotiated and response is None and returncode in (2, 127):
            raise CredentialRequestError(
                f"source {self.selector} did not accept the credential protocol. Check its Katchup version."
            )
        detail = f"credential-enabled capture via {self.alias} exited with status {returncode}"
        if returncode == 1:
            if response == frames[CredentialFailure.SCOPE]:
                raise CredentialRequestError(
                    f"source {self.selector} has no database components with collector credential scope"
                )
            if response == frames[CredentialFailure.EXCHANGE]:
                raise CaptureError(f"credential exchange with {self.alias} did not complete")
            if response == frames[CredentialFailure.MEMORY]:
                raise RemoteCommandError(MEMORY_ERROR, returncode)
            if response == frames[CredentialFailure.CAPTURE]:
                raise RemoteCommandError(detail, returncode)
        # A bare SSH exit status or unexpected frame does not confirm a source-side failure.
        raise CaptureError(detail)

    def capture_status(self, request_id: str, lock_fd: int, *, timeout: float) -> RequestStatus:
        result = self._spool("status", lock_fd, request_id, timeout=timeout)
        return self._parse_status(result, "status", request_id)

    def list_ready(self, lock_fd: int | None = None) -> tuple[RemoteRun, ...]:
        output = self._spool("list", lock_fd)
        if (
            not isinstance(output, dict) or output.get("selector") != self.selector
            or not isinstance(output.get("runs"), list)
        ):
            raise CaptureError(f"invalid ready list for {self.selector}")
        runs = {}
        for entry in output["runs"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("manifest"), dict):
                raise CaptureError(f"invalid ready run for {self.selector}")
            manifest = entry["manifest"]
            run_id = manifest.get("run_id")
            checksum = entry.get("manifest_sha256")
            if (
                not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in runs
                or not isinstance(checksum, str) or not SHA256.fullmatch(checksum)
            ):
                raise CaptureError(f"invalid or duplicate ready run for {self.selector}")
            path = self.ready / run_id
            if entry.get("path") != str(path):
                raise CaptureError(f"ready path disagrees with configured spool for {self.selector} run {run_id}")
            captured = manifest_identity(manifest, self.selector, run_id)
            runs[run_id] = RemoteRun(run_id, checksum, captured, path)
        return tuple(sorted(runs.values(), key=lambda run: (run.captured_at, run.run_id)))

    def pull(self, run: RemoteRun, destination: Path, lock_fd: int) -> None:
        rate = () if self.bandwidth_limit is None else (f"--bwlimit={self.bandwidth_limit}",)
        _run(
            (
                "rsync", "-aHAXXs", "--no-devices", "--no-specials", "--numeric-ids",
                "--modify-window=-1", "--partial", "--checksum", "--delete", "--fsync", *rate,
                "-e", shlex.join(_SSH), "--", f"{self.alias}:{_remote_path(run.path)}", f"{destination}/",
            ),
            f"pull {self.selector} run {run.run_id}", self.alias, lock_fd,
        )

    def acknowledge(self, run_id: str, checksum: str, lock_fd: int) -> None:
        output = self._spool("ack", lock_fd, run_id, checksum)
        if (
            not isinstance(output, dict) or output.get("selector") != self.selector
            or output.get("run_id") != run_id or output.get("acknowledged") is not True
        ):
            raise CaptureError(f"invalid acknowledgement response for {self.selector} run {run_id}")

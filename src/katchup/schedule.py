"""Generate and install a matched pair of systemd user units."""

import os
import shlex
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path

from katchup.shell_setup import Contents, Edit, config_dir, file_data, read_contents
from katchup.spool import directory_lock

SERVICE = "katchup-backup.service"
TIMER = "katchup-backup.timer"
_HEADER = b"# katchup schedule "
_CONTROL_ESCAPES = {chr(code): rf"\x{code:02x}" for code in (*range(1, 32), 127)}
_PATH_ESCAPES = str.maketrans({"\\": r"\\", '"': r'\"', "%": "%%", **_CONTROL_ESCAPES})


def _systemd(*command: str, hint: str) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=30,
            env={**os.environ, "SYSTEMD_COLORS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OSError(f"{shlex.join(command)}: {error}. {hint}") from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
        raise OSError(f"{shlex.join(command)} failed: {detail}\n{hint}")
    return result.stdout


def _exec_path(path: Path) -> str:
    # ExecStart quotes use systemd's C escapes. Double percent signs survive
    # specifier expansion. The command's ':' prefix disables dollar expansion.
    return '"' + str(path.absolute()).translate(_PATH_ESCAPES) + '"'


def _exec_start(executable: Path, config: Path) -> str:
    command = _exec_path(executable)
    if any(c in _CONTROL_ESCAPES or c in "\\\"'*?[]" for c in str(executable)):
        # systemd rejects these characters in the executable itself, but
        # accepts them in arguments. Pass the path as data to a fixed shell
        # command so filenames containing '=' also retain their meaning.
        shell = shutil.which("sh", path=os.defpath)
        if shell is None:
            raise OSError("Install sh or use a launcher path without quotes, backslashes, glob or control characters.")
        command = rf'{_exec_path(Path(shell))} -c "exec \"$@\"" sh {command}'
    return f"ExecStart=:{command} --config {_exec_path(config)} backup\n"


def _managed_header(body: bytes) -> bytes:
    return _HEADER + sha256(body).hexdigest().encode()


def make_schedule(executable: Path, config: Path, expression: str) -> tuple[dict[Path, bytes], str]:
    # Never allow an extra assignment, a continuation, or a specifier in the
    # unit. Leave the calendar grammar and timezone validation to systemd.
    if any(c in expression for c in "\x00\r\n\\%") or not expression.strip():
        raise ValueError("--on-calendar must be a single systemd calendar expression.")
    expression = expression.strip()
    calendar = _systemd(
        "systemd-analyze", "calendar", "--", expression,
        hint="Check --on-calendar and the host's timezone data. Install systemd-analyze if it is missing.",
    )
    executable = executable.absolute()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f"{executable} is unavailable. Invoke the installed Katchup launcher.")
    directory = config_dir() / "systemd/user"
    bodies = {
        SERVICE: (
            "[Unit]\n"
            "Description=Run all configured Katchup backups\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            + _exec_start(executable, config)
        ),
        TIMER: (
            "[Unit]\n"
            "Description=Schedule Katchup backups\n\n"
            "[Timer]\n"
            f"OnCalendar={expression}\n"
            "Persistent=true\n"
            f"Unit={SERVICE}\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        ),
    }
    units = {}
    for name, body in bodies.items():
        data = body.encode()
        units[directory / name] = _managed_header(data) + b"\n" + data
    return units, calendar


def _unit_edit(path: Path, data: bytes) -> Edit:
    before = read_contents(path)
    if before is not None:
        header, _, body = file_data(path, before).partition(b"\n")
        if header != _managed_header(body):
            raise OSError(f"{path} is unmanaged or has been edited. Review and move it before retrying.")
    return Edit(path, before, Contents(data, before.mode if before else 0o644))


def _user_systemctl(*args: str, hint: str) -> str:
    return _systemd("systemctl", "--user", "--no-pager", *args, hint=hint)


def _unit_state(path: Path) -> tuple[Path | None, str]:
    result = _user_systemctl(
        "show", "--property=FragmentPath", "--property=LoadState", path.name,
        hint="Run as the backup account from a session with access to its systemd user manager.",
    )
    properties = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
    fragment = properties.get("FragmentPath")
    return (Path(fragment).resolve() if fragment else None), properties.get("LoadState", "unknown")


def install_units(units: dict[Path, bytes], *, enable: bool) -> None:
    directory = next(iter(units)).parent
    directory.mkdir(parents=True, exist_ok=True)
    with directory_lock(directory.resolve(), blocking=True):
        edits = [_unit_edit(path, data) for path, data in units.items()]
        for path in units:
            current, _ = _unit_state(path)
            if current is not None and current != path.resolve():
                raise OSError(f"The user manager already finds {current}. Review that unit before retrying.")

        try:
            for edit in edits:
                edit.apply()
        except OSError as error:
            raise OSError(f"Unit installation is incomplete. Check the files in {directory} and retry. {error}") from error

        _user_systemctl(
            "daemon-reload",
            hint=f"Units were written to {directory}. Restore access to the user manager and rerun schedule install.",
        )
        for path in units:
            fragment, state = _unit_state(path)
            if fragment != path.resolve():
                raise OSError(
                    f"{path} was written but is not loaded by the user manager. "
                    "Check that XDG_CONFIG_HOME matches the manager's unit search path and retry."
                )
            if state != "loaded":
                raise OSError(f"{path} was written but its load state is {state}. "
                              f"Check 'systemctl --user status {path.name}' and retry.")
        if enable:
            _user_systemctl(
                "enable", "--now", TIMER,
                hint=f"The units are installed. Check 'systemctl --user status {TIMER}' and retry with --enable.",
            )

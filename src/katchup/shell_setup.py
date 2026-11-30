"""Plan and apply user-local shell configuration changes."""

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from fcntl import LOCK_EX, flock
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

import typer
from typer.completion import _get_shell_name


class Shell(StrEnum):
    BASH = "bash"
    ZSH = "zsh"
    FISH = "fish"


def detect_shell(shell: Shell | None) -> Shell:
    if shell is not None:
        return shell
    for candidate in (_get_shell_name(), Path(os.environ.get("SHELL", "")).name):
        if candidate in Shell:
            return Shell(candidate)
    raise ValueError("Could not detect a supported shell. Specify bash, zsh or fish.")


def config_dir() -> Path:
    return _absolute_directory("XDG_CONFIG_HOME", Path.home() / ".config")


def startup_file(shell: Shell) -> Path:
    if shell == Shell.BASH:
        return Path.home() / ".bashrc"
    if shell == Shell.ZSH:
        return _absolute_directory("ZDOTDIR", Path.home()) / ".zshrc"
    return config_dir() / "fish/conf.d/katchup-path.fish"


def _absolute_directory(variable: str, default: Path) -> Path:
    value = os.environ.get(variable)
    path = Path(value) if value else default
    if not path.is_absolute():
        raise ValueError(f"{variable} must be an absolute path.")
    return path


@dataclass(frozen=True)
class Contents:
    data: bytes | Path
    mode: int = 0o600


def read_contents(path: Path) -> Contents | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return Contents(path.readlink())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError(f"{path} must be a regular file owned by you and writable only by you.")
    return Contents(path.read_bytes(), stat.S_IMODE(info.st_mode))


def file_data(path: Path, contents: Contents | None) -> bytes:
    if contents is None:
        return b""
    if isinstance(contents.data, Path):
        raise OSError(f"{path} is a symlink. Review its configuration before continuing.")
    return contents.data


@dataclass(frozen=True)
class Edit:
    path: Path
    before: Contents | None
    after: Contents | None

    @property
    def action(self) -> str:
        if self.before is None:
            return "Create"
        return "Remove" if self.after is None else "Update"

    def apply(self) -> None:
        actual = read_contents(self.path)
        if actual == self.after:
            return
        if actual != self.before:
            raise OSError(f"{self.path} changed after preview. Review it and retry.")
        if self.after is None:
            self.path.unlink()
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(self.after.data, Path):
            self.path.symlink_to(self.after.data)
            return

        with NamedTemporaryFile(dir=self.path.parent, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                pending.write(self.after.data)
                pending.close()
                temporary.chmod(self.after.mode)
                if self.before is None:
                    # Create without replacing a file that appeared after preview.
                    self.path.hardlink_to(temporary)
                else:
                    temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)


def update_block(path: Path, data: bytes, name: str, body: bytes | None) -> bytes:
    start = f"# >>> katchup {name}".encode()
    end = f"# <<< katchup {name}".encode()
    pattern = rb"^" + start + rb" ([0-9a-f]{64})\n(.*?)^" + end + rb"\n"
    matches = list(re.finditer(pattern, data, re.MULTILINE | re.DOTALL))
    markers = sum(line.startswith((start, end)) for line in data.splitlines())
    if markers:
        if markers != 2 or len(matches) != 1 or matches[0][1] != _digest(matches[0][2]):
            raise OSError(f"{path} contains an edited katchup {name} block. Review it before continuing.")
    replacement = start + b" " + _digest(body) + b"\n" + body + end + b"\n" if body is not None else b""
    if matches:
        match = matches[0]
        return data[:match.start()] + replacement + data[match.end():]
    if replacement and data and not data.endswith(b"\n"):
        data += b"\n"
    return data + replacement


def _digest(data: bytes) -> bytes:
    return sha256(data).hexdigest().encode()


def managed_script(path: Path, data: bytes | None, script: bytes, *, legacy: bytes | None = None) -> bytes:
    prefix = b"# katchup completion "
    if data is not None:
        header, _, body = data.partition(b"\n")
        if header != prefix + _digest(body) and data != legacy:
            raise OSError(f"{path} contains an unmanaged or edited completion script. Review it before continuing.")
    return prefix + _digest(script) + b"\n" + script


def apply_edits(edits: list[Edit], prompt: str, *, yes: bool, optional: bool = False) -> bool:
    changes = [edit for edit in edits if edit.before != edit.after]
    if not changes:
        return False
    for edit in changes:
        typer.echo(f"{edit.action} {edit.path}")
    if not yes and not typer.confirm(prompt, default=False):
        if optional:
            return False
        raise typer.Abort()
    # Serialize edits from Katchup commands without leaving a lock file behind.
    directory = os.open(Path.home(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(directory, LOCK_EX)
        for edit in edits:
            if read_contents(edit.path) not in (edit.before, edit.after):
                raise OSError(f"{edit.path} changed after preview. Review it and retry.")
        for edit in changes:
            edit.apply()
    finally:
        os.close(directory)
    return True


@contextmanager
def report_setup_errors() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

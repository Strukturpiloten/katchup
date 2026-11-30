"""Install the standalone launcher and shell PATH configuration."""

import os
import shlex
import sys
import sysconfig
from pathlib import Path

from katchup.shell_setup import (
    Contents,
    Edit,
    Shell,
    file_data,
    read_contents,
    startup_file,
    update_block,
)


def _launcher_edit(bin_dir: Path) -> Edit:
    source = Path(sysconfig.get_path("scripts")) / "katchup"
    if not source.is_file() or not os.access(source, os.X_OK):
        raise OSError(
            f"Console script {source} is unavailable. Run self install from a prepared installation."
        )
    target = bin_dir / "katchup"
    before = read_contents(target)
    after = Contents(source)
    if target == source:
        return Edit(target, before, before)
    if before is not None and before != after:
        raise FileExistsError(f"{target} already exists. Review it or choose a different --bin-dir.")
    return Edit(target, before, after)


def _path_edit(shell: Shell, bin_dir: Path) -> Edit:
    path = startup_file(shell)
    before = read_contents(path)
    if shell == Shell.FISH:
        quoted = "'" + str(bin_dir).replace("\\", "\\\\").replace("'", "\\'") + "'"
        body = f"if not contains -- {quoted} $PATH[1]\n    set -gx PATH {quoted} $PATH\nend\n"
    else:
        quoted = shlex.quote(str(bin_dir))
        body = (
            f'case "${{PATH-}}:" in\n'
            f"    {quoted}:*) ;;\n"
            f'    *) export PATH={quoted}${{PATH:+":$PATH"}} ;;\n'
            f"esac\n"
        )
    data = update_block(path, file_data(path, before), "PATH", body.encode())
    return Edit(path, before, Contents(data, before.mode if before else 0o600))


def install_edits(shell: Shell, bin_dir: Path | None) -> list[Edit]:
    target_bin = (bin_dir if bin_dir is not None else Path.home() / ".local/bin").expanduser().resolve()
    if any(character in str(target_bin) for character in ":\r\n"):
        raise ValueError("--bin-dir cannot contain colons or line breaks.")
    return [_launcher_edit(target_bin), _path_edit(shell, target_bin)]


def require_launcher(shell: Shell) -> None:
    source = Path(sysconfig.get_path("scripts")) / "katchup"
    invoked = Path(sys.argv[0]).absolute()
    for bin_dir in (invoked.parent.resolve(), (Path.home() / ".local/bin").resolve()):
        launcher = bin_dir / "katchup"
        if launcher == source or (launcher.is_symlink() and launcher.readlink() == source):
            path = _path_edit(shell, bin_dir)
            if path.before == path.after:
                return
    raise ValueError(
        f"Set up the standalone command first with uv run --locked katchup self install {shell}."
    )

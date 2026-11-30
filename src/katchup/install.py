"""Expose the prepared, locked installation through a user-local symlink."""

import sysconfig
from os import X_OK, access
from pathlib import Path


def install_launcher(bin_dir: Path) -> Path:
    source = Path(sysconfig.get_path("scripts")) / "katchup"
    if not source.is_file() or not access(source, X_OK):
        raise FileNotFoundError(
            f"Console script {source} is unavailable. Run self install from a prepared installation."
        )
    bin_dir = bin_dir.expanduser().resolve()
    target = bin_dir / "katchup"
    if target == source:
        return target

    bin_dir.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(source)
    except FileExistsError:
        if not target.is_symlink() or target.readlink() != source:
            raise FileExistsError(f"{target} already exists. Choose a different --bin-dir.") from None
    return target

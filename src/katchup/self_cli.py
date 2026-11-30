"""Commands for the standalone Katchup installation."""

from pathlib import Path
from typing import Annotated

import typer

from katchup.completion_cli import install_completion
from katchup.install import install_edits
from katchup.shell_setup import Shell, apply_edits, detect_shell, report_setup_errors

self_app = typer.Typer(help="Manage this installation.", no_args_is_help=True)


@self_app.command()
def install(
    shell: Annotated[Shell | None, typer.Argument(help="Shell to configure. Defaults to the detected shell.")] = None,
    bin_dir: Annotated[Path | None, typer.Option(help="User-local bin directory.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Approve launcher and PATH setup only.")] = False,
) -> None:
    """Set up the user-local command and offer shell completion."""
    with report_setup_errors():
        selected = detect_shell(shell)
        if not apply_edits(install_edits(selected, bin_dir), "Set up the standalone command?", yes=yes):
            typer.echo(f"Launcher and {selected} PATH are already set up.")

        if not yes:
            install_completion(selected, optional=True)
        typer.echo(f"Open a new {selected} terminal, then run katchup --help.")

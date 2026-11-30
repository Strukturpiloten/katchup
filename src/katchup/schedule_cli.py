"""Install or preview the backup host's systemd user timer."""

import sys
from pathlib import Path
from typing import Annotated

import typer

from katchup.schedule import install_units, make_schedule
from katchup.shell_setup import report_setup_errors

schedule_app = typer.Typer(help="Schedule backups with systemd.", no_args_is_help=True)


@schedule_app.command()
def install(
    ctx: typer.Context,
    on_calendar: Annotated[str, typer.Option(help="systemd calendar expression, optionally with a timezone.")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print both units and the next calendar run.")] = False,
    enable: Annotated[bool, typer.Option("--enable", help="Enable and start the timer after installation.")] = False,
) -> None:
    """Install the user service and timer for all configured backups."""
    with report_setup_errors():
        units, calendar = make_schedule(Path(sys.argv[0]), ctx.obj.config_path, on_calendar)
        if dry_run:
            for path, body in units.items():
                typer.echo(f"# {path}")
                typer.echo(body.decode(), nl=False)
                typer.echo()
            typer.echo(calendar, nl=False)
            return

        install_units(units, enable=enable)
        for path in units:
            typer.echo(f"Installed {path}")
        if enable:
            typer.echo("Enabled and started katchup-backup.timer.")

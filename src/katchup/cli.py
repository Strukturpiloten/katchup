"""Console entry point and shared command settings."""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table
from rich.text import Text
from typer.completion import completion_init
from typer.core import TyperGroup

from katchup.backup_cli import backup
from katchup.capture_cli import capture, spool_app
from katchup.collect_cli import collect
from katchup.completion_cli import completion_app, legacy_install, legacy_show
from katchup.config import default_config_path
from katchup.diagnostics import Operation, check_tools
from katchup.plan_cli import plan
from katchup.rendering import OutputFormat, Renderer
from katchup.report_cli import backups, inventory, status
from katchup.restore_cli import restore
from katchup.schedule_cli import schedule_app
from katchup.self_cli import self_app


class AlphabeticalGroup(TyperGroup):
    def list_commands(self, ctx: typer.Context) -> list[str]:
        return sorted(super().list_commands(ctx))


app = typer.Typer(
    name="katchup",
    help="Back up and restore application data.",
    cls=AlphabeticalGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    rich_markup_mode=None,
    pretty_exceptions_show_locals=False,
    add_completion=False,
)
# Keep the completion protocol used by existing scripts when hiding Typer's installer flags.
completion_init()


@dataclass(frozen=True)
class CLIContext:
    config_path: Path
    renderer: Renderer


@app.callback()
def configure(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="KATCHUP_CONFIG", help="Global YAML configuration path."),
    ] = None,
    no_color: Annotated[bool, typer.Option("--no-color", help="Disable output colors.")] = False,
    install_completion: Annotated[
        bool, typer.Option("--install-completion", hidden=True, is_eager=True, callback=legacy_install),
    ] = False,
    show_completion: Annotated[
        bool, typer.Option("--show-completion", hidden=True, is_eager=True, callback=legacy_show),
    ] = False,
) -> None:
    ctx.obj = CLIContext(
        config.expanduser() if config is not None else default_config_path(),
        Renderer(no_color=no_color),
    )


@app.command()
def doctor(
    ctx: typer.Context,
    operation: Annotated[Operation, typer.Argument(help="Operation to check on this host.")],
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Check the external tools required by an operation."""
    checks = check_tools(operation)
    ok = all(check.path is not None for check in checks)
    table = Table(title=f"Prerequisites for {operation}")
    table.add_column("Tool")
    table.add_column("Executable on PATH")
    for check in checks:
        status = Text(check.path) if check.path is not None else Text("Missing", style="bold red")
        table.add_row(check.tool, status)
    ctx.obj.renderer.report(
        output,
        {"operation": operation, "ok": ok, "tools": [asdict(check) for check in checks]},
        table if checks else Text(f"{operation} has no external tool requirements."),
    )
    if not ok:
        raise typer.Exit(1)


app.command()(backup)
app.command()(backups)
app.command()(inventory)
app.command()(status)
app.command()(plan)
app.command()(capture)
app.command()(collect)
app.command()(restore)
app.add_typer(spool_app, name="capture-spool")
app.add_typer(self_app, name="self", cls=AlphabeticalGroup)
app.add_typer(completion_app, name="completion", cls=AlphabeticalGroup)
app.add_typer(schedule_app, name="schedule")

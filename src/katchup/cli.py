"""Console entry point and shared command settings."""

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from katchup.capture_cli import capture, spool_app
from katchup.collect_cli import collect
from katchup.diagnostics import Operation, check_tools
from katchup.install import install_launcher
from katchup.plan_cli import plan
from katchup.rendering import OutputFormat, Renderer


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
)
self_app = typer.Typer(
    help="Manage this installation.",
    cls=AlphabeticalGroup,
    no_args_is_help=True,
)


@dataclass(frozen=True)
class CLIContext:
    config_path: Path
    renderer: Renderer


def default_config_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_home = Path(xdg_config) if xdg_config else Path.home() / ".config"
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "katchup" / "config.yaml"


@app.callback()
def configure(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", envvar="KATCHUP_CONFIG", help="Global YAML configuration path."),
    ] = None,
    no_color: Annotated[bool, typer.Option("--no-color", help="Disable output colors.")] = False,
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


app.command()(plan)
app.command()(capture)
app.command()(collect)
app.add_typer(spool_app, name="capture-spool")
app.add_typer(self_app, name="self")


@self_app.command()
def install(
    ctx: typer.Context,
    bin_dir: Annotated[Path | None, typer.Option(help="User-local bin directory.")] = None,
) -> None:
    """Link the prepared console script into your user-local bin directory."""
    try:
        path = install_launcher(bin_dir if bin_dir is not None else Path.home() / ".local/bin")
    except OSError as exc:
        ctx.obj.renderer.error(str(exc))
        raise typer.Exit(1) from exc
    ctx.obj.renderer.stdout.print(Text(f"Installed {path}"))

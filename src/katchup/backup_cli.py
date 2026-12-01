"""Command-line entry point for the managed backup sequence."""

from dataclasses import asdict
from signal import SIGTERM, getsignal, signal
from typing import Annotated

import typer
from rich.text import Text

from katchup.backup import backup_selectors, run_backups
from katchup.capture_fs import CaptureError
from katchup.completion import complete_selector
from katchup.config import ConfigError, load_config
from katchup.plan import plan_source
from katchup.plan_cli import render_plan
from katchup.rendering import OutputFormat


def _interrupt(_sig, _frame):
    raise KeyboardInterrupt


def _preview(ctx: typer.Context, selector: str | None, output: OutputFormat) -> None:
    renderer = ctx.obj.renderer
    try:
        config = load_config(ctx.obj.config_path)
        plans = [plan_source(config, name) for name in backup_selectors(config, selector)]
    except ConfigError as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None

    collector = {"backend": config.storage.backend, "path": str(config.storage.path)}
    text = Text(
        "Backup dry run. Configured sequence of planned backups, independent of the live journal.\n"
        f"Collector {collector['path']} ({collector['backend']})"
    )
    for plan in plans:
        text.append("\n\nPlanned backup for ")
        text.append(render_plan(plan))
    if not plans:
        text.append("\nNo configured sources.")
    renderer.report(output, {
        "dry_run": True,
        "sequence": "configured",
        "collector": collector,
        "sources": [{"status": "planned", **plan} for plan in plans],
    }, text)


def backup(
    ctx: typer.Context,
    selector: Annotated[
        str | None, typer.Argument(
            help="Source selector (HOST/SOURCE). Defaults to all.", autocompletion=complete_selector,
        )
    ] = None,
    bwlimit: Annotated[int | None, typer.Option(min=1, help="Maximum receive rate in KiB/s.")] = None,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview the configured backup sequence using only YAML."),
    ] = False,
) -> None:
    """Capture over SSH, verify and retain each backup, and acknowledge the source."""
    if dry_run:
        _preview(ctx, selector, output)
        return

    renderer = ctx.obj.renderer
    previous = getsignal(SIGTERM)
    signal(SIGTERM, _interrupt)
    try:
        report = run_backups(load_config(ctx.obj.config_path), selector, bwlimit)
    except (ConfigError, CaptureError, OSError) as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        renderer.error("Backup interrupted. Run backup again to resume the journaled sequence.")
        raise typer.Exit(130) from None
    finally:
        signal(SIGTERM, previous)

    lines = []
    for source in report.sources:
        line = f"{source.selector} {source.status}"
        if source.run_id is not None:
            line += f" run {source.run_id}"
        elif source.request_id is not None:
            line += f" request {source.request_id}"
        if source.error is not None:
            line += f". {source.error}"
        lines.append(line)
    if report.remaining:
        lines.append("Remaining backups  " + ", ".join(report.remaining))
    if report.previous_failures:
        lines.append(f"{report.previous_failures} earlier backups in this sequence failed.")
    renderer.report(output, asdict(report), Text("\n".join(lines) or "No configured sources."))
    if not report.ok:
        raise typer.Exit(1)

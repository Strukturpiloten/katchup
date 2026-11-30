"""Command-line entry point for the managed backup sequence."""

from dataclasses import asdict
from signal import SIGTERM, getsignal, signal
from typing import Annotated

import typer
from rich.text import Text

from katchup.backup import run_backups
from katchup.capture_fs import CaptureError
from katchup.completion import complete_selector
from katchup.config import ConfigError, load_config
from katchup.rendering import OutputFormat


def _interrupt(_sig, _frame):
    raise KeyboardInterrupt


def backup(
    ctx: typer.Context,
    selector: Annotated[
        str | None, typer.Argument(
            help="Source selector (HOST/SOURCE). Defaults to all.", autocompletion=complete_selector,
        )
    ] = None,
    bwlimit: Annotated[int | None, typer.Option(min=1, help="Maximum receive rate in KiB/s.")] = None,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Capture over SSH, verify and retain each backup, and acknowledge the source."""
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

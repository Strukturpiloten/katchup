"""Operator commands for discovering sources and collection progress."""

from collections.abc import Iterator
from dataclasses import asdict
from typing import Annotated

import typer
from rich.text import Text

from katchup.capture_fs import CaptureError
from katchup.config import Config, ConfigError, default_config_path, load_config
from katchup.rendering import OutputFormat
from katchup.reporting import (
    RemoteQueue, backup_history, collection_status, configured_selectors, inventory_hosts,
)


def _completion_config(ctx: typer.Context) -> Config | None:
    path = ctx.find_root().params.get("config")
    try:
        return load_config(path.expanduser() if path is not None else default_config_path())
    except ConfigError:
        return None


def complete_host(ctx: typer.Context, incomplete: str) -> Iterator[str]:
    config = _completion_config(ctx)
    if config is not None:
        yield from (host for host in sorted(config.hosts) if host.startswith(incomplete))


def complete_selector(ctx: typer.Context, incomplete: str) -> Iterator[str]:
    config = _completion_config(ctx)
    if config is not None:
        yield from (name for name in configured_selectors(config) if name.startswith(incomplete))


def _render_remote(remote: RemoteQueue) -> list[str]:
    match remote.state:
        case "retired":
            return ["  Remote queue unavailable for retired source"]
        case "not_checked":
            return ["  Remote queue not checked"]
        case "unknown":
            return [f"  Remote queue unknown. {remote.error}"]
        case "known":
            lines = ["  Remote runs awaiting collection"]
            if remote.pending:
                lines.extend(f"    {run.run_id}  {run.captured_at}" for run in remote.pending)
            else:
                lines.append("    None")
            return lines


def inventory(
    ctx: typer.Context,
    host: Annotated[str | None, typer.Option(help="Filter by host ID.", autocompletion=complete_host)] = None,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """List configured hosts, sources and their components."""
    renderer = ctx.obj.renderer
    try:
        hosts = inventory_hosts(load_config(ctx.obj.config_path), host)
    except ConfigError as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None
    lines = []
    for entry in hosts:
        lines.append(f"Host {entry.host}")
        if not entry.sources:
            lines.append("  No configured sources")
        for source in entry.sources:
            lines.append(f"  {source.selector}")
            lines.append(f"    Files       {', '.join(source.files) or '—'}")
            lines.append(f"    Volumes     {', '.join(source.volumes) or '—'}")
            lines.append(f"    Databases   {', '.join(source.databases) or '—'}")
    renderer.report(output, {"version": 1, "hosts": [asdict(entry) for entry in hosts]},
                    Text("\n".join(lines) or "No configured hosts."))


def backups(
    ctx: typer.Context,
    selector: Annotated[
        str | None, typer.Argument(help="Source selector (HOST/SOURCE).", autocompletion=complete_selector)
    ] = None,
    remote: Annotated[bool, typer.Option(help="Check ready queues on configured source hosts.")] = False,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """List retained local restore points, newest first for each source."""
    renderer = ctx.obj.renderer
    try:
        sources = backup_history(load_config(ctx.obj.config_path), selector, remote)
    except (ConfigError, CaptureError, OSError) as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None
    lines = []
    for source in sources:
        lines.append(source.selector if source.configured else f"{source.selector} (retired)")
        lines.append("  Local restore points")
        if not source.runs:
            lines.append("    None")
        for run in source.runs:
            lines.append(f"    {run.run_id}  {run.captured_at}")
            lines.extend(
                f"      {part['kind']}/{part['name']} ({part['format']})" for part in run.components
            )
        if remote:
            lines.extend(_render_remote(source.remote))
    renderer.report(output, {"version": 1, "sources": [asdict(source) for source in sources]},
                    Text("\n".join(lines) or "No retained restore points."))


def status(
    ctx: typer.Context,
    selector: Annotated[
        str | None, typer.Argument(help="Source selector (HOST/SOURCE).", autocompletion=complete_selector)
    ] = None,
    remote: Annotated[bool, typer.Option(help="Check ready queues on configured source hosts.")] = False,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Show collection success, pending work and the latest failure for each source."""
    renderer = ctx.obj.renderer
    try:
        sources = collection_status(load_config(ctx.obj.config_path), selector, remote)
    except (ConfigError, CaptureError, OSError) as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None
    lines = []
    for source in sources:
        lines.append(source.selector if source.configured else f"{source.selector} (retired)")
        lines.append(f"  Last successful collection   {source.last_successful_collection or 'None recorded'}")
        lines.append(f"  Pending local transfers      {', '.join(source.pending_transfers) or 'None'}")
        lines.append(f"  Pending acknowledgements     {', '.join(source.pending_acknowledgements) or 'None'}")
        failure = source.last_failure
        if failure is None:
            lines.append("  Last failure                 None recorded")
        else:
            lines.append(f"  Last failure                 {failure['failed_at']}  {failure['error']}")
        lines.extend(_render_remote(source.remote))
    renderer.report(output, {"version": 1, "sources": [asdict(source) for source in sources]},
                    Text("\n".join(lines) or "No configured sources or local history."))

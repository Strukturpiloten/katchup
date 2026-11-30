"""Command-line entry point for the collector."""

from dataclasses import asdict
from signal import SIGTERM, getsignal, signal
from typing import Annotated

import typer
from rich.text import Text

from katchup.capture_fs import CaptureError
from katchup.collector import collect_source
from katchup.completion import complete_selector
from katchup.config import ConfigError, load_config
from katchup.rendering import OutputFormat
from katchup.storage import BtrfsStorage
from katchup.transport import SSHTransport


def _interrupt(_sig, _frame):
    raise KeyboardInterrupt


def collect(
    ctx: typer.Context,
    selector: Annotated[
        str | None, typer.Argument(
            help="Source selector (HOST/SOURCE). Defaults to all.", autocompletion=complete_selector,
        )
    ] = None,
    bwlimit: Annotated[int | None, typer.Option(min=1, help="Maximum receive rate in KiB/s.")] = None,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Collect ready runs and apply local retention."""
    renderer = ctx.obj.renderer
    results = []
    lines = []
    previous = getsignal(SIGTERM)
    signal(SIGTERM, _interrupt)
    try:
        config = load_config(ctx.obj.config_path)
        if selector is not None:
            config.source(selector)
        selectors = [selector] if selector is not None else [
            f"{host_id}/{source_id}" for host_id, host in config.hosts.items() for source_id in host.sources
        ]
        storage = BtrfsStorage(config.storage.path)
        for name in selectors:
            host, source = config.source(name)
            try:
                result = collect_source(storage, SSHTransport(host, name, bwlimit), source.retention or config.retention)
            except (CaptureError, OSError) as error:
                results.append({"selector": name, "ok": False, "error": str(error)})
                lines.append(f"{name} failed. {error}")
            else:
                results.append({"selector": name, "ok": True, **asdict(result)})
                lines.append(
                    f"{name} published {len(result.published)}, acknowledged {len(result.acknowledged)}, "
                    f"pruned {len(result.pruned)}."
                )
        ok = all(row["ok"] for row in results)
        renderer.report(output, {"ok": ok, "sources": results}, Text("\n".join(lines) or "No configured sources."))
    except (ConfigError, OSError) as error:
        renderer.error(str(error))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        renderer.error("Collection interrupted. Run collect again to resume.")
        raise typer.Exit(130) from None
    finally:
        signal(SIGTERM, previous)
    if not ok:
        raise typer.Exit(1)

"""Render the plan command through the shared CLI context."""

from typing import Annotated

import typer
from rich.text import Text

from katchup.config import ConfigError, load_config
from katchup.plan import CapturePlan, EndpointPlan, Plan, plan_source
from katchup.rendering import OutputFormat


def _backend(capture: CapturePlan) -> str:
    backend = capture["backend"]
    boundary = capture["subvolume"]
    if "scratch" in capture:
        return f"{backend} ({boundary}, scratch {capture['scratch']})"
    return f"{backend} ({boundary})" if boundary is not None else backend


def _endpoint(endpoint: EndpointPlan) -> str:
    container = endpoint["container"]
    client = f"in container {container}" if container is not None else "on host"
    server = endpoint["host"] or "default host"
    if endpoint["port"] is not None:
        server += f' port {endpoint["port"]}'
    return f"\n          Client {client}\n          Server {server}"


def _render(report: Plan) -> Text:
    text = Text(f'{report["selector"]}\n', style="bold")
    text.append(f'Host {report["ssh_alias"]}\nSpool {report["spool"]}')
    for tree in report["files"]:
        text.append(f'\n\nFiles {tree["name"]}', style="bold")
        text.append(f'\n  Base    {tree["base"]}')
        text.append(f'\n  Create  {tree["create_method"]} via {_backend(tree["capture"])}')
        text.append("\n  Include " + ("\n          ".join(tree["include"]) or "(none)"))
        text.append("\n  Exclude " + ("\n          ".join(tree["exclude"]) or "(none)"))
        text.append(f'\n  Restore {tree["restore_mode"]} at {tree["restore_path"]}')
    for database in report["databases"]:
        text.append(f'\n\nDatabase {database["name"]} ({database["engine"]})', style="bold")
        capture_target = database["create_target"]
        text.append(f'\n  Create  {database["create_method"]} for {capture_target["database"]}')
        if database["options"]:
            text.append(" with " + ", ".join(database["options"]))
        text.append(_endpoint(capture_target))
        restore_target = database["restore_target"]
        text.append(
            f'\n  Restore {database["restore_method"]} for {restore_target["database"]} '
            f'({database["restore_mode"]})'
        )
        text.append(_endpoint(restore_target))
    for volume in report["volumes"]:
        text.append(f'\n\nVolume {volume["name"]} ({volume["engine"]})', style="bold")
        text.append(f'\n  Create  {volume["create_method"]} for {volume["volume"]}')
        if volume["capture"] is not None:
            text.append(f' via {_backend(volume["capture"])}')
        text.append(f'\n  Restore {volume["restore_mode"]} at {volume["restore_volume"]}')
    return text


def plan(
    ctx: typer.Context,
    selector: Annotated[str, typer.Argument(help="Source selector (HOST/SOURCE).")],
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Show configured selections and methods before capture."""
    try:
        report = plan_source(load_config(ctx.obj.config_path), selector)
    except ConfigError as error:
        ctx.obj.renderer.error(str(error))
        raise typer.Exit(1) from None
    ctx.obj.renderer.report(output, report, _render(report))

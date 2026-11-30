"""Plan or explicitly apply restores of one retained run."""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from katchup.capture_fs import CaptureError
from katchup.completion import Selector
from katchup.config import ConfigError, Source, load_config
from katchup.manifest import Component
from katchup.rendering import OutputFormat
from katchup.restore_db import DatabaseRestore
from katchup.restore_tree import TreeRestore, saved_selection
from katchup.restore_volume import VolumeRestore
from katchup.run_verification import verify_run
from katchup.storage import BtrfsStorage, RetainedRun


def _step(
    run: RetainedRun, component: Component, source: Source, private: Path,
) -> tuple[dict, Callable[[], None], tuple[Path, ...]]:
    kind, name = component["kind"], component["name"]
    if not isinstance(component.get("details"), dict):
        raise CaptureError("invalid component details in the saved manifest")
    configured = getattr(source, kind).get(name)
    if configured is None:
        raise CaptureError(f"configure a restore destination for {kind}/{name}")
    if kind == "files":
        artifacts = component["artifacts"]
        if (component["format"] != "filesystem-tree-v1" or len(artifacts) != 1
                or artifacts[0]["type"] != "tree"):
            raise CaptureError("unsupported saved file-tree format")
        target = Path(configured.restore.path)
        mode = configured.restore.mode
        step = TreeRestore(run.path, artifacts[0], saved_selection(component["selection"]),
                           target, mode, private)
        report = {"destination": {"path": str(target)}, "mode": mode, **step.report()}
        return report, step.apply, step.destination.selection.roots
    if kind == "volumes":
        step = VolumeRestore(run.path, component, configured, private)
        return step.report(), step.apply, (step.target,)
    step = DatabaseRestore(run.path, component, configured)
    return step.report(), step.apply, ()


def _restore_run(
    run: RetainedRun, source: Source, private: Path, selected: list[str], apply: bool,
) -> list[dict]:
    verify_run(run.path, run.manifest)
    components = {
        f"{component['kind']}/{component['name']}": component for component in run.manifest["components"]
    }
    if len(selected) != len(set(selected)):
        raise CaptureError("select each component at most once")
    unknown = set(selected).difference(components)
    if unknown:
        raise CaptureError(f"components missing from saved run: {', '.join(sorted(unknown))}")

    results = []
    actions = []
    roots: list[Path] = []
    database_targets = set()
    for identifier, component in components.items():
        if selected and identifier not in selected:
            continue
        row = {"component": identifier, "format": component["format"], "status": "planned"}
        results.append(row)
        try:
            report, action, paths = _step(run, component, source, private)
            row.update(report)
            if any(path.is_relative_to(other) or other.is_relative_to(path)
                   for path in paths for other in roots):
                raise CaptureError("filesystem destination overlaps another selected component")
            roots.extend(paths)
            if component["kind"] == "databases":
                target = report["destination"]
                key = tuple(target[field] for field in ("engine", "container", "host", "port", "database"))
                if key in database_targets:
                    raise CaptureError("database destination overlaps another selected component")
                database_targets.add(key)
            actions.append((row, action))
        except (CaptureError, OSError, KeyError, TypeError, ValueError) as error:
            row.update(status="blocked", error=str(error))

    if not apply:
        return results
    failed = any(row["status"] == "blocked" for row in results)
    for row, action in actions:
        if failed:
            row["status"] = "skipped"
            continue
        try:
            action()
        except (CaptureError, OSError) as error:
            row.update(status="failed", error=str(error), may_have_written=True)
            failed = True
        except KeyboardInterrupt:
            row.update(status="interrupted", error="Restore interrupted. This component may be partially restored.")
            failed = True
        else:
            row["status"] = "completed"
    return results


def _render(report: dict) -> Text:
    lines = [f"Restore {report['selector']} run {report['run']} ({report['mode']})"]
    if "error" in report:
        lines.append(report["error"])
    for result in report["components"]:
        lines.append(f"{result['component']} [{result['status']}] ({result['format']})")
        if "mode" in result:
            lines.append(f"  Mode {result['mode']}")
        for key, value in result.get("destination", {}).items():
            if value is not None:
                lines.append(f"  {key} {value}")
        for change in result.get("writes", []) + result.get("deletions", []):
            action = change["action"]
            location = change.get("path") or change.get("archive") or change["database"]
            lines.append(f"  {action} {location}")
        for path in result.get("manual_artifacts", []):
            lines.append(f"  Manual review {path}")
        if "error" in result:
            lines.append(f"  {result['error']}")
        if result.get("may_have_written"):
            lines.append("  This component may be partially restored.")
    return Text("\n".join(lines))


def restore(
    ctx: typer.Context,
    selector: Selector,
    run: Annotated[str, typer.Option("--run", help="Explicit retained run ID.")],
    component: Annotated[
        list[str] | None, typer.Option("--component", help="Repeat to select KIND/NAME components."),
    ] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Write the planned restore to its destinations.")] = False,
    output: Annotated[OutputFormat, typer.Option(help="Report format.")] = OutputFormat.TEXT,
) -> None:
    """Preview or apply a restore from a retained run."""
    report = {"selector": selector, "run": run, "mode": "apply" if apply else "preview", "components": []}
    ok = False
    try:
        config = load_config(ctx.obj.config_path)
        _, source = config.source(selector)
        storage = BtrfsStorage(config.storage.path)
        with storage.open_run(selector, run) as retained:
            results = _restore_run(retained, source, storage.root, component or [], apply)
        report["components"] = results
        ok = all(row["status"] == ("completed" if apply else "planned") for row in results)
    except (CaptureError, ConfigError, OSError) as error:
        report["error"] = str(error)
    except KeyboardInterrupt:
        report["error"] = "Restore interrupted."
        ctx.obj.renderer.report(output, {"ok": False, **report}, _render(report))
        raise typer.Exit(130) from None
    ctx.obj.renderer.report(output, {"ok": ok, **report}, _render(report))
    if not ok:
        raise typer.Exit(130 if any(row["status"] == "interrupted" for row in report["components"]) else 1)

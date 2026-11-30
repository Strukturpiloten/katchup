"""Build a configuration report with optional source-host volume checks."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from katchup.capture_fs import CaptureError
from katchup.capture_volume import inspect_volume, volume_warning
from katchup.config import VOLUME_METHODS, Capture, Config, DatabaseEndpoint


class CapturePlan(TypedDict):
    backend: str
    subvolume: str | None
    scratch: NotRequired[str]


class FilePlan(TypedDict):
    name: str
    base: str
    include: list[str]
    exclude: list[str]
    create_method: str
    capture: CapturePlan
    restore_mode: str
    restore_path: str


class EndpointPlan(TypedDict):
    database: str
    scope: str
    container: str | None
    host: str | None
    port: int | None


class DatabasePlan(TypedDict):
    name: str
    engine: str
    create_method: str
    create_target: EndpointPlan
    restore_method: str
    restore_target: EndpointPlan
    restore_mode: str
    options: list[str]


class VolumePlan(TypedDict):
    name: str
    engine: str
    volume: str
    create_method: str
    available_methods: list[str]
    capture: CapturePlan | None
    restore_volume: str
    restore_mode: str
    helper_image: NotRequired[str]
    warning: NotRequired[str]
    runtime: NotRequired[dict]


class Plan(TypedDict):
    selector: str
    ssh_alias: str
    spool: str
    files: list[FilePlan]
    databases: list[DatabasePlan]
    volumes: list[VolumePlan]


def _capture(capture: Capture) -> CapturePlan:
    plan: CapturePlan = {
        "backend": capture.backend,
        "subvolume": str(capture.subvolume) if capture.subvolume is not None else None,
    }
    if capture.scratch is not None:
        plan["scratch"] = str(capture.scratch)
    return plan


def _target(endpoint: DatabaseEndpoint) -> EndpointPlan:
    return {
        "database": endpoint.database,
        "scope": endpoint.scope,
        "container": endpoint.container,
        "host": endpoint.host,
        "port": endpoint.port,
    }


def plan_source(config: Config, selector: str, *, check_volumes: bool = False) -> Plan:
    """Describe effective selections and optionally check local engines and volume storage."""
    host, source = config.source(selector)
    volumes: list[VolumePlan] = []
    scratch_roots = tuple(sorted({
        policy.scratch
        for other in host.sources.values()
        for group in (other.files, other.volumes)
        for component in group.values()
        if (policy := component.create.capture) is not None and policy.scratch is not None
    })) if check_volumes else ()
    for name, volume in source.volumes.items():
        entry: VolumePlan = {
            "name": name,
            "engine": volume.engine,
            "volume": volume.name,
            "create_method": volume.create.method,
            "available_methods": list(VOLUME_METHODS[volume.engine]),
            "capture": _capture(volume.create.capture) if volume.create.capture else None,
            "restore_volume": volume.restore.name,
            "restore_mode": volume.restore.mode,
        }
        if volume.create.helper_image:
            entry["helper_image"] = volume.create.helper_image
        if warning := volume_warning(volume):
            entry["warning"] = warning
        if check_volumes:
            try:
                entry["runtime"] = inspect_volume(volume, host.spool, scratch_roots)
            except (CaptureError, OSError) as exc:
                raise CaptureError(f"{selector} volumes/{name}: {exc}") from None
        volumes.append(entry)
    return {
        "selector": selector,
        "ssh_alias": host.ssh_alias,
        "spool": str(host.spool),
        "files": [
            {
                "name": name,
                "base": str(tree.selection.base),
                "include": list(map(str, tree.selection.roots)),
                "exclude": list(map(str, tree.selection.exclusions)),
                "create_method": tree.create.method,
                "capture": _capture(tree.create.capture),
                "restore_mode": tree.restore.mode,
                "restore_path": str(tree.restore.path),
            }
            for name, tree in source.files.items()
        ],
        "databases": [
            {
                "name": name,
                "engine": database.engine,
                "create_method": database.create.method,
                "create_target": _target(database.create.endpoint),
                "restore_method": database.restore.method,
                "restore_target": _target(database.restore.endpoint),
                "restore_mode": database.restore.mode,
                "options": [
                    option
                    for option in ("routines", "events", "globals")
                    if getattr(database.create, option)
                ],
            }
            for name, database in source.databases.items()
        ],
        "volumes": volumes,
    }

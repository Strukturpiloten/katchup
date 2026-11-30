"""Build an offline report from a validated configuration."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from katchup.config import Capture, Config, DatabaseEndpoint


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
    capture: CapturePlan | None
    restore_volume: str
    restore_mode: str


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


def plan_source(config: Config, selector: str) -> Plan:
    """Describe effective selections and methods without reading source or credential files."""
    host, source = config.source(selector)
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
        "volumes": [
            {
                "name": name,
                "engine": volume.engine,
                "volume": volume.name,
                "create_method": volume.create.method,
                "capture": _capture(volume.create.capture) if volume.create.capture else None,
                "restore_volume": volume.restore.name,
                "restore_mode": volume.restore.mode,
            }
            for name, volume in source.volumes.items()
        ],
    }

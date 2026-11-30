"""Check external prerequisites without executing external tools."""

from dataclasses import dataclass
from enum import StrEnum
from shutil import which


class Operation(StrEnum):
    COLLECT = "collect"
    CAPTURE_BTRFS = "capture-btrfs"
    CAPTURE_STAGE = "capture-stage"
    CAPTURE_MARIADB = "capture-mariadb"
    CAPTURE_POSTGRESQL = "capture-postgresql"
    CAPTURE_PODMAN = "capture-podman"
    CAPTURE_DOCKER = "capture-docker"
    SERVE_COLLECTION = "serve-collection"
    RESTORE_MARIADB = "restore-mariadb"
    RESTORE_POSTGRESQL = "restore-postgresql"


_TOOLS = {
    Operation.COLLECT: ("ssh", "rsync", "btrfs"),
    Operation.CAPTURE_BTRFS: ("btrfs",),
    Operation.CAPTURE_STAGE: (),
    Operation.CAPTURE_MARIADB: ("mariadb-dump",),
    Operation.CAPTURE_POSTGRESQL: ("pg_dump", "pg_restore"),
    Operation.CAPTURE_PODMAN: ("podman",),
    Operation.CAPTURE_DOCKER: ("docker",),
    Operation.SERVE_COLLECTION: ("rsync",),
    Operation.RESTORE_MARIADB: ("mariadb",),
    Operation.RESTORE_POSTGRESQL: ("psql", "pg_restore"),
}


@dataclass(frozen=True)
class ToolCheck:
    tool: str
    path: str | None


def check_tools(operation: Operation) -> list[ToolCheck]:
    return [ToolCheck(tool, which(tool)) for tool in _TOOLS[operation]]

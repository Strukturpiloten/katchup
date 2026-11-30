"""Validate the manifest identity and declared layout of a collected run."""

import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import cast

from katchup.capture_fs import CaptureError, open_directory
from katchup.manifest import Artifact, Manifest, digest, verify_artifact

IDENTIFIER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
RUN_ID = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")


def capture_time(value: object) -> datetime:
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            if instant.utcoffset() is not None:
                return instant.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise CaptureError("expected a capture timestamp with a UTC offset")


def read_regular(path: Path) -> bytes:
    with open_directory(path.parent) as directory:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CaptureError(f"expected a regular file at {path}")
            return stream.read()


def manifest_identity(manifest: object, selector: str, run_id: str) -> datetime:
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
        or manifest.get("selector") != selector
        or manifest.get("run_id") != run_id
    ):
        raise CaptureError(f"invalid manifest identity for {selector} run {run_id}")
    started = capture_time(manifest.get("started_at"))
    finished = capture_time(manifest.get("finished_at"))
    if finished < started:
        raise CaptureError(f"invalid capture interval for {selector} run {run_id}")
    return finished


def read_manifest(
    directory: Path, selector: str, run_id: str, expected_digest: str | None = None
) -> tuple[Manifest, str, datetime]:
    raw = read_regular(directory / "manifest.json")
    checksum = digest(raw)
    if expected_digest is not None and checksum != expected_digest:
        raise CaptureError(f"manifest digest mismatch for {selector} run {run_id}")
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError):
        raise CaptureError(f"invalid manifest JSON for {selector} run {run_id}") from None
    captured = manifest_identity(manifest, selector, run_id)
    return cast(Manifest, manifest), checksum, captured


def _declared_path(value: object, parent: PurePosixPath) -> PurePosixPath:
    if isinstance(value, str) and "\0" not in value:
        path = PurePosixPath(value)
        if path.as_posix() == value and ".." not in path.parts and parent in path.parents:
            return path
    raise CaptureError(f"invalid manifest path under {parent}")


def _declared_artifacts(manifest: Manifest) -> dict[PurePosixPath, Artifact | None]:
    leaves: dict[PurePosixPath, Artifact | None] = {PurePosixPath("manifest.json"): None}
    components = manifest.get("components")
    if not isinstance(components, list) or not components:
        raise CaptureError("manifest must declare at least one component")
    seen = set()
    for component in components:
        if not isinstance(component, dict):
            raise CaptureError("invalid manifest component")
        kind, name = component.get("kind"), component.get("name")
        if (
            kind not in ("files", "databases", "volumes")
            or not isinstance(name, str) or not IDENTIFIER.fullmatch(name)
            or not isinstance(component.get("format"), str) or not component["format"]
        ):
            raise CaptureError("invalid manifest component identity")
        if (kind, name) in seen:
            raise CaptureError(f"duplicate manifest component {kind}/{name}")
        seen.add((kind, name))
        artifacts = component.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise CaptureError(f"missing manifest artifacts for {kind}/{name}")
        for artifact in artifacts:
            if (
                not isinstance(artifact, dict)
                or artifact.get("type") not in ("file", "tree")
                or not isinstance(artifact.get("sha256"), str)
                or not SHA256.fullmatch(artifact["sha256"])
                or type(artifact.get("size")) is not int or artifact["size"] < 0
            ):
                raise CaptureError(f"invalid manifest artifact for {kind}/{name}")
            path = _declared_path(artifact.get("path"), PurePosixPath("components", kind, name))
            if path in leaves:
                raise CaptureError(f"duplicate manifest path {path}")
            leaves[path] = artifact
            inventory = artifact.get("inventory")
            if artifact["type"] == "tree":
                path = _declared_path(inventory, PurePosixPath("verification", kind, name))
                if path in leaves:
                    raise CaptureError(f"duplicate manifest path {path}")
                leaves[path] = None
            elif inventory is not None:
                raise CaptureError(f"unexpected inventory for manifest file {path}")
    return leaves


def verify_run(path: Path, manifest: Manifest) -> None:
    leaves = _declared_artifacts(manifest)
    parents = {parent for item in leaves for parent in item.parents}
    if parents.intersection(leaves):
        raise CaptureError("manifest paths overlap")

    def check_layout(parent: Path) -> None:
        with open_directory(parent):
            for entry in parent.iterdir():
                relative = entry.relative_to(path)
                if relative in parents:
                    check_layout(entry)
                elif relative not in leaves:
                    raise CaptureError(f"undeclared run entry {relative}")

    check_layout(path)
    for artifact in leaves.values():
        if artifact is not None:
            try:
                verify_artifact(path, artifact)
            except (KeyError, TypeError, ValueError, RecursionError):
                raise CaptureError(f"invalid inventory for {artifact['path']}") from None

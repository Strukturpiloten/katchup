"""Load and validate the version 1 katchup configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Callable, Mapping, Self

import yaml
from yaml.nodes import MappingNode

from katchup.selection import PathSelection, resolve_selection, source_path


class ConfigError(ValueError):
    """A diagnostic suitable for reporting to an operator."""


@dataclass(frozen=True)
class Retention:
    daily: int
    weekly: int
    monthly: int


@dataclass(frozen=True)
class Storage:
    backend: str
    path: Path


@dataclass(frozen=True)
class Capture:
    backend: str
    subvolume: PurePosixPath | None = None
    scratch: PurePosixPath | None = None


@dataclass(frozen=True)
class FileCreate:
    method: str
    capture: Capture


@dataclass(frozen=True)
class FileRestore:
    mode: str
    path: PurePosixPath


@dataclass(frozen=True)
class FileTree:
    selection: PathSelection
    create: FileCreate
    restore: FileRestore


@dataclass(frozen=True)
class CredentialFile:
    scope: str
    path: PurePosixPath = field(repr=False)


@dataclass(frozen=True)
class DatabaseEndpoint:
    database: str
    container: str | None
    host: str | None
    port: int | None
    user: str | None
    credentials: CredentialFile | None = field(repr=False)

    @property
    def scope(self) -> str:
        return "container" if self.container is not None else "host"


@dataclass(frozen=True)
class DatabaseCreate:
    method: str
    endpoint: DatabaseEndpoint
    routines: bool = False
    events: bool = False
    globals: bool = False
    collector_credentials: bool = False


@dataclass(frozen=True)
class DatabaseRestore:
    method: str
    endpoint: DatabaseEndpoint
    mode: str


@dataclass(frozen=True)
class Database:
    engine: str
    create: DatabaseCreate
    restore: DatabaseRestore


@dataclass(frozen=True)
class VolumeCreate:
    method: str
    capture: Capture | None
    helper_image: str | None = None


@dataclass(frozen=True)
class VolumeRestore:
    name: str
    mode: str


@dataclass(frozen=True)
class Volume:
    engine: str
    name: str
    create: VolumeCreate
    restore: VolumeRestore


@dataclass(frozen=True)
class Source:
    capture: Capture
    files: Mapping[str, FileTree]
    databases: Mapping[str, Database]
    volumes: Mapping[str, Volume]
    retention: Retention | None = None

    @property
    def collector_components(self) -> tuple[str, ...]:
        return tuple(sorted(
            name for name, db in self.databases.items() if db.create.collector_credentials
        ))


@dataclass(frozen=True)
class Host:
    ssh_alias: str
    spool: PurePosixPath
    sources: Mapping[str, Source]


@dataclass(frozen=True)
class Config:
    version: int
    storage: Storage
    retention: Retention
    hosts: Mapping[str, Host]
    collector_credentials: Mapping[str, Mapping[str, PurePosixPath]] = field(
        default_factory=lambda: MappingProxyType({}), repr=False,
    )

    def source(self, selector: str) -> tuple[Host, Source]:
        """Find a host and source by their stable filename-stem/source-key selector."""
        host_id, separator, source_id = selector.partition("/")
        if not separator or not _valid_identity(host_id) or not _valid_identity(source_id):
            raise ConfigError("expected a selector of the form HOST/SOURCE")
        try:
            host = self.hosts[host_id]
            return host, host.sources[source_id]
        except KeyError:
            raise ConfigError(f"unknown source {selector}") from None


class _DuplicateKey(yaml.MarkedYAMLError):
    pass


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        if not isinstance(node, MappingNode):
            raise yaml.MarkedYAMLError(problem_mark=node.start_mark)
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node)
            if not isinstance(key, str):
                raise yaml.MarkedYAMLError(problem_mark=key_node.start_mark)
            if key in keys:
                raise _DuplicateKey(problem_mark=key_node.start_mark)
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


_MISSING = object()
_IDENTITY = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*")


def _valid_identity(value: str) -> bool:
    return _IDENTITY.fullmatch(value) is not None


@dataclass(frozen=True)
class _Node:
    value: object
    location: str

    def error(self, message: str) -> ConfigError:
        return ConfigError(f"{self.location}: {message}")

    def mapping(self, *allowed: str) -> dict:
        if not isinstance(self.value, dict):
            raise self.error("expected a mapping")
        if allowed and self.value.keys() - set(allowed):
            raise self.error(f"unknown field (allowed: {', '.join(allowed)})")
        return self.value

    def get(self, key: str, default: object = _MISSING) -> Self:
        value = self.mapping().get(key, default)
        child = type(self)(value, f"{self.location}.{key}")
        if value is _MISSING:
            raise child.error("required field")
        return child

    def string(self) -> str:
        if not isinstance(self.value, str) or not self.value or not self.value.isprintable():
            raise self.error("expected a non-empty string without control characters")
        return self.value

    def identifier(self) -> str:
        value = self.string()
        if not _valid_identity(value):
            raise self.error("expected an identifier containing letters, digits, _, . or -")
        return value

    def choice(self, *allowed: str) -> str:
        value = self.string()
        if value not in allowed:
            raise self.error(f"expected one of {', '.join(allowed)}")
        return value

    def integer(self, minimum: int, maximum: int | None = None) -> int:
        if type(self.value) is not int or self.value < minimum:
            raise self.error(f"expected an integer of at least {minimum}")
        if maximum is not None and self.value > maximum:
            raise self.error(f"expected an integer of at most {maximum}")
        return self.value

    def boolean(self) -> bool:
        if not isinstance(self.value, bool):
            raise self.error("expected a boolean")
        return self.value

    def items(self, *, nonempty: bool = False) -> tuple[Self, ...]:
        if not isinstance(self.value, list) or (nonempty and not self.value):
            description = "a non-empty list" if nonempty else "a list"
            raise self.error(f"expected {description}")
        return tuple(type(self)(value, f"{self.location}[{i}]") for i, value in enumerate(self.value))

    def path(self, *, base: PurePosixPath | None = None, allow_root: bool = True) -> PurePosixPath:
        value = self.string()
        try:
            path = source_path(value, base=base)
        except ValueError as error:
            raise self.error(str(error)) from None
        if not allow_root and path == PurePosixPath("/"):
            raise self.error("expected a path below the filesystem root")
        return path

    def named[T](self, parse: Callable[[Self], T], *, declaration_order: bool = False) -> Mapping[str, T]:
        entries = {}
        names = self.mapping()
        for name in names if declaration_order else sorted(names):
            if not _valid_identity(name):
                raise self.error("invalid key; expected an identifier")
            entries[name] = parse(self.get(name))
        return MappingProxyType(entries)


def _document(path: Path, label: str) -> _Node:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    except OSError as error:
        raise ConfigError(f"{label}: cannot read configuration ({error.strerror})") from None
    except UnicodeError:
        raise ConfigError(f"{label}: expected UTF-8 YAML") from None
    except yaml.YAMLError as error:
        message = "duplicate YAML key" if isinstance(error, _DuplicateKey) else "invalid YAML"
        mark = getattr(error, "problem_mark", None)
        if mark is not None:
            message += f" at line {mark.line + 1}, column {mark.column + 1}"
        raise ConfigError(f"{label}: {message}") from None
    except (RecursionError, ValueError, OverflowError):
        raise ConfigError(f"{label}: invalid YAML") from None
    return _Node(data, label)


def _version(node: _Node) -> int:
    version = node.get("version")
    if type(version.value) is not int or version.value != 1:
        raise version.error("unsupported configuration version (expected 1)")
    return 1


def _capture(node: _Node) -> Capture:
    fields = node.mapping("backend", "subvolume", "scratch")
    backend = node.get("backend").choice("btrfs", "staging")
    if backend == "btrfs":
        scratch = node.get("scratch").path(allow_root=False) if "scratch" in fields else None
        return Capture(backend, node.get("subvolume").path(), scratch)
    for field in ("subvolume", "scratch"):
        if field in fields:
            raise node.error(f"{field} requires the btrfs capture backend")
    return Capture(backend)


def _capture_override(node: _Node, default: Capture) -> Capture:
    return _capture(node.get("capture")) if "capture" in node.mapping() else default


def _files(node: _Node, capture: Capture, spool: PurePosixPath) -> FileTree:
    fields = node.mapping("path", "include", "exclude", "create", "restore")
    base = node.get("path").path()
    includes = None
    if "include" in fields:
        includes = tuple(item.path(base=base) for item in node.get("include").items(nonempty=True))
    excludes = tuple(item.path(base=base) for item in node.get("exclude", []).items())
    selection = resolve_selection(base, includes, excludes)
    if selection.contains(spool) or any(root.is_relative_to(spool) for root in selection.roots):
        raise node.error(f"selected paths overlap the host spool {spool}")

    create = node.get("create", {})
    create.mapping("method", "capture")
    method = create.get("method", "filesystem").choice("filesystem")
    capture = _capture_override(create, capture)
    if capture.subvolume is not None:
        outside = selection.outside(capture.subvolume)
        if outside:
            paths = ", ".join(map(str, outside))
            raise node.error(f"selected paths outside snapshot boundary {capture.subvolume}: {paths}")

    restore = node.get("restore", {})
    restore.mapping("mode", "path")
    mode = restore.get("mode", "overwrite").choice("overwrite", "mirror")
    destination = restore.get("path", str(base)).path()
    if destination != base and selection.outside(base):
        raise restore.error("cannot remap a file tree with selected roots outside its base")
    return FileTree(selection, FileCreate(method, capture), FileRestore(mode, destination))


_ENDPOINT_FIELDS = ("database", "container", "host", "port", "user", "credentials")


def _endpoint(
    node: _Node, engine: str, *, database: str | None = None, collector_credentials: bool = False,
) -> DatabaseEndpoint:
    fields = node.mapping()
    database_node = node.get("database", _MISSING if database is None else database)
    name = database_node.string()
    if engine == "postgresql" and ("=" in name or name.startswith(("postgresql://", "postgres://"))):
        raise database_node.error("expected a PostgreSQL database name")
    container = node.get("container").identifier() if "container" in fields else None
    host_node = node.get("host", None)
    host = host_node.string() if "host" in fields else None
    if host is not None and any(delimiter in host for delimiter in ("@", "=", "://")):
        raise host_node.error("expected a hostname, IP address or socket directory")
    port = node.get("port").integer(1, 65535) if "port" in fields else None
    user = node.get("user").string() if "user" in fields else None
    credentials = None
    if collector_credentials:
        reference = node.get("credentials")
        reference.mapping("scope")
        if engine != "mariadb" or container is not None or user is not None:
            raise reference.error("collector credentials require host MariaDB capture with user in the login file")
    elif "credentials" in fields:
        reference = node.get("credentials")
        reference.mapping("scope", "path")
        scope = reference.get("scope").choice("host", "container")
        if scope != ("container" if container else "host"):
            raise reference.error("credential scope must match the client execution context")
        credentials = CredentialFile(scope, reference.get("path").path(allow_root=False))
    return DatabaseEndpoint(name, container, host, port, user, credentials)


def _database(node: _Node) -> Database:
    node.mapping("engine", "create", "restore")
    engine = node.get("engine").choice("mariadb", "postgresql")
    create = node.get("create")
    options = ("routines", "events") if engine == "mariadb" else ("globals",)
    create.mapping("method", *_ENDPOINT_FIELDS, *options)
    capture_method = "mariadb-dump" if engine == "mariadb" else "pg_dump"
    collector_credentials = create.get("credentials", {}).get("scope", None).value == "collector"
    capture = DatabaseCreate(
        method=create.get("method", capture_method).choice(capture_method),
        endpoint=_endpoint(create, engine, collector_credentials=collector_credentials),
        collector_credentials=collector_credentials,
        **{option: create.get(option, False).boolean() for option in options},
    )
    restore = node.get("restore", {})
    restore.mapping("mode", "method", *_ENDPOINT_FIELDS)
    restore_method = "mariadb" if engine == "mariadb" else "pg_restore"
    target = DatabaseRestore(
        method=restore.get("method", restore_method).choice(restore_method),
        endpoint=_endpoint(restore, engine, database=capture.endpoint.database),
        mode=restore.get("mode", "require-empty").choice("require-empty", "replace"),
    )
    return Database(engine, capture, target)


VOLUME_METHODS = {"podman": ("podman-export", "filesystem"), "docker": ("filesystem",)}
DEFAULT_DOCKER_HELPER_IMAGE = "debian:bookworm-slim"


def _volume(node: _Node, capture: Capture) -> Volume:
    node.mapping("engine", "name", "create", "restore")
    engine = node.get("engine").choice(*VOLUME_METHODS)
    name = node.get("name").identifier()
    create = node.get("create")
    create.mapping("method", "capture", "helper_image")
    method = create.get("method").choice(*VOLUME_METHODS[engine])
    effective_capture = None
    helper_image = None
    if method == "filesystem":
        effective_capture = _capture_override(create, capture)
        if engine == "docker" and effective_capture.backend != "staging":
            raise create.error("Docker filesystem capture requires the staging backend")
    elif "capture" in create.mapping():
        raise create.error("capture settings require the filesystem method")
    if engine == "docker":
        image = create.get("helper_image", DEFAULT_DOCKER_HELPER_IMAGE)
        helper_image = image.string()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]*", helper_image):
            raise image.error("expected a Docker image reference")
    elif "helper_image" in create.mapping():
        raise create.error("helper_image requires Docker filesystem capture")
    restore = node.get("restore", {})
    restore.mapping("name", "mode")
    modes = ("require-empty", "merge", "overwrite", "mirror") if engine == "podman" else (
        "require-empty", "overwrite", "mirror"
    )
    mode = restore.get("mode", "require-empty").choice(*modes)
    target = VolumeRestore(restore.get("name", name).identifier(), mode)
    return Volume(engine, name, VolumeCreate(method, effective_capture, helper_image), target)


def _retention(node: _Node, defaults: Retention) -> Retention:
    node.mapping("daily", "weekly", "monthly")
    return Retention(
        node.get("daily", defaults.daily).integer(0),
        node.get("weekly", defaults.weekly).integer(0),
        node.get("monthly", defaults.monthly).integer(0),
    )


def _source(node: _Node, spool: PurePosixPath, defaults: Retention) -> Source:
    fields = node.mapping("capture", "files", "databases", "volumes", "retention")
    capture = _capture_override(node, Capture("staging"))
    files = node.get("files", {}).named(lambda entry: _files(entry, capture, spool))
    databases = node.get("databases", {}).named(_database)
    volumes = node.get("volumes", {}).named(lambda entry: _volume(entry, capture))
    if not (files or databases or volumes):
        raise node.error("expected at least one file tree, database or volume")
    retention = _retention(node.get("retention"), defaults) if "retention" in fields else None
    return Source(capture, files, databases, volumes, retention)


def _host(path: Path, host_id: str, retention: Retention) -> Host:
    node = _document(path, f"host {host_id}")
    _version(node)
    node.mapping("version", "ssh_alias", "spool", "sources")
    spool = node.get("spool").path(allow_root=False)
    return Host(
        ssh_alias=node.get("ssh_alias").identifier(),
        spool=spool,
        sources=node.get("sources").named(lambda source: _source(source, spool, retention), declaration_order=True),
    )


def default_config_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_home = Path(xdg_config) if xdg_config else Path.home() / ".config"
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "katchup" / "config.yaml"


def configured_selectors(config: Config) -> dict[str, Host]:
    return {
        f"{host}/{source}": entry
        for host, entry in sorted(config.hosts.items())
        for source in sorted(entry.sources)
    }


def load_config(path: Path) -> Config:
    """Read only the global YAML and referenced host YAML files."""
    node = _document(path, "global config")
    version = _version(node)
    node.mapping("version", "host_files", "storage", "retention", "collector_credentials")
    storage = node.get("storage")
    storage.mapping("backend", "path")
    backend = storage.get("backend").choice("btrfs")
    local = Storage(backend, Path(storage.get("path").path(allow_root=False)))
    policy = _retention(node.get("retention", {}), Retention(7, 4, 12))
    host_paths = {}
    resolved_paths = set()
    for entry in node.get("host_files").items():
        reference = Path(entry.string())
        host_id = reference.stem
        if reference.suffix not in {".yaml", ".yml"} or not _valid_identity(host_id):
            raise entry.error("expected a .yaml or .yml filename with an identifier as its stem")
        if host_id in host_paths:
            raise entry.error(f"duplicate host identity {host_id}")
        host_path = path.parent / reference
        try:
            resolved = host_path.resolve()
        except (OSError, RuntimeError):
            raise entry.error("cannot resolve host configuration file") from None
        if resolved in resolved_paths:
            raise entry.error("duplicate host configuration file")
        host_paths[host_id] = host_path
        resolved_paths.add(resolved)
    hosts = {host_id: _host(host_path, host_id, policy) for host_id, host_path in host_paths.items()}
    config = Config(version, local, policy, MappingProxyType(hosts))
    credentials = node.get("collector_credentials", {})
    bindings = {}
    for selector in credentials.mapping():
        _, source = config.source(selector)
        entry = credentials.get(selector)
        if entry.mapping().keys() - set(source.collector_components):
            raise entry.error("bindings require a database component with collector credential scope")
        bindings[selector] = entry.named(lambda path: path.path(allow_root=False))
    return Config(version, local, policy, config.hosts, MappingProxyType(bindings))

from pathlib import Path, PurePosixPath

import pytest

from katchup.config import ConfigError, load_config
from katchup.plan import plan_source


@pytest.fixture
def documents(tmp_path):
    global_path = tmp_path / "config.yaml"
    global_path.write_text(
        "version: 1\nhost_files: [hosts/demo.yaml]\n"
        "storage: {backend: btrfs, path: /srv/synthetic-history}\n"
        "retention: {daily: 3, weekly: 2, monthly: 1}\n",
        encoding="utf-8",
    )
    hosts = tmp_path / "hosts"
    hosts.mkdir()
    host_path = hosts / "demo.yaml"
    host_path.write_text(
        "version: 1\nssh_alias: first.example.invalid\nspool: /var/lib/synthetic-spool\n"
        "sources:\n  site:\n    files:\n      project:\n        path: /srv/synthetic-site\n",
        encoding="utf-8",
    )
    return global_path, host_path


def test_selector_uses_filename_and_source_key(documents, monkeypatch, tmp_path):
    global_path, host_path = documents
    monkeypatch.chdir(tmp_path / "hosts")
    config = load_config(global_path)
    host, source = config.source("demo/site")
    assert config.storage.path == Path("/srv/synthetic-history")
    assert config.retention.daily == 3
    assert host.ssh_alias == "first.example.invalid"
    assert source.files["project"].selection.roots == (PurePosixPath("/srv/synthetic-site"),)

    host_path.write_text(
        host_path.read_text(encoding="utf-8")
        .replace("first.example.invalid", "second.example.invalid")
        .replace("/srv/synthetic-site", "/var/example"),
        encoding="utf-8",
    )
    plan = plan_source(load_config(global_path), "demo/site")
    assert plan["selector"] == "demo/site"
    assert plan["ssh_alias"] == "second.example.invalid"
    assert plan["files"][0]["base"] == "/var/example"


@pytest.mark.parametrize("selector", ["demo", "demo/site/extra", "../site", "demo/"])
def test_rejects_malformed_selector(documents, selector):
    with pytest.raises(ConfigError, match=r"expected a selector of the form HOST/SOURCE"):
        load_config(documents[0]).source(selector)


def test_hosts_and_sources_keep_declaration_order(documents):
    global_path, host_path = documents
    global_path.write_text(global_path.read_text().replace("[hosts/demo.yaml]", "[hosts/zeta.yaml, hosts/demo.yaml]"))
    host = host_path.read_text()
    (host_path.parent / "zeta.yaml").write_text(host + "  alpha:\n    files:\n      doc: {path: /srv/alpha}\n")
    config = load_config(global_path)
    assert tuple(config.hosts) == ("zeta", "demo")
    assert tuple(config.hosts["zeta"].sources) == ("site", "alpha")


@pytest.mark.parametrize(
    ("target", "before", "after", "message"),
    [
        (0, "version: 1", "version: true", "unsupported configuration version"),
        (1, "version: 1", "version: 2", "unsupported configuration version"),
        (0, "backend: btrfs", "backend: ext4", r"storage.backend: expected one of btrfs"),
        (0, "daily: 3", "daily: -1", r"retention.daily: expected an integer"),
        (0, "[hosts/demo.yaml]", "[hosts/demo.yaml, elsewhere/demo.yml]", "duplicate host identity"),
        (1, "  site:", "  site: {}\n  site:", "duplicate YAML key at line"),
        (1, "      project:", "      project: {}\n      project:", "duplicate YAML key at line"),
        (1, "      project:", "      folder/project:", "invalid key"),
        (1, "      project:", "      true:", "invalid YAML"),
        (1, "  site:", "  site: !!map [test]\n  other:", "invalid YAML"),
        (1, "    files:", "    unknown: test\n    files:", "unknown field"),
        (1, "        path:", "        include: []\n        path:", "expected a non-empty list"),
        (1, "        path:", "        include: null\n        path:", "expected a non-empty list"),
        (1, "        path:", "        include: [../example]\n        path:", "parent traversal"),
        (1, "        path:", "        restore: {mode: replace}\n        path:", "overwrite, mirror"),
    ],
)
def test_rejects_invalid_configuration(documents, target, before, after, message):
    path = documents[target]
    path.write_text(path.read_text(encoding="utf-8").replace(before, after), encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(documents[0])


def test_rejects_path_aliases_for_the_same_host_file(documents):
    global_path, host_path = documents
    host_path.with_stem("alias").symlink_to(host_path)
    global_path.write_text(
        global_path.read_text(encoding="utf-8").replace(
            "[hosts/demo.yaml]", "[hosts/demo.yaml, hosts/alias.yaml]"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="duplicate host configuration file"):
        load_config(global_path)


def test_snapshot_boundary_applies_to_effective_absolute_roots(documents):
    global_path, host_path = documents
    host_path.write_text(
        host_path.read_text(encoding="utf-8")
        + "        include: [assets, /srv/synthetic-site-old/assets]\n"
        + "        create: {capture: {backend: btrfs, subvolume: /srv/synthetic-site}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="outside snapshot boundary") as error:
        load_config(global_path)
    assert "/srv/synthetic-site-old/assets" in str(error.value)
    with host_path.open("a", encoding="utf-8") as stream:
        stream.write("        exclude: [/srv/synthetic-site-old]\n")
    plan = plan_source(load_config(global_path), "demo/site")
    assert plan["files"][0]["include"] == ["/srv/synthetic-site/assets"]
    assert plan["files"][0]["capture"] == {"backend": "btrfs", "subvolume": "/srv/synthetic-site"}


def test_volume_overrides_capture_and_database_credentials_are_independent(documents):
    global_path, host_path = documents
    with host_path.open("a", encoding="utf-8") as stream:
        stream.write(
            "    databases:\n"
            "      records:\n"
            "        engine: postgresql\n"
            "        create:\n"
            "          database: synthetic_records\n"
            "          container: example-db\n"
            "          globals: true\n"
            "          credentials: {scope: container, path: /run/example-capture/pgpass}\n"
            "        restore:\n"
            "          database: synthetic_target\n"
            "          credentials: {scope: host, path: /run/example-restore/pgpass}\n"
            "    volumes:\n"
            "      media:\n"
            "        engine: podman\n"
            "        name: example_media\n"
            "        create:\n"
            "          method: filesystem\n"
            "          capture: {backend: btrfs, subvolume: /srv/synthetic-volume}\n"
            "        restore: {mode: require-empty}\n"
        )
    config = load_config(global_path)
    _, source = config.source("demo/site")
    assert source.capture.backend == "staging"
    assert source.volumes["media"].create.capture.backend == "btrfs"
    database = source.databases["records"]
    assert database.create.endpoint.credentials.path == PurePosixPath("/run/example-capture/pgpass")
    assert database.restore.endpoint.credentials.path == PurePosixPath("/run/example-restore/pgpass")
    report = plan_source(config, "demo/site")
    assert report["databases"][0]["create_target"]["scope"] == "container"
    assert report["databases"][0]["restore_target"]["scope"] == "host"
    assert report["databases"][0]["options"] == ["globals"]
    assert "pgpass" not in repr(report)


@pytest.mark.parametrize(
    ("component", "message"),
    [
        (
            "databases: {db: {engine: mariadb, create: {database: test, globals: true}}}",
            "unknown field",
        ),
        (
            "databases: {db: {engine: postgresql, create: {database: test, method: mariadb-dump}}}",
            "expected one of pg_dump",
        ),
        (
            "databases: {db: {engine: postgresql, create: {database: 'password=synthetic'}}}",
            "expected a PostgreSQL database name",
        ),
        (
            "databases: {db: {engine: postgresql, create: {database: test, container: test, "
            "credentials: {scope: host, path: /run/example-credential}}}}",
            "credential scope must match",
        ),
        (
            "databases: {db: {engine: mariadb, create: {database: test, credentials: "
            "{scope: host, path: relative}}}}",
            "expected an absolute path",
        ),
        (
            "databases: {db: {engine: mariadb, create: {database: test}, "
            "restore: {password: example-inline, mode: replace}}}",
            "unknown field",
        ),
        (
            "volumes: {media: {engine: docker, name: example, create: {method: podman-export}}}",
            "expected one of filesystem",
        ),
        (
            "volumes: {media: {engine: docker, name: example, create: "
            "{method: filesystem, capture: {backend: btrfs, subvolume: /srv/example}}}}",
            "requires the staging backend",
        ),
        (
            "volumes: {media: {engine: podman, name: example, create: "
            "{method: podman-export, capture: {backend: staging}}}}",
            "capture settings require the filesystem method",
        ),
    ],
)
def test_validates_component_and_engine_options(documents, component, message):
    global_path, host_path = documents
    with host_path.open("a", encoding="utf-8") as stream:
        stream.write(f"    {component}\n")
    with pytest.raises(ConfigError, match=message) as error:
        load_config(global_path)
    assert "example-inline" not in str(error.value)
    assert "password=synthetic" not in str(error.value)

import json
from pathlib import Path
from shutil import copytree

import pytest
from typer.testing import CliRunner

from katchup.cli import app

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def example_copy(tmp_path):
    directory = tmp_path / "config"
    copytree(EXAMPLES, directory)
    return directory / "config.yaml", directory / "hosts/demo.yaml"


def test_plan_text_shows_selection_methods_and_exclusions():
    result = runner.invoke(app, [
        "--no-color", "--config", str(EXAMPLES / "config.yaml"), "plan", "demo/site",
    ])
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output
    assert "demo/site" in result.stdout
    assert "/srv/example-site/settings" in result.stdout
    assert "/srv/example-site/content/uploads/previews" in result.stdout
    assert "filesystem via staging" in result.stdout
    assert "podman-export" in result.stdout
    assert "pg_dump" in result.stdout
    assert "example-capture/pgpass" not in result.stdout


def test_plan_json_honors_global_config_environment(monkeypatch):
    monkeypatch.setenv("KATCHUP_CONFIG", str(EXAMPLES / "config.yaml"))
    result = runner.invoke(app, ["plan", "demo/site", "--output", "json"])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["selector"] == "demo/site"
    assert report["files"] == [{
        "name": "project",
        "base": "/srv/example-site",
        "include": ["/srv/example-site/content/uploads", "/srv/example-site/settings"],
        "exclude": ["/srv/example-site/content/uploads/previews"],
        "create_method": "filesystem",
        "capture": {"backend": "staging", "subvolume": None},
        "restore_mode": "overwrite",
        "restore_path": "/srv/example-site",
    }]
    assert report["databases"][0]["create_target"]["scope"] == "container"
    assert report["databases"][0]["restore_target"]["host"] == "/run/example-restore/postgresql"
    assert report["volumes"][0]["capture"] == {
        "backend": "btrfs", "subvolume": "/srv/example-volumes",
    }
    assert "pgpass" not in result.stdout


def test_plan_reports_unknown_source_on_stderr():
    result = runner.invoke(app, [
        "--config", str(EXAMPLES / "config.yaml"), "plan", "demo/absent", "--output", "json",
    ])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "unknown source demo/absent" in result.stderr


def test_plan_reports_invalid_yaml_without_echoing_configuration(example_copy):
    config, host = example_copy
    host.write_text(
        "version: 1\nssh_alias: [synthetic-inline-password\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, [
        "--config", str(config), "plan", "demo/site", "--output", "json",
    ])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "host demo: invalid YAML at line" in result.stderr
    assert "synthetic-inline-password" not in result.stderr


@pytest.mark.parametrize(
    ("spool", "include", "expected_exit"),
    [
        ("/srv/example-site/content/uploads/spool", "[settings, content/uploads]", 1),
        ("/var/lib/example-spool", "[/var/lib/example-spool/run/files]", 1),
        ("/srv/example-site/content/uploads/previews/spool", "[content/uploads]", 0),
        ("/srv/example-site/content/uploads-old/spool", "[content/uploads]", 0),
    ],
)
def test_plan_validates_spool_overlap_after_exclusions(example_copy, spool, include, expected_exit):
    config, host = example_copy
    host.write_text(
        host.read_text(encoding="utf-8")
        .replace("spool: /var/lib/example-katchup/spool", f"spool: {spool}")
        .replace("include: [settings, content/uploads]", f"include: {include}"),
        encoding="utf-8",
    )
    result = runner.invoke(app, ["--config", str(config), "plan", "demo/site", "--output", "json"])
    assert result.exit_code == expected_exit, result.output
    if expected_exit:
        assert result.stdout == ""
        assert f"selected paths overlap the host spool {spool}" in " ".join(result.stderr.split())
    else:
        assert result.stderr == ""
        assert json.loads(result.stdout)["spool"] == spool


def test_plan_distinguishes_database_servers_in_text_and_json(example_copy):
    config, host = example_copy
    host.write_text(
        host.read_text(encoding="utf-8")
        .replace("database: example_records\n", (
            "database: example_records\n"
            "          host: one.example.invalid\n"
            "          port: 5432\n"
        ))
        .replace("database: example_records_recovered\n", "database: example_records\n")
        .replace("host: /run/example-restore/postgresql\n", "host: two.example.invalid\n          port: 6543\n"),
        encoding="utf-8",
    )
    command = ["--config", str(config), "plan", "demo/site"]
    result = runner.invoke(app, [*command, "--output", "json"])
    assert result.exit_code == 0, result.output
    database = json.loads(result.stdout)["databases"][0]
    assert database["create_target"] == {
        "database": "example_records",
        "scope": "container",
        "container": "example-db",
        "host": "one.example.invalid",
        "port": 5432,
    }
    assert database["restore_target"] == {
        "database": "example_records",
        "scope": "host",
        "container": None,
        "host": "two.example.invalid",
        "port": 6543,
    }
    assert "pgpass" not in result.stdout

    result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    report = " ".join(result.stdout.split())
    assert "Client in container example-db Server one.example.invalid port 5432" in report
    assert "Client on host Server two.example.invalid port 6543" in report
    assert "pgpass" not in result.stdout

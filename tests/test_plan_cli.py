import json
from pathlib import Path
from shutil import copytree

from typer.testing import CliRunner

from katchup.cli import app

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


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


def test_plan_reports_invalid_yaml_without_echoing_configuration(tmp_path):
    fixture_dir = tmp_path / "config"
    copytree(EXAMPLES, fixture_dir)
    (fixture_dir / "hosts/demo.yaml").write_text(
        "version: 1\nssh_alias: [synthetic-inline-password\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, [
        "--config", str(fixture_dir / "config.yaml"), "plan", "demo/site", "--output", "json",
    ])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "host demo: invalid YAML at line" in result.stderr
    assert "synthetic-inline-password" not in result.stderr

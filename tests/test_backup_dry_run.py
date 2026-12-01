import json
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from katchup.backup_journal import BackupJournal
from katchup.cli import app
from katchup.storage import BtrfsStorage

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ORDER = ["zeta/site", "zeta/alpha", "alpha/site"]


@pytest.fixture
def preview_config(tmp_path, monkeypatch):
    collector = tmp_path / "unmounted-collector"
    spool = tmp_path / "absent-spool"
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "version": 1,
        "host_files": ["zeta.yaml", "alpha.yaml"],
        "storage": {"backend": "btrfs", "path": str(collector)},
    }))
    host = yaml.safe_load((EXAMPLES / "hosts/demo.yaml").read_text())
    host["spool"] = str(spool)
    for name in ("alpha", "zeta"):
        host["ssh_alias"] = f"{name}.example.invalid"
        if name == "zeta":
            host["sources"]["alpha"] = {"files": {"app": {"path": "/srv/example-app"}}}
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(host, sort_keys=False))

    def unexpected_access(*args, **kwargs):
        pytest.fail("dry run attempted operational access")

    monkeypatch.setattr(subprocess, "Popen", unexpected_access)
    monkeypatch.setattr(BtrfsStorage, "backup_lock", unexpected_access)
    monkeypatch.setattr(BackupJournal, "load", unexpected_access)
    return config, collector, spool


def invoke(config, *args):
    return runner.invoke(
        app, ["--no-color", "--config", str(config), "backup", "--dry-run", *args],
        env={"COLUMNS": "160"},
    )


def test_single_preview_uses_the_offline_plan_and_ignores_pending_backup(preview_config):
    config, collector, spool = preview_config
    journal = collector / ".backup/sequence.json"
    journal.parent.mkdir(parents=True)
    pending = json.dumps({
        "version": 1, "remaining": ["zeta/alpha"], "single": True, "failures": 0,
        "capture": {
            "request_id": "a" * 32, "ssh_alias": "zeta.example.invalid", "spool": str(spool),
        },
    })
    journal.write_text(pending)

    result = invoke(config, "zeta/site", "--output", "json")
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    expected = runner.invoke(app, [
        "--config", str(config), "plan", "zeta/site", "--output", "json",
    ])
    assert expected.exit_code == 0, expected.output
    assert json.loads(result.stdout) == {
        "dry_run": True,
        "sequence": "configured",
        "collector": {"backend": "btrfs", "path": str(collector)},
        "sources": [{"status": "planned", **json.loads(expected.stdout)}],
    }

    text = invoke(config, "zeta/site")
    assert text.exit_code == 0, text.output
    assert "Planned backup for zeta/site" in text.stdout
    assert "zeta/alpha" not in text.stdout
    for output in (result.stdout, text.stdout):
        assert "pgpass" not in output
        assert "example_export" not in output
        assert "example_import" not in output
        assert "a" * 32 not in output
    assert journal.read_text() == pending
    assert sorted(collector.rglob("*")) == [journal.parent, journal]
    assert not spool.exists()


def test_all_previews_follow_yaml_order_with_no_collector_or_spool(preview_config):
    config, collector, spool = preview_config
    result = invoke(config, "--output", "json")
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    sources = json.loads(result.stdout)["sources"]
    assert [source["selector"] for source in sources] == ORDER
    assert all(source["status"] == "planned" for source in sources)

    result = invoke(config)
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert "Configured sequence" in result.stdout
    assert "independent of the live journal" in " ".join(result.stdout.split())
    assert [
        line.removeprefix("Planned backup for ")
        for line in result.stdout.splitlines()
        if line.startswith("Planned backup for ")
    ] == ORDER
    assert f"Collector {collector} (btrfs)" in " ".join(result.stdout.split())
    assert "/srv/example-site/content/uploads/previews" in result.stdout
    assert "filesystem via staging" in result.stdout
    assert "pg_dump" in result.stdout
    assert "podman-export" in result.stdout
    assert not collector.exists()
    assert not spool.exists()


@pytest.mark.parametrize(("selector", "message"), [
    ("zeta", "expected a selector of the form HOST/SOURCE"),
    ("zeta/missing", "unknown source zeta/missing"),
])
def test_preview_rejects_invalid_selectors(preview_config, selector, message):
    config, collector, spool = preview_config
    result = invoke(config, selector, "--output", "json")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert message in result.stderr
    assert not collector.exists()
    assert not spool.exists()


def test_single_preview_validates_all_referenced_yaml(preview_config):
    config, collector, spool = preview_config
    config.with_name("alpha.yaml").write_text("version: [synthetic-secret\n")
    result = invoke(config, "zeta/site", "--output", "json")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "host alpha: invalid YAML" in result.stderr
    assert "synthetic-secret" not in result.stderr
    assert not collector.exists()
    assert not spool.exists()

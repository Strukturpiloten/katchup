import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from katchup import transport
from katchup.cli import app


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 1\nhost_files: [demo.yaml, empty.yaml]\n"
        f"storage: {{backend: btrfs, path: {tmp_path / 'collector'}}}\n"
    )
    example = Path(__file__).resolve().parents[1] / "examples" / "hosts" / "demo.yaml"
    (tmp_path / "demo.yaml").write_text(example.read_text())
    (tmp_path / "empty.yaml").write_text(
        "version: 1\nssh_alias: other.example.invalid\nspool: /var/example\nsources: {}\n"
    )
    return path


def test_inventory_and_empty_history_are_offline(config, monkeypatch):
    def unexpected_ssh(*args):
        pytest.fail("unexpected remote request")

    monkeypatch.setattr(transport, "_run", unexpected_ssh)
    runner = CliRunner()

    def report(*args):
        result = runner.invoke(app, ["--config", str(config), *args, "--output", "json"])
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        return json.loads(result.stdout)

    site = {
        "host": "demo", "sources": [{
            "selector": "demo/site", "files": ["project"], "volumes": ["documents", "static"],
            "databases": ["records"],
        }],
    }
    assert report("inventory") == {"version": 1, "hosts": [site, {"host": "empty", "sources": []}]}
    assert report("inventory", "--host", "demo") == {"version": 1, "hosts": [site]}
    assert report("backups") == {"version": 1, "sources": []}
    assert report("backups", "demo/site")["sources"][0]["runs"] == []
    assert report("status") == {
        "version": 1,
        "sources": [{
            "selector": "demo/site",
            "configured": True,
            "local_state": "known",
            "last_successful_collection": None,
            "pending_transfers": [],
            "pending_acknowledgements": [],
            "last_failure": None,
            "remote": {"state": "not_checked", "pending": None, "error": None},
        }],
    }
    assert not (config.parent / "collector").exists()


def test_remote_backups_include_configured_source_without_local_history(config, monkeypatch):
    calls = []

    def list_empty(command, action, alias, lock_fd):
        assert command[0] == "ssh" and " list " in command[-1]
        assert lock_fd is None
        calls.append(alias)
        return '{"selector": "demo/site", "runs": []}'

    monkeypatch.setattr(transport, "_run", list_empty)
    result = CliRunner().invoke(app, ["--config", str(config), "backups", "--remote", "--output", "json"])
    assert result.exit_code == 0, result.output
    assert calls == ["demo.example.invalid"]
    assert json.loads(result.stdout)["sources"] == [{
        "selector": "demo/site", "configured": True, "runs": [],
        "remote": {"state": "known", "pending": [], "error": None},
    }]
    assert not (config.parent / "collector").exists()


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ("backups demo/s", "demo/site"),
        ("status demo/s", "demo/site"),
        ("plan demo/s", "demo/site"),
        ("capture demo/s", "demo/site"),
        ("collect demo/s", "demo/site"),
        ("capture-spool list demo/s", "demo/site"),
        ("capture-spool ack demo/s", "demo/site"),
        ("inventory --host e", "empty"),
    ],
)
def test_bash_completion_reads_config(config, args, match):
    launcher = Path(sys.executable).with_name("katchup")
    words = f"katchup --config {config} {args}"
    result = subprocess.run(
        [launcher], check=True, text=True, capture_output=True,
        env={
            **os.environ, "_KATCHUP_COMPLETE": "complete_bash",
            "COMP_WORDS": words, "COMP_CWORD": str(len(words.split()) - 1),
        },
    )
    assert result.stdout.splitlines() == [match]
    assert result.stderr == ""
    assert not (config.parent / "collector").exists()

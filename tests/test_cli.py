import json
import subprocess
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from katchup import diagnostics
from katchup.cli import app

runner = CliRunner()


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(flag):
    result = runner.invoke(app, [flag])
    assert result.exit_code == 0
    assert result.stdout.index("  doctor ") < result.stdout.index("  self ")
    nested = runner.invoke(app, ["self", "install", flag])
    assert nested.exit_code == 0
    assert "--bin-dir" in nested.stdout


def test_commands_added_out_of_order_are_sorted(monkeypatch):
    def describe():
        """Describe backups."""

    monkeypatch.setattr(app, "registered_commands", app.registered_commands.copy())
    app.command()(describe)
    result = runner.invoke(app, ["-h"])
    assert result.exit_code == 0
    assert result.stdout.index("  describe ") < result.stdout.index("  doctor ")


def test_no_color(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PATH", "")
    result = runner.invoke(app, ["--no-color", "doctor", "capture-btrfs"])
    assert result.exit_code == 1
    assert "Missing" in result.stdout
    assert "\x1b" not in result.output
    assert "\x1b" not in runner.invoke(app, ["--no-color", "doctor", "-h"]).output


def test_json_diagnostics_report_all_missing_tools(monkeypatch):
    monkeypatch.setattr(diagnostics, "which", {"ssh": "/example/bin/ssh"}.get)
    result = runner.invoke(app, ["doctor", "collect", "--output", "json"])
    assert result.exit_code == 1
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "operation": "collect",
        "ok": False,
        "tools": [
            {"tool": "ssh", "path": "/example/bin/ssh"},
            {"tool": "rsync", "path": None},
            {"tool": "btrfs", "path": None},
        ],
    }


def test_config_path_precedence(monkeypatch, tmp_path):
    def inspect_config(ctx: typer.Context) -> None:
        typer.echo(ctx.obj.config_path)

    monkeypatch.setattr(app, "registered_commands", app.registered_commands.copy())
    app.command()(inspect_config)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("KATCHUP_CONFIG", raising=False)
    default = runner.invoke(app, ["inspect-config"])
    assert default.exit_code == 0
    assert Path(default.stdout.strip()) == tmp_path / "xdg/katchup/config.yaml"

    monkeypatch.setenv("KATCHUP_CONFIG", str(tmp_path / "env.yaml"))
    from_env = runner.invoke(app, ["inspect-config"])
    assert from_env.exit_code == 0
    assert Path(from_env.stdout.strip()) == tmp_path / "env.yaml"

    explicit = runner.invoke(app, ["--config", "explicit.yaml", "inspect-config"])
    assert explicit.exit_code == 0
    assert Path(explicit.stdout.strip()) == Path("explicit.yaml")


def test_completion(monkeypatch):
    monkeypatch.setattr("katchup.shell_setup._get_shell_name", lambda: "bash")
    result = runner.invoke(app, ["completion", "show", "bash"], prog_name="katchup")
    assert result.exit_code == 0
    assert "_KATCHUP_COMPLETE" in result.stdout
    assert "complete -o default -F _katchup_completion katchup" in result.stdout
    legacy = runner.invoke(app, ["--show-completion"], prog_name="katchup")
    assert legacy.exit_code == 0
    assert legacy.stdout == result.stdout


def test_user_launcher_runs_with_empty_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for _ in range(2):
        result = runner.invoke(app, ["self", "install", "bash", "--yes"])
        assert result.exit_code == 0, result.output
    launcher = tmp_path / ".local/bin/katchup"
    assert launcher.is_symlink()
    assert launcher.resolve() == Path(sys.executable).with_name("katchup").resolve()

    result = subprocess.run(
        [
            launcher,
            "--config",
            tmp_path / "config.yaml",
            "doctor",
            "capture-stage",
            "--output",
            "json",
        ],
        cwd=tmp_path,
        env={"PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert json.loads(result.stdout) == {"operation": "capture-stage", "ok": True, "tools": []}


def test_user_launcher_preserves_existing_executable(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    launcher = tmp_path / "katchup"
    launcher.write_text("preexisting")
    result = runner.invoke(app, ["self", "install", "bash", "--bin-dir", str(tmp_path), "--yes"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "already exists" in result.stderr
    assert launcher.read_text() == "preexisting"
    assert not (tmp_path / ".bashrc").exists()

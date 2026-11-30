import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from katchup import schedule
from katchup.cli import app


@pytest.fixture
def setup(tmp_path, monkeypatch):
    executable = tmp_path / r'bin $PATH %n "quoted" \ name' / "katchup"
    executable.parent.mkdir()
    executable.symlink_to("/bin/true")
    monkeypatch.setattr("sys.argv", [str(executable)])
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("KATCHUP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    return executable


@pytest.fixture
def manager(monkeypatch, setup):
    calls = []

    def control(*args, hint):
        calls.append(args)
        if args[0] == "show":
            path = setup.parent.parent / "xdg/systemd/user" / args[-1]
            return f"FragmentPath={path}\nLoadState=loaded\n" if path.exists() else "LoadState=not-found\n"
        return ""

    monkeypatch.setattr(schedule, "_user_systemctl", control)
    monkeypatch.setattr(schedule, "_systemd", lambda *args, **kwargs: "Next elapse: tomorrow\n")
    return calls


def install(*args, expression="daily", config=()):
    return CliRunner().invoke(
        app, [*config, "schedule", "install", "--on-calendar", expression, *args],
    )


def test_preview_is_read_only_even_with_enable(setup, manager):
    config = 'config $HOME %n "quoted" \\ name.yaml'
    result = install("--dry-run", "--enable", config=("--config", config))
    assert result.exit_code == 0, result.output
    assert manager == []
    assert not Path("xdg").exists()
    assert f' sh "{setup.parent.parent}/bin $PATH %%n \\"quoted\\" \\\\ name/katchup"' in result.stdout
    assert ' --config "' + str(setup.parent.parent) + '/config $HOME %%n \\"quoted\\" \\\\ name.yaml" backup' in result.stdout
    assert "Next elapse: tomorrow" in result.stdout
    assert "Type=oneshot" in result.stdout
    assert "Persistent=true" in result.stdout
    assert "Unit=katchup-backup.service" in result.stdout


def test_default_and_environment_config_paths(setup, manager, monkeypatch):
    root = setup.parent.parent
    assert f'--config "{root}/xdg/katchup/config.yaml"' in install("--dry-run").stdout
    monkeypatch.setenv("KATCHUP_CONFIG", "env.yaml")
    assert f'--config "{root}/env.yaml"' in install("--dry-run").stdout
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("KATCHUP_CONFIG")
    assert f'--config "{Path.home()}/.config/katchup/config.yaml"' in install("--dry-run").stdout


def test_execstart_runs_launcher_with_brackets_and_equals(tmp_path, manager):
    executable = tmp_path / "backup [env=prod]" / "katchup"
    executable.parent.mkdir()
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    executable.chmod(0o700)
    config = tmp_path / "backup config.yaml"
    units, _ = schedule.make_schedule(executable, config, "daily")
    service = next(data.decode() for path, data in units.items() if path.name == schedule.SERVICE)
    line = next(line for line in service.splitlines() if line.startswith("ExecStart=:"))
    # This fixture uses the common subset of systemd and shell word quoting.
    # The opt-in user-manager test also runs the unit with systemd's parser.
    command = shlex.split(line.removeprefix("ExecStart=:"))
    result = subprocess.run(command, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["--config", str(config), "backup"]


def test_install_reloads_only_and_identical_install_can_enable(manager):
    directory = Path("xdg/systemd/user")
    result = install()
    assert result.exit_code == 0, result.output
    service = directory / schedule.SERVICE
    timer = directory / schedule.TIMER
    assert manager.count(("daemon-reload",)) == 1
    assert not any(args[0] == "enable" for args in manager)
    inodes = [path.stat().st_ino for path in (service, timer)]
    result = install("--enable")
    assert result.exit_code == 0, result.output
    assert [path.stat().st_ino for path in (service, timer)] == inodes
    assert manager[-1] == ("enable", "--now", schedule.TIMER)
    result = install(expression="weekly")
    assert result.exit_code == 0, result.output
    assert "OnCalendar=weekly\n" in timer.read_text()
    assert service.stat().st_ino == inodes[0]


@pytest.mark.parametrize("kind", ["unmanaged", "symlink", "edited"])
def test_preserves_conflicting_units_and_leaves_pair_unmodified(manager, kind):
    directory = Path("xdg/systemd/user")
    directory.mkdir(parents=True)
    timer = directory / schedule.TIMER
    unrelated = directory / "other.timer"
    unrelated.write_text("operator file")
    if kind == "edited":
        assert install().exit_code == 0
        with timer.open("a") as unit:
            unit.write("# local edit\n")
    elif kind == "symlink":
        timer.symlink_to(unrelated.name)
    else:
        timer.write_text("[Timer]\nOnCalendar=weekly\n")
    contents = timer.read_bytes()
    service = directory / schedule.SERVICE
    before = service.read_bytes() if service.exists() else None
    manager.clear()

    result = install("--enable", config=("--config", "another.yaml"))

    assert result.exit_code == 1
    assert schedule.TIMER in result.stderr
    assert timer.read_bytes() == contents
    assert timer.is_symlink() == (kind == "symlink")
    assert unrelated.read_text() == "operator file"
    assert (service.read_bytes() if service.exists() else None) == before
    assert manager == []


@pytest.mark.parametrize("operation", ["daemon-reload", "enable"])
def test_reports_incomplete_manager_steps(manager, monkeypatch, operation):
    control = schedule._user_systemctl

    def failing(*args, hint):
        if args[0] == operation:
            raise OSError(hint)
        return control(*args, hint=hint)

    monkeypatch.setattr(schedule, "_user_systemctl", failing)
    result = install("--enable")
    assert result.exit_code == 1
    assert ("rerun schedule install" if operation == "daemon-reload" else "retry with --enable") in result.stderr
    assert (Path("xdg/systemd/user") / schedule.TIMER).is_file()
    assert "Enabled and started" not in result.output


def test_refuses_to_shadow_an_existing_unit_from_another_directory(manager, monkeypatch):
    control = schedule._user_systemctl

    def other_unit(*args, hint):
        if args[0] == "show" and args[-1] == schedule.TIMER:
            return f"FragmentPath=/etc/systemd/user/{schedule.TIMER}\nLoadState=loaded\n"
        return control(*args, hint=hint)

    monkeypatch.setattr(schedule, "_user_systemctl", other_unit)
    result = install("--enable")
    assert result.exit_code == 1
    assert f"/etc/systemd/user/{schedule.TIMER}" in result.stderr
    assert list(Path("xdg/systemd/user").iterdir()) == []
    assert not any(args[0] == "enable" for args in manager)


def test_reports_when_manager_cannot_find_installed_units(manager, monkeypatch):
    def control(*args, hint):
        manager.append(args)
        return "LoadState=not-found\n"

    monkeypatch.setattr(schedule, "_user_systemctl", control)
    result = install("--enable")
    assert result.exit_code == 1
    assert "XDG_CONFIG_HOME matches the manager's unit search path" in result.stderr
    assert (Path("xdg/systemd/user") / schedule.TIMER).is_file()
    assert not any(args[0] == "enable" for args in manager)


@pytest.mark.parametrize("expression", ["daily\nUnit=other.service", "daily\\", " "])
def test_rejects_non_calendar_directive_content(manager, expression):
    result = install(expression=expression)
    assert result.exit_code == 1
    assert "single systemd calendar expression" in result.stderr
    assert not Path("xdg").exists()


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="requires systemd-analyze")
def test_real_systemd_calendar_and_unit_verification(setup):
    source = "Mon..Fri *-*-* 02:00:00 Europe/Berlin"
    units, report = schedule.make_schedule(setup, Path("config %n $HOME.yaml"), source)
    assert source in report
    invalid = install("--dry-run", expression="daily Not/A_Timezone")
    assert invalid.exit_code == 1
    assert "Check --on-calendar" in invalid.stderr
    assert not Path("xdg").exists()
    for path, data in units.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    runtime = Path("runtime").absolute()
    runtime.mkdir(mode=0o700)
    result = subprocess.run(
        ["systemd-analyze", "--user", "verify", *units],
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "XDG_RUNTIME_DIR": str(runtime)},
    )
    assert result.returncode == 0, result.stderr
    assert "katchup-backup" not in result.stderr

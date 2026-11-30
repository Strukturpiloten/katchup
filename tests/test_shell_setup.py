import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from katchup.cli import app

RUNNER = CliRunner()
SCRIPTS = {
    "bash": "katchup/completion.bash",
    "zsh": "katchup/completion.zsh",
    "fish": "fish/completions/katchup.fish",
}


@pytest.fixture
def operator(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config with spaces"))
    monkeypatch.setenv("ZDOTDIR", str(home / "zsh config"))
    monkeypatch.delenv("KATCHUP_CONFIG", raising=False)
    return home


def _invoke(*args, input=None, code=0):
    result = RUNNER.invoke(app, args, input=input, prog_name="katchup")
    assert result.exit_code == code, result.output
    return result


@pytest.mark.parametrize("shell", SCRIPTS)
def test_install_and_remove_in_real_shell(operator, shell, tmp_path, monkeypatch):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is unavailable")
    xdg = Path(os.environ["XDG_CONFIG_HOME"])
    startup = {
        "bash": operator / ".bashrc",
        "zsh": Path(os.environ["ZDOTDIR"]) / ".zshrc",
        "fish": xdg / "fish/conf.d/katchup-path.fish",
    }[shell]
    startup.parent.mkdir(parents=True, exist_ok=True)
    startup.write_bytes(b"# existing user configuration\n")
    startup.chmod(0o640)
    configured = Path(__file__).resolve().parents[1] / "examples"
    monkeypatch.setenv("KATCHUP_CONFIG", str(configured / "config.yaml"))
    target_bin = operator / "custom bin's"
    launcher = target_bin / "katchup"
    completion = xdg / SCRIPTS[shell]
    earlier_bin = operator / "earlier bin"
    earlier_bin.mkdir()
    shadow = earlier_bin / "katchup"
    shadow.write_text("#!/bin/sh\nexit 42\n")
    shadow.chmod(0o700)

    unavailable = _invoke("completion", "install", shell, "--yes", code=1)
    assert "uv run --locked katchup self install" in unavailable.stderr
    assert not completion.exists()
    declined = _invoke("self", "install", shell, "--bin-dir", str(target_bin), input="y\nn\n")
    assert str(launcher) in declined.stdout
    assert str(startup) in declined.stdout
    assert str(completion) in declined.stdout
    assert not completion.exists()

    _invoke("self", "install", shell, "--bin-dir", str(target_bin), input="y\n")
    before = {path: path.stat().st_mtime_ns for path in (startup, completion, launcher)}
    repeated = _invoke("self", "install", shell, "--bin-dir", str(target_bin))
    assert "already set up" in repeated.stdout
    assert "already installed" in repeated.stdout
    assert before == {path: path.stat().st_mtime_ns for path in before}

    complete = {
        "bash": "COMP_WORDS=(katchup plan demo/s); COMP_CWORD=2; "
                "_katchup_completion katchup; printf '%s\\n' \"${COMPREPLY[@]}\"",
        "zsh": "[[ ${_comps[katchup]} == _katchup_completion ]] || exit 1; "
               "words=(katchup plan demo/s); CURRENT=3; "
               "_arguments() { print -r -- \"$@\"; }; _katchup_completion",
        "fish": "complete -C 'katchup plan demo/s'",
    }[shell]
    verified = subprocess.run(
        [executable, "-ic", "command -v katchup && katchup --help && " + complete],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{earlier_bin}:{target_bin}:/usr/bin:/bin", "TERM": "xterm"},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=15,
    )
    assert str(launcher) in verified.stdout.splitlines()
    assert "Usage: katchup " in verified.stdout
    assert "demo/site" in verified.stdout

    named_install = subprocess.run(
        [launcher, "completion", "install", shell, "--yes"], cwd=tmp_path,
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert "already installed" in named_install.stdout
    with startup.open("ab") as stream:
        stream.write(b"# user edit outside managed blocks\n")
    _invoke("completion", "uninstall", shell, "--yes")
    _invoke("completion", "uninstall", shell, "--yes")
    assert not completion.exists()
    assert launcher.is_symlink()
    assert b"# existing user configuration\n" in startup.read_bytes()
    assert startup.read_bytes().endswith(b"# user edit outside managed blocks\n")
    assert b"katchup PATH" in startup.read_bytes()
    assert startup.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("shell", SCRIPTS)
def test_upgrade_framework_completion(operator, monkeypatch, shell):
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("ZDOTDIR")
    monkeypatch.setattr("katchup.shell_setup._get_shell_name", lambda: None)
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    legacy = operator / {
        "bash": ".bash_completions/katchup.sh",
        "zsh": ".zfunc/_katchup",
        "fish": ".config/fish/completions/katchup.fish",
    }[shell]
    legacy.parent.mkdir(parents=True)
    script = _invoke("completion", "show", shell).stdout
    legacy.write_text(script if shell == "fish" else script.rstrip("\n"))
    old_zshrc = "fpath+=~/.zfunc; autoload -Uz compinit; compinit\nzstyle ':completion:*' menu select\n"
    if shell == "bash":
        (operator / ".bashrc").write_text(f"# unrelated\nsource '{legacy}'\n")
    elif shell == "zsh":
        (operator / ".zshrc").write_text(old_zshrc)
    _invoke("self", "install", "--yes")
    _invoke("--install-completion", input="y\n")
    managed = operator / ".config" / SCRIPTS[shell]
    assert managed.read_text().startswith("# katchup completion ")
    if legacy != managed:
        assert not legacy.exists()
    if shell == "bash":
        assert str(legacy) not in (operator / ".bashrc").read_text()
    elif shell == "zsh":
        assert (operator / ".zshrc").read_text().startswith(old_zshrc)
    _invoke("completion", "uninstall", "--yes")
    assert not managed.exists()


def test_preserve_edited_managed_files(operator):
    _invoke("self", "install", "bash", input="y\ny\n")
    startup = operator / ".bashrc"
    completion = Path(os.environ["XDG_CONFIG_HOME"]) / SCRIPTS["bash"]
    before = startup.read_bytes()
    with completion.open("ab") as stream:
        stream.write(b"# manually edited\n")
    edited = completion.read_bytes()
    _invoke("completion", "uninstall", "bash", "--yes", code=1)
    assert completion.read_bytes() == edited
    assert startup.read_bytes() == before

    startup.write_bytes(before.replace(b"export PATH", b"export OTHER"))
    edited_rc = startup.read_bytes()
    _invoke("self", "install", "bash", "--yes", code=1)
    assert startup.read_bytes() == edited_rc


@pytest.mark.parametrize("include_standard_hook", [False, True])
def test_preserve_legacy_bash_completion_with_custom_hook(operator, include_standard_hook):
    legacy = operator / ".bash_completions/katchup.sh"
    legacy.parent.mkdir()
    script = _invoke("completion", "show", "bash").stdout.rstrip("\n")
    legacy.write_text(script)
    startup = operator / ".bashrc"
    hook = 'source "$HOME/.bash_completions/katchup.sh"\n'
    if include_standard_hook:
        hook += f"source '{legacy}'\n"
    startup.write_text(hook)
    _invoke("self", "install", "bash", "--yes")
    original = startup.read_bytes()

    for action in ("install", "uninstall"):
        result = _invoke("completion", action, "bash", "--yes", code=1)
        assert "unambiguous Typer startup hook" in result.stderr
        assert str(legacy) in result.stderr
        assert legacy.read_text() == script
        assert startup.read_bytes() == original
        assert not (Path(os.environ["XDG_CONFIG_HOME"]) / SCRIPTS["bash"]).exists()

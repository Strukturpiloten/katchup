"""Install and remove completion scripts while retaining Typer's shell protocol."""

import shlex
from pathlib import Path
from typing import Annotated

import typer
from typer.completion import get_completion_script

from katchup.install import require_launcher
from katchup.shell_setup import (
    Contents,
    Edit,
    Shell,
    apply_edits,
    config_dir,
    detect_shell,
    file_data,
    managed_script,
    read_contents,
    report_setup_errors,
    startup_file,
    update_block,
)

completion_app = typer.Typer(help="Manage shell completion.", no_args_is_help=True)
DetectedShell = Annotated[Shell | None, typer.Argument(help="Shell. Defaults to the detected shell.")]
Approve = Annotated[bool, typer.Option("--yes", help="Approve the proposed completion changes.")]


def _script(shell: Shell) -> str:
    return get_completion_script(prog_name="katchup", complete_var="_KATCHUP_COMPLETE", shell=shell)


def _legacy_edit(shell: Shell, script: bytes) -> Edit | None:
    if shell == Shell.FISH:
        # Typer ignores XDG_CONFIG_HOME. Leave that location alone when Fish uses a different one.
        return None
    legacy = Path.home() / (".bash_completions/katchup.sh" if shell == Shell.BASH else ".zfunc/_katchup")
    before = read_contents(legacy)
    if before is None:
        return None
    if file_data(legacy, before) != script.removesuffix(b"\n"):
        raise OSError(f"{legacy} contains an edited or unrecognized legacy script. Review it before continuing.")
    return Edit(legacy, before, None)


def _completion_edits(shell: Shell, *, install: bool) -> list[Edit]:
    script = (_script(shell) + "\n").encode()
    if shell == Shell.FISH:
        script_path = config_dir() / "fish/completions/katchup.fish"
    else:
        script_path = config_dir() / "katchup" / f"completion.{shell}"

    before = read_contents(script_path)
    managed = managed_script(
        script_path, file_data(script_path, before) if before is not None else None, script,
        legacy=script if shell == Shell.FISH else None,
    )
    script_edit = Edit(script_path, before, Contents(managed, before.mode if before else 0o600) if install else None)
    if shell == Shell.FISH:
        return [script_edit]

    legacy_edit = _legacy_edit(shell, script)
    rc_path = startup_file(shell)
    rc_before = read_contents(rc_path)
    rc_data = file_data(rc_path, rc_before)
    if legacy_edit is not None and shell == Shell.BASH:
        legacy_path = str(legacy_edit.path).encode()
        source_line = b"source '" + legacy_path + b"'"
        lines = rc_data.splitlines(keepends=True)
        remaining = [line for line in lines if line.rstrip(b"\r\n") != source_line]
        filename = legacy_edit.path.name.encode()
        # A generated script alone does not establish how it is sourced.
        has_other_reference = any(filename in line for line in remaining if not line.lstrip().startswith(b"#"))
        if remaining == lines or has_other_reference:
            raise OSError(
                f"Could not identify an unambiguous Typer startup hook in {rc_path} for {legacy_edit.path}. "
                "Review the legacy script and any custom source lines before continuing."
            )
        rc_data = b"".join(remaining)
    quoted = shlex.quote(str(script_path))
    body = ""
    if shell == Shell.ZSH:
        body = (
            "if ! (( $+functions[compdef] )); then\n"
            "    autoload -Uz compinit\n"
            "    compinit\n"
            "fi\n"
        )
    body += f"if [ -r {quoted} ]; then\n    source {quoted}\nfi\n"
    rc_data = update_block(rc_path, rc_data, "completion", body.encode() if install else None)
    rc_after = Contents(rc_data, rc_before.mode if rc_before else 0o600) if rc_before or rc_data else None
    rc_edit = Edit(rc_path, rc_before, rc_after)

    edits = [script_edit, rc_edit] if install else [rc_edit, script_edit]
    if legacy_edit is not None:
        edits.append(legacy_edit)
    return edits


def install_completion(shell: Shell, *, yes: bool = False, optional: bool = False) -> None:
    edits = _completion_edits(shell, install=True)
    if apply_edits(edits, f"Enable {shell} completion?", yes=yes, optional=optional):
        typer.echo(f"Open a new {shell} terminal to use completion.")
    elif all(edit.before == edit.after for edit in edits):
        typer.echo(f"{shell} completion is already installed.")


@completion_app.command("install")
def install(shell: DetectedShell = None, yes: Approve = False) -> None:
    """Enable and refresh shell completion."""
    with report_setup_errors():
        selected = detect_shell(shell)
        require_launcher(selected)
        install_completion(selected, yes=yes)


@completion_app.command()
def show(shell: Shell) -> None:
    """Print the completion script for SHELL."""
    typer.echo(_script(shell))


@completion_app.command()
def uninstall(shell: DetectedShell = None, yes: Approve = False) -> None:
    """Remove shell completion."""
    with report_setup_errors():
        selected = detect_shell(shell)
        if apply_edits(_completion_edits(selected, install=False), f"Remove {selected} completion?", yes=yes):
            typer.echo(f"Open a new {selected} terminal to finish removing completion.")
        else:
            typer.echo(f"{selected} completion is already absent.")


def legacy_install(ctx: typer.Context, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        install()
        raise typer.Exit()


def legacy_show(ctx: typer.Context, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        with report_setup_errors():
            show(detect_shell(None))
        raise typer.Exit()

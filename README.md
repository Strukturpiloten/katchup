# katchup

Katchup's v1 workflow captures application files, databases, and volumes on a
source host. A collector pulls completed runs over SSH and keeps restore points
on Btrfs. This repository provides the installer, CLI, prerequisite checks,
planning, source-side filesystem and named-volume capture, and collection. Follow the
[v1 workflow issue](https://github.com/Strukturpiloten/katchup/issues/1).

## Install on the collector or source host

Use Linux and [uv 0.13.10](https://github.com/astral-sh/uv/releases/tag/0.13.10),
the version tested in CI. Katchup requires Python 3.15 or later. The checkout
selects the Python 3.15 series, including its patch releases. If a matching
interpreter is missing, uv automatically downloads a managed Python build when
one is available for the host's architecture and libc. The download has been
verified on x86-64 Linux with glibc. Use `uv python list --only-downloads 3.15`
to check availability on your host. The first setup needs network access to
download Python and dependencies that are missing locally.

From a checkout in a permanent location, prepare the environment and install
a launcher for the current user. Run this as the account that will use Katchup.

```sh
uv run --locked katchup self install
```

Setup detects the current shell. Append `bash`, `zsh` or `fish` to select a
specific shell. Review and approve the proposed launcher and PATH changes.
Completion is a separate choice. Use `--bin-dir PATH` to choose another bin
directory, or `--yes` to approve the launcher and PATH without the completion
prompt.

The startup configuration puts the selected bin directory first on PATH.
Open a new terminal for the selected shell and verify the command from any
directory.

```sh
command -v katchup
katchup --help
```

The launcher defaults to `~/.local/bin/katchup` and points to the console
script in the prepared project environment, normally `.venv/bin/katchup`.
Keep the checkout, the project environment, and its Python interpreter at
their original paths, including the uv-managed interpreter if used. The
launcher runs directly from that environment, so daily use and scheduled
invocations need no uv prefix, shell activation, or dependency downloads.
Run `uv sync --locked` from the checkout when updating or repairing the
environment.

| Shell | PATH configuration | Completion script |
| --- | --- | --- |
| Bash | `~/.bashrc` | `$XDG_CONFIG_HOME/katchup/completion.bash`, sourced from `~/.bashrc` |
| Zsh | `$ZDOTDIR/.zshrc` | `$XDG_CONFIG_HOME/katchup/completion.zsh`, sourced from `.zshrc` |
| Fish | `$XDG_CONFIG_HOME/fish/conf.d/katchup-path.fish` | `$XDG_CONFIG_HOME/fish/completions/katchup.fish`, loaded by Fish |

`XDG_CONFIG_HOME` defaults to `~/.config` and `ZDOTDIR` defaults to the home
directory. Set either to an absolute path. For a Bash login shell, your login
profile must source `~/.bashrc` for these settings to take effect.

Use `-h` or `--help` on any command. Put `--no-color` and `--config PATH`
before the subcommand. The config path can also come from `KATCHUP_CONFIG`
and defaults to `$XDG_CONFIG_HOME/katchup/config.yaml` or
`~/.config/katchup/config.yaml`.

### Shell completion

After standalone setup, install or refresh completion for the selected shell.

```sh
katchup completion install
katchup completion show bash
katchup completion uninstall
```

`install` and `uninstall` detect the shell when omitted and accept an explicit
`bash`, `zsh` or `fish` argument. They show the proposed changes and ask for
approval. `show` requires a shell and prints its script for manual use.
Open a new terminal after applying changes. Type `katchup ` and press Tab for
commands, or try `katchup plan ` for configured source selectors.

The old `--install-completion` and `--show-completion` flags still work for the
detected shell. The completion manager recognizes unedited Typer scripts at
`~/.bash_completions/katchup.sh`, `~/.zfunc/_katchup`, and the default Fish
completion path. It migrates them on installation or removes them on
uninstallation. It keeps shared Zsh initialization and styling. Automatic
Bash migration requires the standard Typer source line in `~/.bashrc`.
With a custom Fish config directory, inspect any old script in
`~/.config/fish/completions/` separately. Review edited scripts, custom source
lines, or symlinked shell files before retrying a reported conflict.

## Collector prerequisites

Plan for a writable Btrfs filesystem and permissions to create snapshots.
Install the `btrfs`, `rsync`, and OpenSSH client tools. Configure the
collector account with the source host's SSH alias, a verified host key, and
key-based access. Run the tool check under the collector account.

```sh
katchup doctor collect --output json
katchup backup demo/site --output json
```

Run `katchup backup` without a selector to capture and collect all configured
sources in order. Use `katchup collect` to pull already captured runs.
See [Collection and local history](docs/collection.md) for SSH setup,
journaled retries, and retention.

Preview one source with `katchup backup demo/site --dry-run` or the whole
configured sequence with `katchup backup --dry-run`. Add `--output json`
for a machine-readable report. The preview validates the YAML offline, with
no source connection or collector disk required. See the [backup preview
details](docs/collection.md#preview-the-configured-sequence).

Run `katchup inventory` for configured sources, `katchup backups` for
retained restore points, and `katchup status` for collection progress.
See [Inventory and status](docs/inventory.md) for selectors, remote checks,
and the JSON report format.

## Source host prerequisites

Use a writable private spool outside selected content. Install `btrfs` for
Btrfs capture and grant the capture account the required snapshot permissions.
Directory staging has no separate executable prerequisite. Install `rsync`
and provide an SSH service for the collector connection. Install database
client programs or container runtimes according to the configured components.
Check database clients in the environment where the command will run. That
may be inside the selected container.

```sh
katchup doctor capture-stage
katchup doctor capture-btrfs
katchup doctor capture-mariadb
katchup doctor capture-postgresql
katchup doctor serve-collection
```

`doctor --help` lists the available checks. Each checks the invoking process's
`PATH`. A missing tool produces exit status 1. Use `--output json` after the
operation for a single JSON report on stdout, including when tools are missing.

## Scheduler invocation

On the backup host, use the backup account's installed launcher to preview
and activate a systemd user timer for all configured sources.

```sh
katchup schedule install --on-calendar '*-*-* 02:00:00 Europe/Berlin' --dry-run
katchup schedule install --on-calendar '*-*-* 02:00:00 Europe/Berlin' --enable
```

The service reads the current YAML on every invocation. See
[Scheduled backups](docs/schedule.md) for user-manager setup, verification
and SSH and storage permissions.

Source hosts serve foreground SSH requests for managed backups. For
standalone capture, run the command on the source host under the source
capture account with the capture tools on its `PATH`.

```sh
/home/example/.local/bin/katchup --config /home/example/.config/katchup/config.yaml capture demo/site
```

Both invocations use the prepared environment directly. No shell activation or
dependency synchronization runs in the job. See `examples/config.yaml` and
`examples/hosts/demo.yaml` for an illustrative global and host configuration.
See [Source capture](docs/capture.md) for the spool, collection handoff, and
manifest format.

## Restore from the collector

Select a retained run and preview its destination changes before applying
them. See [Restore a retained run](docs/restore.md) for file, volume, and
database examples and recovery behavior.

## Development

Run these commands from the checkout with uv 0.13.10. uv selects Python 3.15
from `.python-version` and uses the committed dependency lockfile.

```sh
uv sync --locked
.venv/bin/python -m pytest
uv build --no-sources
```

Katchup is licensed under the GNU AGPL v3. See [LICENSE](LICENSE).

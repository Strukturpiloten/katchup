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
a launcher for the current user.

```sh
uv sync --locked --no-dev --no-editable
.venv/bin/katchup self install
.venv/bin/katchup --help
```

The launcher at `~/.local/bin/katchup` points to the prepared environment.
Keep that environment and its Python interpreter at their original paths.
Use `self install --bin-dir PATH` to choose another directory. Add that
directory to your interactive `PATH` to use the short command name.

```sh
katchup --install-completion
# To see the completion script for your current shell
katchup --show-completion
```

Use `-h` or `--help` on any command. Put `--no-color` and `--config PATH`
before the subcommand. The config path can also come from `KATCHUP_CONFIG`
and defaults to `$XDG_CONFIG_HOME/katchup/config.yaml` or
`~/.config/katchup/config.yaml`.

## Collector prerequisites

Plan for a writable Btrfs filesystem and permissions to create snapshots.
Install the `btrfs`, `rsync`, and OpenSSH client tools. Configure the
collector account with the source host's SSH alias, a verified host key, and
key-based access. Run the tool check under the collector account.

```sh
katchup doctor collect --output json
katchup collect demo/site --output json
```

See [Collection and local history](docs/collection.md) for SSH setup, retry
behavior, and retention.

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

Provision dependencies before enabling the job. Run the prepared console script
by absolute path under the capture account. Set the job's `PATH` to include
any operation-specific external tools.

```sh
/home/example/.local/bin/katchup --config /home/example/.config/katchup/config.yaml doctor capture-stage
```

Schedule the capture job for a configured source:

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

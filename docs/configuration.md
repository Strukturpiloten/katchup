# Version 1 configuration

Start with [examples/config.yaml](../examples/config.yaml) and [examples/hosts/demo.yaml](../examples/hosts/demo.yaml). Both documents use `version: 1` and UTF-8 YAML. Use unique string keys and the fields described below.

```sh
katchup --config examples/config.yaml plan demo/site
katchup --config examples/config.yaml plan demo/site --output json
```

`--config` goes before the command. Its default comes from `KATCHUP_CONFIG`, then `$XDG_CONFIG_HOME/katchup/config.yaml` or `~/.config/katchup/config.yaml`. Planning reads the global file and all referenced host files. It reports effective paths and methods without connecting to a source host or reading credentials. On the source host, add `--check-volumes` to inspect local volume storage and check that the capture account can access it. Failed configuration and volume checks exit with status 1 and a diagnostic on standard error.

## Global file

| Field | Meaning |
| --- | --- |
| `version` | Required integer `1`. |
| `host_files` | Required list of `.yaml` or `.yml` files. Relative references start in the global file's directory. |
| `storage.backend` | Required. Version 1 uses `btrfs` on the collector. |
| `storage.path` | Required absolute directory for collector history. |
| `retention.daily`, `weekly`, `monthly` | Default counts by period for each source. Defaults are 7, 4, and 12. A count of zero disables that tier. |
| `collector_credentials` | Optional collector-only mapping from `HOST/SOURCE` to database component names and absolute local login file paths. |

## Host file

A host declares `version: 1`, a key-authenticated OpenSSH `ssh_alias`, the absolute `spool` path on the source host, and a `sources` mapping. Use a private spool outside served and selected content. Configuration validation rejects lexical overlap between the spool and an effective file selection after exclusions.

The filename stem and the source mapping key form the selector. For example, the entry `site` in `hosts/demo.yaml` is `demo/site`. The selector stays the same when an SSH alias, path, or container name changes. Host stems must be unique, including across directories and extensions. Identifiers for hosts, sources, and components are case sensitive. Start with an ASCII letter, digit, or underscore. The rest may also contain a dot or hyphen. Component names are scoped to their type.

Each source declares one or more components under `files`, `databases`, or `volumes`. Optional source-level `retention` overrides any of the global `daily`, `weekly`, and `monthly` counts. Omitted tiers inherit their global values. See [Collection and local history](collection.md) for the retention rules.

The optional source-level `capture` supplies defaults to file trees and filesystem volumes.

| Capture backend | Settings |
| --- | --- |
| `staging` (the default) | Uses directory staging. |
| `btrfs` | Requires `subvolume`, the absolute snapshot boundary on the source host. If the spool is on another filesystem, set `scratch` to a private absolute directory on the subvolume's Btrfs filesystem. |

## File trees

Each entry under `files` requires an absolute `path` on the source host. Relative entries in `include` and `exclude` start at that base. Absolute entries refer to the source host's root. Paths are literal, including wildcard characters if present. Use `assets` to select that entry and its descendants. The sibling `assets-old` is separate. Dotfiles are included by the same rules as other entries.

Omit `include` to select the whole base tree. An explicit include must be a nonempty list. Exclusions take precedence over every include and apply recursively. If exclusions cover every include, the effective selection is empty. Paths that repeat or are already covered by a parent root collapse to a single root. Distinct absolute roots with the same basename remain distinct. Btrfs capture requires every effective root to fall inside its configured subvolume.

Path normalization removes repeated separators and `.` segments. Parent traversal with `..` is invalid. Selection treats a symlink as a leaf and rejects traversal through symlink ancestors when inspecting the filesystem. Capture and restore must enforce the same rule during filesystem I/O.

`create.method` defaults to `filesystem`. A file tree can supply its own `create.capture` to select a different backend or subvolume. `restore.mode` accepts `overwrite` (the default) or `mirror`. An optional absolute `restore.path` remaps the base on the destination host. A tree with selected roots outside its base must use its original paths.

## Databases

Each entry under `databases` declares its engine and a `create` mapping with the database name. Set an optional `container` to execute the client in that Podman container. Without a container, the client runs on the host for the operation. An endpoint can also declare `host`, `port`, and `user` for client connection settings. The plan reports the client execution context and the configured server host and port for each phase.

| Engine | `create.method` | Additional capture options | `restore.method` |
| --- | --- | --- | --- |
| `mariadb` | `mariadb-dump` | Boolean `routines` and `events`, default false | `mariadb` |
| `postgresql` | `pg_dump` | Boolean `globals`, default false | `pg_restore` |

The method names shown are the defaults for their engines. The `restore` mapping accepts independent endpoint settings. The database name defaults to the capture database name. Set the destination `restore.host` and `restore.user` before running a restore. `restore.mode` defaults to `require-empty` and also accepts `replace`. See [Restore a retained run](restore.md) for the destination and privilege requirements.

### Credential files

Declare a reference separately under `create.credentials` or `restore.credentials`. Each reference has a `scope` of `host` or `container` and an absolute `path` in that execution context. For capture, `host` refers to the source host. For restore, it refers to the host running the restore client. A `container` reference requires the named container in the same phase.

Host-executed MariaDB capture also supports `create.credentials: {scope: collector}`.
Put that marker in the host file on both sides. Set the server address or
socket in `create.host`, and put the login name and password in the collector
file. Add the absolute file path to `collector_credentials[HOST/SOURCE][COMPONENT]`
in the collector's global file. The source global file omits that mapping.
This scope is available with `katchup backup` over SSH. See
[Collector-local MariaDB credentials](database-capture.md#collector-local-mariadb-credentials)
for the complete setup and valid file syntax.

Use a private, client-native credentials file, such as a MariaDB option file or a PostgreSQL password file. Keep passwords and private keys in protected files or OpenSSH configuration outside katchup YAML. Operations must keep secret contents out of process arguments, manifests, and diagnostics. The planner omits credential paths from both output formats.

See [Database capture](database-capture.md) for setup examples, verification,
and the saved formats.

## Named volumes

Each entry under `volumes` declares an `engine`, a runtime `name`, and a `create.method`.

| Engine | Capture method | Settings |
| --- | --- | --- |
| `podman` | `podman-export` | Native archive. |
| `podman` | `filesystem` | Inherits source capture or uses its own `create.capture`. |
| `docker` | `filesystem` | Requires `staging` for capture through a read-only helper container. Optionally set `create.helper_image` to a locally installed image. The default is `debian:bookworm-slim`. |

`restore.name` defaults to the configured volume name. `restore.mode` defaults to `require-empty`. Podman accepts `merge` for archives. Filesystem trees allow `overwrite` and `mirror`. Restore checks the mode against the saved format, which can differ from the current capture method.

Use a file-tree component for bind mounts. See [Named volume capture](capture.md#named-volume-capture)
for storage and ownership requirements.

## Python interface

Operations can use `katchup.config.load_config(path)` and then `config.source("demo/site")` to retrieve the host and source. They can also enumerate the read-only mappings in `config.hosts` and `host.sources`. Each file tree exposes a `PathSelection` with effective absolute `roots` and `exclusions`. Use `contains` for lexical membership and `inspect_root` on the source host for no-follow root inspection. `katchup.plan.plan_source(config, selector)` builds the reporting payload without invoking the CLI.

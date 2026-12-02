# Database capture

Run `katchup capture HOST/SOURCE` on the source host. Katchup finishes the
logical exports there before making the run available for collection. You can
connect to a managed endpoint from a host client or use the clients installed
in a running Podman container. The capture account needs access to Podman in
the same user context that owns that container. Podman uses the source host's
local engine and runs without a TTY. Each client runs with closed stdin except
when katchup feeds the completed archive into `pg_restore` for verification.
If Podman configuration forces remote-only mode, capture fails. Run it with
a Podman configuration that enables the local engine.

```yaml
databases:
  catalog:
    engine: mariadb
    create:
      database: example_catalog
      host: mariadb.example.invalid
      port: 3306
      user: example_backup
      routines: true
      events: true
      credentials:
        scope: host
        path: /home/example/.config/katchup/catalog.cnf
  orders:
    engine: postgresql
    create:
      database: example_orders
      container: example-postgres
      host: 127.0.0.1
      user: example_backup
      globals: false
      credentials:
        scope: container
        path: /run/secrets/orders.pgpass
```

Use a regular credential file readable by the client with mode `0600` or
stricter. MariaDB uses an option file containing client connection settings
in the `[client]` group. With an explicit file, keep dump options in katchup
configuration and connection settings in the option file. PostgreSQL uses a
native password file with `host:port:database:user:password` records. When a
credential path is omitted, normal client defaults apply. Store capture and
restore credentials separately. A container credential reference resolves
inside that container and needs the `stat` and `test` utilities there.

An explicit MariaDB hostname or port selects TCP. To use a specific Unix
socket, set `host` to its absolute filename. For PostgreSQL, an absolute
`host` denotes the directory containing the Unix socket. Choose compatible
client versions and provision any TLS settings required by the endpoint.
See the [MariaDB dump client documentation](https://mariadb.com/docs/server/clients-and-utilities/backup-restore-and-import-clients/mariadb-dump)
and the [PostgreSQL password file documentation](https://www.postgresql.org/docs/current/libpq-pgpass.html).

## MariaDB

Install `mariadb-dump` where capture runs. It streams rows with `--quick` and
uses `--single-transaction` for a consistent InnoDB snapshot. Changes to
nontransactional tables can appear inconsistently in the dump. Schedule
schema changes such as `ALTER TABLE`, `DROP TABLE`, or `TRUNCATE TABLE` outside
the capture window because concurrent DDL can cause incorrect results or a
failed dump. Enable `routines` and `events` individually and grant the dump
account permission to read those definitions and the database objects it
exports.

The component format `mariadb-sql-v1` contains `database.sql` for one
database. Use a compatible `mariadb` client for a native import into the
selected database on a running server.

### Collector-local MariaDB credentials

Use the same host definition on the collector and the source. For selector
`demo/site`, the file is named `demo.yaml` and the database component is
`catalog` in this example.

```yaml
version: 1
ssh_alias: demo-backup
spool: /var/lib/katchup/spool
sources:
  site:
    databases:
      catalog:
        engine: mariadb
        create:
          database: example_catalog
          host: mariadb.example.invalid
          port: 3306
          credentials:
            scope: collector
```

In the collector's global YAML, reference the host file and bind that
component to its private login file under `collector_credentials`.

```yaml
version: 1
host_files: [hosts/demo.yaml]
storage:
  backend: btrfs
  path: /srv/katchup
collector_credentials:
  demo/site:
    catalog: /home/backup/.config/katchup/credentials/catalog.cnf
```

On the source, the global YAML also references its copy of `hosts/demo.yaml`
and declares the required `storage` settings. Omit `collector_credentials`
there. The SSH login's source command must resolve the installed `katchup`
and the source's global config. Configure the collector's SSH alias with
public-key authentication and the verified source host key. The source
account needs access to its spool and a host `mariadb-dump` that can connect
to the configured endpoint from there.

Store one file per component in a directory controlled by the collector
account. The file must be regular, owned by that account and mode `0600` or
stricter, such as `0400`. A symlink at the file path is refused. The accepted
syntax is one `[client]` section with exactly one lowercase `user` and one
lowercase `password` assignment. Blank lines and lines beginning with `#`
or `;` are accepted. Use LF or CRLF and keep each physical line at most
1,024 bytes and the file at most 4,096 bytes. Extra groups, includes and
other options are rejected. MariaDB handles quoting and escape sequences.
For example, quotes preserve literal spaces and `#`, and `\\` and `\"`
inside double quotes represent a literal backslash and double quote.

```ini
[client]
user = "example backup"
password = "example # with \\ and \" and a trailing space "
```

Run `katchup --config /path/to/collector.yaml backup demo/site` on the
collector for one site. Omit the selector for the sequential backup or use
that collector config with the [backup timer](schedule.md). The scheduled
account needs read access to its login files and working SSH authentication.
`backup --dry-run`, `plan` and `inventory` work without reading the files.

Upgrade both installations before switching a component to `scope: collector`.
Existing host and container credentials keep their original request behavior.
Local `katchup capture` cannot start a collector-credential capture. During
the SSH request, the source asks for the configured components when it has
the capture lock and room in the spool. The collector opens only the
matching local bindings. The source passes each login to its native dump
client using an anonymous Linux file descriptor exposed through
`/proc/self/fd`. Linux `memfd` support and access to that descriptor path
are required. The source writes no credential file to its filesystem.

If interrupted, rerun the same collector backup command to resume. A
completed or acknowledged capture needs no credential replay. A capture
that must run again uses the current collector files for that request.

## PostgreSQL

Install `pg_dump` and `pg_restore` in the same execution context. Use a
`pg_dump` version at least as new as the server's major version. The
`postgresql-custom-v1` component contains one custom-format archive,
`database.dump`, readable by a compatible `pg_restore`.

Enable `globals` only for a source that also owns cluster-wide roles and
tablespaces. It requires `pg_dumpall` and permission to inspect those
definitions. It adds a separate `globals.sql` artifact with format
`postgresql-globals-sql-v1` and its own capture interval. The globals
artifact excludes role passwords. Set role passwords separately when needed
after importing globals. Use `psql` for this SQL artifact on a running cluster
with a compatible tablespace layout. See the
[PostgreSQL logical backup documentation](https://www.postgresql.org/docs/current/backup-dump.html).

## Ready publication

The database client writes stdout to a private partial file. Katchup checks
the exit status and syncs the output. It checks completion markers on SQL
exports and reads both the PostgreSQL archive table of contents and its data
through `pg_restore`. Client stderr stays out of the artifacts and CLI reports
to protect connection details. A failure reports the tool and status or the
failed verification check. The run stays partial while previous ready runs
remain collectable. If katchup is killed while the export process is still
running, the export keeps the source locked until it exits.

The manifest records the engine, saved format, native client and server
versions, export start and finish times, and SHA-256 for each artifact.
Katchup publishes the ready run after all configured components are complete.
Logical exports recover the database at a saved run. Independently captured
filesystem trees, volumes, and PostgreSQL globals can reflect different
instants. Coordinate application writes independently if recovery requires
those components to align.

## Integration tests

Make the `docker.io/library/mariadb:11.8` and
`docker.io/library/postgres:18` images available locally in Podman. To include
host-client cases, install the corresponding compatible native clients on
`PATH`. Run the fixtures with an account that can start and delete its own
disposable Podman containers.

```sh
KATCHUP_DATABASE_INTEGRATION=1 uv run --locked pytest tests/test_database_capture.py
```

To exercise the collector protocol with the installed CLI, use an
unprivileged test account, disposable Btrfs space with subvolume create and
delete permissions, OpenSSH server, rsync and native MariaDB server and
client tools. The fixture creates its own SSH keys and database.

```sh
KATCHUP_TEST_SSH=1 KATCHUP_TEST_COLLECTOR_MARIADB=1 \
  KATCHUP_TEST_BTRFS_DIR=/path/to/disposable/btrfs \
  uv run --locked pytest tests/test_backup_ssh.py -k native_collector_credentials
```

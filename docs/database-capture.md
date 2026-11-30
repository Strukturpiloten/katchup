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

# Restore a retained run

Run the restore on the collector. Files and volume storage are written on
that host. Database clients connect from the collector or from the configured
local Podman container to the configured database endpoint.

```sh
katchup --config examples/config.yaml restore demo/site --run 0123456789abcdef0123456789abcdef
katchup --config examples/config.yaml restore demo/site --run 0123456789abcdef0123456789abcdef \
  --component files/project --component databases/records --output json
katchup --config examples/config.yaml restore demo/site --run 0123456789abcdef0123456789abcdef \
  --component files/project --apply
```

Use the run ID shown by `katchup backups demo/site`. Omitting
`--component` selects all components in the saved run. Each needs a matching
component key in the current [configuration](configuration.md). The saved
manifest and its inventories specify the format, capture scope, and data.
The current `restore` settings specify the destination and policy. The
preview verifies the retained run, lists writes and proposed deletions, and
shows database import targets and archives without connecting to the
database or estimating row changes. Only `--apply` writes a destination.

Keep destination files, volumes, and databases quiescent during apply.
Stop application writers and manage their restart after checking the
result. The database engine needs to be running for logical imports.

## Files

Set `restore.path` to remap the saved base to an absolute destination. A
selection with roots outside the saved base can only use its original
paths. A directory used solely to reach a selected entry keeps its existing
metadata. A selected directory containing an excluded path also keeps its
metadata so its permissions and ownership do not change around that path.

`overwrite` creates or replaces selected files and preserves other
entries. `mirror` also removes extra entries within the saved roots.
Excluded subtrees, their necessary parents, and unselected siblings stay in
place. Another component can restore into a saved exclusion. Components
can also create a shared missing parent while restoring disjoint trees.
Directory/file type conflicts block the plan. Relative symbolic links and
link chains must resolve within the saved selection through known entries.
Absolute links, dangling links, link cycles, symbolic links in destination
parent paths, and nested mounts within the selection block the plan.
Replace existing leaf symlinks by writing the saved entry at the same path.
Use a separate path from collector history.

## Named volumes

Set `restore.name` to the existing local named volume. Native Podman tar
restores use `podman volume import`. The `merge` policy leaves entries
absent from the archive in place. Use `require-empty` for an exact recovery
into a fresh volume. The preview checks the archive paths and existing
mountpoint for conflicts before import.

Filesystem volume restores use the saved tree and ownership information.
Use `require-empty`, `overwrite`, or `mirror`. Run as an account that can
inspect the existing mountpoint and preserve mapped UID/GID and metadata on
the destination. For Podman filesystem trees, the saved and destination
namespace maps resolve host ownership through the volume's logical IDs.
Native Podman import handles its own namespace. Docker filesystem restores
use the trusted local Unix socket context and require a rootful daemon
without user namespace remapping. Install the configured helper image
locally. A read-only helper verifies that the mounted view matches the
inspected host path during planning and again before apply.

## Databases

Set the destination `restore.host`, `restore.user`, and `restore.database`
in the source's database entry. Use a hostname or the MariaDB Unix socket
path or PostgreSQL socket directory as the host. TCP ports default to 3306
and 5432 respectively. Set a separate private `restore.credentials`
reference if local authentication requires a credential file. Use a
client-native file containing the destination credentials. The preview
reports the credential scope and keeps the file path and contents private.

Provision the destination database before restoring. With `require-empty`,
the client checks for existing database objects before import. MariaDB
checks for database-wide `SELECT`, `EXECUTE`, and `EVENT` privileges so
it can see tables, routines, and events. It reads the SQL through
`mariadb`. PostgreSQL uses `psql` for checks and `pg_restore` to load the
custom archive in a single transaction. It preserves saved object owners
and grants. Provision the referenced roles and give the restore account
permission to assign those owners and grants before applying. Captured
PostgreSQL globals are listed for separate review and manual recovery.

Set `restore.mode: replace` to drop and recreate the named database
before import. Both clients require sufficient privileges to drop and
create databases. PostgreSQL also needs a maintenance connection to
`template1`. Database recreation uses server defaults. If recreation
or import fails after the drop, the target can be empty or, for MariaDB,
partially loaded. Establish the backup and recovery procedure for the
destination before using `replace`.

## Results

The report gives an outcome for each selected component. A plan error blocks
all writes. During apply, the first failed step stops execution and the
report lists completed, failed, and skipped components. An interrupted or
failed component may have written part of its data. Completed steps stay
applied. Inspect the destination and select individual components with
`--component` when retrying. Exit status 1 indicates failure, and status
130 indicates interruption. Capture and collection run independently of
restore.

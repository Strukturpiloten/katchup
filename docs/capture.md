# Source capture

Run capture on the source host under the account that owns the private spool.
Set the host's `spool` path outside selected trees and anywhere that serves
application files. The spool's parent must exist, and katchup creates the spool
with mode `0700` if needed. Provision each source host with the global and host
YAML files needed to load its selector.

```sh
katchup --config /home/example/.config/katchup/config.yaml capture demo/site --output json
katchup --config /home/example/.config/katchup/config.yaml capture-spool list demo/site --output json
```

The capture command needs no connection to the collector. It assigns a new
run ID for each attempt and holds a per-source lock during capture. By default,
three unacknowledged ready runs block further captures of that source. Set
`--max-pending` on the scheduled command to use another limit. The successful
capture report includes the ready count and the number of partial runs it
recovered. `capture-spool list` reports the current backlog.

A failed or interrupted capture leaves its work in `partial/`. The next
capture for that selector cleans up the abandoned work under the source lock.
An out-of-space failure leaves earlier ready runs available for collection.
When a pending-run limit is reached, collect and acknowledge existing runs to
free capacity.

## Filesystem backends

- **Staging** copies selected entries into the spool. The manifest records the
  start and end of the copy. Live changes during that interval can result in
  files from different instants. Stop writers before capture if the application
  needs a consistent tree.
- **Btrfs** uses one read-only snapshot per configured source subvolume per run,
  shared by components using that subvolume. It materializes the selected paths
  under the component's payload and releases scratch snapshots before ready
  publication. The capture account needs permission to create and delete
  snapshots. For a nested subvolume, exclude its path from the parent selection
  and configure a separate component with its own capture boundary if needed.
  The manifest records the snapshot operation's time interval for each
  component based on it.

Btrfs capture uses the spool for snapshot scratch when it is on the same Btrfs
filesystem as the subvolume. Set `scratch` when the spool and subvolume are on
different filesystems. Each Btrfs filesystem can have its own scratch directory,
and the transfer spool can use an ordinary filesystem such as ext4.

```yaml
files:
  assets:
    path: /srv/example-btrfs/app/assets
    create:
      capture:
        backend: btrfs
        subvolume: /srv/example-btrfs/app
        scratch: /srv/example-btrfs/private-snapshots
```

Create the scratch directory with mode `0700`, owned by the capture account.
Keep it separate from the spool and outside served or selected data. All
scratch directories declared by file and volume policies on the host are
checked against the host's file selections and resolved volume selections.
Exclude a scratch directory explicitly if a file selection covers its parent.
The spool records external scratch locations before creating snapshots.
Keep those mounts and directories in
place until a subsequent capture can remove abandoned snapshots, even if you
change the capture settings in between. A Btrfs policy requires a working
snapshot destination on the same filesystem as its source.

A selection may name a separate mount as an explicit staging root or use a
Btrfs boundary rooted at the mounted subvolume. Crossing a mount during a
recursive selection fails, including same-device bind mounts. Exclude that
mount from the parent selection and configure its capture separately. The copy
preserves regular file and directory ownership, modes, times, ACLs and xattrs
when the account and destination filesystem support them. It preserves hard
links among selected paths and copies symlinks as links. Capture rejects
symlink ancestors and unsupported special entries, such as sockets or devices.
On permissions or storage errors the whole run remains partial.

## Ready-run handoff

The JSON response from `capture-spool list HOST/SOURCE` includes a `runs` array.
Each entry has an absolute source-host `path`, the parsed `manifest`, and
`manifest_sha256` for the bytes of `manifest.json`. Ready run directories are
published atomically under `SPOOL/HOST/SOURCE/ready/RUN_ID`. Use the same ready
path when retrying a pull. Use rsync with `-aHAXX --numeric-ids --modify-window=-1`
and a receiver that supports nanosecond mtimes. The sender must be able to
read the private spool and all required attributes. The receiving account and
filesystem must support the recorded numeric owners, modes, times, ACLs, and
xattrs as native metadata. For arbitrary numeric owners, this requires
sufficient privilege on the collector.

After validating the manifest digest and payload and durably publishing the
collector restore point, call:

```sh
katchup --config /home/example/.config/katchup/config.yaml capture-spool ack demo/site RUN_ID MANIFEST_SHA256 --output json
```

Acknowledgement checks the exact manifest digest, moves the run out of
`ready/`, releases payload storage, and keeps a small receipt. Retry the same
acknowledgement if the SSH response is lost. Acknowledgement is idempotent for
the same selector, run ID and digest.

In Python, use `SourceSpool(config, selector).list_ready()` and
`SourceSpool(config, selector).acknowledge(run_id, manifest_sha256)`.

## Manifest version 1

`manifest.json` contains `version`, `selector`, `run_id`, UTC `started_at` and
`finished_at`, and a `components` array. A component identifies its `kind`
(`files`, `databases`, or `volumes`), `name`, saved `format`, capture start and
end, `selection`, `tools`, `details`, and `artifacts`. Component intervals may
overlap or describe different instants. Tool versions are recorded per
component. The format string identifies the reader used for restore.

Each artifact identifies its run-relative `path`, `type` (`file` or `tree`),
`size` in bytes, `sha256` and optional `inventory`. A file's digest covers its
bytes. A tree's digest covers the associated JSON inventory directly. The
inventory records each relative path and type and covers modes, numeric UID
and GID, and mtime at exact nanosecond precision. It records the name and value
digest of each xattr, including Linux POSIX access and default ACLs. The tree
carries the attribute values. Access time can change during copying and
verification, and change time belongs to the receiving filesystem.
Regular files record size and SHA-256. Symlinks record their
literal targets, and subsequent hard links record the relative path of the
first linked file. Tree size sums the bytes of unique regular files.
`katchup.manifest.verify_artifact(run_path, artifact)` verifies contents,
inventory digest, path completeness, types, link relationships, and the
recorded restore metadata.

`filesystem-tree-v1` components have a single tree artifact. Under that tree,
source paths are relative to `/`. For example, `/srv/example/assets/logo.png`
appears as `srv/example/assets/logo.png`. `selection` holds the absolute
`base`, effective `roots`, and `exclusions`. Directories created only to locate
a selected root have `metadata: null` in the inventory. Verification still
requires those paths and directory types. Observe the saved boundaries during
restore, including when removing files in mirror mode.

## Contributor interface

Database and volume modules can pass callbacks to
`capture_source(config, selector, database_capture=..., volume_capture=...)`.
Each callback receives a `ComponentWork` and the component's typed
configuration (`Database` or `Volume`). Register the callback in the CLI's
call to `capture_source` when adding its implementation. Capture calls database
contributors first and waits for each contributor to finish before ready
publication. A configured component without a registered contributor blocks
publication.

Direct output to the private `work.directory`. Close each output after writing
and return a `ComponentResult` with a stable format name and one or more
`Payload(relative_path, "file" | "tree")` descriptors. For example, a PostgreSQL
contributor can return a custom dump file and a separate optional globals file.
For tree payloads, the optional `synthetic_dirs` argument lists tree-relative
directory paths that serve solely to locate selected payload data.
Use additional fields to report actual tool versions, selection boundaries,
engine and runtime identity, and capture timestamps as applicable. Use
`katchup.capture.utc_now()` for UTC intervals. The workflow rejects undeclared
output and inventories and syncs all returned payloads before publication.
Complete subprocesses and remove temporary files or mounts before returning.
Pass `work.lock_fd` to subprocesses that operate on capture data using
`pass_fds=(work.lock_fd,)` so a retry cannot clean up their work while they
are still running after an interruption.
Raise `CaptureError` with a sanitized diagnostic on component failure.
Keep credential paths and contents out of diagnostics and manifest fields.

For a resolved filesystem volume, use
`work.capture_tree(resolve_selection(mountpoint), capture_policy)`. It uses the
same mount checks and snapshot cache as file components. Extend the returned
result with the volume engine, identity, and ownership mapping needed for
restore. Runtime-mounted views must live outside the spool while capture
reads from them.

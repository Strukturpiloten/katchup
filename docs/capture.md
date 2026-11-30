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

## Foreground capture over SSH

The collector can submit a capture over a non-interactive SSH connection
using the account that owns the source spool. Katchup runs in the foreground
of that connection. A staging capture needs only access to the selected data
and a private writable spool. This mode needs no root access, systemd user
session, lingering, cron, or resident Katchup process.

The collector generates and persists a request ID before its first
submission. Use 32 lowercase hexadecimal characters, for example the hex
form of a random UUID. A request ID identifies one logical capture within
one `HOST/SOURCE` selector. Persist and reuse the same selector and request ID
when retrying. The source assigns a separate 32-character hexadecimal run ID.
An interrupted attempt reuses that run ID when restarted.

Run these commands over SSH as the capture account. Use a shell-quoted remote
command with the same Katchup executable and source configuration for every
operation. The connection must support remote command execution and an rsync
sender. Use public-key authentication, a verified host key, batch mode,
and no PTY. The example uses an SSH alias with its source user and credentials
configured and a source executable available on the non-interactive PATH.

```sh
ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes -- demo-source \
  'katchup --config /home/example/.config/katchup/config.yaml capture-spool request demo/site 8328558d640e4ebaa5475293c9b86029 --output json'
ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes -- demo-source \
  'katchup --config /home/example/.config/katchup/config.yaml capture-spool status demo/site 8328558d640e4ebaa5475293c9b86029 --output json'
```

`request` runs capture synchronously if the request can start. It uses the
same per-source lock and pending limit as ordinary `capture`. It accepts
`--max-pending N`, with the same default of three. `status` observes an
existing request without starting capture or deleting partial files. Both
commands return exit status 0 and a single JSON object for protocol outcomes.

```json
{
  "selector": "demo/site",
  "request_id": "8328558d640e4ebaa5475293c9b86029",
  "status": "ready",
  "run_id": "be013d518ba44c16bf08d18ca5503def",
  "manifest_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

The `run_id` and `manifest_sha256` fields are JSON `null` except for
`ready` and `acknowledged`. The digest is 64 lowercase hexadecimal characters.

| Status | Returned by | Collector action |
| --- | --- | --- |
| `unknown` | `status` | The source has no durable allocation for this request. Submit the same request ID. |
| `busy` | Both | The source is locked by this request, another capture, or a surviving capture subprocess. Poll status with a delay. |
| `interrupted` | `status` | The request was allocated and no writer held the lock when checked. Replay the same request to clean up partial work and start again. |
| `backlog_full` | `request` | The pending-ready limit blocks new work. Collect and acknowledge ready runs, then retry with the same request ID. |
| `ready` | Both | Find the returned run ID and digest in `capture-spool list`, pull that run with rsync, verify and publish locally, then acknowledge it. |
| `acknowledged` | Both | The receipt identifies the same completed run. Reconcile this identity with the durable collector result. Repeat the acknowledgement to finish any interrupted payload cleanup. |

If SSH disconnects, the command returns a nonzero exit status, or a response
is missing or invalid, query status on a fresh connection with the same
selector and request ID. Treat each answer as a point-in-time observation.
If the run has left the ready list, use request status to reconcile its
receipt. Compare the returned selector, request ID, run ID and digest to the
expected values before using a result. Configuration, capture and I/O errors
use stderr and a nonzero exit status. Repeated errors require diagnosis.

The source records the request-to-run mapping before creating partial work.
It uses the ready manifest and the acknowledgement receipt to resolve
completion, including when a connection breaks around either rename. A
completed request bypasses the backlog check and returns the original run ID
and digest. Keep the request records and acknowledgement receipts under
`SPOOL/HOST/SOURCE/` for as long as a collector can replay a request. Ordinary
`capture` does not use a request ID, and the run manifest and acknowledgement
receipt keep their v1 format.

### Foreground test coverage

The regular suite exercises concurrent submissions and inherited writer locks
with local CLI subprocesses. It injects failures immediately before and after
the request allocation and ready renames and immediately after the receipt
rename. It also checks backlog handling, selector scoping, and replay after
acknowledgement.

Run `KATCHUP_TEST_SSH=1 .venv/bin/python -m pytest -q tests/test_capture_request_ssh.py`
under an unprivileged user with OpenSSH client and server installed. The tests
start a temporary loopback SSH server with disposable keys and spool state.
They use real SSH for concurrent submissions, dropping the connection while
capture is active, observing a surviving writer after interrupting its parent,
resuming after that writer exits, dropping the connection after publication
with the reply withheld, and replaying after acknowledgement. The capture
payloads are a staged file and a synthetic MariaDB dump.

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

## Named volume capture

Run volume checks under the same account and on the same source host as the
scheduled capture. Use `plan` without the flag for configuration-only planning.

```sh
katchup --config /home/example/.config/katchup/config.yaml plan demo/site --check-volumes --output json
```

- Podman `podman-export` runs local native volume export and stores a checksummed
  `podman-volume-tar-v1` artifact. For rootless Podman, run as the account that
  owns that Podman storage. The archive preserves numeric ownership as seen by
  Podman, including files owned by mapped IDs.
- Podman `filesystem` resolves the engine's local mountpoint. A `btrfs` policy
  requires the containing subvolume and captures data from a read-only snapshot.
  A `staging` policy copies the live directory. The capture account must be able
  to read the tree and preserve its host UID/GID, permissions, timestamps,
  extended attributes and links. For rootless volume data whose mapped owners
  prevent those operations, use `podman-export` if an archive suits the backup.
- Docker `filesystem` requires `staging` and a locally installed helper image
  with GNU tar, a POSIX shell, and standard Linux utilities including GNU
  `find`, `stat`, and `awk`. The helper mounts the named volume read-only,
  streams its contents with numeric IDs, ACLs and extended attributes, and
  runs without networking or image pulls. The source host needs GNU tar and
  a capture account that can preserve the helper's emitted UID/GID and metadata
  when materializing and sealing the tree. Use a trusted helper image with no
  declared volumes. `create.helper_image` accepts a digest-pinned image reference.

Capture supports the local volume driver on Btrfs, ext2/3/4, XFS, and ZFS.
Mount-altering driver options, plugin drivers, and bind-backed named volumes
are unsupported. Configure bind mounts as file trees. The checked plan reports
the runtime mountpoint, filesystem and ownership space. Docker requires a local
Unix socket context and permission to stat the daemon's reported mountpoint.
Katchup compares the helper's kernel boot ID and mounted directory identity
with the source host before reading the view. The read-only helper reads the
volume data. All methods reject overlap with the private spool or any configured
snapshot scratch directory on the host. File-tree capture requires regular
files, directories and links.

The manifest records the saved format, engine, volume name, driver, storage
filesystem, capture interval and ownership space with UID/GID maps. For
`filesystem-tree-v1` artifacts, `details.volume_root` identifies the relative
directory containing the volume's files inside the artifact. Restore readers
should use this recorded format and layout when capture settings change.

Live archives and staged trees can span writes and do not provide database
consistency. A Btrfs snapshot captures filesystem state at one instant, with
the database files in whatever state the application had written at that
instant. For an online database, use a database component to capture a
consistent logical dump.

## Contributor interface

Database and volume modules can pass callbacks to
`capture_source(config, selector, database_capture=..., volume_capture=...)`.
Each callback receives a `ComponentWork` and the component's typed
configuration (`Database` or `Volume`). The source capture service registers
its named-volume contributor by default. Capture calls database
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

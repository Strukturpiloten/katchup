# Collection and local history

Run `katchup collect` on the collector to pull ready runs for all configured
sources. Pass a selector to limit the invocation to one source.

```sh
katchup --config /home/example/.config/katchup/config.yaml collect
katchup collect demo/site --bwlimit 4096 --output json
```

`--bwlimit` sets the rsync receive limit in KiB/s for each transfer. The JSON
report gives each source's outcome and the run IDs published, acknowledged,
and pruned during a successful collection. Collection returns status 1 if
any selected source fails. An all-source collection attempts the remaining
sources after a source fails.

## Connection and storage

Configure the source's `ssh_alias` in OpenSSH under the collector account.
Install and verify the source's host key in the known-hosts file in advance.
Use a key the scheduled process can access directly or through its SSH agent.
Katchup requires a known host key and uses batch-mode public-key
authentication. Configure the source SSH account to require public-key
authentication and give it access to its private spool. If OpenSSH uses a
jump host, configure strict host-key checking and key-based access for that
hop in OpenSSH as well.

The collector invokes `katchup capture-spool list` and `capture-spool ack`
through SSH. Put the prepared `katchup` executable and `rsync` on the remote
account's noninteractive PATH. The source uses its default configuration path
or `KATCHUP_CONFIG` as set on the source host. Both sides need the same
selector and source spool path. Use rsync 3.2.4 or later on both hosts for
`--fsync` and nanosecond timestamp preservation.

Set `storage.path` to a private directory on a writable Btrfs filesystem,
owned by the collector account with mode `0700`. Katchup can create the
directory when its parent exists. The collector needs permission to create
and delete subvolumes and to reproduce the recorded numeric ownership, modes,
ACLs and xattrs. Receiving arbitrary numeric owners or restricted attributes
can require privileges. The SSH source account needs permission to read the
captured files and their attributes.

## Retries and retention

Repeat the same collect command after a disconnect, transfer error, or lack of
space. The collector keeps each unfinished pull in its own writable
subvolume and rsync reuses partial data for that run ID. Checks against the
sealed manifest cover the layout, artifact checksums, and recorded tree
metadata before the collector publishes the read-only snapshot. Collection
and retention share a per-source lock. The previous snapshots remain
available when a transfer fails.

After syncing publication to disk, the collector acknowledges the run and the
source can release its payload. If the acknowledgement response is lost, the
collector retries it from the existing snapshot even when the run has left
the remote ready list. The collector keeps a small receipt for each confirmed
acknowledgement to prevent republication after pruning.

Retention uses the remote manifest's run completion time, expressed in UTC.
For each source and enabled tier, it keeps the newest run in each of the
configured number of most recent occupied periods. Daily periods are calendar
days, weekly periods are ISO weeks starting Monday, and monthly periods are
calendar months. A run can satisfy multiple tiers. A count of zero disables
that tier. Retention always keeps the newest snapshot and any published run
whose acknowledgement is pending. It leaves partial transfers intact.
Collection applies retention before pulling the ready queue and after each
acknowledgement, so a later pull in the same batch can use the reclaimed space.
Some versions of Btrfs tools require elevated privileges to wait for deletion
cleanup. Under those versions, an unprivileged collector can retry a pull
after Btrfs finishes reclaiming the space.

Global `retention` settings are defaults for every source. A source can
override individual tiers in its host file.

```yaml
sources:
  site:
    retention:
      daily: 14
      monthly: 6
    files:
      assets:
        path: /srv/example/assets
```

Removing a source from configuration leaves its history on disk. Automatic
retention only runs for sources selected by collection.

## Python storage interface

`BtrfsStorage(config.storage.path).list_runs()` lists published versions,
including previously configured sources. Pass a selector to list one source.
`with storage.open_run(selector, run_id) as run:` holds the source lock
throughout a read or restore and provides the snapshot path, manifest,
manifest digest, and capture time. The ready-list and acknowledgement
operations live in `SSHTransport`.

The collection tests support real snapshots with `KATCHUP_TEST_BTRFS_DIR`
pointed at a disposable Btrfs directory. Also set `KATCHUP_TEST_LOOP_MOUNTS=1`
inside a private mount namespace with loop-mount permission to test rsync
exhausting a separate disposable Btrfs filesystem and recovering after it
grows.

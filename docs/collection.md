# Collection and local history

## Managed backups

Run `katchup backup` on the backup host to capture, collect, verify, publish
and acknowledge all configured sources. The backup host reads `host_files`
in the order listed in its global YAML, then reads each `sources` mapping in
declaration order. It waits for the current source's acknowledgement before
starting the next capture. Use a selector to start one backup.

```sh
katchup --config /home/example/.config/katchup/config.yaml backup
katchup backup demo/site --output json
```

The backup host holds a lock shared by every `backup` invocation using the
same `storage.path`. Use the same storage directory and account for scheduled
and manual runs. The journal under `STORAGE/.backup/` records the remaining
sequence and the request ID before SSH dispatch. Keep it with the history.
An interrupted sequence resumes with the recorded source and order. To run
one source while a sequence is pending, select the current source. A different
selector returns an error until the current source is resolved. Keep the
current selector, SSH endpoint and spool in place until the request is resolved.

The source captures in the foreground over SSH. If the connection drops
around dispatch or capture, the backup host checks the same request ID on a
fresh connection. Each status wait is bounded to 60 seconds. A capture still
running can finish while the collector is offline. An interrupted attempt
with no active writer can restart with the same request ID. If the status
remains uncertain, the sequence stops and the next invocation resumes it.
If the ready spool is full, the backup host collects and acknowledges its
ready runs before retrying the capture request.

Once capture reports a run ID and manifest digest, the backup host journals
both and collects that specific run. Use `collect` to pull other queued runs.
An interrupted transfer resumes in the existing staging subvolume with the
same run ID. If the acknowledgement response is lost, the backup host uses the
existing snapshot to retry it. See [Retries and retention](#retries-and-retention)
for how publication, acknowledgement and retention work.

The report labels each attempted source `completed`, `failed` or `pending`.
JSON includes the current request and run IDs when known, collection results
and the remaining selectors. A confirmed capture failure may be followed by
other sources. A failed or pending backup returns exit status 1. An invocation
interrupted by SIGINT or SIGTERM returns 130. The optional `--bwlimit` sets the
same transfer limit as `collect`.

### Preview the configured sequence

Use the installed command on the backup host to preview one source or every
configured backup before deploying to source hosts or starting a transfer.

```sh
katchup backup demo/site --dry-run
katchup backup --dry-run
katchup --config /path/to/config.yaml backup --dry-run --output json
```

The preview validates the global YAML, all referenced host files, and the
selector when supplied. It shows the configured collector backend and path
and uses the same component details as `plan` to show file selections and
exclusions, database targets, named volumes, and capture methods. Credential
references and values stay out of the report.

The all-source preview follows `host_files` order and each host's `sources`
declaration order. It is independent of the live journal, which a later
live backup may resume in a different order. JSON identifies the report
with `dry_run: true` and `sequence: "configured"`, includes the `collector`
backend and path, and lists the ordered `sources` with `status: "planned"`.
Invalid configuration or selectors return exit status 1.

The preview needs only the YAML files. It leaves storage, locks, snapshots,
spools and any pending backup journal untouched and starts no external
tools. It provides no connectivity check, runtime prerequisite check,
transfer size, or duration estimate.

## Collection only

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

Install Katchup on both hosts. On the backup host, supply the global YAML
using `--config` before the command, `KATCHUP_CONFIG`, or the default
`$XDG_CONFIG_HOME/katchup/config.yaml` (`~/.config/katchup/config.yaml` if
`XDG_CONFIG_HOME` is unset). Its host files define the SSH aliases and order.
On each source host, install its own global YAML and referenced host files
under the source SSH account. The same default path rules apply there.
For a different source path, set `KATCHUP_CONFIG` in the source account's
noninteractive SSH environment. The two configurations must agree on each
managed selector and its source spool path.

The collector sends the following remote commands without a PTY. A restricted
SSH key or forced command must allow these operations for its configured
selectors and spool only. Collection alone needs the last three operations.

| Remote command | Capability |
| --- | --- |
| `katchup capture-spool request HOST/SOURCE REQUEST_ID --output json` | Start or replay a foreground capture. |
| `katchup capture-spool status HOST/SOURCE REQUEST_ID --output json` | Observe a request after a disconnect. |
| `katchup capture-spool list HOST/SOURCE --output json` | List ready runs and their manifest digests. |
| `katchup capture-spool ack HOST/SOURCE RUN_ID MANIFEST_SHA256 --output json` | Release a published run and keep an acknowledgement receipt. |
| `rsync --server --sender` with the pull options and protected arguments | Read the contents of the selected ready run. |

Put the prepared `katchup` launcher, `rsync` and capture-specific tools on the
source account's noninteractive `PATH`. If you installed the launcher under
`~/.local/bin`, add that directory to the SSH command environment or link the
launcher from a directory already on that environment's `PATH`. The rsync
sender uses protected arguments (`-s`), so the ready path travels inside the
rsync protocol. Enforce any path restrictions with a sender that understands
those arguments. Use rsync 3.2.4 or later on both hosts for `--fsync` and
nanosecond timestamp preservation. Verify the setup from the backup account.

```sh
ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes -- demo-source \
  'katchup capture-spool list demo/site --output json'
```

For unattended operation, invoke the absolute installed launcher under the
backup account. Set its `PATH` so it finds `ssh`, `rsync` and `btrfs`. The
account needs read access to its host keys and SSH identity. If the identity
requires an agent, make its socket available to the job through OpenSSH's
`IdentityAgent` or the job's `SSH_AUTH_SOCK` environment variable.

Set `storage.path` to a private directory on a writable Btrfs filesystem,
owned by the collector account with mode `0700`. Katchup can create the
directory when its parent exists. The collector needs permission to create
and delete subvolumes and to reproduce the recorded numeric ownership, modes,
ACLs and xattrs. Receiving arbitrary numeric owners or restricted attributes
can require privileges. A Btrfs mount using `user_subvol_rm_allowed` permits
an unprivileged collector to delete eligible subvolumes it owns. The SSH
source account needs permission to read the captured files and their attributes.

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
An expired snapshot leaves published history before Katchup makes it writable
for deletion. Retained restore points stay read-only.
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

To exercise the installed backup CLI with a disposable loopback SSH server
and real Btrfs history, set `KATCHUP_TEST_SSH=1` and
`KATCHUP_TEST_BTRFS_DIR=/path/to/disposable/btrfs-directory` and run
`.venv/bin/python -m pytest -q tests/test_backup_ssh.py` as an unprivileged user.

# Inventory, restore points, and collection status

Run these commands on the collector. Inventory reads the global and host
YAML files. Backups and status also read the configured local history.
All three commands work offline by default.

```sh
katchup inventory
katchup inventory --host demo
katchup backups demo/site
katchup backups
katchup status demo/site
katchup status --remote --output json
```

Install shell completion with `katchup --install-completion`. The host
filter and source selector completions, including those for plan, capture,
capture-spool, and collect, read the selected configuration. Set it with
`--config` or `KATCHUP_CONFIG`. Type a retired selector explicitly or find
it in the unfiltered backups report.

## Local and remote history

`inventory` lists the component names as configured. A source can appear
here before its first backup. For example, the synthetic configuration in
this repository produces the following inventory.

```text
Host demo
  demo/site
    Files       project
    Volumes     documents, static
    Databases   records
```

`backups` lists local restore points by source, newest first by remote run
completion time. The run ID and available components come from the retained
manifest. Without a selector, the offline report includes every source with
retained runs. Here is an example after retiring `demo/old-site` and adding
`demo/site` before its first collection.

```text
$ katchup backups
demo/old-site (retired)
  Local restore points
    2b5d1a0090fa4acba13fb4f40c6cb2f4  2025-01-02T00:00:00+00:00
      files/project (filesystem-tree-v1)

$ katchup backups demo/site
demo/site
  Local restore points
    None
```

Add `--remote` to backups or status to query the ready spool over the
collector's usual key-authenticated SSH connection. An unfiltered remote
backups report also includes configured sources without local history.
Ready runs awaiting a local transfer appear under a separate heading. A run
already published locally stays in local history while its acknowledgement
is pending. When a query fails, the remote queue is unknown and the report
still includes local history. A retired source has no configured endpoint.

```text
$ katchup backups demo/site --remote
demo/site
  Local restore points
    None
  Remote queue unknown. spool list for demo/site via demo.example.invalid: Connection timed out
```

`status` includes configured sources and previously configured sources with
local collection state. It shows the last successful collection time from
the newest local acknowledgement receipt, including receipts for pruned
runs. A source that has never completed an acknowledgement has no recorded
success time. Pending transfers are locally staged run IDs. Pending
acknowledgements are published run IDs without a confirmed receipt. The
last failure is the latest failed collection recorded for a source after
its local history was opened. A successful retry clears the failure.
Failures before opening writable history are reported by `collect` at the
time they occur.

If collection or another operation holds the source lock, `status` reports
that source as busy and continues to the other sources. A remote status
check skips busy sources. For an available source the query runs without
holding the collector's lock, then the command checks local history against
the returned queue. This accounts for runs collected while the query was
in flight.

## JSON reports

Use `--output json` for a single object with `version: 1`. Hosts, source
selectors, and component names are in lexical order. Retained and ready runs
are ordered newest first by UTC capture completion time, using the run ID to
break ties. A report that includes a remote query failure still exits
successfully. Check the remote state in automation.

| Command | Top-level array | Entry fields |
| --- | --- | --- |
| `inventory` | `hosts` | `host`, `sources` with `selector`, `files`, `volumes`, `databases` |
| `backups` | `sources` | `selector`, `configured`, `runs`, `remote` |
| `status` | `sources` | `selector`, `configured`, `local_state`, `last_successful_collection`, `pending_transfers`, `pending_acknowledgements`, `last_failure`, `remote` |

A retained run has `run_id`, `captured_at`, and `components`. Every
component has `kind`, `name`, and `format`. A failure has `failed_at` and
`error`. When `local_state` is `known`, unrecorded success or failure
fields are `null` and the local pending fields are arrays of run IDs.
When it is `busy`, all four fields are `null`.

The `remote` object always has `state`, `pending`, and `error`. Its state
is `known`, `unknown`, `not_checked`, or `retired`. A known queue has a
`pending` array of objects with `run_id` and `captured_at`, which can be
empty. Otherwise `pending` is `null`. Only an unknown queue has an `error`
message.

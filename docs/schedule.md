# Scheduled backups with systemd

Install Katchup on the backup and source hosts and configure the SSH and
storage access described in [Collection and local history](collection.md).
Run setup on the backup host as the account that owns the backup history,
from a login session with access to that account's systemd user manager.
Use the launcher installed in a permanent location.

## Install and activate

Preview the service, timer and next calendar occurrence.

```sh
katchup schedule install --on-calendar 'Mon..Fri *-*-* 02:00:00 Europe/Berlin' --dry-run
```

Choose a [systemd calendar expression](https://www.freedesktop.org/software/systemd/man/latest/systemd.time.html#Calendar%20Events)
and, if needed, append a timezone installed on the backup host. A preview
with --enable still leaves the filesystem and user manager untouched.
The next calendar occurrence in the preview can differ from the actual
first start if systemd is catching up on a missed run.

```sh
katchup schedule install --on-calendar 'Mon..Fri *-*-* 02:00:00 Europe/Berlin' --enable
```

Omit --enable to install the pair and reload the manager without explicitly
enabling or starting the timer. The units are installed under
$XDG_CONFIG_HOME/systemd/user or ~/.config/systemd/user. If you set
XDG_CONFIG_HOME, it must agree with the user manager's unit search path.
Use `systemctl --user show -p UnitPath` to inspect that path.

The oneshot service runs `katchup --config PATH backup` with the absolute
launcher and configuration paths. Put `--config PATH` before `schedule`
when installing with a custom config path. KATCHUP_CONFIG and the normal
default location also apply. The selected config path is recorded in the
service. Edit the global or host YAML to add a site and the next invocation
will read it. An in-progress sequence resumes from its journal first.

Repeat the install to update an unedited generated unit or retry a failed
activation. If Katchup reports an existing custom or edited unit, inspect it
and move it aside before replacing it. Put local service settings in a
systemd drop-in to keep them across reinstalls. If activation fails after
the files are installed, check the timer's status and rerun with --enable
once the reported problem is fixed.

## Verify, inspect logs and disable

```sh
systemctl --user cat katchup-backup.service katchup-backup.timer
systemctl --user list-timers --all katchup-backup.timer
systemctl --user status katchup-backup.timer
systemctl --user start katchup-backup.service
journalctl --user -u katchup-backup.service -u katchup-backup.timer
```

Starting the service manually runs a real backup under the same runtime
environment as the timer. Verify the resulting history with `katchup backups`
using the same config path. Stop upcoming runs and disable startup with
the user manager using the command below. Any backup already running can
finish.

```sh
systemctl --user disable --now katchup-backup.timer
```

## Run unattended on the backup host

On a system using systemd-logind, enable lingering for the backup account so
its user manager can start at boot and keep running after logout. An
administrator can run the following, replacing `backup-account` with the
account name. The persistent timer can run on startup to catch up if a
calendar event was missed while the timer was inactive.

```sh
sudo loginctl enable-linger backup-account
loginctl show-user backup-account -p Linger
```

The service runs with the backup account's permissions and user-manager
environment. It launches directly without reading interactive shell startup
files or synchronizing dependencies. Keep the launcher, checkout, virtual
environment and Python interpreter accessible after logout. Inspect the
manager's PATH with `systemctl --user show-environment`. If it lacks ssh,
rsync or btrfs, set a persistent PATH with
`systemctl --user edit katchup-backup.service`. Adjust the directories to match
your host.

```ini
[Service]
Environment=PATH=/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin
```

- **SSH.** Under the backup account, preconfigure the source aliases,
  verified host keys and a key available unattended. For a key that needs an
  agent, configure OpenSSH `IdentityAgent` or give the service `SSH_AUTH_SOCK`
  pointing to an agent available after logout and reboot. Test key-based
  authentication in batch mode.
- **Source spool.** Give the source SSH account access to its own private
  spool and permission to capture and read the selected data and metadata.
  Its noninteractive SSH environment needs the Katchup launcher, source YAML,
  rsync and any capture tools. Capture and collection are foreground SSH
  requests from the backup host.
- **Backup storage.** Give the backup account ownership of its private
  storage directory (mode `0700`) on a writable Btrfs filesystem. It must be
  able to write data and metadata, create snapshots and delete eligible
  subvolumes for retention. Where needed, mount Btrfs with
  `user_subvol_rm_allowed` for deletion by the owning user. Check that the
  filesystem and required SSH credentials are available when the manager
  starts at boot.

## Integration verification

The CLI tests check read-only previews, timezone validation, quoting,
conflict handling and retries. With `systemd-analyze` available they verify
the generated unit files. To run the live integration test, use an
unprivileged disposable login account with its own running systemd user
manager, no existing Katchup units, OpenSSH client and server, rsync and a
disposable writable Btrfs directory with subvolume deletion permission.

```sh
KATCHUP_TEST_SSH=1 KATCHUP_TEST_SYSTEMD=1 \
  KATCHUP_TEST_BTRFS_DIR=/path/to/disposable/btrfs-directory \
  .venv/bin/python -m pytest -q tests/test_backup_ssh.py -k scheduled_backup
```

The test uses loopback SSH and real Btrfs snapshots. It verifies timer
activation, starts the service, adds a site to the fixture YAML, starts the
same service again and checks that the new site has a read-only snapshot and
an empty ready spool. It does not reboot the host.

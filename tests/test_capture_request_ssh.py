"""Opt-in loopback OpenSSH tests using the current unprivileged account."""

import getpass
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import pytest

from test_capture import CLI, SELECTOR, configure
from test_capture_request import REQUEST_ID
from test_database_capture import configure as configure_database

pytestmark = pytest.mark.skipif(
    os.getenv("KATCHUP_TEST_SSH") != "1" or os.geteuid() == 0,
    reason="requires opt-in and an unprivileged OpenSSH account",
)


def wait_for(probe):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if result := probe():
            return result
        sleep(0.02)
    pytest.fail("timed out waiting for the SSH fixture")


@pytest.fixture
def ssh_environment():
    return {}


@pytest.fixture
def ssh(tmp_path, ssh_environment):
    sshd = shutil.which("sshd", path=os.defpath + ":/usr/sbin:/usr/local/sbin")
    assert sshd, "KATCHUP_TEST_SSH requires OpenSSH server"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    for key in ("host", "client"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", tmp_path / key],
                       check=True)
    user = getpass.getuser()
    known = tmp_path / "known_hosts"
    known.write_text("katchup-loopback " + (tmp_path / "host.pub").read_text())
    config = tmp_path / "sshd_config"
    home = tmp_path / "home"
    home.mkdir()
    environment = " ".join(
        f"{key}={value}" for key, value in {
            "HOME": home, "XDG_CONFIG_HOME": home / ".config", **ssh_environment,
        }.items()
    )
    config.write_text(
        f"ListenAddress 127.0.0.1\nPort {port}\nHostKey {tmp_path / 'host'}\n"
        f"PidFile {tmp_path / 'sshd.pid'}\nAuthorizedKeysFile {tmp_path / 'client.pub'}\n"
        f"AllowUsers {user}\nUsePAM no\nPermitRootLogin no\nStrictModes no\n"
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\nDisableForwarding yes\n"
        f"PermitUserRC no\nSetEnv {environment}\n"
    )
    args = (
        "ssh", "-F", "/dev/null", "-T", "-n", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
        "-oIdentityAgent=none", "-oGlobalKnownHostsFile=/dev/null",
        "-oStrictHostKeyChecking=yes", "-oHostKeyAlias=katchup-loopback",
        f"-oUserKnownHostsFile={known}", "-oConnectTimeout=3",
        "-i", str(tmp_path / "client"), "-p", str(port), "--", f"{user}@127.0.0.1",
    )
    log = tmp_path / "sshd.log"

    def command(*remote):
        return (*args, shlex.join(map(str, remote)))

    def ready():
        assert server.poll() is None, log.read_text()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except ConnectionRefusedError:
            return False

    with log.open("w") as stream, subprocess.Popen(
        [sshd, "-D", "-e", "-f", config], stderr=stream,
    ) as server:
        try:
            wait_for(ready)
            login = subprocess.run(command("id", "-u"), capture_output=True, text=True, timeout=5)
            assert login.returncode == 0, login.stderr + log.read_text()
            assert int(login.stdout) == os.geteuid() != 0
            yield command
        finally:
            server.terminate()
            server.wait(timeout=5)


def ssh_json(ssh, config, action, *arguments, prefix=()):
    result = subprocess.run(
        ssh(*prefix, CLI, "--config", config, "capture-spool", action, SELECTOR, *arguments,
            "--output", "json"), capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def exited(pid):
    try:
        info = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return True
    return info.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.mark.parametrize("interrupt_remote", [False, True])
def test_disconnect_with_live_writer(ssh, tmp_path, interrupt_remote):
    config = configure_database(tmp_path, "mariadb", {})
    marker = tmp_path / "capture-pid"
    release = tmp_path / "release"
    dump = tmp_path / "mariadb-dump"
    dump.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
from time import monotonic, sleep

print("-- MariaDB dump 10.19  Distrib 11.8.1-MariaDB")
print("-- Server version\\t11.8.1-MariaDB", flush=True)
Path({str(marker)!r}).write_text(str(os.getppid()))
deadline = monotonic() + 30
while not Path({str(release)!r}).exists():
    if monotonic() >= deadline:
        raise SystemExit(1)
    sleep(0.02)
print("-- Dump completed on 2026-01-01 00:00:00")
""")
    dump.chmod(0o700)
    prefix = ("env", f"PATH={tmp_path}:{os.defpath}")
    launch = ssh(*prefix, CLI, "--config", config, "capture-spool", "request", SELECTOR,
                 REQUEST_ID, "--output", "json")
    client = subprocess.Popen(launch, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def status():
        return ssh_json(ssh, config, "status", REQUEST_ID)["status"]

    try:
        pid = wait_for(lambda: marker.read_text() if marker.exists() else None)
        assert status() == "busy"
        assert ssh_json(ssh, config, "request", REQUEST_ID, prefix=prefix)["status"] == "busy"
        partial = tmp_path / "spool" / SELECTOR / "partial"
        attempt, = partial.iterdir()

        # Close the TCP connection without signalling the remote command.
        client.kill()
        stdout, _ = client.communicate(timeout=5)
        assert client.returncode == -signal.SIGKILL and not stdout
        assert status() == "busy"
        subprocess.run(ssh("kill", "-0", pid), check=True, timeout=5)
        if interrupt_remote:
            subprocess.run(ssh("kill", "-KILL", pid), check=True, timeout=5)
            wait_for(lambda: exited(pid))
            assert ssh_json(ssh, config, "request", REQUEST_ID, prefix=prefix)["status"] == "busy"
            assert list(partial.iterdir()) == [attempt]

        release.touch()
        expected = "interrupted" if interrupt_remote else "ready"
        wait_for(lambda: status() == expected)
        replay = ssh_json(ssh, config, "request", REQUEST_ID, prefix=prefix)
        assert replay["status"] == "ready" and replay["run_id"] == attempt.name
        assert ssh_json(ssh, config, "request", REQUEST_ID, prefix=prefix) == replay
        listing = ssh_json(ssh, config, "list")
        entry, = listing["runs"]
        assert entry["manifest_sha256"] == replay["manifest_sha256"]
        assert listing["partial"] == 0
    finally:
        release.touch()
        if client.poll() is None:
            client.kill()
        client.communicate(timeout=5)


def test_disconnect_after_publication_before_reply(ssh, tmp_path):
    page = tmp_path / "page"
    page.write_text("SSH fixture")
    config = configure(tmp_path, files={"doc": {"path": str(page)}})
    capture = shlex.join(map(str, (
        CLI, "--config", config, "capture-spool", "request", SELECTOR, REQUEST_ID,
        "--output", "json",
    )))
    response = tmp_path / "response"
    blocked = tmp_path / "blocked"
    script = (
        f"{capture} > {shlex.quote(str(response))} && "
        f"echo $$ > {shlex.quote(str(blocked))} && exec sleep 30"
    )
    client = subprocess.Popen(ssh("sh", "-c", script), stdout=subprocess.PIPE)
    try:
        pid = wait_for(lambda: blocked.read_text() if blocked.exists() else None)
        published = json.loads(response.read_text())
        assert published["status"] == "ready"
        client.kill()
        stdout, _ = client.communicate(timeout=5)
        assert client.returncode == -signal.SIGKILL and not stdout
        assert ssh_json(ssh, config, "status", REQUEST_ID) == published
        assert ssh_json(ssh, config, "request", REQUEST_ID) == published
        ack = ssh_json(ssh, config, "ack", published["run_id"], published["manifest_sha256"])
        assert ack["acknowledged"] is True
        assert ssh_json(ssh, config, "request", REQUEST_ID) == {**published, "status": "acknowledged"}
        assert ssh_json(ssh, config, "list")["runs"] == []
    finally:
        if client.poll() is None:
            client.kill()
        client.communicate(timeout=5)
        if blocked.exists() and blocked.read_text().strip():
            subprocess.run(ssh("kill", "-TERM", blocked.read_text().strip()), timeout=5, check=False)

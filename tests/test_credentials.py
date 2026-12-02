import os

import pytest

from katchup.capture_fs import CaptureError
from katchup.credentials import MemoryCredentialsUnavailable, load_login, memory_options, validate_login


LOGIN = rb"""[client]
user = "test# ; user"
password = "a\\b # \" ' $(test) "
"""


@pytest.mark.parametrize("line", [
    b"!include /tmp/other.cnf", b"?includedir /tmp", b"[mysqldump]",
    b"host=elsewhere", b"plugin-dir=/tmp", b"result-file=/tmp/dump", b"user=duplicate",
    b"\x00!include /tmp/other.cnf", b"\x0b!include /tmp/other.cnf", b"#" * 1025,
])
def test_login_rejects_non_login_options(line):
    with pytest.raises(CaptureError, match=r"\[client\] login file") as error:
        validate_login(LOGIN + line + b"\n")
    assert "test# ; user" not in str(error.value)


def test_login_preserves_native_quoting_and_strips_full_line_comments():
    assert validate_login(b"; local note\r\n" + LOGIN.replace(b"\n", b"\r\n")) == LOGIN


def test_collector_requires_private_regular_file(tmp_path):
    path = tmp_path / "login.cnf"
    path.write_bytes(LOGIN)
    path.chmod(0o600)
    assert load_login(path) == LOGIN
    path.chmod(0o640)
    with pytest.raises(CaptureError, match="mode 0600"):
        load_login(path)
    link = tmp_path / "link.cnf"
    link.symlink_to(path)
    with pytest.raises(CaptureError, match="symlinks are refused"):
        load_login(link)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(CaptureError, match="regular"):
        load_login(fifo)


def test_unavailable_memfd_fails_without_fallback(monkeypatch):
    def unavailable(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(os, "memfd_create", unavailable, raising=False)
    with pytest.raises(MemoryCredentialsUnavailable, match=r"Linux memfd"):
        with memory_options(LOGIN):
            pytest.fail("unexpected credential handoff")

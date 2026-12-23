from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

from session_ledger import log

LINE_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (\S+) (\S+) (\S+) (\S+)(?: (.*))?$")


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.log"
    log.configure(path, "capture-start")
    return path


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


def test_line_format_and_sid8(log_path: Path) -> None:
    log.info("db_open", "opened ok", sid="0123456789abcdef")
    (line,) = _lines(log_path)
    m = LINE_RE.match(line)
    assert m is not None, line
    assert m.groups() == ("INFO", "capture-start", "01234567", "db_open", "opened ok")


def test_missing_sid_and_cmd_are_dashes(tmp_path: Path) -> None:
    path = tmp_path / "l.log"
    log.configure(path, "")
    log.warn("code_only")
    m = LINE_RE.match(_lines(path)[0])
    assert m is not None and m.groups() == ("WARN", "-", "-", "code_only", None)


def test_message_is_one_line_home_shortened_and_capped(log_path: Path, isolated) -> None:
    home = str(isolated.home)
    log.error("x", f"first\nsecond {home}/a/b {home}extra")
    (line,) = _lines(log_path)
    assert "first second ~/a/b " in line
    assert f"{home}extra" in line  # only shortened at a path boundary
    log.error("y", "z" * 1000)
    assert len(LINE_RE.match(_lines(log_path)[1]).group(5)) == log.MAX_MESSAGE_CHARS


def test_each_entry_is_one_os_write_and_closes_its_fd(log_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []
    real_open, real_write, real_close = os.open, os.write, os.close

    def spy_open(path, flags, mode=0o777, *a, **k):
        fd = real_open(path, flags, mode, *a, **k)
        if Path(path) == log_path:
            assert flags & os.O_APPEND and flags & os.O_CREAT
            calls.append(("open", fd))
        return fd

    def spy_write(fd, data):
        if any(c == ("open", fd) for c in calls):
            calls.append(("write", fd))
            assert data.endswith(b"\n") and data.count(b"\n") == 1
        return real_write(fd, data)

    def spy_close(fd):
        if any(c == ("open", fd) for c in calls):
            calls.append(("close", fd))
        return real_close(fd)

    monkeypatch.setattr(log.os, "open", spy_open)
    monkeypatch.setattr(log.os, "write", spy_write)
    monkeypatch.setattr(log.os, "close", spy_close)
    log.info("a")
    log.info("b")
    monkeypatch.undo()
    kinds = [k for k, _ in calls]
    assert kinds == ["open", "write", "close", "open", "write", "close"]


def test_log_file_mode_is_0600(log_path: Path) -> None:
    log.info("mode")
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600


def test_rotation_keeps_one_backup(log_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(log, "LOG_MAX_BYTES", 300)
    for i in range(40):
        log.info("fill", f"entry {i:03d} " + "x" * 40)
    backup = Path(f"{log_path}.1")
    assert backup.exists() and log_path.exists()
    assert log_path.stat().st_size < 300 + 200
    assert not Path(f"{log_path}.2").exists()
    assert "entry 039" in log_path.read_text()


def test_logging_failures_are_swallowed(tmp_path: Path) -> None:
    log.configure(tmp_path / "missing-dir" / "x.log", "c")
    log.error("nowhere")  # parent dir missing: must not raise
    log.configure(tmp_path, "c")  # a directory, not a file
    log.error("nowhere")
    log.configure(None, "c")
    log.error("unconfigured")


def test_describe_exception_is_type_and_first_line(isolated) -> None:
    exc = OSError(f"cannot open {isolated.home}/secret/path\nsecond line with token=abc")
    text = log.describe_exception(exc)
    assert text == "OSError: cannot open ~/secret/path"
    assert log.describe_exception(KeyError()) == "KeyError"


def test_set_session_is_the_default_sid(log_path: Path) -> None:
    log.info("before")
    log.set_session("abcdef0123456789")
    log.info("after")
    log.info("explicit", sid="99999999zz")
    sids = [LINE_RE.match(line).group(3) for line in _lines(log_path)]
    assert sids == ["-", "abcdef01", "99999999"]
    log.configure(log_path, "capture-start")  # configure resets the default
    log.info("reset")
    assert LINE_RE.match(_lines(log_path)[-1]).group(3) == "-"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("failed token=abc123XYZ here", "failed token=<redacted> here"),
        ("auth_token: s3cr3t-value", "auth_token: <redacted>"),
        ('"password": "hunter2 two"', '"password": <redacted>'),
        ("api-key=k1 API_KEY=k2 access_key=k3", "api-key=<redacted> API_KEY=<redacted> access_key=<redacted>"),
        ("Authorization: Bearer eyJhbGciOi.abc", "Authorization: <redacted>"),
        ("header bearer eyJhbGciOi.abc end", "header bearer <redacted> end"),
        ("cookie=sessionid=xyz", "cookie=<redacted>"),
        ("key sk-live-0123456789abcdef in text", "key <redacted> in text"),
        ("ghp_0123456789abcdefABCDEF and xoxb-1234-5678-abcdefgh", "<redacted> and <redacted>"),
        ("aws AKIAABCDEFGHIJKLMNOP done", "aws <redacted> done"),
    ],
)
def test_redact_secrets(text: str, expected: str) -> None:
    assert log.redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "head 0123456789abcdef0123456789abcdef01234567",
        "session 8d908865-92b1-4233-9bbc-6b7d84ce4c24",
        "~/secret/dir/token.txt and /tmp/password-store",
        "payload_unknown_fields api_key,auth_token,password",
        "tokens 5 secrets none",
        "captured session_end quality=complete total=230",
    ],
)
def test_redact_leaves_ordinary_text_alone(text: str) -> None:
    assert log.redact(text) == text


def test_log_lines_are_redacted(log_path: Path, isolated) -> None:
    log.error("hook_crash", log.describe_exception(OSError(f"at {isolated.home}/x token=abc123XYZ\npassword=hunter2")))
    (line,) = _lines(log_path)
    assert line.endswith("hook_crash OSError: at ~/x token=<redacted>")
    assert "abc123XYZ" not in line and "hunter2" not in line

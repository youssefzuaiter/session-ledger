"""Self-tests for the isolation guard. They never touch a real path: the audit
hook raises before the syscall, and the intended violations are cleared so the
run itself stays green. For a new path, use an action that is harmless without
the guard too (open a file that isn't there): the test is first run before the
guard covers the path."""

from __future__ import annotations

import os
import socket
import sqlite3
from pathlib import Path

import guard
import pytest
from helpers import run_python

PROBE_NAME = "session-ledger-guard-selftest-does-not-exist"


def _clear_intended(before: int) -> None:
    del guard.violations[before:]
    report = Path(os.environ[guard.REPORT_ENV])
    if report.exists():
        report.unlink()


@pytest.mark.parametrize(
    "action",
    [
        lambda: open(guard.REAL_CLAUDE_DIR / PROBE_NAME),
        lambda: os.mkdir(guard.REAL_CLAUDE_DIR / PROBE_NAME),
        lambda: sqlite3.connect(str(guard.REAL_DATA_DIRS[0] / PROBE_NAME)),
        lambda: os.listdir(guard.REAL_DATA_DIRS[0]),
        lambda: open(guard.REAL_HOME / "Claude archive" / PROBE_NAME),
        lambda: os.listdir(guard.REAL_HOME / "Library" / "LaunchAgents"),
        lambda: open(guard.REAL_HOME / "Claude backup" / PROBE_NAME),
        lambda: open(guard.REAL_HOME / "Library" / "CloudStorage" / PROBE_NAME),
    ],
    ids=["open-claude", "mkdir-claude", "sqlite-datadir", "listdir-datadir", "open-archive", "listdir-launchagents",
         "open-backup", "open-cloudstorage"],
)
def test_guard_blocks_real_paths_before_access(action) -> None:
    before = len(guard.violations)
    with pytest.raises(guard.GuardViolation):
        action()
    assert len(guard.violations) == before + 1
    assert not (guard.REAL_CLAUDE_DIR / PROBE_NAME).exists()
    _clear_intended(before)


def test_guard_allows_tmp_paths(tmp_path: Path) -> None:
    (tmp_path / "ok.txt").write_text("x")
    assert not guard.is_forbidden(tmp_path / "ok.txt")
    assert guard.is_forbidden(guard.REAL_CLAUDE_DIR / "projects")
    assert not guard.is_forbidden(str(guard.REAL_CLAUDE_DIR) + "-not-it")
    assert guard.is_forbidden(guard.REAL_HOME / "claude ARCHIVE" / "x.zip")  # APFS ignores case
    assert not guard.is_forbidden(guard.REAL_HOME / "Claude archive 2")
    assert guard.is_forbidden(guard.REAL_HOME / "claude backup" / "index.age")
    assert not guard.is_forbidden(guard.REAL_HOME / "Library")


def test_guard_is_active_in_subprocesses() -> None:
    before = len(guard.violations)
    code = (
        "import guard, sys\n"
        f"open(guard.REAL_CLAUDE_DIR / {PROBE_NAME!r})\n"
    )
    result = run_python(code)
    assert result.returncode != 0
    assert "GuardViolation" in result.stderr
    report = Path(os.environ[guard.REPORT_ENV])
    assert report.exists() and PROBE_NAME in report.read_text()
    _clear_intended(before)


def test_isolated_fixture_redirects_home_and_paths(isolated) -> None:
    assert Path.home() == isolated.home
    assert isolated.paths.data_dir.is_relative_to(isolated.root)
    assert isolated.paths.projects_dir.is_relative_to(isolated.root)
    assert isolated.paths.archive_dir.is_relative_to(isolated.root)


@pytest.mark.parametrize("address", [
    ("127.0.0.1", guard.OLLAMA_PORT), ("localhost", guard.OLLAMA_PORT), ("::1", guard.OLLAMA_PORT, 0, 0),
    ("192.0.2.1", 80),
])
def test_guard_blocks_the_real_ollama_and_other_computers(address: tuple) -> None:
    """docs/M7.md §7. The connection would fail or hang, so the guard must stop it before."""
    before = len(guard.violations)
    with socket.socket(socket.AF_INET6 if ":" in address[0] else socket.AF_INET) as s:
        s.settimeout(0.2)
        with pytest.raises(guard.GuardViolation):
            s.connect(address)
    assert len(guard.violations) == before + 1
    _clear_intended(before)


def test_guard_blocks_looking_up_another_computer() -> None:
    before = len(guard.violations)
    with pytest.raises(guard.GuardViolation):
        socket.getaddrinfo("example.invalid", 443)
    _clear_intended(before)


def test_guard_allows_other_ports_of_this_mac_and_socket_files(tmp_path: Path) -> None:
    before = len(guard.violations)
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname(), timeout=5):
        pass
    with socket.socket(socket.AF_UNIX) as s, pytest.raises(OSError) as error:
        s.connect("no-such-socket")
    assert not isinstance(error.value, guard.GuardViolation) and len(guard.violations) == before


def test_guard_stops_a_connection_in_a_subprocess() -> None:
    before = len(guard.violations)
    proc = run_python("import guard, http.client\n"
                      "http.client.HTTPConnection('127.0.0.1', guard.OLLAMA_PORT, timeout=0.2).request('GET', '/')\n")
    assert proc.returncode != 0 and "GuardViolation" in proc.stderr
    assert str(guard.OLLAMA_PORT) in Path(os.environ[guard.REPORT_ENV]).read_text()
    _clear_intended(before)

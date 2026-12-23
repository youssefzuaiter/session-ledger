"""Test isolation (CLAUDE.md testing rules). Never weaken or skip this guard.

- Before any test runs, an audit hook (tests/support/guard.py) is installed that
  raises before any access to the real ~/.claude, the real ledger data dir, the
  real ~/Claude archive and ~/Claude backup, ~/Library/LaunchAgents or
  ~/Library/CloudStorage.
- Every test runs with HOME, all SESSION_LEDGER_* paths, XDG_DATA_HOME and
  CLAUDE_CONFIG_DIR pointing under its tmp_path, and the fixture asserts that
  every resolved path is inside tmp_path.
- A violation fails the test (teardown) and the whole run (session finish),
  including violations in guarded subprocesses and ones swallowed by the code
  under test. The run also fails if a real data dir changed.
"""

from __future__ import annotations

import dataclasses
import os
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))

import benchtable  # noqa: E402
import guard  # noqa: E402

_REAL_DATA_BEFORE = guard.snapshot_real_data_dirs()
guard.install()

from gitrepo import GitShim, make_repo, write_shim  # noqa: E402

from session_ledger import log  # noqa: E402
from session_ledger.config import Paths, resolve_paths  # noqa: E402


@dataclass(frozen=True)
class Isolated:
    root: Path
    home: Path
    paths: Paths


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Isolated]:
    home = tmp_path / "home"
    home.mkdir()
    data = tmp_path / "data"
    report = tmp_path / "guard-violations.txt"
    env = {
        "HOME": home,
        "SESSION_LEDGER_HOME": data,
        "SESSION_LEDGER_DB": data / "ledger.db",
        "SESSION_LEDGER_LOG": data / "ledger.log",
        "SESSION_LEDGER_SPOOL": data / "spool",
        "SESSION_LEDGER_PROJECTS_DIR": tmp_path / "projects",
        "SESSION_LEDGER_ARCHIVE": tmp_path / "archive",
        "SESSION_LEDGER_BACKUP": tmp_path / "backup",
        "XDG_DATA_HOME": tmp_path / "xdg",
        "CLAUDE_CONFIG_DIR": tmp_path / "claude",
        guard.REPORT_ENV: report,
    }
    for name, value in env.items():
        monkeypatch.setenv(name, str(value))
    # CLAUDE_CODE_SESSION_ID: pytest started from a Claude Code session inherits that
    # session's real id, which the /wrap session check (docs/M2.md MD3) must never see.
    for name in ("SESSION_LEDGER_DISABLE", "SESSION_LEDGER_RUN_KIND", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)

    paths = resolve_paths()
    for f in dataclasses.fields(paths):
        value: Path = getattr(paths, f.name)
        assert value.is_relative_to(tmp_path), f"{f.name} resolves outside tmp_path"

    log.configure(None, "-")
    before = len(guard.violations)
    yield Isolated(root=tmp_path, home=home, paths=paths)
    log.configure(None, "-")

    found = list(guard.violations[before:])
    if report.exists():
        found += [line for line in report.read_text().splitlines() if line]
    if found:
        pytest.fail("isolation guard: real path touched: " + "; ".join(found), pytrace=False)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    problems: list[str] = []
    if guard.violations:
        problems.append("real paths touched: " + "; ".join(guard.violations))
    if guard.snapshot_real_data_dirs() != _REAL_DATA_BEFORE:
        problems.append("a real ledger data dir changed during the run")
    if problems:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            for problem in problems:
                reporter.write_line(f"ISOLATION GUARD FAILED: {problem}", red=True)


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    rows = config.stash.get(benchtable.ROWS, None)
    if rows:
        terminalreporter.section("T41 latency benchmark")
        for line in benchtable.format_table(rows):
            terminalreporter.write_line(line)


@pytest.fixture
def git_shim(isolated: Isolated, monkeypatch: pytest.MonkeyPatch) -> GitShim:
    """A recording `git` shim first on PATH (it can sleep or fail on a subcommand)."""
    shim = write_shim(isolated.root)
    monkeypatch.setenv("PATH", f"{shim.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    for name in ("SHIM_SLEEP_ON", "SHIM_SLEEP_S", "SHIM_FAIL_ON"):
        monkeypatch.delenv(name, raising=False)
    return shim


@pytest.fixture
def repo(isolated: Isolated) -> Path:
    """A real git repo (branch `main`, one commit) under tmp_path."""
    return make_repo(isolated.root / "repo")


@pytest.fixture
def conn(isolated: Isolated) -> Iterator[sqlite3.Connection]:
    """A ledger connection on this test's isolated DB."""
    from session_ledger import db

    connection = db.connect(isolated.paths.db, busy_timeout_ms=5000)
    try:
        yield connection
    finally:
        connection.close()

"""CP-C concurrency: parallel hooks (T34) and a locked DB → spool → ingest (T35)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from helpers import ROOM, popen_python
from hookrun import (
    LOG_LINE_RE,
    fixture_payload,
    log_lines,
    read_rows,
    realpath,
    run_hook,
    spool_files,
    wait_for_fresh_dedup_window,
)

from session_ledger import db, reconcile, spool
from session_ledger.config import HOOK_BUDGET_END_MS
from session_ledger.deadline import now_ms

END_FIXTURE = "s11b-end-prompt-input-exit.json"
START_FIXTURE = "s11b-start-startup.json"
SESSION_END_DEFAULT_BUDGET_MS = 1500  # Claude Code's default for all SessionEnd hooks


@pytest.fixture(autouse=True)
def _git_isolation(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))


@pytest.fixture
def plain_dir(isolated) -> Path:
    path = isolated.root / "plain"
    path.mkdir()
    return path


def _env(workdir: Path) -> dict[str, str]:
    return {"CLAUDE_PROJECT_DIR": str(workdir), "CLAUDE_CODE_ENTRYPOINT": "cli"}


def _codes(log_path: Path) -> list[str]:
    return [re.match(LOG_LINE_RE, line).group(4) for line in log_lines(log_path)]


# ------------------------------------------------------------------ T34


def test_t34_parallel_capture_end_processes(isolated, plain_dir: Path) -> None:
    home = isolated.home
    distinct = [fixture_payload(END_FIXTURE, home, cwd=str(plain_dir), session_id=f"parallel-{i}") for i in range(5)]
    duplicate = fixture_payload(END_FIXTURE, home, cwd=str(plain_dir), session_id="parallel-dup")
    payloads = distinct + [duplicate] * 5
    assert not isolated.paths.db.exists()  # fresh DB: the init race is part of the test
    wait_for_fresh_dedup_window()
    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        runs = list(pool.map(lambda p: run_hook("capture-end", p, env=_env(plain_dir)), payloads))
    assert all(r.silent_and_zero for r in runs), [(r.returncode, r.stdout, r.stderr) for r in runs]
    events = read_rows(isolated.paths.db)
    assert len(events) == 6
    assert sorted({e["session_id"] for e in events}) == ["parallel-0", "parallel-1", "parallel-2", "parallel-3", "parallel-4", "parallel-dup"]
    assert len(read_rows(isolated.paths.db, "SELECT * FROM sessions")) == 6
    assert spool_files(isolated.paths.spool_dir) == []
    text = isolated.paths.log.read_text()
    assert "database is locked" not in text and " ERROR " not in text and "db_unavailable" not in text
    codes = _codes(isolated.paths.log)
    assert (codes.count("captured"), codes.count("duplicate")) == (6, 4)


# ------------------------------------------------------------------ T35

LOCK_HOLDER = """
import sys, time
from pathlib import Path
from session_ledger import db
mode, db_path, ready, release = sys.argv[1:5]
conn = db.connect(Path(db_path), busy_timeout_ms=5000)
if mode == "begin-exclusive":
    conn.execute("BEGIN EXCLUSIVE")
else:  # locking_mode=EXCLUSIVE: after one write, other connections can't even read
    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    conn.execute("BEGIN EXCLUSIVE")
    conn.execute("COMMIT")
open(ready, "w").close()
give_up = time.monotonic() + 30
while not Path(release).exists() and time.monotonic() < give_up:
    time.sleep(0.005)
if len(sys.argv) > 5:  # hold a little longer after the release signal
    time.sleep(float(sys.argv[5]))
if conn.in_transaction:
    conn.execute("ROLLBACK")
conn.close()
"""


def _wait_for(path: Path, timeout_s: float = 15.0) -> None:
    give_up = time.monotonic() + timeout_s
    while not path.exists():
        assert time.monotonic() < give_up, f"timed out waiting for {path.name}"
        time.sleep(0.01)


def _hook_total_ms(log_path: Path) -> int:
    for line in log_lines(log_path):
        m = re.search(r" spooled session_end file=\S+ total=(\d+)ms$", line)
        if m:
            return int(m.group(1))
    raise AssertionError("no spooled line in the log")


RETRY_SPY = """
from pathlib import Path
import session_ledger.deadline as deadline_mod
_slice = deadline_mod.Deadline.busy_slice_ms
def _spy(self, *, first=False):
    if not first:  # the hook is retrying after a busy attempt: tell the lock holder
        Path({marker!r}).touch()
    return _slice(self, first=first)
deadline_mod.Deadline.busy_slice_ms = _spy
"""


@pytest.mark.parametrize("lock_mode", ["begin-exclusive", "locking-mode-exclusive"])
def test_lock_released_during_the_wait_is_captured_not_spooled(isolated, plain_dir: Path, lock_mode: str) -> None:
    ready, retrying = isolated.root / "locked", isolated.root / "retrying"
    # The holder releases its lock 150 ms after the hook's first retry: the hook keeps waiting in slices.
    holder = popen_python(LOCK_HOLDER, lock_mode, str(isolated.paths.db), str(ready), str(retrying), "0.15")
    try:
        _wait_for(ready)
        payload = fixture_payload(END_FIXTURE, isolated.home, cwd=str(plain_dir))
        run = run_hook("capture-end", payload, env=_env(plain_dir), inject=RETRY_SPY.format(marker=str(retrying)))
    finally:
        retrying.touch()
        holder.wait(timeout=15)
    assert holder.returncode == 0, holder.stderr.read()
    assert run.silent_and_zero
    assert retrying.exists()
    (ev,) = read_rows(isolated.paths.db)
    assert (ev["event_type"], ev["ingested_from_spool"]) == ("session_end", 0)
    assert spool_files(isolated.paths.spool_dir) == []
    codes = _codes(isolated.paths.log)
    assert "captured" in codes and "db_unavailable" not in codes
    (waited,) = [line for line in log_lines(isolated.paths.log) if " db_busy_waited " in line]
    assert int(waited.rsplit("attempts=", 1)[1]) >= 2
    timings = json.loads(ev["timings_json"])
    assert timings["db"] >= 150 and timings["total"] <= HOOK_BUDGET_END_MS * ROOM


@pytest.mark.parametrize("ingest_by", ["ingest_pending", "next-hook", "reconcile"])
@pytest.mark.parametrize("lock_mode", ["begin-exclusive", "locking-mode-exclusive"])
def test_t35_locked_db_spools_within_budget_then_ingests_once(
    isolated, plain_dir: Path, lock_mode: str, ingest_by: str
) -> None:
    ready, release = isolated.root / "locked", isolated.root / "release"
    holder = popen_python(LOCK_HOLDER, lock_mode, str(isolated.paths.db), str(ready), str(release))
    try:
        _wait_for(ready)
        if lock_mode == "locking-mode-exclusive":  # the setup really blocks readers
            probe = sqlite3.connect(isolated.paths.db, timeout=0.05)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                probe.execute("SELECT count(*) FROM events").fetchone()
            probe.close()
        payload = fixture_payload(END_FIXTURE, isolated.home, cwd=str(plain_dir))
        run = run_hook("capture-end", payload, env=_env(plain_dir))
        assert run.silent_and_zero
        assert run.wall_ms < SESSION_END_DEFAULT_BUDGET_MS, run.wall_ms
        assert _hook_total_ms(isolated.paths.log) <= HOOK_BUDGET_END_MS * ROOM
        (spooled,) = spool_files(isolated.paths.spool_dir)
        assert stat.S_IMODE(os.stat(spooled).st_mode) == 0o600
        assert "db_unavailable" in _codes(isolated.paths.log)
    finally:
        release.touch()
        holder.wait(timeout=15)
    assert holder.returncode == 0, holder.stderr.read()
    assert read_rows(isolated.paths.db) == []

    if ingest_by == "ingest_pending":
        conn = db.connect(isolated.paths.db, busy_timeout_ms=5000)
        try:
            first = spool.ingest_pending(conn, isolated.paths.spool_dir)
            second = spool.ingest_pending(conn, isolated.paths.spool_dir)
        finally:
            conn.close()
        assert (first.ingested, second.ingested, second.duplicates) == (1, 0, 0)
        (ev,) = read_rows(isolated.paths.db)
        assert (ev["session_id"], ev["event_type"], ev["ingested_from_spool"]) == (
            "e2231ede-1565-444f-94ae-9c23ac4b5abe",
            "session_end",
            1,
        )
    elif ingest_by == "reconcile":
        isolated.paths.projects_dir.mkdir()
        conn = db.connect(isolated.paths.db, busy_timeout_ms=5000)
        try:
            now = now_ms()
            first = reconcile.run(conn, isolated.paths.projects_dir, isolated.paths.spool_dir, now=now)
            second = reconcile.run(conn, isolated.paths.projects_dir, isolated.paths.spool_dir, now=now)
        finally:
            conn.close()
        assert (first.spool_ingested, second.spool_ingested, first.scanned) == (1, 0, 0)
        (ev,) = read_rows(isolated.paths.db)
        assert (ev["event_type"], ev["ingested_from_spool"]) == ("session_end", 1)
    else:
        nxt = fixture_payload(START_FIXTURE, isolated.home, cwd=str(plain_dir), session_id="next-session")
        assert run_hook("capture-start", nxt, env=_env(plain_dir)).silent_and_zero
        events = read_rows(isolated.paths.db)
        assert sorted((e["session_id"], e["ingested_from_spool"]) for e in events) == [
            ("e2231ede-1565-444f-94ae-9c23ac4b5abe", 1),
            ("next-session", 0),
        ]
        assert "spool_ingest ingested=1 duplicates=0 failed=0 moved=0 stopped=-" in isolated.paths.log.read_text()
    assert spool_files(isolated.paths.spool_dir) == []
    session = read_rows(isolated.paths.db, "SELECT * FROM sessions WHERE session_id LIKE 'e2231ede%'")[0]
    assert session["lifecycle_status"] == "ended"

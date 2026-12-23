"""T02 (concurrent first-time init) and T62 (write contention honours busy_timeout)."""

from __future__ import annotations

import select
import sqlite3
import subprocess
import time

from helpers import make_event, popen_python

from session_ledger import db


def _readline(proc: subprocess.Popen[str], timeout: float = 15.0) -> str:
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    assert ready, "child did not respond in time"
    return proc.stdout.readline().strip()


def test_t02_concurrent_first_time_init(isolated) -> None:
    start_at = time.time() + 2.0
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from session_ledger import db\n"
        "start_at = float(sys.argv[2])\n"
        "while time.time() < start_at:\n"
        "    time.sleep(0.001)\n"
        "c = db.connect(Path(sys.argv[1]), busy_timeout_ms=5000)\n"
        "c.close()\n"
    )
    procs = [popen_python(code, str(isolated.paths.db), repr(start_at)) for _ in range(5)]
    results = [p.communicate(timeout=60) + (p.returncode,) for p in procs]
    for out, err, rc in results:
        assert (rc, err) == (0, ""), err
    raw = sqlite3.connect(str(isolated.paths.db))
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
        kinds = raw.execute(
            "SELECT type, count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_autoindex_%' GROUP BY type"
        ).fetchall()
        assert dict(kinds) == {"table": 6, "trigger": 10, "index": 7}
    finally:
        raw.close()


HOLDER = """
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("BEGIN")
c.execute("SELECT count(*) FROM events").fetchone()   # a read transaction
print("reading", flush=True)
time.sleep(0.1)
c.execute(
    "INSERT INTO events (id, session_id, event_type, occurred_ms, capture_quality, run_kind,"
    " idempotency_key, tool_version, created_ms)"
    " VALUES ('holder', 'holder-session', 'session_start', 1, 'complete', 'unknown', 'holder-key', 'test', 1)"
)                                                     # now holds the write lock
print("locked", flush=True)
time.sleep(0.3)
c.execute("COMMIT")
print("done", flush=True)
"""


def test_t62_write_contention_waits_for_busy_timeout(isolated) -> None:
    db.connect(isolated.paths.db, busy_timeout_ms=1000).close()
    holder = popen_python(HOLDER, str(isolated.paths.db))
    try:
        assert _readline(holder) == "reading"
        assert _readline(holder) == "locked"
        conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            t0 = time.monotonic()
            assert db.insert_event(conn, make_event(occurred_ms=2)) is True
            waited_ms = (time.monotonic() - t0) * 1000
            isolation_level = conn.isolation_level
        finally:
            conn.close()
        assert _readline(holder) == "done"
        assert holder.wait(timeout=15) == 0
    finally:
        if holder.poll() is None:
            holder.kill()
        holder.communicate()

    assert 50 <= waited_ms < 1000, waited_ms
    assert isolation_level is None
    begins = [s for s in statements if s.strip().upper().startswith("BEGIN")]
    assert begins == ["BEGIN IMMEDIATE"]
    assert statements[0] == "BEGIN IMMEDIATE" and statements[-1] == "COMMIT"
    raw = sqlite3.connect(str(isolated.paths.db))
    try:
        assert raw.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    finally:
        raw.close()

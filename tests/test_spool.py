"""Spool write and ingest (docs/M1.md §5.6; T36, plus T35's ingest step)."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
from helpers import counts, make_event, popen_python

from session_ledger import db, log, spool
from session_ledger.db import NewEvent

NAME_RE = re.compile(r"^\d+-[0-9a-f]{32}\.json$")


def _rich_event(**overrides) -> NewEvent:
    base = dict(
        session_id="8d908865-92b1-4233-9bbc-6b7d84ce4c24",
        event_type="session_end",
        occurred_ms=1_796_460_686_939,
        key="spool-key-1",
        end_reason="prompt_input_exit",
        missing_fields=("git_status",),
        capture_quality="partial",
        is_git_repo=True,
        cwd="/tmp/x",
        repo_root="/tmp/x",
        head_state="branch",
        branch="main",
        dirty_count=2,
        dirty_files=({"xy": "??", "path": "caf\udce9.txt", "orig": None}, {"xy": "R.", "path": "b", "orig": "a"}),
        run_kind="interactive",
        run_kind_basis="entrypoint",
        timings={"stdin": 1, "git": 20},
        payload={"session_id": "8d908865-92b1-4233-9bbc-6b7d84ce4c24", "reason": "prompt_input_exit"},
    )
    base.update(overrides)
    return make_event(**base)


@pytest.fixture
def spool_dir(isolated) -> Path:
    return isolated.paths.spool_dir


# ----------------------------------------------------------------- write


def test_write_is_0600_in_0700_dir_and_round_trips(spool_dir: Path) -> None:
    ev = _rich_event()
    path = spool.write_spool(spool_dir, ev)
    assert path.parent == spool_dir and NAME_RE.match(path.name) and path.name.startswith(f"{ev.occurred_ms}-")
    assert stat.S_IMODE(os.stat(spool_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert sorted(os.listdir(spool_dir)) == [path.name]  # no temp file left behind
    back = spool.event_from_spool(path.read_bytes())
    assert back.ingested_from_spool is True
    assert back == NewEvent(**{**ev.__dict__, "ingested_from_spool": True})


def test_failed_write_leaves_no_temp_file(spool_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(fd: int) -> None:
        raise OSError("injected fsync failure")

    monkeypatch.setattr(spool.os, "fsync", boom)
    with pytest.raises(spool.SpoolError, match="injected fsync failure"):
        spool.write_spool(spool_dir, _rich_event())
    assert os.listdir(spool_dir) == []


def test_pending_ignores_temp_failed_and_foreign_files(spool_dir: Path) -> None:
    a = spool.write_spool(spool_dir, _rich_event(occurred_ms=2000, key="a"))
    b = spool.write_spool(spool_dir, _rich_event(occurred_ms=100, key="b"))
    (spool_dir / ".tmp-0123").write_text("partial")
    (spool_dir / "notes.txt").write_text("x")
    (spool_dir / "failed").mkdir()
    (spool_dir / "failed" / b.name).write_text("old")
    assert spool.pending(spool_dir) == [b, a]  # oldest occurred_ms first
    assert spool.pending(spool_dir / "missing") == []


# ---------------------------------------------------------------- ingest


def test_ingest_inserts_once_and_deletes(conn: sqlite3.Connection, spool_dir: Path) -> None:
    path = spool.write_spool(spool_dir, _rich_event())
    report = spool.ingest_pending(conn, spool_dir)
    assert (report.ingested, report.duplicates, report.failed_attempts, report.stopped) == (1, 0, 0, None)
    assert not path.exists()
    assert counts(conn) == (1, 1)
    row = conn.execute("SELECT ingested_from_spool, idempotency_key, occurred_ms FROM events").fetchone()
    assert row == (1, "spool-key-1", 1_796_460_686_939)
    report = spool.ingest_pending(conn, spool_dir)  # nothing left
    assert (report.ingested, report.duplicates) == (0, 0)


def test_t36_replaying_the_same_file_is_a_duplicate(conn: sqlite3.Connection, spool_dir: Path, isolated) -> None:
    path = spool.write_spool(spool_dir, _rich_event())
    copy = isolated.root / "copy.json"
    shutil.copy(path, copy)
    assert spool.ingest_pending(conn, spool_dir).ingested == 1
    shutil.copy(copy, path)
    report = spool.ingest_pending(conn, spool_dir)
    assert (report.ingested, report.duplicates) == (0, 1)
    assert not path.exists()
    assert counts(conn) == (1, 1)


def test_t36_corrupt_file_goes_to_failed_after_three_attempts(conn: sqlite3.Connection, spool_dir: Path) -> None:
    good = spool.write_spool(spool_dir, _rich_event(occurred_ms=5, key="good"))
    bad = spool_dir / f"1-{'a' * 32}.json"
    bad.write_bytes(b'{"spool_version": 1, "event": {"trunc')
    base = bad.name[: -len(".json")]
    expected = [f"{base}.retry1.json", f"{base}.retry2.json", None]
    for attempt, name in enumerate(expected, start=1):
        report = spool.ingest_pending(conn, spool_dir)
        assert report.failed_attempts == 1
        if name is None:
            assert report.moved_to_failed == 1
            assert (spool_dir / "failed" / f"{base}.json").read_bytes() == b'{"spool_version": 1, "event": {"trunc'
            assert stat.S_IMODE(os.stat(spool_dir / "failed").st_mode) == 0o700
        else:
            assert (spool_dir / name).exists()
        if attempt == 1:
            assert report.ingested == 1 and not good.exists()  # one bad file doesn't block the rest
    assert spool.pending(spool_dir) == []
    assert counts(conn) == (1, 1)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["event"].pop("branch"),
        lambda d: d["event"].update(extra="x"),
        lambda d: d["event"].update(event_type="session_middle"),
        lambda d: d["event"].update(run_kind="robot"),
        lambda d: d["event"].update(session_id="a/b"),
        lambda d: d["event"].update(occurred_ms="soon"),
        lambda d: d["event"].update(head_state="weird"),  # rejected by the DB CHECK
        lambda d: d.update(spool_version=2),
    ],
    ids=["missing-field", "extra-field", "bad-type", "bad-run-kind", "bad-sid", "bad-time", "db-check", "version"],
)
def test_t36_invalid_event_counts_as_an_attempt(conn: sqlite3.Connection, spool_dir: Path, mutate) -> None:
    path = spool.write_spool(spool_dir, _rich_event())
    doc = json.loads(path.read_bytes())
    mutate(doc)
    path.write_text(json.dumps(doc))
    report = spool.ingest_pending(conn, spool_dir)
    assert (report.ingested, report.failed_attempts) == (0, 1)
    assert counts(conn) == (0, 0)
    assert [p.name for p in spool.pending(spool_dir)] == [path.name.replace(".json", ".retry1.json")]


def test_busy_db_stops_without_counting_an_attempt(isolated, conn: sqlite3.Connection, spool_dir: Path) -> None:
    path = spool.write_spool(spool_dir, _rich_event())
    holder = popen_python(
        "import sqlite3, sys, time\n"
        "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "c.execute('BEGIN IMMEDIATE')\n"
        "print('locked', flush=True)\n"
        "time.sleep(60)\n",
        str(isolated.paths.db),
    )
    busy_conn = db.connect(isolated.paths.db, busy_timeout_ms=50)
    try:
        assert holder.stdout.readline().strip() == "locked"
        report = spool.ingest_pending(busy_conn, spool_dir)
        assert report.stopped == "busy" and report.failed_attempts == 0
        assert spool.pending(spool_dir) == [path]  # not renamed
    finally:
        holder.kill()
        holder.wait(timeout=10)
        busy_conn.close()
    assert spool.ingest_pending(conn, spool_dir).ingested == 1


def test_schema_too_new_stops(conn: sqlite3.Connection, spool_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = spool.write_spool(spool_dir, _rich_event())

    def too_new(*a, **k):
        raise db.SchemaTooNewError("user_version 99 > supported 1")

    monkeypatch.setattr(spool.db, "insert_event", too_new)
    report = spool.ingest_pending(conn, spool_dir)
    assert (report.stopped, report.failed_attempts) == ("schema", 0)
    assert spool.pending(spool_dir) == [path]


def test_limit_and_keep_going(conn: sqlite3.Connection, spool_dir: Path) -> None:
    for i in range(7):
        spool.write_spool(spool_dir, _rich_event(occurred_ms=1000 + i, key=f"k{i}"))
    report = spool.ingest_pending(conn, spool_dir, limit=5)
    assert (report.ingested, report.stopped) == (5, "limit")
    assert len(spool.pending(spool_dir)) == 2
    report = spool.ingest_pending(conn, spool_dir, keep_going=lambda: False)
    assert (report.ingested, report.stopped) == (0, "budget")
    assert spool.ingest_pending(conn, spool_dir).ingested == 2


def test_file_taken_by_another_process_is_skipped(conn: sqlite3.Connection, spool_dir: Path, monkeypatch) -> None:
    first = spool.write_spool(spool_dir, _rich_event(occurred_ms=1, key="first"))
    spool.write_spool(spool_dir, _rich_event(occurred_ms=2, key="second"))
    real_pending = spool.pending

    def racing_pending(d: Path) -> list[Path]:
        paths = real_pending(d)
        first.unlink()  # gone between listing and reading
        return paths

    monkeypatch.setattr(spool, "pending", racing_pending)
    report = spool.ingest_pending(conn, spool_dir)
    assert (report.ingested, report.failed_attempts) == (1, 0)


def test_ingest_log_has_counts_not_contents(conn: sqlite3.Connection, spool_dir: Path, isolated) -> None:
    log.configure(isolated.paths.log, "reconcile")
    spool.write_spool(spool_dir, _rich_event())
    spool.ingest_pending(conn, spool_dir)
    text = isolated.paths.log.read_text()
    assert "spool_ingest ingested=1 duplicates=0 failed=0 moved=0 stopped=-" in text
    assert "/tmp/x" not in text and "caf" not in text

"""The hook path on v1, v2 and v3 databases (docs/M2.md §3.2, MD9; docs/M3.md §3.2).

A hook may be the first command to open an older ledger after an upgrade: it must
migrate it, record its event, keep every row, and still write nothing and exit 0.
"""

from __future__ import annotations

import sqlite3

import pytest
from helpers import make_event, make_v1_db, make_v2_db, schema_objects
from hookrun import fixture_payload, project_env, read_rows, realpath, run_hook

from session_ledger import db

FIXTURES = {"capture-start": "s11b-start-startup.json", "capture-end": "s11b-end-prompt-input-exit.json"}
EVENT_TYPES = {"capture-start": "session_start", "capture-end": "session_end"}


@pytest.fixture(autouse=True)
def _git_isolation(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))


def _prior_event():
    return make_event("m1-session", "session_start", 1_796_000_000_000, source="startup", run_kind="interactive")


@pytest.mark.parametrize("start_version", [1, 2, 3])
@pytest.mark.parametrize("cmd", ["capture-start", "capture-end"])
def test_hook_on_an_older_or_current_db(isolated, repo, cmd: str, start_version: int) -> None:
    path = isolated.paths.db
    if start_version == 1:
        make_v1_db(path, [_prior_event()])
    elif start_version == 2:
        make_v2_db(path, [_prior_event()])
    else:
        conn = db.connect(path, busy_timeout_ms=5000)
        try:
            db.insert_event(conn, _prior_event())
        finally:
            conn.close()
    (prior,) = read_rows(path)

    payload = fixture_payload(FIXTURES[cmd], isolated.home, cwd=str(repo))
    run = run_hook(cmd, payload, env=project_env(repo))

    assert run.silent_and_zero
    rows = read_rows(path)
    assert rows[0] == prior
    assert [(r["event_type"], r["capture_quality"]) for r in rows[1:]] == [(EVENT_TYPES[cmd], "complete")]
    raw = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
        assert {"wraps", "evidence", "tasks", "closures"} <= schema_objects(raw)["table"]
        kept = [("t1", "open"), ("t2", "verified")] if start_version == 2 else []
        assert raw.execute("SELECT id, label FROM tasks ORDER BY id").fetchall() == kept
    finally:
        raw.close()
    assert "ERROR" not in isolated.paths.log.read_text()

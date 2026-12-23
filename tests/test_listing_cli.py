"""CP-E: `session-ledger list` as a subprocess (docs/M1.md §4.4; T52–T54)."""

from __future__ import annotations

import json
import sqlite3
import stat
from typing import Any

import pytest
from helpers import make_event
from hookrun import log_lines, run_cli, spool_files

from session_ledger import db, spool
from session_ledger.deadline import now_ms
from session_ledger.listing import EVENT_KEYS, ROW_KEYS

HOUR = 3_600_000
DAY = 24 * HOUR
UTC = {"TZ": "UTC"}
SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"


def _ev(conn: sqlite3.Connection, sid: str, event_type: str, ms: int, **kw: Any) -> None:
    git = {"is_git_repo": True, "head_sha": "c" * 40, "branch": "main", "head_state": "branch", "dirty_count": 0}
    assert db.insert_event(conn, make_event(sid, event_type, ms, **{**git, **kw}))


def _list(*args: str) -> tuple[int, str, str]:
    proc = run_cli(["list", *args], env=UTC)
    return proc.returncode, proc.stdout, proc.stderr


def _json(*args: str) -> dict[str, Any]:
    code, out, err = _list("--json", *args)
    assert (code, err) == (0, ""), err
    return json.loads(out)


@pytest.fixture
def population(conn) -> int:
    now = now_ms()
    _ev(conn, "interactive-1", "session_start", now - HOUR, source="startup", project_dir="/w/alpha",
        run_kind="interactive")
    _ev(conn, "headless-1", "session_start", now - 2 * HOUR, source="startup", project_dir="/w/alpha",
        run_kind="headless")
    _ev(conn, SID, "session_start", now - 3 * DAY, source="startup", project_dir="/w/beta")
    _ev(conn, SID, "session_end", now - 3 * DAY + 60_000, end_reason="prompt_input_exit", head_sha="d" * 40)
    return now


def test_t52_headless_hidden_by_default(population) -> None:
    code, out, err = _list()
    assert (code, err) == (0, "")
    lines = out.splitlines()
    rows = lines[1:3]
    assert [r.split()[0] for r in rows] == ["interact", SID[:8]]
    assert lines[3:] == ["1 headless session(s) hidden (--include-headless)"]
    code, out, _ = _list("--include-headless")
    rows = out.splitlines()[1:]
    # RUN, then WRAP (docs/M2.md §4.5): none of these sessions was wrapped
    assert code == 0 and [r.split()[-2:] for r in rows] == [["interactive", "-"], ["headless", "-"], ["unknown", "-"]]
    assert [s["session_id"] for s in _json("--include-headless")["sessions"]] == ["interactive-1", "headless-1", SID]


def test_t53_json_schema_and_filters(population) -> None:
    out = _json()
    assert list(out) == ["generated_ms", "spool_ingested", "headless_hidden", "sessions"]
    assert all(list(s) == list(ROW_KEYS) for s in out["sessions"])
    assert [s["session_id"] for s in out["sessions"]] == ["interactive-1", SID]
    assert [s["session_id"] for s in _json("--since", "1d")["sessions"]] == ["interactive-1"]
    assert [s["session_id"] for s in _json("--project", "beta")["sessions"]] == [SID]
    assert [s["session_id"] for s in _json("--status", "ended")["sessions"]] == [SID]
    assert [s["session_id"] for s in _json("--limit", "1")["sessions"]] == ["interactive-1"]
    ended = _json("--status", "ended")["sessions"][0]
    assert (ended["head_baseline"], ended["head_latest"], ended["end_reason"]) == ("c" * 40, "d" * 40, "prompt_input_exit")


def test_t54_session_timeline(population) -> None:
    code, out, err = _list("--session", SID[:6])
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[1].startswith(SID)
    events = [line for line in lines if line.startswith("  ")]
    assert [line.split()[1] for line in events] == ["session_start", "session_end"]
    assert events[0].endswith("[baseline]") and "+00:00" in events[0]
    tl = _json("--session", SID)
    assert [e["event_type"] for e in tl["events"]] == ["session_start", "session_end"]
    assert all(list(e) == list(EVENT_KEYS) for e in tl["events"])
    assert tl["session"]["session_id"] == SID and tl["duplicates_hidden"] == 0


@pytest.mark.parametrize(("arg", "fragment"), [("nope-none", "no session"), ("zzzz", "no session"), ("ab", "at least 4")])
def test_unknown_session_exits_1_without_an_error_log(population, isolated, arg: str, fragment: str) -> None:
    code, out, err = _list("--session", arg)
    assert (code, out) == (1, "")
    assert err.count("\n") == 1 and err.startswith("session-ledger list: ") and fragment in err
    assert not [line for line in log_lines(isolated.paths.log) if " ERROR " in line]


def test_list_ingests_the_spool_first(isolated) -> None:
    spool.write_spool(isolated.paths.spool_dir, make_event(SID, "session_end", now_ms() - HOUR, end_reason="other"))
    out = _json()
    assert out["spool_ingested"] == 1 and [s["session_id"] for s in out["sessions"]] == [SID]
    assert spool_files(isolated.paths.spool_dir) == []
    assert _json()["spool_ingested"] == 0


def test_empty_ledger_creates_a_private_db(isolated) -> None:
    code, out, err = _list()
    assert (code, out, err) == (0, "no sessions match\n", "")
    assert stat.S_IMODE(isolated.paths.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(isolated.paths.db.stat().st_mode) == 0o600


@pytest.mark.parametrize("kind", ["schema-too-new", "not-a-database"])
def test_unusable_db_exits_1(isolated, kind: str) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700)
    if kind == "schema-too-new":
        raw = sqlite3.connect(isolated.paths.db)
        raw.execute("PRAGMA user_version = 99")
        raw.close()
    else:
        isolated.paths.db.write_bytes(b"not a database " * 200)
    before = isolated.paths.db.read_bytes()
    code, out, err = _list()
    assert (code, out) == (1, "")
    assert err.count("\n") == 1 and err.startswith("session-ledger list: ")
    assert ("schema too new" in err) is (kind == "schema-too-new")
    assert isolated.paths.db.read_bytes() == before


@pytest.mark.parametrize("args", [["--since", "3y"], ["--status", "done"], ["--limit", "0"], ["--bogus"]])
def test_usage_errors_exit_1(isolated, args: list[str]) -> None:
    code, out, err = _list(*args)
    assert (code, out) == (1, "") and "error:" in err
    assert not isolated.paths.data_dir.exists()

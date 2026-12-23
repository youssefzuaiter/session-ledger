"""CP-D: `session-ledger reconcile` as a subprocess (docs/M1.md §4.3; T48, T50, T51, T60)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
from hookrun import read_rows, run_cli
from transcripts import DAY_MS, HOUR_MS, record, session_transcript, write_transcript

from session_ledger.deadline import now_ms

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "transcripts"
SID = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"
JSON_KEYS = [
    "scanned",
    "new_candidates",
    "already_recorded",
    "possibly_active",
    "skipped_known",
    "empty",
    "unreadable",
    "spool_ingested",
]


@pytest.fixture
def projects(isolated) -> Path:
    path = isolated.paths.projects_dir
    path.mkdir()
    return path


def _old() -> int:
    return now_ms() - 2 * DAY_MS


def _json(args: list[str] | None = None, **kw) -> tuple[int, dict, str]:
    proc = run_cli(["reconcile", "--json", *(args or [])], **kw)
    return proc.returncode, (json.loads(proc.stdout) if proc.stdout else {}), proc.stderr


def _fingerprint(root: Path) -> dict[str, tuple[int, int, str]]:
    out = {}
    for path in sorted(root.rglob("*.jsonl")):
        st = path.stat()
        out[str(path)] = (st.st_size, st.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    return out


# ------------------------------------------------------------------ T51 exit codes


def test_t51_clean_run_exits_0(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    proc = run_cli(["reconcile"])
    assert (proc.returncode, proc.stderr) == (0, "")
    assert "recovery candidates (unconfirmed): 1 new, 0 already recorded" in proc.stdout
    assert stat.S_IMODE(isolated.paths.data_dir.stat().st_mode) == 0o700
    for path in (isolated.paths.db, isolated.paths.log):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    (ev,) = read_rows(isolated.paths.db)
    assert (ev["session_id"], ev["event_type"]) == (SID, "reconcile_discovered")


@pytest.mark.parametrize("kind", ["missing", "a-file"])
def test_t51_unusable_projects_dir_exits_1_and_writes_nothing(isolated, kind: str) -> None:
    if kind == "a-file":
        isolated.paths.projects_dir.write_text("not a dir")
    proc = run_cli(["reconcile"])
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr.count("\n") == 1 and proc.stderr.startswith("session-ledger reconcile: projects dir")
    assert not isolated.paths.data_dir.exists()  # nothing written, not even the DB


@pytest.mark.parametrize("kind", ["parent-is-a-file", "not-a-database", "schema-too-new"])
def test_t51_unopenable_db_exits_1(isolated, projects, kind: str) -> None:
    session_transcript(projects, SID, last_ms=_old())
    env = {}
    if kind == "parent-is-a-file":
        blocker = isolated.root / "blocker"
        blocker.write_text("x")
        env["SESSION_LEDGER_DB"] = str(blocker / "ledger.db")
    else:
        isolated.paths.data_dir.mkdir(mode=0o700)
        if kind == "not-a-database":
            isolated.paths.db.write_bytes(b"this is not a database file" * 100)
        else:
            raw = sqlite3.connect(isolated.paths.db)
            raw.execute("PRAGMA user_version = 99")
            raw.close()
    before = isolated.paths.db.read_bytes() if isolated.paths.db.exists() else None
    proc = run_cli(["reconcile"], env=env)
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr.count("\n") == 1 and proc.stderr.startswith("session-ledger reconcile: ")
    if kind == "schema-too-new":
        assert "schema too new" in proc.stderr
        assert sqlite3.connect(isolated.paths.db).execute("PRAGMA user_version").fetchone()[0] == 99
    if kind == "not-a-database":
        assert isolated.paths.db.read_bytes() == before


def test_t51_unreadable_transcript_among_good_ones_exits_2(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    other = "e2231ede-1565-444f-94ae-9c23ac4b5abe"
    session_transcript(projects, other, last_ms=_old())
    locked = session_transcript(projects, "aaaaaaaa-0000-4000-8000-000000000001", last_ms=_old())
    locked.chmod(0)
    try:
        code, out, err = _json()
    finally:
        locked.chmod(0o600)
    assert (code, err) == (2, "")
    assert (out["scanned"], out["new_candidates"], out["unreadable"]) == (3, 2, 1)
    assert sorted(e["session_id"] for e in read_rows(isolated.paths.db)) == sorted([SID, other])


def test_t51_unlistable_project_dir_exits_2(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    locked = projects / "-Users-USER-locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        code, out, _ = _json()
    finally:
        locked.chmod(0o700)
    assert (code, out["unreadable"], out["new_candidates"]) == (2, 1, 1)


# ------------------------------------------------------------------ T48, T50, T60


def test_t48_transcripts_are_never_modified(isolated, projects) -> None:
    folder = projects / "-Users-USER-ledger-scratch"
    folder.mkdir()
    for fixture in FIXTURES.glob("*.jsonl"):
        shutil.copyfile(fixture, folder / fixture.name)
    session_transcript(projects, SID, last_ms=_old())
    session_transcript(projects, "e2231ede-1565-444f-94ae-9c23ac4b5abe", last_ms=now_ms() - HOUR_MS)
    write_transcript(projects, "bbbbbbbb-0000-4000-8000-000000000002", [])
    before = _fingerprint(projects)
    entries_before = sorted(p.name for p in projects.rglob("*"))
    code, out, _ = _json()
    assert code == 0 and out["new_candidates"] == 3  # SID + both fixtures
    assert _fingerprint(projects) == before
    assert sorted(p.name for p in projects.rglob("*")) == entries_before  # nothing created or removed


def test_t50_agent_files_and_subagent_dirs_are_not_scanned(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    write_transcript(projects, "agent-1234", [record("agent-session-1", _old())])
    nested = projects / "-Users-USER-proj" / SID / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-abcd.jsonl").write_text(json.dumps(record("agent-session-2", _old())) + "\n")
    (nested / "plain.jsonl").write_text(json.dumps(record("nested-session-3", _old())) + "\n")
    code, out, _ = _json()
    assert (code, out["scanned"], out["new_candidates"]) == (0, 1, 1)
    assert [e["session_id"] for e in read_rows(isolated.paths.db)] == [SID]


def test_t60_empty_transcript_exits_0(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    write_transcript(projects, "e2231ede-1565-444f-94ae-9c23ac4b5abe", [])
    code, out, err = _json()
    assert (code, err, out["empty"], out["new_candidates"], out["unreadable"]) == (0, "", 1, 1, 0)


# ------------------------------------------------------------------ output and flags


def test_json_keys_are_stable_and_verbose_adds_per_transcript_results(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    code, out, _ = _json()
    assert code == 0 and list(out) == JSON_KEYS
    code, out, _ = _json(["--verbose"])
    assert list(out) == [*JSON_KEYS, "transcripts"]
    assert out["transcripts"] == [{"transcript": SID[:8], "result": "possibly_active", "reason": None}]


def test_text_verbose_lists_each_transcript(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=_old())
    proc = run_cli(["reconcile", "--verbose"])
    assert proc.returncode == 0
    assert f"{SID[:8]}  new_candidates  no_session_end_recorded" in proc.stdout


def test_inactive_hours_flag(isolated, projects) -> None:
    session_transcript(projects, SID, last_ms=now_ms() - HOUR_MS)
    assert _json()[1]["possibly_active"] == 1  # default 6 h
    assert _json(["--inactive-hours", "0.5"])[1]["new_candidates"] == 1


def test_projects_dir_flag_overrides_env(isolated, projects) -> None:
    elsewhere = isolated.root / "elsewhere"
    session_transcript(elsewhere, SID, last_ms=_old())
    code, out, _ = _json(["--projects-dir", str(elsewhere)])
    assert (code, out["new_candidates"]) == (0, 1)


@pytest.mark.parametrize("args", [["--inactive-hours", "-1"], ["--inactive-hours", "nan"], ["--bogus"]])
def test_usage_errors_exit_1(isolated, projects, args: list[str]) -> None:
    proc = run_cli(["reconcile", *args])
    assert (proc.returncode, proc.stdout) == (1, "")
    assert "error:" in proc.stderr
    assert not isolated.paths.data_dir.exists()


def test_stderr_shortens_home(isolated) -> None:
    missing = isolated.home / "no-such-projects"
    proc = run_cli(["reconcile", "--projects-dir", str(missing)])
    assert proc.returncode == 1
    assert "~/no-such-projects" in proc.stderr and str(isolated.home) not in proc.stderr


def test_help_lists_reconcile(isolated) -> None:
    proc = run_cli(["--help"])
    assert proc.returncode == 0 and "reconcile" in proc.stdout
    assert os.environ["SESSION_LEDGER_PROJECTS_DIR"] == str(isolated.paths.projects_dir)

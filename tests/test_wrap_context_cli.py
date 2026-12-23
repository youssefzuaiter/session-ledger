"""M2-CP-B: `session-ledger wrap context` as a real subprocess (docs/M2.md §2, §4.1, §7).

It always exits 0 and never writes to stderr: a `!` line that exits non-zero aborts the whole
skill (M2-CP0 B7). Every run sets CLAUDE_PROJECT_DIR, so git only ever sees repos under tmp_path.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from checksfile import marker_code, py_argv, write_checks
from gitrepo import GitShim, commit_all, git
from helpers import child_env, make_event, python_argv
from hookrun import RUN_MAIN, fixture_payload, project_env, run_cli, run_hook

from session_ledger import db, spool
from session_ledger.deadline import now_ms

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
IDENTIFY_STOP = "Stop: /wrap can't identify this session."
LEDGER_STOP = "Stop: /wrap can't read the ledger; tell the user."
FAILED_STOP = "Stop: /wrap failed; tell the user."


def _start(isolated, workdir: Path, sid: str = SID) -> None:
    """A real `capture-start` for `sid` in `workdir`: the baseline exactly as M1 records it."""
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(workdir))
    assert run_hook("capture-start", payload, env=project_env(workdir)).silent_and_zero


def _context(workdir: Path, *args: str, sid: str | None = SID, extra: dict[str, str] | None = None, timeout: float = 60):
    env = project_env(workdir, **(extra or {}))
    if sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    return run_cli(["wrap", "context", *args], env=env, cwd=workdir, timeout=timeout)


def _ok(cp: subprocess.CompletedProcess[str]) -> str:
    assert (cp.returncode, cp.stderr) == (0, ""), cp.stderr
    return cp.stdout


def _error_line(cp: subprocess.CompletedProcess[str], stop: str) -> str:
    out = _ok(cp)
    assert out.count("\n") == 1 and out.endswith(f"{stop}\n"), out
    assert out.startswith("wrap-context-error: ")
    return out


# ----------------------------------------------------------------- the normal case


def test_prints_the_context_for_this_session(isolated, repo: Path) -> None:
    _start(isolated, repo)
    (repo / "notes.txt").write_text("n\n")
    commit_all(repo, "Add notes")
    (repo / "draft.md").write_text("d\n")
    out = _ok(_context(repo, "--session", SID))
    lines = out.splitlines()
    assert lines[0] == f"Session: {SID} (matches this session)"
    assert lines[1].startswith("Baseline: ") and ", startup, full snapshot" in lines[1]
    assert "  Git evidence: this_session." in lines
    assert "Commits since the baseline: 1" in lines
    assert any(line.endswith("  Add notes") for line in lines)
    assert "Changed files since the baseline: 2" in lines
    assert "  untracked  draft.md" in lines and "  A          notes.txt" in lines
    assert "Overlapping sessions: none" in lines
    assert lines[-2:] == ["Earlier wraps of this session: none",
                          "Open items from earlier sessions in this repository: none"]


def test_session_equals_form_and_a_subfolder(isolated, repo: Path) -> None:
    _start(isolated, repo)
    (repo / "sub").mkdir()
    out = _ok(_context(repo / "sub", f"--session={SID}", extra={"CLAUDE_PROJECT_DIR": str(repo)}))
    assert out.startswith(f"Session: {SID} ")


def test_an_overlapping_session_and_earlier_wraps(isolated, repo: Path) -> None:
    _start(isolated, repo)
    time.sleep(0.01)
    _start(isolated, repo, sid=OTHER)
    conn = db.connect(isolated.paths.db, busy_timeout_ms=5000)
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO wraps (id, session_id, overlapping_json, checks_status, claim_count, verified_ms, "
                "tool_version, created_ms) VALUES ('w1', ?, '[]', 'absent', 0, 1, 't', ?)",
                (SID, now_ms()),
            )
    finally:
        conn.close()
    out = _ok(_context(repo, "--session", SID))
    assert "  Git evidence: mixed (1 overlapping session). Mixed evidence alone can't verify a claim." in out
    assert "Overlapping sessions: 1\n  845ead76  " in out
    assert re.search(r"^Earlier wraps of this session: 1, latest \S+$", out, re.MULTILINE)


def test_a_spooled_start_becomes_the_baseline(isolated, repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    ev = make_event(SID, "session_start", now_ms() - 1000, source="startup", run_kind="interactive", is_git_repo=True,
                    cwd=str(repo), worktree_path=str(repo.resolve()), repo_root=str(repo.resolve()),
                    git_common_dir=str((repo / ".git").resolve()), head_sha=head, branch="main", head_state="branch",
                    dirty_count=0, dirty_files=[])
    spool.write_spool(isolated.paths.spool_dir, ev)
    out = _ok(_context(repo, "--session", SID))
    assert "Baseline: none" not in out and "  Git evidence: this_session." in out
    assert spool.pending(isolated.paths.spool_dir) == []


def test_no_baseline_when_the_database_is_missing(isolated, repo: Path) -> None:
    assert not isolated.paths.db.exists()
    out = _ok(_context(repo, "--session", SID))
    assert "Baseline: none recorded." in out
    assert "Overlapping sessions: not available (no baseline)" in out


def test_not_a_git_repository(isolated) -> None:
    plain = isolated.root / "plain"
    plain.mkdir()
    _start(isolated, plain)
    out = _ok(_context(plain, "--session", SID))
    assert "  not a git repository" in out
    assert "Now: not a git repository (" in out
    assert "Git evidence: unknown (the baseline has no HEAD commit)" in out


# ----------------------------------------------------------------- one error line, exit 0, silent stderr


@pytest.mark.parametrize(
    ("args", "sid", "fragment"),
    [
        (("--session", SID), None, "CLAUDE_CODE_SESSION_ID is not set"),
        (("--session", OTHER), SID, "845ead76... is not this session"),
        (("--session", "${CLAUDE_SESSION_ID}"), SID, "not filled in"),
        ((), SID, "not filled in"),
        (("--session", "bad/id"), "bad/id", "not a valid session id"),
        (("--session", SID, "--bogus"), SID, "invalid arguments"),
        (("--session",), SID, "invalid arguments"),
    ],
)
def test_session_and_usage_errors(isolated, repo: Path, args, sid, fragment: str) -> None:
    out = _error_line(_context(repo, *args, sid=sid), IDENTIFY_STOP)
    assert fragment in out
    assert SID not in out
    assert not isolated.paths.db.exists()  # stopped before opening the ledger


def test_help_goes_to_stdout(repo: Path) -> None:
    out = _ok(_context(repo, "--help"))
    assert "usage:" in out and "--session" in out


def test_a_locked_database(isolated, repo: Path) -> None:
    db.connect(isolated.paths.db, busy_timeout_ms=1000).close()
    holder = sqlite3.connect(isolated.paths.db, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        out = _error_line(_context(repo, "--session", SID, timeout=30), LEDGER_STOP)
        assert time.monotonic() - started < 15
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert "database" in out


def test_a_database_newer_than_this_version(isolated, repo: Path) -> None:
    db.connect(isolated.paths.db, busy_timeout_ms=1000).close()
    raw = sqlite3.connect(isolated.paths.db)
    raw.execute("PRAGMA user_version = 99")
    raw.commit()
    raw.close()
    assert "too new" in _error_line(_context(repo, "--session", SID), LEDGER_STOP)


def test_a_database_folder_that_is_a_file(isolated, repo: Path) -> None:
    blocker = isolated.root / "not-a-dir"
    blocker.write_text("x")
    out = _error_line(_context(repo, "--session", SID, "--db", str(blocker / "ledger.db")), LEDGER_STOP)
    assert "cannot open the ledger database" in out


def test_an_unexpected_crash(isolated, repo: Path) -> None:
    inject = (
        "import session_ledger.wrapctx as w\n"
        "def boom(*a, **k):\n    raise RuntimeError('boom\\nsecond line')\n"
        "w.find_baseline = boom\n"
    )
    env = project_env(repo, CLAUDE_CODE_SESSION_ID=SID)
    cp = subprocess.run(python_argv(inject + RUN_MAIN, "wrap", "context", "--session", SID), env=child_env(env),
                        cwd=repo, capture_output=True, text=True, timeout=60, shell=False, check=False)
    out = _error_line(cp, FAILED_STOP)
    assert "RuntimeError: boom" in out and "second line" not in out


# ----------------------------------------------------------------- the Checks section (§4.1 item 7, M2-CP-C)


def test_the_checks_section_lists_this_repositorys_checks_and_runs_none(isolated, repo: Path) -> None:
    counter = isolated.root / "runs.txt"
    write_checks(isolated.paths.data_dir, {
        "/somewhere/else": [{"name": "other repo", "argv": py_argv(marker_code(counter))}],
        str(repo): [{"name": "unit tests", "argv": py_argv(marker_code(counter))},
                    {"name": "lint", "argv": py_argv(marker_code(counter)), "timeout_s": 60}],
    })
    _start(isolated, repo)
    lines = _ok(_context(repo, "--session", SID)).splitlines()
    i = lines.index("Checks: 2 from checks.toml")
    assert lines[i + 1:i + 4] == ["  unit tests (timeout 300 s)", "  lint (timeout 60 s)",
                                  "Earlier wraps of this session: none"]
    assert not counter.exists()
    assert "checks=used" in isolated.paths.log.read_text()


def test_a_checks_file_changed_during_the_session(isolated, repo: Path) -> None:
    _start(isolated, repo)
    time.sleep(0.01)
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "t", "argv": py_argv("pass")}]})
    assert ("Checks: not available (checks.toml was changed after the baseline); "
            "no check commands will run in this wrap") in _ok(_context(repo, "--session", SID)).splitlines()


def test_no_checks_file(isolated, repo: Path) -> None:
    _start(isolated, repo)
    assert "Checks: none (there is no checks.toml)" in _ok(_context(repo, "--session", SID)).splitlines()


# ----------------------------------------------------------------- git trouble is not fatal


def test_a_failing_git_step(isolated, repo: Path, git_shim: GitShim) -> None:
    _start(isolated, repo)
    out = _ok(_context(repo, "--session", SID, extra={"SHIM_FAIL_ON": "diff"}))
    assert "Changed files since the baseline: not available (git diff failed)" in out
    assert "Commits since the baseline: none" in out


def test_a_hanging_git_step_is_cut_at_ten_seconds(isolated, repo: Path, git_shim: GitShim) -> None:
    """The real 10 s bound (§2), end to end: about 10 s."""
    _start(isolated, repo)
    started = time.monotonic()
    out = _ok(_context(repo, "--session", SID, extra={"SHIM_SLEEP_ON": "log", "SHIM_SLEEP_S": "30"}, timeout=40))
    elapsed = time.monotonic() - started
    assert 9.5 < elapsed < 15, elapsed
    assert "Commits since the baseline: not available (git log timed out)" in out
    assert "Changed files since the baseline: none" in out


# ----------------------------------------------------------------- privacy and the CLI surface


def test_the_log_holds_no_paths_subjects_or_full_ids(isolated, repo: Path) -> None:
    _start(isolated, repo)
    (repo / "secret-file-name.txt").write_text("x\n")
    commit_all(repo, "SECRET-SUBJECT-123")
    _ok(_context(repo, "--session", SID))
    _error_line(_context(repo, "--session", OTHER), IDENTIFY_STOP)
    text = isolated.paths.log.read_text()
    assert " wrap-context " in text and "wrap_context" in text
    for leak in ("secret-file-name", "SECRET-SUBJECT", SID, OTHER, str(repo)):
        assert leak not in text, leak


def test_top_level_help_lists_wrap(isolated) -> None:
    cp = run_cli(["--help"], cwd=isolated.root)
    assert cp.returncode == 0 and "wrap" in cp.stdout

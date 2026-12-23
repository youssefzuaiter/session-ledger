"""M2-CP-D: `session-ledger wrap save` as a real subprocess (docs/M2.md §2, §4.3, MD7, MD8, D-D1–D-D4).

Every run sets CLAUDE_PROJECT_DIR, so git only ever sees repos under tmp_path.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from gitrepo import commit_all, git_out
from helpers import child_env, python_argv
from hookrun import RUN_MAIN, fixture_payload, project_env, run_cli, run_hook
from wrapdata import row_counts

from session_ledger import db

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
IDENTIFY_STOP = "Stop: /wrap can't identify this session."
LEDGER_STOP = "Stop: /wrap can't read the ledger; tell the user."
FAILED_STOP = "Stop: /wrap failed; tell the user."
FIX = "Fix the decisions and run wrap save again."
OUTSIDE = "Edits made outside Claude Code during the session can't be told apart from this session's work."


def _start(isolated, workdir: Path, sid: str = SID) -> None:
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(workdir))
    assert run_hook("capture-start", payload, env=project_env(workdir)).silent_and_zero
    time.sleep(0.01)


def _env(workdir: Path, sid: str | None = SID) -> dict[str, str]:
    env = project_env(workdir)
    if sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    return env


def _verify(workdir: Path, claims) -> dict:
    cp = run_cli(["wrap", "verify", "--session", SID], env=_env(workdir), cwd=workdir,
                 input=json.dumps({"claims": claims}), timeout=120)
    assert (cp.returncode, cp.stderr) == (0, ""), cp.stderr
    return json.loads(cp.stdout)


def _save(workdir: Path, wrap_id: str | None, doc=None, *args: str, raw: str | None = None, sid: str | None = SID,
          stdin: int | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    argv = ["wrap", "save", *(args or ("--session", SID, *(("--wrap", wrap_id) if wrap_id else ())))]
    text = raw if raw is not None else (None if doc is None else json.dumps(doc))
    return run_cli(argv, env=_env(workdir, sid), cwd=workdir, input=text, stdin=stdin, timeout=timeout)


def _refused(cp: subprocess.CompletedProcess[str], code: int) -> str:
    assert cp.returncode == code, (cp.returncode, cp.stderr)
    assert cp.stdout == ""
    assert cp.stderr.count("\n") == 1 and cp.stderr.startswith("wrap-save-error: "), cp.stderr
    return cp.stderr


def _pending(isolated) -> list[str]:
    folder = isolated.paths.pending_dir
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _counts(isolated) -> tuple[int, int, int]:
    conn = sqlite3.connect(isolated.paths.db)
    try:
        return row_counts(conn)
    finally:
        conn.close()


@pytest.fixture
def verified(isolated, repo: Path) -> tuple[Path, dict]:
    """A session that created a file and committed it, then ran wrap verify on three claims."""
    _start(isolated, repo)
    (repo / "listing.py").write_text("x = 1\n")
    commit_all(repo, "Add the --since flag")
    out = _verify(repo, [
        {"text": "Added the --since flag", "checks": [{"kind": "file_created", "path": "listing.py"}]},
        {"text": "Changed the README", "checks": [{"kind": "file_changed", "path": "README"}]},
        {"text": "Left the docs as a draft"},
    ])
    return repo, out


DECISIONS = {
    "answers": [{"question": "Should the README change wait?", "answer": "Yes, drop it", "result": "pass",
                 "claims": [1]}],
    "tasks": [{"claim_index": 0, "label": "verified"}, {"claim_index": 1, "label": "dropped"},
              {"claim_index": 2, "label": "open", "note": "examples missing"}],
}


# ----------------------------------------------------------------- the whole flow


def test_verify_then_save(isolated, verified) -> None:
    repo, out = verified
    wrap_id = out["wrap_id"]
    cp = _save(repo, wrap_id, DECISIONS)
    assert (cp.returncode, cp.stderr) == (0, ""), cp.stderr
    lines = cp.stdout.splitlines()
    assert lines[0] == f"Wrap {wrap_id[:8]} saved for session {SID[:8]}: 3 claims."
    assert lines[2].startswith("verified           Added the --since flag · file_created listing.py pass")
    assert lines[3].startswith("dropped            Changed the README · file_changed README fail")
    assert lines[4] == "open               Left the docs as a draft · no evidence · note: examples missing"
    assert "Labels: 1 verified, 1 open, 1 dropped" in lines and lines[-1] == OUTSIDE
    assert _pending(isolated) == []
    assert _counts(isolated) == (1, 3, 3)

    context = run_cli(["wrap", "context", "--session", SID], env=_env(repo), cwd=repo)
    assert "Earlier wraps of this session: 1, latest " in context.stdout

    again = _verify(repo, [{"text": "Added the --since flag", "checks": [{"kind": "file_exists", "path": "listing.py"}]}])
    cp = _save(repo, again["wrap_id"], {"tasks": [{"claim_index": 0, "label": "claimed_only"}]})
    assert cp.returncode == 0, cp.stderr
    assert _counts(isolated) == (2, 4, 4)
    listed = run_cli(["list", "--json"], env=_env(repo), cwd=repo)
    (session,) = [s for s in json.loads(listed.stdout)["sessions"] if s["session_id"] == SID]
    assert session["wrap"]["id"] == again["wrap_id"] and session["wrap"]["counts"] == {"claimed_only": 1}


# ----------------------------------------------------------------- refusals: exit 2, nothing written, pending kept


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("not json", "invalid input: the input is not UTF-8 JSON"),
        ('{"tasks": [{"claim_index": 0}]}', "invalid input: tasks[0].label must be one of"),
        (json.dumps({"tasks": [{"claim_index": 0, "label": "verified", "evidence_ids": []}]}),
         "unknown key 'evidence_ids'"),
        (json.dumps({"tasks": [{"claim_index": 0, "label": "verified"}]}), "invalid input: no task for claim 1"),
        (json.dumps({"tasks": [{"claim_index": 0, "label": "verified"}, {"claim_index": 1, "label": "verified"},
                               {"claim_index": 2, "label": "open"}]}),
         "invalid input: tasks[1] (claim 1): label 'verified' isn't allowed: a linked check failed"),
        (json.dumps({"tasks": [{"claim_index": 0, "label": "open"}, {"claim_index": 1, "label": "open"},
                               {"claim_index": 2, "label": "confirmed_by_user"}]}),
         "invalid input: tasks[2] (claim 2): label 'confirmed_by_user' isn't allowed"),
        (json.dumps({**DECISIONS, "answers": DECISIONS["answers"] * 5}), "invalid input: more than 4 answers"),
    ],
)
def test_invalid_decisions(isolated, verified, raw: str, fragment: str) -> None:
    repo, out = verified
    err = _refused(_save(repo, out["wrap_id"], raw=raw), 2)
    assert fragment in err and err.endswith(f"{FIX}\n")
    assert _pending(isolated) == [f"{out['wrap_id']}.json"]
    assert _counts(isolated) == (0, 0, 0)


@pytest.mark.parametrize(
    ("args", "sid", "fragment", "stop"),
    [
        (("--session", SID, "--wrap", "WRAP"), None, "CLAUDE_CODE_SESSION_ID is not set", IDENTIFY_STOP),
        (("--session", OTHER, "--wrap", "WRAP"), SID, "is not this session", IDENTIFY_STOP),
        (("--session", "${CLAUDE_SESSION_ID}", "--wrap", "WRAP"), SID, "not filled in", IDENTIFY_STOP),
        (("--session", SID), SID, "--wrap must be the wrap id that wrap verify printed", "Run wrap verify again."),
        (("--session", SID, "--wrap", "../../etc/x"), SID, "--wrap must be the wrap id", "Run wrap verify again."),
        (("--session", SID, "--wrap", "WRAP", "--bogus"), SID, "invalid arguments", None),
    ],
)
def test_session_wrap_id_and_usage_errors(isolated, verified, args, sid, fragment: str, stop) -> None:
    repo, out = verified
    args = tuple(out["wrap_id"] if a == "WRAP" else a for a in args)
    err = _refused(_save(repo, None, DECISIONS, *args, sid=sid), 2)
    assert fragment in err
    if stop:
        assert err.endswith(f"{stop}\n")
    assert _pending(isolated) == [f"{out['wrap_id']}.json"] and _counts(isolated) == (0, 0, 0)


def test_an_unknown_or_expired_wrap_id(isolated, verified) -> None:
    repo, out = verified
    err = _refused(_save(repo, "0" * 32, DECISIONS), 2)
    assert ("no pending wrap 00000000: it was saved already, is older than 24 hours, or the id is wrong. "
            "Run wrap verify again.") in err
    assert _counts(isolated) == (0, 0, 0)


def test_another_sessions_pending_wrap(isolated, repo: Path) -> None:
    _start(isolated, repo, sid=OTHER)
    cp = run_cli(["wrap", "verify", "--session", OTHER], env=_env(repo, OTHER), cwd=repo,
                 input=json.dumps({"claims": []}))
    other_wrap = json.loads(cp.stdout)["wrap_id"]
    err = _refused(_save(repo, other_wrap, {"tasks": []}), 2)
    assert f"the pending wrap {other_wrap[:8]} belongs to another session. Run wrap verify again." in err
    assert _pending(isolated) == [f"{other_wrap}.json"]


def test_saving_twice(isolated, verified) -> None:
    repo, out = verified
    assert _save(repo, out["wrap_id"], DECISIONS).returncode == 0
    err = _refused(_save(repo, out["wrap_id"], DECISIONS), 2)
    assert "no pending wrap" in err and _counts(isolated) == (1, 3, 3)


def test_a_leftover_pending_file_of_a_saved_wrap_is_removed(isolated, verified) -> None:
    repo, out = verified
    path = isolated.paths.pending_dir / f"{out['wrap_id']}.json"
    kept = path.read_bytes()
    assert _save(repo, out["wrap_id"], DECISIONS).returncode == 0
    path.write_bytes(kept)
    os.chmod(path, 0o600)
    err = _refused(_save(repo, out["wrap_id"], DECISIONS), 2)
    assert f"wrap {out['wrap_id'][:8]} is already saved" in err
    assert _pending(isolated) == [] and _counts(isolated) == (1, 3, 3)


def test_a_terminal_on_stdin_is_refused_without_waiting(isolated, verified) -> None:
    repo, out = verified
    primary, secondary = os.openpty()
    try:
        started = time.monotonic()
        err = _refused(_save(repo, out["wrap_id"], stdin=secondary, timeout=30), 2)
        assert time.monotonic() - started < 15
    finally:
        os.close(primary)
        os.close(secondary)
    assert "the decisions must come as JSON on stdin" in err


# ----------------------------------------------------------------- ledger or pending trouble: exit 1


def test_a_locked_database(isolated, verified) -> None:
    repo, out = verified
    holder = sqlite3.connect(isolated.paths.db, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        err = _refused(_save(repo, out["wrap_id"], DECISIONS, timeout=30), 1)
        assert time.monotonic() - started < 15
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert "cannot open the ledger database" in err and err.endswith(f"{LEDGER_STOP}\n")
    assert _pending(isolated) == [f"{out['wrap_id']}.json"] and _counts(isolated) == (0, 0, 0)


def test_a_pending_file_that_is_a_symlink(isolated, verified) -> None:
    repo, out = verified
    path = isolated.paths.pending_dir / f"{out['wrap_id']}.json"
    moved = isolated.root / "elsewhere.json"
    path.rename(moved)
    path.symlink_to(moved)
    err = _refused(_save(repo, out["wrap_id"], DECISIONS), 1)
    assert "pending wrap file is a symbolic link" in err and err.endswith(f"{FAILED_STOP}\n")
    assert _counts(isolated) == (0, 0, 0)


def test_an_edited_pending_file(isolated, verified) -> None:
    repo, out = verified
    path = isolated.paths.pending_dir / f"{out['wrap_id']}.json"
    doc = json.loads(path.read_text())
    doc["evidence"][1]["result"] = "great"  # not a result §3.2 knows
    path.write_text(json.dumps(doc))
    err = _refused(_save(repo, out["wrap_id"], DECISIONS), 1)
    assert "pending wrap is malformed: evidence[1].result" in err and err.endswith(f"{FAILED_STOP}\n")


def test_an_unexpected_crash(isolated, verified) -> None:
    repo, out = verified
    inject = (
        "import session_ledger.wrap as w\n"
        "def boom(*a, **k):\n    raise RuntimeError('boom\\nsecond line')\n"
        "w.write_wrap = boom\n"
    )
    cp = subprocess.run(python_argv(inject + RUN_MAIN, "wrap", "save", "--session", SID, "--wrap", out["wrap_id"]),
                        env=child_env(_env(repo)), cwd=repo, input=json.dumps(DECISIONS), capture_output=True,
                        text=True, timeout=60, shell=False, check=False)
    err = _refused(cp, 1)
    assert "RuntimeError: boom" in err and "second line" not in err and err.endswith(f"{FAILED_STOP}\n")
    assert _pending(isolated) == [f"{out['wrap_id']}.json"]


# ----------------------------------------------------------------- help, privacy


def test_help_goes_to_stdout(repo: Path) -> None:
    cp = run_cli(["wrap", "save", "--help"], cwd=repo)
    assert (cp.returncode, cp.stderr) == (0, "") and "--wrap" in cp.stdout and "--session" in cp.stdout


def test_wrap_help_lists_save(isolated) -> None:
    cp = run_cli(["wrap", "--help"], cwd=isolated.root)
    assert cp.returncode == 0 and "save" in cp.stdout


def test_the_log_holds_no_claims_answers_notes_or_paths(isolated, repo: Path) -> None:
    _start(isolated, repo)
    (repo / "secret-file-name.txt").write_text("x\n")
    commit_all(repo, "SECRET-SUBJECT")
    sha = git_out(repo, "rev-parse", "HEAD")
    out = _verify(repo, [{"text": "SECRET-CLAIM", "checks": [{"kind": "file_created", "path": "secret-file-name.txt"},
                                                            {"kind": "commit", "sha": sha}]}])
    decisions = {"answers": [{"question": "SECRET-QUESTION", "answer": "SECRET-ANSWER", "result": "pass",
                              "claims": [0]}],
                 "tasks": [{"claim_index": 0, "label": "verified", "note": "SECRET-NOTE"}]}
    _refused(_save(repo, out["wrap_id"], None, raw=json.dumps({**decisions, "x": "SECRET-BAD"})), 2)
    assert _save(repo, out["wrap_id"], decisions).returncode == 0
    text = isolated.paths.log.read_text()
    assert " wrap-save " in text and "wrap_save " in text and "tasks=1" in text and "verified=1" in text
    for leak in ("SECRET", "secret-file-name", sha, SID, out["wrap_id"], str(repo)):
        assert leak not in text, leak

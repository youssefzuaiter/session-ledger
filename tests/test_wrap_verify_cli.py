"""M2-CP-C: `session-ledger wrap verify` as a real subprocess (docs/M2.md §2, §4.2, MD1, MD8, D-C5).

Every run sets CLAUDE_PROJECT_DIR, so git only ever sees repos under tmp_path. Check commands
are only `sys.executable -c …` in fake projects under tmp_path.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from pathlib import Path

import pytest
from checksfile import marker_code, py_argv, write_checks
from gitrepo import commit_all, git_out
from helpers import child_env, python_argv
from hookrun import RUN_MAIN, fixture_payload, project_env, run_cli, run_hook

from session_ledger import db
from session_ledger.wrap import read_pending, write_pending

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"
OTHER = "845ead76-8138-4144-b2a7-8661f58db9f3"
IDENTIFY_STOP = "Stop: /wrap can't identify this session."
LEDGER_STOP = "Stop: /wrap can't read the ledger; tell the user."
FAILED_STOP = "Stop: /wrap failed; tell the user."


def _start(isolated, workdir: Path, sid: str = SID) -> None:
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(workdir))
    assert run_hook("capture-start", payload, env=project_env(workdir)).silent_and_zero
    time.sleep(0.01)


def _verify(workdir: Path, claims, *args: str, sid: str | None = SID, raw: str | None = None,
            stdin: int | None = None, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = project_env(workdir)
    if sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    text = raw if raw is not None else (None if claims is None else json.dumps({"claims": claims}))
    return run_cli(["wrap", "verify", *(args or ("--session", SID))], env=env, cwd=workdir, timeout=timeout,
                   input=text, stdin=stdin)


def _ok(cp: subprocess.CompletedProcess[str]) -> dict:
    assert (cp.returncode, cp.stderr) == (0, ""), cp.stderr
    return json.loads(cp.stdout)


def _refused(cp: subprocess.CompletedProcess[str], code: int) -> str:
    assert cp.returncode == code, (cp.returncode, cp.stderr)
    assert cp.stdout == ""
    assert cp.stderr.count("\n") == 1 and cp.stderr.startswith("wrap-verify-error: "), cp.stderr
    return cp.stderr


def _pending_files(isolated) -> list[Path]:
    folder = isolated.paths.pending_dir
    return sorted(folder.iterdir()) if folder.exists() else []


def _evidence(out: dict, claim: int) -> list[dict]:
    return out["claims"][claim]["evidence"]


# ----------------------------------------------------------------- a full run


def test_a_full_verify(isolated, repo: Path) -> None:
    counter = isolated.root / "runs.txt"
    write_checks(isolated.paths.data_dir, {str(repo): [
        {"name": "unit tests", "argv": py_argv(marker_code(counter))},
        {"name": "lint", "argv": py_argv("import sys; print('E501 line too long'); sys.exit(1)"), "timeout_s": 60},
    ]})
    _start(isolated, repo)
    (repo / "listing.py").write_text("x = 1\n")
    commit_all(repo, "Add the --since flag")
    sha = git_out(repo, "rev-parse", "HEAD")
    (repo / "notes.md").write_text("n\n")
    claims = [
        {"text": "Added the --since flag", "checks": [
            {"kind": "file_created", "path": "listing.py"}, {"kind": "commit", "sha": sha[:12]},
            {"kind": "check_command", "name": "unit tests"}]},
        {"text": "Changed the README", "checks": [{"kind": "file_changed", "path": "README"}]},
        {"text": "Kept lint clean", "checks": [{"kind": "check_command", "name": "lint"},
                                               {"kind": "check_command", "name": "unit tests"}]},
        {"text": "Left the notes as a draft", "checks": [{"kind": "file_exists", "path": "notes.md"}]},
    ]
    out = _ok(_verify(repo, claims))
    assert counter.read_text() == "ran\n"  # cited twice, run once
    assert set(out) == {"wrap_id", "git_evidence", "checks", "overlapping_sessions", "claims", "reminder"}
    assert out["git_evidence"] == "this_session"
    assert out["checks"] == {"status": "used", "note": None, "ran": 2}
    assert out["overlapping_sessions"] == []
    assert [(e["kind"], e["result"], e["attribution"]) for e in _evidence(out, 0)] == [
        ("file_created", "pass", "this_session"), ("commit", "pass", "this_session"),
        ("check_command", "pass", "this_session")]
    assert _evidence(out, 0)[1]["target"] == sha
    assert out["claims"][0]["allowed_labels"] == ["verified", "claimed_only", "open"]
    assert out["claims"][0]["labels_needing_an_answer"] == ["confirmed_by_user", "dropped"]
    assert _evidence(out, 1)[0]["result"] == "fail"
    assert out["claims"][1]["allowed_labels"] == ["claimed_only", "failed", "open"]
    lint = _evidence(out, 2)[0]
    assert lint["result"] == "fail" and lint["detail"].endswith(": E501 line too long")
    assert _evidence(out, 2)[1]["id"] == _evidence(out, 0)[2]["id"]
    assert out["claims"][3]["allowed_labels"] == ["claimed_only", "open"]  # file_exists can't verify
    assert not re.search(r"\b(done|complete|completed|finished)\b", json.dumps(out), re.IGNORECASE)

    (pending,) = _pending_files(isolated)
    assert pending.name == f"{out['wrap_id']}.json"
    assert stat.S_IMODE(pending.stat().st_mode) == 0o600
    assert stat.S_IMODE(isolated.paths.pending_dir.stat().st_mode) == 0o700
    doc = read_pending(isolated.paths.pending_dir, out["wrap_id"])
    assert doc["format"] == 1 and doc["session_id"] == SID and doc["wrap_id"] == out["wrap_id"]
    assert doc["baseline"]["quality"] == "complete" and doc["baseline"]["event_id"]
    assert doc["worktree_path"] == os.path.realpath(repo) and doc["head_sha"] == sha
    assert doc["checks"]["status"] == "used" and len(doc["checks"]["sha256"]) == 64
    assert doc["attribution"] == {"value": "this_session", "reasons": []}
    assert [c["text"] for c in doc["claims"]] == [c["text"] for c in claims]
    assert len(doc["evidence"]) == 6  # the shared check is one row
    shared = next(e for e in doc["evidence"] if e["target"] == "unit tests")
    assert shared["claim_index"] is None and shared["claims"] == [0, 2]
    assert shared["detail"]["exit_code"] == 0 and shared["detail"]["argv"][1:] == ["-c", marker_code(counter)]
    assert {(c["status"], c["path"]) for c in doc["changes"]} == {("A", "listing.py"), ("untracked", "notes.md")}


def test_pending_files_older_than_24_hours_are_removed(isolated, repo: Path) -> None:
    _start(isolated, repo)
    old = write_pending(isolated.paths.pending_dir, "a" * 32, {"old": True})
    fresh = write_pending(isolated.paths.pending_dir, "b" * 32, {"fresh": True})
    day_ago = time.time() - 25 * 3600
    os.utime(old, (day_ago, day_ago))
    out = _ok(_verify(repo, []))
    names = {p.name for p in _pending_files(isolated)}
    assert names == {fresh.name, f"{out['wrap_id']}.json"}


def test_without_a_baseline_only_file_exists_settles_anything(isolated, repo: Path) -> None:
    counter = isolated.root / "runs.txt"
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "t", "argv": py_argv(marker_code(counter))}]})
    claims = [{"text": "x", "checks": [{"kind": "file_exists", "path": "README"},
                                       {"kind": "file_created", "path": "README"},
                                       {"kind": "check_command", "name": "t"}]}]
    out = _ok(_verify(repo, claims))
    assert out["git_evidence"] == "unknown (no baseline recorded for this session); no claim can be verified"
    assert [e["result"] for e in _evidence(out, 0)] == ["pass", "skipped", "skipped"]
    assert out["checks"]["status"] == "ignored_changed" and not counter.exists()


# ----------------------------------------------------------------- checks.toml guards end to end


def test_a_checks_file_changed_after_the_baseline_runs_nothing(isolated, repo: Path) -> None:
    counter = isolated.root / "runs.txt"
    _start(isolated, repo)
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "t", "argv": py_argv(marker_code(counter))}]})
    out = _ok(_verify(repo, [{"text": "x", "checks": [{"kind": "check_command", "name": "t"}]}]))
    assert not counter.exists()
    assert out["checks"] == {"status": "ignored_changed", "note": "checks.toml was changed after the baseline",
                             "ran": 0}
    assert _evidence(out, 0)[0]["detail"] == "not run: checks.toml was changed after the baseline"


@pytest.mark.parametrize("mode", [0o600, 0o666])
def test_an_invalid_checks_file_runs_nothing(isolated, repo: Path, mode: int) -> None:
    counter = isolated.root / "runs.txt"
    text = f'[[repo]]\nroot = "{repo}"\n[[repo.check]]\nname = "t"\nargv = ["{"x" if mode == 0o600 else ""}"]\n'
    if mode == 0o666:
        text = text.replace('argv = [""]', f"argv = {json.dumps(py_argv(marker_code(counter)))}")
    else:
        text = text.replace('argv = ["x"]', f"argv = {json.dumps(py_argv(marker_code(counter)))}\nextra = 1")
    write_checks(isolated.paths.data_dir, text, mode=mode)
    _start(isolated, repo)
    out = _ok(_verify(repo, [{"text": "x", "checks": [{"kind": "check_command", "name": "t"}]}]))
    assert not counter.exists()
    assert out["checks"]["status"] == "invalid" and _evidence(out, 0)[0]["result"] == "skipped"


# ----------------------------------------------------------------- refusals: exit 2, nothing written


def _nothing_written(isolated) -> None:
    assert _pending_files(isolated) == []
    assert not isolated.paths.db.exists()


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("not json", "invalid input: the input is not UTF-8 JSON"),
        ('{"claims": [{"text": ""}]}', "invalid input: claims[0].text must be a non-empty string"),
        (json.dumps({"claims": [{"text": "x"}] * 31}), "invalid input: more than 30 claims"),
        ('{"claims": [{"text": "x", "checks": [{"kind": "commit", "sha": "HEAD"}]}]}', ".sha must be"),
        ("", "invalid input: the input is not UTF-8 JSON"),
    ],
)
def test_invalid_input(isolated, repo: Path, raw: str, fragment: str) -> None:
    err = _refused(_verify(repo, None, raw=raw), 2)
    assert fragment in err and err.endswith("Fix the claims and run wrap verify again.\n")
    _nothing_written(isolated)


def test_no_stdin_at_all(isolated, repo: Path) -> None:
    assert "not UTF-8 JSON" in _refused(_verify(repo, None), 2)
    _nothing_written(isolated)


def test_a_terminal_on_stdin_is_refused_without_waiting(isolated, repo: Path) -> None:
    primary, secondary = os.openpty()
    try:
        started = time.monotonic()
        err = _refused(_verify(repo, None, stdin=secondary, timeout=30), 2)
        assert time.monotonic() - started < 15
    finally:
        os.close(primary)
        os.close(secondary)
    assert "the claims must come as JSON on stdin" in err
    _nothing_written(isolated)


@pytest.mark.parametrize(
    ("args", "sid", "fragment"),
    [
        (("--session", SID), None, "CLAUDE_CODE_SESSION_ID is not set"),
        (("--session", OTHER), SID, "is not this session"),
        (("--session", "${CLAUDE_SESSION_ID}"), SID, "not filled in"),
        ((), SID, "--session"),
        (("--session", SID, "--bogus"), SID, "invalid arguments"),
    ],
)
def test_session_and_usage_errors(isolated, repo: Path, args, sid, fragment: str) -> None:
    cp = _verify(repo, [], *args, sid=sid) if args else run_cli(
        ["wrap", "verify"], env={**project_env(repo), "CLAUDE_CODE_SESSION_ID": SID}, cwd=repo, input="{}")
    err = _refused(cp, 2)
    assert fragment in err
    if "invalid arguments" not in err:
        assert err.endswith(f"{IDENTIFY_STOP}\n")
    assert OTHER not in err or "845ead76" in err
    _nothing_written(isolated)


def test_help_goes_to_stdout(repo: Path) -> None:
    cp = run_cli(["wrap", "verify", "--help"], cwd=repo)
    assert (cp.returncode, cp.stderr) == (0, "") and "--session" in cp.stdout


def test_top_level_help_lists_verify(isolated) -> None:
    cp = run_cli(["wrap", "--help"], cwd=isolated.root)
    assert cp.returncode == 0 and "verify" in cp.stdout and "context" in cp.stdout


# ----------------------------------------------------------------- ledger trouble: exit 1


def test_a_locked_database(isolated, repo: Path) -> None:
    db.connect(isolated.paths.db, busy_timeout_ms=1000).close()
    holder = sqlite3.connect(isolated.paths.db, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        err = _refused(_verify(repo, [], timeout=30), 1)
        assert time.monotonic() - started < 15
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert "cannot open the ledger database" in err and err.endswith(f"{LEDGER_STOP}\n")
    assert _pending_files(isolated) == []


def test_a_pending_folder_that_cannot_be_written(isolated, repo: Path) -> None:
    _start(isolated, repo)
    isolated.paths.pending_dir.write_text("a file, not a folder")
    err = _refused(_verify(repo, []), 1)
    assert "cannot write pending wrap" in err and err.endswith(f"{FAILED_STOP}\n")


def test_an_unexpected_crash(isolated, repo: Path) -> None:
    inject = (
        "import session_ledger.wrap as w\n"
        "def boom(*a, **k):\n    raise RuntimeError('boom\\nsecond line')\n"
        "w.evaluate = boom\n"
    )
    env = project_env(repo, CLAUDE_CODE_SESSION_ID=SID)
    cp = subprocess.run(python_argv(inject + RUN_MAIN, "wrap", "verify", "--session", SID), env=child_env(env),
                        cwd=repo, input='{"claims": []}', capture_output=True, text=True, timeout=60, shell=False,
                        check=False)
    err = _refused(cp, 1)
    assert "RuntimeError: boom" in err and "second line" not in err and err.endswith(f"{FAILED_STOP}\n")


# ----------------------------------------------------------------- privacy


def test_the_log_holds_no_claims_paths_names_or_output(isolated, repo: Path) -> None:
    write_checks(isolated.paths.data_dir, {str(repo): [
        {"name": "SECRET-CHECK-NAME", "argv": py_argv("print('SECRET-OUTPUT'); raise SystemExit(1)")}]})
    _start(isolated, repo)
    (repo / "secret-file-name.txt").write_text("x\n")
    commit_all(repo, "SECRET-SUBJECT-123")
    sha = git_out(repo, "rev-parse", "HEAD")
    claims = [{"text": "SECRET-CLAIM-TEXT", "checks": [
        {"kind": "file_created", "path": "secret-file-name.txt"}, {"kind": "commit", "sha": sha},
        {"kind": "check_command", "name": "SECRET-CHECK-NAME"}]}]
    _ok(_verify(repo, claims))
    _refused(_verify(repo, [], "--session", OTHER), 2)
    _refused(_verify(repo, None, raw='{"claims": [{"text": "SECRET-BAD-INPUT", "x": 1}]}'), 2)
    text = isolated.paths.log.read_text()
    assert " wrap-verify " in text and "wrap_verify " in text and "ran=1" in text
    for leak in ("SECRET", "secret-file-name", sha, SID, OTHER, str(repo)):
        assert leak not in text, leak

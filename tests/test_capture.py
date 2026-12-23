"""CP-C hook commands end to end (T28–T33, T37–T40, T61), run as real subprocesses."""

from __future__ import annotations

import json
import os
import pty
import re
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest
from gitrepo import git_out
from hookrun import (
    LOG_LINE_RE,
    fixture_payload,
    log_lines,
    project_env,
    read_rows,
    realpath,
    run_hook,
    spool_files,
    wait_for_fresh_dedup_window,
)

from session_ledger import __version__, db, hookio
from session_ledger.capture import build_event, parse_hook_args
from session_ledger.cli import hook_command
from session_ledger.config import LOG_MAX_BYTES, MAX_STDIN_BYTES
from session_ledger.gitsnap import GitSnapshot
from session_ledger.runkind import RunKind

COMMANDS = ("capture-start", "capture-end")
START_FIXTURE = "s11b-start-startup.json"
END_FIXTURE = "s11b-end-prompt-input-exit.json"
WHITELIST = set(hookio.WHITELIST)


@pytest.fixture(autouse=True)
def _git_isolation(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))


@pytest.fixture
def dirty_repo(repo: Path) -> Path:
    (repo / "notes.txt").write_text("untracked\n")
    return repo


def _payload(isolated, repo: Path, cmd: str = "capture-start", **override) -> bytes:
    name = START_FIXTURE if cmd == "capture-start" else END_FIXTURE
    return fixture_payload(name, isolated.home, cwd=str(repo), **override)


def _events(isolated) -> list[dict]:
    return read_rows(isolated.paths.db)


def _session(isolated, sid: str) -> dict | None:
    rows = read_rows(isolated.paths.db, f"SELECT * FROM sessions WHERE session_id = '{sid}'")
    return rows[0] if rows else None


def _codes(isolated) -> list[str]:
    return [re.match(LOG_LINE_RE, line).group(4) for line in log_lines(isolated.paths.log)]


# ------------------------------------------------------------------ T28 / T29


def test_t28_capture_start_records_a_session_start(isolated, dirty_repo: Path) -> None:
    payload = _payload(isolated, dirty_repo)
    run = run_hook("capture-start", payload, env=project_env(dirty_repo))
    assert run.silent_and_zero
    (ev,) = _events(isolated)
    repo = realpath(dirty_repo)
    assert (ev["event_type"], ev["source"], ev["end_reason"]) == ("session_start", "startup", None)
    assert (ev["cwd"], ev["project_dir"], ev["worktree_path"], ev["repo_root"]) == (repo, repo, repo, repo)
    assert ev["git_common_dir"] == realpath(dirty_repo / ".git")
    assert (ev["head_sha"], ev["branch"], ev["head_state"]) == (git_out(dirty_repo, "rev-parse", "HEAD"), "main", "branch")
    assert (ev["is_git_repo"], ev["dirty_count"], ev["dirty_truncated"]) == (1, 1, 0)
    assert json.loads(ev["dirty_files_json"]) == [{"xy": "??", "path": "notes.txt", "orig": None}]
    assert (ev["run_kind"], ev["run_kind_basis"]) == ("interactive", "entrypoint")
    assert (ev["capture_quality"], ev["missing_fields_json"]) == ("complete", "[]")
    raw = json.loads(payload)
    assert json.loads(ev["payload_json"]) == {k: v for k, v in raw.items() if k in WHITELIST}
    assert set(json.loads(ev["timings_json"])) == {"stdin", "git", "run_kind", "db", "total"}
    assert (ev["tool_version"], ev["ingested_from_spool"]) == (__version__, 0)
    assert ev["transcript_path"] == raw["transcript_path"]
    session = _session(isolated, raw["session_id"])
    assert (session["lifecycle_status"], session["baseline_event_id"], session["event_count"]) == ("started", ev["id"], 1)
    assert "captured" in _codes(isolated) and "ERROR" not in isolated.paths.log.read_text()


def test_t29_capture_end_records_a_session_end(isolated, repo: Path) -> None:
    env = project_env(repo)
    assert run_hook("capture-start", _payload(isolated, repo), env=env).silent_and_zero
    assert run_hook("capture-end", _payload(isolated, repo, "capture-end"), env=env).silent_and_zero
    start, end = _events(isolated)
    assert (end["event_type"], end["end_reason"], end["source"]) == ("session_end", "prompt_input_exit", None)
    assert end["capture_quality"] == "complete"
    session = _session(isolated, end["session_id"])
    assert (session["lifecycle_status"], session["end_reason"], session["ended_ms"]) == (
        "ended",
        "prompt_input_exit",
        end["occurred_ms"],
    )
    assert (session["baseline_event_id"], session["latest_end_event_id"]) == (start["id"], end["id"])


# ------------------------------------------------------------------ T30 / T31 / T32

INJECT_GIT_ERROR = (
    "import session_ledger.gitsnap as g\n"
    "def boom(*a, **k):\n"
    "    raise RuntimeError('injected failure')\n"
    "g.snapshot = boom\n"
)


def _schema_too_new(isolated) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700, exist_ok=True)
    conn = sqlite3.connect(isolated.paths.db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()


CASES = {
    # name: (payload kind, setup, inject, expected events, expected spool files, expected log code)
    "success": ("valid", None, None, 1, 0, "captured"),
    "garbage": (b"{not json", None, None, 0, 0, "stdin_malformed_json"),
    "empty": (b"", None, None, 0, 0, "stdin_empty"),
    "bad-session-id": ("bad-sid", None, None, 0, 0, "invalid_session_id"),
    "db-path-unusable": ("valid", "db-under-file", None, 0, 1, "spooled"),
    "schema-too-new": ("valid", "schema-too-new", None, 0, 1, "spooled"),
    "injected-exception": ("valid", None, INJECT_GIT_ERROR, 0, 0, "hook_crash"),
}


@pytest.mark.parametrize("case", list(CASES))
@pytest.mark.parametrize("cmd", COMMANDS)
def test_t30_t31_t32_no_output_and_exit_0(isolated, repo: Path, cmd: str, case: str) -> None:
    kind, setup, inject, n_events, n_spool, code = CASES[case]
    env = project_env(repo)
    if kind == "valid":
        payload = _payload(isolated, repo, cmd)
    elif kind == "bad-sid":
        payload = _payload(isolated, repo, cmd, session_id="a/b")
    else:
        payload = kind
    if setup == "db-under-file":
        blocker = isolated.root / "not-a-dir"
        blocker.write_text("")
        env["SESSION_LEDGER_DB"] = str(blocker / "ledger.db")
    elif setup == "schema-too-new":
        _schema_too_new(isolated)
    run = run_hook(cmd, payload, env=env, inject=inject)
    assert (run.returncode, run.stdout, run.stderr) == (0, b"", b"")
    assert len(_events(isolated)) == n_events
    files = spool_files(isolated.paths.spool_dir)
    assert len(files) == n_spool
    for f in files:
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert code in _codes(isolated)


def test_stray_writes_inside_the_hook_never_reach_stdout_or_stderr(isolated, repo: Path) -> None:
    inject = (
        "import os, sys, warnings\n"
        "import session_ledger.capture as c\n"
        "_orig = c.persist\n"
        "def noisy(*a, **k):\n"
        "    print('stdout noise'); sys.stdout.flush()\n"
        "    sys.stderr.write('stderr noise\\n'); sys.stderr.flush()\n"
        "    os.write(1, b'fd1'); os.write(2, b'fd2')\n"
        "    warnings.warn('a warning')\n"
        "    return _orig(*a, **k)\n"
        "c.persist = noisy\n"
    )
    for cmd in COMMANDS:
        run = run_hook(cmd, _payload(isolated, repo, cmd), env=project_env(repo), inject=inject)
        assert run.silent_and_zero
    assert len(_events(isolated)) == 2

    # Control: with the fd redirect disabled, the same writes do reach the pipes,
    # so the assertion above can fail.
    control = inject + "import session_ledger.cli as cli\ncli._silence_stdio = lambda: None\n"
    run = run_hook("capture-start", _payload(isolated, repo, session_id="control-1"), env=project_env(repo), inject=control)
    assert run.returncode == 0
    assert b"stdout noise" in run.stdout and b"fd1" in run.stdout
    assert b"stderr noise" in run.stderr and b"fd2" in run.stderr


@pytest.mark.parametrize("exc", ["KeyboardInterrupt()", "SystemExit(3)", "BaseException('base')"])
def test_t32_base_exceptions_inside_the_transaction_exit_0_and_roll_back(isolated, repo: Path, exc: str) -> None:
    inject = (
        "import session_ledger.db as d\n"
        "def boom(*a, **k):\n"
        f"    raise {exc}\n"
        "d._project_session = boom\n"  # after the event INSERT, inside the transaction
    )
    run = run_hook("capture-end", _payload(isolated, repo, "capture-end"), env=project_env(repo), inject=inject)
    assert run.silent_and_zero
    assert read_rows(isolated.paths.db) == []
    assert read_rows(isolated.paths.db, "SELECT * FROM sessions") == []
    assert spool_files(isolated.paths.spool_dir) == []
    assert _codes(isolated)[-1] == "hook_crash"


def test_argparse_is_not_imported_on_the_hook_path(isolated, repo: Path) -> None:
    out = isolated.root / "modules.json"
    inject = (
        "import json, sys\n"
        "import session_ledger.capture as c\n"
        "_orig = c.persist\n"
        "def spy(*a, **k):\n"
        f"    open({str(out)!r}, 'w').write(json.dumps(sorted(sys.modules)))\n"
        "    return _orig(*a, **k)\n"
        "c.persist = spy\n"
    )
    assert run_hook("capture-start", _payload(isolated, repo), env=project_env(repo), inject=inject).silent_and_zero
    modules = set(json.loads(out.read_text()))
    assert "session_ledger.capture" in modules and "argparse" not in modules
    # docs/M2.md MD9 and §8: /wrap's modules, and the TOML parser checks.toml needs, stay off the hook path
    assert not modules & {"session_ledger.wrap", "session_ledger.wrapctx", "session_ledger.checks",
                          "session_ledger.tasks", "session_ledger.items", "tomllib"}


# ------------------------------------------------------------------ CP-B inputs end to end (T14–T19)


def test_t14_t19_bad_inputs_through_the_hook(isolated, repo: Path) -> None:
    env = project_env(repo)
    cases: list[tuple[str, bytes, str]] = [
        ("oversize", json.dumps({"session_id": "abc", "cwd": "/x" * 150_000}).encode(), "stdin_oversize"),
        ("non-object", b"[1, 2]", "stdin_not_object"),
        ("invalid-utf8", b'{"session_id": "a\xff"}', "stdin_invalid_utf8"),
        ("missing-session-id", b'{"cwd": "/tmp"}', "invalid_session_id"),
    ]
    assert len(cases[0][1]) > MAX_STDIN_BYTES
    for _, data, code in cases:
        for cmd in COMMANDS:
            run = run_hook(cmd, data, env=env)
            assert run.silent_and_zero
            assert _codes(isolated)[-1] == code
    assert _events(isolated) == [] and spool_files(isolated.paths.spool_dir) == []


def test_t17_t18_stdin_edge_cases_through_the_hook(isolated, repo: Path) -> None:
    env = project_env(repo)
    r, w = os.pipe()  # never closed while the hook runs
    try:
        run = run_hook("capture-end", r, env=env)
    finally:
        os.close(r)
        os.close(w)
    assert run.silent_and_zero and _codes(isolated)[-1] == "stdin_empty"
    master, slave = pty.openpty()
    try:
        run = run_hook("capture-start", slave, env=env)
    finally:
        os.close(master)
        os.close(slave)
    assert run.silent_and_zero and "stdin_tty" in _codes(isolated)
    run = run_hook("capture-start", subprocess.DEVNULL, env=env, inject="import os\nos.close(0)\n")
    assert run.silent_and_zero and "stdin_closed" in _codes(isolated)
    assert _events(isolated) == []


def test_stdin_that_never_closes_after_a_payload_is_partial(isolated, repo: Path) -> None:
    r, w = os.pipe()
    try:
        os.write(w, _payload(isolated, repo, "capture-end"))
        run = run_hook("capture-end", r, env=project_env(repo))
    finally:
        os.close(r)
        os.close(w)
    assert run.silent_and_zero
    (ev,) = _events(isolated)
    assert (ev["capture_quality"], json.loads(ev["missing_fields_json"])) == ("partial", ["stdin_eof"])


# ------------------------------------------------------------------ T33


def test_t33_replaying_one_session_end_three_times_stores_one_event(isolated, repo: Path) -> None:
    payload = _payload(isolated, repo, "capture-end")
    env = project_env(repo)
    wait_for_fresh_dedup_window()
    for _ in range(3):
        assert run_hook("capture-end", payload, env=env).silent_and_zero
    assert len(_events(isolated)) == 1
    assert len(read_rows(isolated.paths.db, "SELECT * FROM sessions")) == 1
    codes = _codes(isolated)
    assert (codes.count("captured"), codes.count("duplicate")) == (1, 2)


# ------------------------------------------------------------------ T37


def test_t37_disabled_writes_nothing_but_one_debug_line(isolated, repo: Path) -> None:
    for cmd in COMMANDS:
        run = run_hook(cmd, _payload(isolated, repo, cmd), env=project_env(repo, SESSION_LEDGER_DISABLE="1"))
        assert run.silent_and_zero
    assert not isolated.paths.db.exists()
    assert not isolated.paths.spool_dir.exists()
    lines = log_lines(isolated.paths.log)
    assert [re.match(LOG_LINE_RE, line).group(1, 2, 3, 4) for line in lines] == [
        ("DEBUG", "capture-start", "-", "disabled"),
        ("DEBUG", "capture-end", "-", "disabled"),
    ]


def test_t37_other_disable_values_do_not_disable(isolated, repo: Path) -> None:
    run = run_hook("capture-start", _payload(isolated, repo), env=project_env(repo, SESSION_LEDGER_DISABLE="true"))
    assert run.silent_and_zero
    assert len(_events(isolated)) == 1
    assert "disable_value_ignored" in _codes(isolated)


# ------------------------------------------------------------------ T38


def test_t38_secrets_and_tokens_never_reach_the_log(isolated, repo: Path) -> None:
    payload = _payload(isolated, repo, api_key="sk-live-0123456789abcdefSECRET", auth_token="tok-value-777")
    inject = (
        "import os\n"
        "import session_ledger.gitsnap as g\n"
        "def boom(*a, **k):\n"
        "    home = os.environ['HOME']\n"
        "    raise OSError(f'failed at {home}/secret/dir token=abc123XYZ\\npassword=hunter2')\n"
        "g.snapshot = boom\n"
    )
    assert run_hook("capture-start", payload, env=project_env(repo), inject=inject).silent_and_zero
    text = isolated.paths.log.read_text()
    for secret in ("sk-live", "0123456789abcdefSECRET", "tok-value-777", "abc123XYZ", "hunter2", str(isolated.home)):
        assert secret not in text, secret
    assert "payload_unknown_fields api_key,auth_token,scratchpad_dir" in text
    assert "hook_crash OSError: failed at ~/secret/dir token=<redacted>" in text


# ------------------------------------------------------------------ T39


def test_t39_log_rotates_at_1mb_during_a_hook(isolated, repo: Path) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700)
    filler = ("2026-01-01T00:00:00.000Z INFO capture-start - filler " + "x" * 46 + "\n").encode()
    with open(isolated.paths.log, "wb") as f:
        f.write(filler * (LOG_MAX_BYTES // len(filler) + 1))
    assert run_hook("capture-start", _payload(isolated, repo), env=project_env(repo)).silent_and_zero
    backup = Path(f"{isolated.paths.log}.1")
    assert backup.stat().st_size >= LOG_MAX_BYTES
    lines = log_lines(isolated.paths.log)
    assert 0 < len(lines) < 10 and all(re.match(LOG_LINE_RE, line) for line in lines)
    assert len(_events(isolated)) == 1


def test_t39_unwritable_log_never_breaks_the_hook(isolated, repo: Path) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700)
    isolated.paths.log.write_text("existing\n")
    isolated.paths.log.chmod(0o400)
    try:
        assert run_hook("capture-start", _payload(isolated, repo), env=project_env(repo)).silent_and_zero
    finally:
        isolated.paths.log.chmod(0o600)
    assert isolated.paths.log.read_text() == "existing\n"
    log_dir = isolated.root / "log-is-a-dir"
    log_dir.mkdir()
    env = project_env(repo, SESSION_LEDGER_LOG=str(log_dir))
    assert run_hook("capture-end", _payload(isolated, repo, "capture-end"), env=env).silent_and_zero
    assert len(_events(isolated)) == 2


# ------------------------------------------------------------------ T40


def test_t40_several_starts_for_one_session_are_all_kept(isolated, repo: Path) -> None:
    sid = "8d908865-92b1-4233-9bbc-6b7d84ce4c24"
    env = project_env(repo)
    for name in ("s3c-start-startup.json", "s4-run1-start-resume.json", "s5-start-compact.json", "s6-start-fork.json"):
        payload = fixture_payload(name, isolated.home, cwd=str(repo), session_id=sid)
        assert run_hook("capture-start", payload, env=env).silent_and_zero
    events = _events(isolated)
    assert [e["source"] for e in events] == ["startup", "resume", "compact", "fork"]
    assert len({e["id"] for e in events}) == 4 and {e["session_id"] for e in events} == {sid}
    session = _session(isolated, sid)
    assert (session["baseline_event_id"], session["latest_start_event_id"]) == (events[0]["id"], events[-1]["id"])
    assert (session["lifecycle_status"], session["event_count"]) == ("started", 4)


# ------------------------------------------------------------------ T61


def test_t61_crash_diagnostic_is_complete_before_os_exit(isolated, repo: Path) -> None:
    long_message = "first line " + "y" * 400 + "\\nsecond line"
    inject = (
        "import session_ledger.gitsnap as g\n"
        "def boom(*a, **k):\n"
        f"    raise RuntimeError('{long_message}')\n"
        "g.snapshot = boom\n"
    )
    payload = _payload(isolated, repo, "capture-end")
    assert run_hook("capture-end", payload, env=project_env(repo), inject=inject).silent_and_zero
    text = isolated.paths.log.read_text()
    assert text.endswith("\n")
    lines = log_lines(isolated.paths.log)
    assert all(re.match(LOG_LINE_RE, line) for line in lines)
    m = re.match(LOG_LINE_RE, lines[-1])
    assert m.group(1, 2, 3, 4) == ("ERROR", "capture-end", "e2231ede", "hook_crash")
    assert m.group(5).startswith("RuntimeError: first line yyy") and len(m.group(5)) == 300
    assert "second line" not in text


def test_t61_interrupt_before_the_session_is_known(isolated, repo: Path) -> None:
    inject = (
        "import session_ledger.hookio as h\n"
        "def interrupted(*a, **k):\n"
        "    raise KeyboardInterrupt\n"
        "h.read_stdin = interrupted\n"
    )
    assert run_hook("capture-start", _payload(isolated, repo), env=project_env(repo), inject=inject).silent_and_zero
    m = re.match(LOG_LINE_RE, log_lines(isolated.paths.log)[-1])
    assert m.group(1, 2, 3, 4, 5) == ("ERROR", "capture-start", "-", "hook_crash", "KeyboardInterrupt")


# ------------------------------------------------------------------ event mismatch, flags, units


def test_event_name_mismatch_is_recorded_as_the_command_type(isolated, repo: Path) -> None:
    payload = _payload(isolated, repo, "capture-end")  # a SessionEnd payload
    assert run_hook("capture-start", payload, env=project_env(repo)).silent_and_zero
    (ev,) = _events(isolated)
    assert (ev["event_type"], ev["source"]) == ("session_start", None)
    assert "hook_event_mismatch got=SessionEnd expected=SessionStart" in isolated.paths.log.read_text()


def test_data_dir_and_db_flags(isolated, repo: Path) -> None:
    alt = isolated.root / "alt-data"
    alt_db = isolated.root / "alt-db" / "x.db"
    env = project_env(repo)
    for name in ("SESSION_LEDGER_HOME", "SESSION_LEDGER_DB", "SESSION_LEDGER_LOG", "SESSION_LEDGER_SPOOL"):
        env[name] = ""
    run = run_hook("capture-start", _payload(isolated, repo), env=env, args=("--data-dir", str(alt), "--bogus"))
    assert run.silent_and_zero
    assert len(read_rows(alt / "ledger.db")) == 1 and stat.S_IMODE(os.stat(alt).st_mode) == 0o700
    assert "hook_unknown_args count=1" in (alt / "ledger.log").read_text()
    run = run_hook("capture-end", _payload(isolated, repo, "capture-end"), env=env, args=(f"--db={alt_db}", "--verbose"))
    assert run.silent_and_zero
    assert len(read_rows(alt_db)) == 1


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["capture-start"], "capture-start"),
        (["--data-dir", "/x", "capture-end"], "capture-end"),
        (["--db=/x/y.db", "--verbose", "capture-start", "--bogus"], "capture-start"),
        (["list", "--project", "capture-start"], None),
        (["--version"], None),
        ([], None),
    ],
)
def test_hook_command_is_the_first_positional_token(argv: list[str], expected: str | None) -> None:
    assert hook_command(argv) == expected


def test_parse_hook_args() -> None:
    got = parse_hook_args(["--data-dir", "/d", "capture-end", "--db=/b.db", "--verbose", "--x", "--db"])
    assert (got.command, got.data_dir, got.db, got.verbose, got.unknown) == ("capture-end", "/d", "/b.db", True, 2)
    assert parse_hook_args(["capture-start", "--data-dir="]).unknown == 1
    with pytest.raises(ValueError):
        parse_hook_args(["--verbose"])


def _inp(**fields) -> hookio.HookInput:
    base = {"session_id": "sid-1", "cwd": "/tmp", "hook_event_name": "SessionStart", "source": "resume", "reason": "other"}
    base.update(fields)
    got = hookio.parse_payload(json.dumps(base).encode())
    assert isinstance(got, hookio.HookInput)
    return got


def test_build_event_start_end_and_quality() -> None:
    snap = GitSnapshot(is_git_repo=False)
    rk = RunKind("headless", "entrypoint")
    start = build_event("session_start", _inp(), "eof", snap, rk, occurred_ms=10_000, project_dir=None, timings={"stdin": 1})
    assert (start.source, start.end_reason, start.capture_quality, tuple(start.missing_fields)) == ("resume", None, "complete", ())
    assert (start.run_kind, start.run_kind_basis, start.is_git_repo, start.project_dir) == ("headless", "entrypoint", False, None)
    assert start.idempotency_key == db.hook_idempotency_key("session_start", start.payload, 10_000)
    end = build_event("session_end", _inp(), "timeout", GitSnapshot(missing_fields=("git_status",)), rk,
                      occurred_ms=10_000, project_dir="/tmp", timings={})
    assert (end.source, end.end_reason, end.capture_quality) == (None, "other", "partial")
    assert tuple(end.missing_fields) == ("stdin_eof", "git_status")
    assert end.idempotency_key != start.idempotency_key
    assert end.project_dir == realpath("/tmp")

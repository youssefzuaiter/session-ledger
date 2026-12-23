"""CP-E: `doctor` checks, one function at a time (docs/M1.md §4.5; T55–T58 units)."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest
from helpers import make_event, make_v1_db, make_v2_db
from settings import write_settings

from session_ledger import checks, db, doctor, log, spool, wrap
from session_ledger.doctor import FAIL, PASS, WARN, Check, DbInfo

NOW = 1_796_400_000_000
HOUR = 3_600_000
DAY = 24 * HOUR


def _exe(root: Path, name: str = "session-ledger", mode: int = 0o700) -> Path:
    path = root / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(mode)
    return path


def _scan(*files: Path) -> doctor.SettingsScan:
    return doctor.scan_settings(list(files))


def _statuses(checks: list[Check]) -> list[tuple[str, str]]:
    return [(c.status, c.name) for c in checks]


def _make_db(isolated) -> None:
    db.connect(isolated.paths.db, busy_timeout_ms=1000).close()


# ------------------------------------------------------------------ settings parsing


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/abs/bin/session-ledger capture-start", ("/abs/bin/session-ledger", "capture-start")),
        ("session-ledger capture-end", ("session-ledger", "capture-end")),
        ("~/.local/bin/session-ledger capture-start", ("~/.local/bin/session-ledger", "capture-start")),
        ("/abs/session-ledger --data-dir /d capture-start", ("/abs/session-ledger", "capture-start")),
        ("env X=1 /abs/session-ledger capture-end", ("/abs/session-ledger", "capture-end")),
        ("'/path with space/session-ledger' capture-end", ("/path with space/session-ledger", "capture-end")),
        ("/abs/session-ledger start-note", ("/abs/session-ledger", "start-note")),
        ("/abs/session-ledger list", ("/abs/session-ledger", None)),
        ("python -m session_ledger capture-start", None),
        ("/bin/sh -c 'session-ledger capture-start'", None),
        ("/abs/session-ledger 'unbalanced", None),
    ],
)
def test_parse_command(command: str, expected) -> None:
    assert doctor.parse_command(command) == expected


def test_settings_files_are_user_then_project_deduped(isolated) -> None:
    user = isolated.root / "claude" / "settings.json"
    proj = isolated.root / "proj"
    assert doctor.settings_files(user, proj) == [
        user, proj / ".claude" / "settings.json", proj / ".claude" / "settings.local.json"
    ]
    # run from the directory that holds the user settings: the same file is not read twice
    same = isolated.home / ".claude" / "settings.json"
    assert doctor.settings_files(same, isolated.home) == [same, isolated.home / ".claude" / "settings.local.json"]
    assert doctor.settings_files(user, None) == [user]


def test_scan_settings_collects_registrations_and_problems(isolated) -> None:
    exe = _exe(isolated.root)
    user = write_settings(isolated.root / "u.json", start=f"{exe} capture-start")
    local = write_settings(isolated.root / "l.json", end=f"{exe} capture-end", end_timeout=30,
                           hooks={"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]})
    broken = isolated.root / "broken.json"
    broken.write_text("{not json")
    array = isolated.root / "array.json"
    array.write_text("[1, 2]")
    scan = _scan(user, local, broken, array, isolated.root / "missing.json")
    assert scan.found == [user, local]
    assert [(r.file, r.event, r.subcommand, r.has_timeout) for r in scan.registrations] == [
        (user, "SessionStart", "capture-start", True), (local, "SessionEnd", "capture-end", True)
    ]
    assert scan.problems == [
        f"cannot parse {broken} (JSONDecodeError)", f"cannot parse {array} (not a JSON object)"
    ]


def test_scan_settings_tolerates_odd_shapes(isolated) -> None:
    odd = isolated.root / "odd.json"
    odd.write_text(
        '{"hooks": {"SessionStart": [7, {"hooks": "x"}, {"hooks": [3, {"type": "prompt", "command": "x"},'
        ' {"type": "command", "command": 5}]}], "SessionEnd": {"not": "a list"}}}'
    )
    scan = _scan(odd)
    assert (scan.registrations, scan.problems) == ([], [])


# ------------------------------------------------------------------ hooks


def _hooks(isolated, **settings) -> list[Check]:
    return doctor.check_hooks(_scan(write_settings(isolated.root / "s.json", **settings)))


def test_hooks_pass_with_absolute_executable_paths(isolated) -> None:
    exe = _exe(isolated.root)
    checks = _hooks(isolated, start=f"{exe} capture-start", end=f"{exe} capture-end")
    assert _statuses(checks) == [(PASS, "hooks SessionStart"), (PASS, "hooks SessionEnd")]


def test_t56_hooks_missing(isolated) -> None:
    checks = _hooks(isolated)
    assert _statuses(checks) == [(FAIL, "hooks SessionStart"), (FAIL, "hooks SessionEnd")]
    assert "`session-ledger capture-start` is not registered" in checks[0].message


@pytest.mark.parametrize("prefix", ["", "~/.local/bin/", "bin/"])
def test_t56_relative_command_path(isolated, prefix: str) -> None:
    exe = _exe(isolated.root)
    checks = _hooks(isolated, start=f"{prefix}session-ledger capture-start", end=f"{exe} capture-end")
    assert _statuses(checks) == [(FAIL, "hooks SessionStart"), (PASS, "hooks SessionEnd")]
    assert checks[0].message.startswith(f"command path is not absolute: {prefix}session-ledger")


@pytest.mark.parametrize("problem", ["missing", "not-executable", "directory"])
def test_registered_path_must_be_an_executable_file(isolated, problem: str) -> None:
    exe = _exe(isolated.root)
    if problem == "missing":
        bad = isolated.root / "nowhere" / "session-ledger"
    elif problem == "not-executable":
        bad = _exe(isolated.root / "other", mode=0o600)
    else:
        bad = isolated.root / "dir" / "session-ledger"
        bad.mkdir(parents=True)
    checks = _hooks(isolated, start=f"{exe} capture-start", end=f"{bad} capture-end")
    assert _statuses(checks) == [(PASS, "hooks SessionStart"), (FAIL, "hooks SessionEnd")]
    assert "is not an executable file" in checks[1].message


def test_hooks_under_the_wrong_event_fail(isolated) -> None:
    exe = _exe(isolated.root)
    checks = _hooks(isolated, start=f"{exe} capture-end", end=f"{exe} capture-start")
    assert _statuses(checks) == [(FAIL, "hooks SessionStart"), (FAIL, "hooks SessionEnd")]
    assert "(capture-start is registered under SessionEnd)" in checks[0].message


def test_t57_session_end_timeout_warns_and_start_timeout_does_not(isolated) -> None:
    exe = _exe(isolated.root)
    checks = _hooks(isolated, start=f"{exe} capture-start", end=f"{exe} capture-end", start_timeout=5, end_timeout=3)
    assert _statuses(checks) == [(PASS, "hooks SessionStart"), (PASS, "hooks SessionEnd"), (WARN, "hooks SessionEnd")]
    assert "a timeout is set" in checks[2].message


def test_t57_duplicate_registration_across_files_and_within_one(isolated) -> None:
    exe = _exe(isolated.root)
    user = write_settings(isolated.root / "u.json", start=f"{exe} capture-start", end=f"{exe} capture-end")
    proj = write_settings(isolated.root / "p.json", start=f"{exe} capture-start")
    checks = doctor.check_hooks(_scan(user, proj))
    assert _statuses(checks) == [(PASS, "hooks SessionStart"), (WARN, "hooks SessionStart"), (PASS, "hooks SessionEnd")]
    assert checks[1].message == f"registered 2 times: {user}, {proj}"
    twice = isolated.root / "twice.json"
    entry = {"hooks": [{"type": "command", "command": f"{exe} capture-end"}]}
    write_settings(twice, start=f"{exe} capture-start", hooks={"SessionEnd": [entry, entry]})
    assert (WARN, "hooks SessionEnd") in _statuses(doctor.check_hooks(_scan(twice)))


def test_unparseable_settings_warn(isolated) -> None:
    broken = isolated.root / "broken.json"
    broken.write_bytes(b"\xff\xfe")
    checks = doctor.check_hooks(_scan(broken))
    assert checks[-1] == Check(WARN, "settings", f"cannot parse {broken} (UnicodeDecodeError)")


# ------------------------------------------------------------------ executable, python, env, git


def test_executable_matches_the_registered_path(isolated) -> None:
    exe = _exe(isolated.root)
    link = isolated.root / "link-to-ledger"
    link.symlink_to(exe)
    scan = _scan(write_settings(isolated.root / "s.json", start=f"{exe} capture-start", end=f"{exe} capture-end"))
    assert doctor.check_executable(str(exe), scan).status == PASS
    assert doctor.check_executable(str(link), scan).status == PASS  # compared by real path
    other = doctor.check_executable(str(_exe(isolated.root / "dev")), scan)
    assert other.status == WARN and "but the hooks run" in other.message
    none = doctor.check_executable(str(exe), _scan())
    assert none.status == WARN and "no registered hook path" in none.message


def test_executable_also_compares_the_start_notes_path(isolated) -> None:
    exe, old = _exe(isolated.root), _exe(isolated.root / "old")
    hooks = {"SessionStart": [_entry(f"{exe} capture-start"), _entry(f"{old} start-note")]}
    scan = _scan(write_settings(isolated.root / "s.json", hooks=hooks, end=f"{exe} capture-end"))
    check = doctor.check_executable(str(exe), scan)
    assert check == Check(WARN, "executable", f"running {exe}, but the hooks run {old}")


# ------------------------------------------------------------------ the start note (docs/M3.md §4.6)


def _entry(command: str) -> dict:
    return {"matcher": "startup|clear|compact", "hooks": [{"type": "command", "command": command, "timeout": 5}]}


def _start_note(isolated, *commands: str, event: str = "SessionStart") -> list[Check]:
    capture = _entry(f"{_exe(isolated.root)} capture-start")
    hooks = {"SessionStart": [capture]}
    hooks.setdefault(event, []).extend(_entry(c) for c in commands)
    scan = _scan(write_settings(isolated.root / "s.json", hooks=hooks))
    starts = [c for c in doctor.check_hooks(scan) if c.name == "hooks SessionStart"]
    assert [c.status for c in starts] == [PASS]  # a second command is no duplicate of capture-start
    return doctor.check_start_note(scan)


def test_start_note_not_registered_passes(isolated) -> None:
    assert _start_note(isolated) == [
        Check(PASS, "start note", "not registered (optional: new sessions get no note)")
    ]


def test_start_note_registered_once_passes(isolated) -> None:
    exe = _exe(isolated.root)
    assert _start_note(isolated, f"{exe} start-note") == [
        Check(PASS, "start note", f"{exe} start-note (in {isolated.root / 's.json'})")
    ]


@pytest.mark.parametrize("prefix", ["", "~/.local/bin/", "bin/"])
def test_start_note_with_a_relative_path_fails(isolated, prefix: str) -> None:
    (check,) = _start_note(isolated, f"{prefix}session-ledger start-note")
    assert check.status == FAIL
    assert check.message.startswith(f"command path is not absolute: {prefix}session-ledger")


@pytest.mark.parametrize("problem", ["missing", "not-executable"])
def test_start_note_must_be_an_executable_file(isolated, problem: str) -> None:
    bad = isolated.root / "no" / "session-ledger" if problem == "missing" else _exe(isolated.root / "other", mode=0o600)
    (check,) = _start_note(isolated, f"{bad} start-note")
    assert check.status == FAIL and "is not an executable file" in check.message


def test_start_note_under_another_event_fails(isolated) -> None:
    (check,) = _start_note(isolated, f"{_exe(isolated.root)} start-note", event="UserPromptSubmit")
    assert check.status == FAIL
    assert check.message.startswith("start-note is registered under UserPromptSubmit; it belongs under SessionStart")


def test_start_note_under_another_event_fails_even_beside_a_right_one(isolated) -> None:
    exe = _exe(isolated.root)
    right = write_settings(isolated.root / "r.json", hooks={"SessionStart": [_entry(f"{exe} start-note")]})
    wrong = write_settings(isolated.root / "w.json", hooks={"SessionEnd": [_entry(f"{exe} start-note")]})
    assert FAIL in {c.status for c in doctor.check_start_note(_scan(right, wrong))}


def test_start_note_registered_twice_warns(isolated) -> None:
    exe = _exe(isolated.root)
    checks = _start_note(isolated, f"{exe} start-note", f"{exe} --verbose start-note")
    assert _statuses(checks) == [(PASS, "start note"), (WARN, "start note")]
    assert checks[1].message == f"registered 2 times: {isolated.root / 's.json'}, {isolated.root / 's.json'}"


@pytest.mark.parametrize("broken", [0, 1])
def test_start_note_checks_every_registration(isolated, broken: int) -> None:
    exe = _exe(isolated.root)
    commands = [f"{exe} start-note", f"{exe} start-note"]
    commands[broken] = "session-ledger start-note"
    assert FAIL in {c.status for c in _start_note(isolated, *commands)}


@pytest.mark.parametrize(("version", "status"), [((3, 10, 14), FAIL), ((3, 11, 0), PASS), ((3, 13, 1), PASS)])
def test_python_version(version, status: str) -> None:
    check = doctor.check_python(version)
    assert check.status == status and ".".join(map(str, version)) in check.message


@pytest.mark.parametrize(("value", "status"), [("1", WARN), ("0", PASS), (None, PASS)])
def test_t57_env_disable(value, status: str) -> None:
    env = {} if value is None else {"SESSION_LEDGER_DISABLE": value}
    assert doctor.check_env(env).status == status


def test_git_found_or_not(isolated) -> None:
    empty = isolated.root / "empty-bin"
    empty.mkdir()
    assert doctor.check_git({"PATH": str(empty)}) == Check(FAIL, "git", "git not found on PATH")
    assert doctor.check_git({"PATH": os.environ["PATH"]}).status == PASS


# ------------------------------------------------------------------ permissions


def test_permissions_pass_after_normal_use(isolated) -> None:
    _make_db(isolated)
    log.configure(isolated.paths.log, "test")
    log.info("x")
    check = doctor.check_permissions(isolated.paths)
    assert check == Check(PASS, "permissions", "data dir 0700, 2 file(s) 0600")


def test_permissions_missing_data_dir_warns(isolated) -> None:
    check = doctor.check_permissions(isolated.paths)
    assert check.status == WARN and "does not exist yet" in check.message
    assert not isolated.paths.data_dir.exists()


@pytest.mark.parametrize("target", ["dir", "db", "log", "log.1", "wal"])
def test_t56_bad_permissions_fail(isolated, target: str) -> None:
    _make_db(isolated)
    paths = isolated.paths
    for path in (paths.log, Path(f"{paths.log}.1"), Path(f"{paths.db}-wal")):
        path.write_text("x")
        path.chmod(0o600)
    victim = {"dir": paths.data_dir, "db": paths.db, "log": paths.log, "log.1": Path(f"{paths.log}.1"),
              "wal": Path(f"{paths.db}-wal")}[target]
    mode = 0o755 if target == "dir" else 0o644
    victim.chmod(mode)
    check = doctor.check_permissions(paths)
    expected = "0700" if target == "dir" else "0600"
    assert check.status == FAIL and f"{victim} is {mode:04o}, expected {expected}" in check.message


# ------------------------------------------------------------------ database


def _files(path: Path) -> dict[str, int]:
    return {p.name: stat.S_IMODE(p.stat().st_mode) for p in path.iterdir()}


def test_database_ok_reports_latest_start_and_changes_nothing(isolated, conn) -> None:
    assert db.insert_event(conn, make_event("s", "session_start", NOW - HOUR))
    assert db.insert_event(conn, make_event("s", "session_start", NOW - 2 * HOUR))
    before = isolated.paths.db.read_bytes()
    info = doctor.inspect_database(isolated.paths.db)
    assert (info.check.status, info.readable, info.latest_start_ms) == (PASS, True, NOW - HOUR)
    assert info.check.message.startswith("schema 3, wal, ")
    assert isolated.paths.db.read_bytes() == before
    # a read-only open may leave SQLite's own -wal/-shm beside the DB; they keep the DB's mode
    assert set(_files(isolated.paths.data_dir).values()) == {0o600}


@pytest.mark.parametrize(("make_old", "version"), [(make_v1_db, 1), (make_v2_db, 2)])
def test_database_at_an_older_version_passes_and_is_not_migrated(isolated, make_old, version: int) -> None:
    """docs/M2.md §4.7: an older ledger is the normal state between an upgrade and its next write."""
    make_old(isolated.paths.db, [make_event("s", "session_start", NOW - HOUR)])
    before = isolated.paths.db.read_bytes()
    info = doctor.inspect_database(isolated.paths.db)
    assert (info.check.status, info.readable, info.latest_start_ms) == (PASS, True, NOW - HOUR)
    assert info.check.message.startswith(f"schema {version} (migrates to 3 on the next write), wal, ")
    assert isolated.paths.db.read_bytes() == before
    raw = sqlite3.connect(f"file:{isolated.paths.db}?mode=ro", uri=True)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    finally:
        raw.close()


def test_database_missing_warns_and_creates_nothing(isolated) -> None:
    info = doctor.inspect_database(isolated.paths.db)
    assert (info.check.status, info.readable) == (WARN, False)
    assert not isolated.paths.data_dir.exists()


@pytest.mark.parametrize(
    ("kind", "status", "fragment"),
    [
        ("garbage", FAIL, "file is not a database"),
        ("too-new", FAIL, "schema too new: user_version 99 > supported 3 (refused)"),
        ("delete-journal", FAIL, "journal_mode is delete, expected wal"),
        ("uninitialized", WARN, "schema not initialized (user_version 0)"),
    ],
)
def test_t56_database_problems(isolated, kind: str, status: str, fragment: str) -> None:
    path = isolated.paths.db
    path.parent.mkdir(mode=0o700)
    if kind == "garbage":
        path.write_bytes(b"not a database " * 200)
    elif kind == "uninitialized":
        raw = sqlite3.connect(path)
        raw.execute("CREATE TABLE t (a)")
        raw.close()
    else:
        _make_db(isolated)
        raw = sqlite3.connect(path, isolation_level=None)
        raw.execute("PRAGMA user_version = 99" if kind == "too-new" else "PRAGMA journal_mode = DELETE")
        raw.close()
    info = doctor.inspect_database(path)
    assert info.check.status == status and fragment in info.check.message, info.check
    if kind == "delete-journal":
        raw = sqlite3.connect(path)
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "delete"  # left as it was
        raw.close()


def test_database_busy_warns(isolated) -> None:
    _make_db(isolated)
    holder = sqlite3.connect(isolated.paths.db, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        info = doctor.inspect_database(isolated.paths.db, busy_timeout_ms=50)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert info.check == Check(WARN, "database", "database is busy; run doctor again")


# ------------------------------------------------------------------ freshness, errors, spool


@pytest.mark.parametrize(
    ("registered", "info", "status", "fragment"),
    [
        (False, DbInfo(Check(WARN, "database", "x"), False, None), PASS, "not applicable"),
        (True, DbInfo(Check(WARN, "database", "x"), False, None), WARN, "see the database check"),
        (True, DbInfo(Check(PASS, "database", "x"), True, None), WARN, "no session_start recorded yet"),
        (True, DbInfo(Check(PASS, "database", "x"), True, NOW - 8 * DAY), WARN, "latest 8d ago"),
        (True, DbInfo(Check(PASS, "database", "x"), True, NOW - 7 * DAY), PASS, "168h ago"),
        (True, DbInfo(Check(PASS, "database", "x"), True, NOW - HOUR), PASS, "1h ago"),
    ],
)
def test_freshness(registered: bool, info: DbInfo, status: str, fragment: str) -> None:
    check = doctor.check_freshness(registered, info, NOW)
    assert check.status == status and fragment in check.message


def _log_line(level: str, code: str, ms: int) -> bytes:
    return log.format_line(level, code, "message", None, "capture-end", ms * 1_000_000)


def test_errors_counts_recent_error_lines_in_both_log_files(isolated) -> None:
    isolated.paths.data_dir.mkdir()
    older = Path(f"{isolated.paths.log}.1")
    older.write_bytes(_log_line("ERROR", "too_old", NOW - 25 * HOUR) + _log_line("ERROR", "first", NOW - 20 * HOUR))
    isolated.paths.log.write_bytes(
        _log_line("WARN", "only_a_warning", NOW - HOUR)
        + b"garbage line\n"
        + _log_line("ERROR", "second", NOW - 3 * HOUR)
        + _log_line("ERROR", "third", NOW - 2 * HOUR)
        + _log_line("ERROR", "fourth", NOW - HOUR)
    )
    check = doctor.check_errors(isolated.paths.log, NOW)
    assert check == Check(WARN, "errors", "4 ERROR line(s) in the last 24 h; latest codes: second, third, fourth")


def test_errors_pass_without_recent_errors(isolated) -> None:
    assert doctor.check_errors(isolated.paths.log, NOW) == Check(PASS, "errors", "no log yet")
    isolated.paths.data_dir.mkdir()
    isolated.paths.log.write_bytes(_log_line("ERROR", "old", NOW - 30 * HOUR) + _log_line("INFO", "x", NOW))
    assert doctor.check_errors(isolated.paths.log, NOW) == Check(PASS, "errors", "no ERROR lines in the last 24 h")


def test_t57_stale_spool_and_failed_files_warn(isolated) -> None:
    assert doctor.check_spool(isolated.paths.spool_dir) == Check(PASS, "spool", "empty")
    spool.write_spool(isolated.paths.spool_dir, make_event("s", "session_end", NOW))
    check = doctor.check_spool(isolated.paths.spool_dir)
    assert check.status == WARN and "1 pending spool file(s); run `session-ledger doctor --fix-spool`" in check.message
    failed = isolated.paths.spool_dir / "failed"
    failed.mkdir()
    (failed / "1-abc.json").write_text("{}")
    check = doctor.check_spool(isolated.paths.spool_dir)
    assert "1 file(s) in" in check.message and "failed need a look" in check.message


def test_fix_spool_ingests_then_spool_passes(isolated) -> None:
    assert doctor.fix_spool(isolated.paths) == Check(PASS, "fix-spool", "nothing to ingest")
    assert not isolated.paths.data_dir.exists()  # nothing pending: nothing opened
    spool.write_spool(isolated.paths.spool_dir, make_event("s", "session_end", NOW))
    assert doctor.fix_spool(isolated.paths) == Check(PASS, "fix-spool", "ingested 1, duplicates 0, failed 0")
    assert doctor.check_spool(isolated.paths.spool_dir).status == PASS


# ------------------------------------------------------------------ run_checks and output


def _run(isolated, **kw) -> list[Check]:
    args = {"cwd": isolated.root / "proj", "env": {"PATH": os.environ["PATH"]}, "argv0": "/x/session-ledger",
            "version_info": (3, 11, 9), "now": NOW, **kw}
    return doctor.run_checks(isolated.paths, **args)


def test_run_checks_order_and_a_crashing_check(isolated, monkeypatch) -> None:
    names = [c.name for c in _run(isolated)]
    assert names == ["python", "executable", "permissions", "database", "hooks SessionStart", "hooks SessionEnd",
                     "start note", "freshness", "errors", "spool", "env", "git", "skill", "checks file", "pending wraps",
                     "archive", "backup"]

    def boom(env):
        raise RuntimeError("boom\nsecond line")

    monkeypatch.setattr(doctor, "check_git", boom)
    assert next(c for c in _run(isolated) if c.name == "git") == Check(FAIL, "git", "check crashed (RuntimeError: boom)")


def test_run_checks_fix_runs_first(isolated) -> None:
    spool.write_spool(isolated.paths.spool_dir, make_event("s", "session_end", NOW))
    checks = _run(isolated, fix=True)
    assert checks[0] == Check(PASS, "fix-spool", "ingested 1, duplicates 0, failed 0")
    assert next(c for c in checks if c.name == "spool").status == PASS


def test_format_checks() -> None:
    text = doctor.format_checks(
        [Check(PASS, "python", "Python 3.11.9"), Check(WARN, "spool", "1 pending"), Check(FAIL, "git", "missing")],
        details=["paths: x"],
    )
    assert text == (
        "PASS  python             Python 3.11.9\n"
        "WARN  spool              1 pending\n"
        "FAIL  git                missing\n"
        "paths: x\n"
        "doctor: 1 pass, 1 warn, 1 fail\n"
    )


# ------------------------------------------------------------------ M2: skill, checks file, pending wraps (§4.7)

SKILL = b"---\nname: wrap\n---\nthe packaged text\n"


def _places(isolated) -> tuple[Path, Path]:
    return (isolated.paths.skills_dir / "wrap" / "SKILL.md",
            isolated.root / "proj" / ".claude" / "skills" / "wrap" / "SKILL.md")


def _put(path: Path, data: bytes = SKILL) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_skill_places_are_the_user_folder_then_the_project_folder(isolated) -> None:
    user, project = _places(isolated)
    assert doctor.skill_places(isolated.paths.skills_dir, isolated.root / "proj") == [user, project]
    assert doctor.skill_places(isolated.paths.skills_dir, None) == [user]
    assert isolated.paths.skills_dir == isolated.root / "claude" / "skills"  # ${CLAUDE_CONFIG_DIR}/skills


def test_skill_not_installed_warns_with_the_install_command(isolated) -> None:
    user, project = _places(isolated)
    check = doctor.check_skill(SKILL, [user, project])
    assert check == Check(WARN, "skill", f"not installed; install it with: mkdir -p {user.parent} && "
                                         f"session-ledger skill-text > {user}")


@pytest.mark.parametrize("where", ["user", "project", "both"])
def test_skill_identical_copies_pass(isolated, where: str) -> None:
    user, project = _places(isolated)
    found = [p for p, w in ((user, "user"), (project, "project")) if where in (w, "both")]
    for path in found:
        _put(path)
    check = doctor.check_skill(SKILL, [user, project])
    assert check == Check(PASS, "skill", "installed and current: " + ", ".join(str(p) for p in found))


@pytest.mark.parametrize("stale", ["user", "project"])
def test_skill_a_copy_that_differs_warns_and_names_it(isolated, stale: str) -> None:
    user, project = _places(isolated)
    _put(user, SKILL if stale == "project" else SKILL + b"old\n")
    _put(project, SKILL if stale == "user" else b"older")
    bad = user if stale == "user" else project
    check = doctor.check_skill(SKILL, [user, project])
    assert check == Check(WARN, "skill", f"{bad} differs from this version's skill; update it with: "
                                         f"session-ledger skill-text > {bad}")


@pytest.mark.parametrize("kind", ["dir", "fifo", "huge"])
def test_skill_odd_files_warn_without_hanging(isolated, kind: str) -> None:
    user, _ = _places(isolated)
    user.parent.mkdir(parents=True)
    if kind == "dir":
        user.mkdir()
    elif kind == "fifo":
        os.mkfifo(user)
    else:
        user.write_bytes(SKILL + b"x" * (2 << 20))
    check = doctor.check_skill(SKILL, [user])
    assert check.status == WARN
    assert check.message.startswith(f"{user} differs") if kind == "huge" else \
        check.message.startswith(f"cannot read {user} (not a regular file)")


def test_skill_missing_from_the_package_fails(isolated) -> None:
    user, _ = _places(isolated)
    _put(user)
    assert doctor.check_skill(None, [user]) == Check(
        FAIL, "skill", "the packaged SKILL.md can't be read; reinstall session-ledger")


def test_run_checks_compares_with_the_packaged_skill(isolated) -> None:
    user, _ = _places(isolated)
    _put(user, wrap.skill_bytes())
    assert next(c for c in _run(isolated) if c.name == "skill").status == PASS


TOML = """
[[repo]]
root = "/Users/you/a"

[[repo.check]]
name = "unit tests"
argv = ["python3", "-m", "pytest"]

[[repo]]
root = "/Users/you/b"

[[repo.check]]
name = "unit tests"
argv = ["python3", "-m", "pytest"]

[[repo.check]]
name = "lint"
argv = ["ruff", "check"]
"""


def _toml(isolated, text: str, mode: int = 0o600) -> Path:
    path = isolated.paths.checks_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def test_checks_file_absent_passes(isolated) -> None:
    assert doctor.check_checks_file(isolated.paths.checks_file) == Check(
        PASS, "checks file", "none (optional: without it /wrap runs no check commands)")


def test_checks_file_valid_passes_even_when_just_written(isolated) -> None:
    path = _toml(isolated, TOML)
    assert doctor.check_checks_file(path) == Check(PASS, "checks file", f"valid: 2 repositories, 3 checks ({path})")
    path = _toml(isolated, TOML.split("[[repo]]")[0] + "[[repo]]" + TOML.split("[[repo]]")[1])
    assert doctor.check_checks_file(path).message == f"valid: 1 repository, 1 check ({path})"


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("[[repo]\n", "not valid TOML: "),
        ('[[repo]]\nroot = "relative"\n', "root"),
        ('extra = 1\n', "unknown key"),
    ],
)
def test_checks_file_invalid_fails_with_the_problem(isolated, text: str, fragment: str) -> None:
    path = _toml(isolated, text)
    check = doctor.check_checks_file(path)
    assert check.status == FAIL and check.message.startswith("invalid: ") and fragment in check.message
    assert check.message.endswith(f"; /wrap runs none of its checks ({path})")


def test_checks_file_symlink_fails(isolated) -> None:
    real = _toml(isolated, TOML)
    target = real.with_name("real.toml")
    real.rename(target)
    real.symlink_to(target)
    assert doctor.check_checks_file(real).status == FAIL


@pytest.mark.parametrize("unsafe", ["mode", "owner"])
def test_checks_file_unsafe_permissions_warn(isolated, unsafe: str) -> None:
    path = _toml(isolated, TOML, mode=0o664 if unsafe == "mode" else 0o600)
    owner = os.getuid() + 1 if unsafe == "owner" else None
    check = doctor.check_checks_file(path, owner_uid=owner)
    problem = checks.UNSAFE_MODE if unsafe == "mode" else checks.NOT_OWNED
    assert check == Check(WARN, "checks file", f"{problem}: /wrap runs none of its checks until only you own and "
                                                f"can write it (chmod 600 {path})")


def _pending_file(isolated, age_ms: int, name: str | None = None) -> Path:
    path = isolated.paths.pending_dir / (name or f"{wrap.new_wrap_id()}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    os.utime(path, ns=((NOW - age_ms) * 1_000_000,) * 2)
    return path


def test_pending_none(isolated) -> None:
    assert doctor.check_pending(isolated.paths.pending_dir, NOW) == Check(PASS, "pending wraps", "none")
    assert not isolated.paths.pending_dir.exists()


def test_pending_fresh_files_pass_with_their_count(isolated) -> None:
    _pending_file(isolated, HOUR)
    _pending_file(isolated, DAY)
    _pending_file(isolated, 3 * DAY, name="notes.json")  # not ours
    check = doctor.check_pending(isolated.paths.pending_dir, NOW)
    assert check == Check(PASS, "pending wraps", "2 pending, none older than 24 hours")


def test_pending_older_than_a_day_warns_and_stays(isolated) -> None:
    old = _pending_file(isolated, DAY + 1)
    _pending_file(isolated, HOUR)
    link = isolated.paths.pending_dir / f"{wrap.new_wrap_id()}.json"
    link.symlink_to(old)
    check = doctor.check_pending(isolated.paths.pending_dir, NOW)
    assert check == Check(WARN, "pending wraps", f"1 of 2 pending file(s) older than 24 hours in "
                                                 f"{isolated.paths.pending_dir}: a /wrap verified but never saved; "
                                                 "the next wrap verify removes them")
    assert old.exists() and link.is_symlink()


def test_pending_unlistable_warns(isolated) -> None:
    isolated.paths.pending_dir.parent.mkdir(parents=True)
    isolated.paths.pending_dir.write_text("not a folder")
    check = doctor.check_pending(isolated.paths.pending_dir, NOW)
    assert check.status == WARN and check.message.startswith(f"cannot list {isolated.paths.pending_dir} (")

"""CP-E: `session-ledger doctor` end to end (docs/M1.md §4.5; T55–T58; docs/M2.md §4.7).

`installed` sets up what CP-F's trial will have: an absolute `session-ledger`
entry point (a guarded wrapper script in tmp), registered in the project's
`.claude/settings.local.json`, one real `capture-start` run through it, and
the /wrap skill in the project's `.claude/skills/wrap/` (M2-CP-F, D-E1).
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers import make_event
from hookrun import fixture_payload, read_rows, run_cli
from settings import ledger_wrapper, run_wrapper, write_settings

from session_ledger import spool, wrap
from session_ledger.deadline import now_ms

START_FIXTURE = "s11b-start-startup.json"
_LINE = re.compile(r"^(PASS|WARN|FAIL)  (.{19})(.*)$")


@dataclass(frozen=True)
class Installed:
    wrapper: Path
    project: Path
    local: Path


@dataclass(frozen=True)
class Result:
    code: int
    checks: list[tuple[str, str, str]]
    lines: list[str]
    stderr: str

    def status(self, name: str) -> list[str]:
        return [s for s, n, _ in self.checks if n == name]

    def message(self, name: str, status: str) -> str:
        return next(m for s, n, m in self.checks if n == name and s == status)


def _parse(code: int, stdout: str, stderr: str) -> Result:
    lines = stdout.splitlines()
    checks = []
    for line in lines:
        match = _LINE.match(line)
        if match:
            checks.append((match.group(1), match.group(2).strip(), match.group(3)))
    return Result(code, checks, lines, stderr)


def _register(installed: Installed, **settings) -> None:
    wrapper = installed.wrapper
    args = {"start": f"{wrapper} capture-start", "end": f"{wrapper} capture-end", **settings}
    write_settings(installed.local, **args)


@pytest.fixture
def installed(isolated) -> Installed:
    wrapper = ledger_wrapper(isolated.root)
    project = isolated.root / "proj"
    project.mkdir()
    found = Installed(wrapper, project, project / ".claude" / "settings.local.json")
    _register(found)
    skill = project / ".claude" / "skills" / "wrap" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(wrap.skill_bytes())
    payload = fixture_payload(START_FIXTURE, isolated.home, cwd=str(project))
    run = run_wrapper(wrapper, ["capture-start"], stdin=payload, cwd=project)
    assert (run.returncode, run.stdout, run.stderr) == (0, b"", b"")
    assert [e["event_type"] for e in read_rows(isolated.paths.db)] == ["session_start"]
    return found


def _doctor(installed: Installed, *args: str, env: dict[str, str] | None = None) -> Result:
    run = run_wrapper(installed.wrapper, ["doctor", *args], cwd=installed.project, env=env)
    return _parse(run.returncode, run.stdout.decode(), run.stderr.decode())


# ------------------------------------------------------------------ T55


def test_t55_all_pass_on_a_correct_setup(installed) -> None:
    result = _doctor(installed)
    assert result.stderr == ""
    assert [n for _, n, _ in result.checks] == [
        "python", "executable", "permissions", "database", "hooks SessionStart", "hooks SessionEnd",
        "start note", "freshness", "errors", "spool", "env", "git", "skill", "checks file", "pending wraps", "archive",
        "backup",
    ]
    assert {s for s, _, _ in result.checks} == {"PASS"}, result.lines
    assert result.lines[-1] == "doctor: 17 pass, 0 warn, 0 fail"
    skill = installed.project / ".claude" / "skills" / "wrap" / "SKILL.md"
    assert result.message("skill", "PASS") == f"installed and current: {skill}"
    assert result.code == 0
    assert result.message("hooks SessionStart", "PASS") == (
        f"{installed.wrapper} capture-start (in {installed.local})"
    )


def test_the_start_note_registered_beside_capture_start(installed) -> None:
    """docs/M3.md §6: a second SessionStart entry with a matcher; `capture-start`'s entry stays as it is."""
    command = f"{installed.wrapper} start-note"
    note = {"matcher": "startup|clear|compact", "hooks": [{"type": "command", "command": command, "timeout": 5}]}
    capture = {"hooks": [{"type": "command", "command": f"{installed.wrapper} capture-start", "timeout": 5}]}
    write_settings(installed.local, end=f"{installed.wrapper} capture-end", hooks={"SessionStart": [capture, note]})
    result = _doctor(installed)
    assert {s for s, _, _ in result.checks} == {"PASS"}, result.lines
    assert result.message("start note", "PASS") == f"{command} (in {installed.local})"
    assert result.code == 0


def test_a_broken_start_note_fails_doctor(installed) -> None:
    wrapper = installed.wrapper
    entries = [{"hooks": [{"type": "command", "command": c}]}
               for c in (f"{wrapper} capture-start", "session-ledger start-note")]
    write_settings(installed.local, end=f"{wrapper} capture-end", hooks={"SessionStart": entries})
    result = _doctor(installed)
    assert "command path is not absolute" in result.message("start note", "FAIL")
    assert result.code == 1


def test_verbose_lists_the_settings_files_read(installed, isolated) -> None:
    result = _doctor(installed, "--verbose")
    (shown,) = [line for line in result.lines if line.startswith("settings read: ")]
    user = isolated.root / "claude" / "settings.json"
    assert shown == (
        f"settings read: {user} (missing), {installed.project}/.claude/settings.json (missing), {installed.local}"
    )
    (skills,) = [line for line in result.lines if line.startswith("skill files read: ")]
    assert skills == (f"skill files read: {isolated.root}/claude/skills/wrap/SKILL.md (missing), "
                      f"{installed.project}/.claude/skills/wrap/SKILL.md")
    (archive,) = [line for line in result.lines if line.startswith("archive: ")]
    assert archive == (f"archive: {isolated.root}/archive, job "
                       "~/Library/LaunchAgents/com.session-ledger.archive.plist (missing)")
    (backup,) = [line for line in result.lines if line.startswith("backup: ")]
    assert backup == (f"backup: {isolated.root}/backup, key {isolated.root}/data/backup.pub (missing), "
                      "job ~/Library/LaunchAgents/com.session-ledger.backup.plist (missing)")
    assert result.code == 0


# ------------------------------------------------------------------ T56: FAILs


def test_t56_hooks_missing(installed) -> None:
    write_settings(installed.local)
    result = _doctor(installed)
    assert (result.status("hooks SessionStart"), result.status("hooks SessionEnd")) == (["FAIL"], ["FAIL"])
    assert result.status("freshness") == ["PASS"]  # not applicable without hooks
    assert result.code == 1


def test_t56_relative_command_path(installed) -> None:
    _register(installed, start="session-ledger capture-start")
    result = _doctor(installed)
    assert result.message("hooks SessionStart", "FAIL") == (
        f"command path is not absolute: session-ledger (in {installed.local})"
    )
    assert result.code == 1


def test_t56_bad_permissions(installed, isolated) -> None:
    isolated.paths.db.chmod(0o644)
    result = _doctor(installed)
    assert result.message("permissions", "FAIL") == f"{isolated.paths.db} is 0644, expected 0600"
    assert result.code == 1


def test_t56_future_user_version(installed, isolated) -> None:
    raw = sqlite3.connect(isolated.paths.db)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    result = _doctor(installed)
    assert result.message("database", "FAIL") == "schema too new: user_version 99 > supported 3 (refused)"
    assert result.status("freshness") == ["WARN"]
    assert result.code == 1
    raw = sqlite3.connect(isolated.paths.db)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 99  # refused, not touched
    raw.close()


# ------------------------------------------------------------------ T57: WARNs


def test_t57_session_end_timeout(installed) -> None:
    _register(installed, end_timeout=10)
    result = _doctor(installed)
    assert result.status("hooks SessionEnd") == ["PASS", "WARN"]
    assert result.code == 0


def test_t57_duplicate_registration(installed, isolated) -> None:
    user = isolated.root / "claude" / "settings.json"
    write_settings(user, start=f"{installed.wrapper} capture-start", end=f"{installed.wrapper} capture-end")
    result = _doctor(installed)
    for event in ("SessionStart", "SessionEnd"):
        assert result.message(f"hooks {event}", "WARN") == f"registered 2 times: {user}, {installed.local}"
    assert result.code == 0


def test_t57_stale_spool_then_fix_spool(installed, isolated) -> None:
    spool.write_spool(isolated.paths.spool_dir, make_event("spooled", "session_end", now_ms(), end_reason="other"))
    result = _doctor(installed)
    assert result.status("spool") == ["WARN"] and result.code == 0
    fixed = _doctor(installed, "--fix-spool")
    assert fixed.checks[0] == ("PASS", "fix-spool", "ingested 1, duplicates 0, failed 0")
    assert fixed.status("spool") == ["PASS"] and fixed.code == 0
    assert "spooled" in {e["session_id"] for e in read_rows(isolated.paths.db)}


def test_t57_disable_set(installed) -> None:
    result = _doctor(installed, env={"SESSION_LEDGER_DISABLE": "1"})
    assert result.status("env") == ["WARN"] and result.code == 0


# ------------------------------------------------------------------ T58 and side effects


@pytest.mark.parametrize(
    ("setup", "code"),
    [("none", 0), ("warn-only", 0), ("fail-only", 1), ("fail-and-warn", 1)],
)
def test_t58_exit_code(installed, isolated, setup: str, code: int) -> None:
    env = {"SESSION_LEDGER_DISABLE": "1"} if "warn" in setup else None
    if "fail" in setup:
        isolated.paths.log.chmod(0o644)
    result = _doctor(installed, env=env)
    assert result.code == code
    assert ("FAIL" in {s for s, _, _ in result.checks}) is (code == 1)


def test_doctor_on_a_fresh_machine_creates_nothing(isolated) -> None:
    proc = run_cli(["doctor"], cwd=isolated.root)
    result = _parse(proc.returncode, proc.stdout, proc.stderr)
    assert result.code == 1 and proc.stderr == ""
    assert (result.status("permissions"), result.status("database")) == (["WARN"], ["WARN"])
    assert (result.status("skill"), result.status("checks file"), result.status("pending wraps")) == (
        ["WARN"], ["PASS"], ["PASS"])
    assert not isolated.paths.data_dir.exists()
    assert sorted(p.name for p in isolated.root.iterdir()) == ["home"]


def test_doctor_log_line_has_counts_only(installed, isolated) -> None:
    _doctor(installed)
    lines = [line for line in isolated.paths.log.read_text().splitlines() if " doctor " in line]
    assert lines and lines[-1].endswith(" INFO doctor - doctor pass=17 warn=0 fail=0")


# ------------------------------------------------------------------ M2 checks (docs/M2.md §4.7)


def test_no_skill_warns_with_the_install_command(installed, isolated) -> None:
    (installed.project / ".claude" / "skills" / "wrap" / "SKILL.md").unlink()
    result = _doctor(installed)
    user = isolated.root / "claude" / "skills" / "wrap"
    assert result.message("skill", "WARN") == (
        f"not installed; install it with: mkdir -p {user} && session-ledger skill-text > {user}/SKILL.md")
    assert result.code == 0
    assert not user.exists()


def test_the_install_command_installs_a_skill_doctor_accepts(installed, isolated) -> None:
    (installed.project / ".claude" / "skills" / "wrap" / "SKILL.md").unlink()
    user = isolated.root / "claude" / "skills" / "wrap" / "SKILL.md"
    user.parent.mkdir(parents=True)
    user.write_bytes(run_wrapper(installed.wrapper, ["skill-text"], cwd=installed.project).stdout)
    assert _doctor(installed).status("skill") == ["PASS"]


def test_an_invalid_checks_file_fails(installed, isolated) -> None:
    isolated.paths.checks_file.write_text("[[repo]\n")
    isolated.paths.checks_file.chmod(0o600)
    result = _doctor(installed)
    assert result.status("checks file") == ["FAIL"] and result.code == 1


def test_a_stale_pending_wrap_warns(installed, isolated) -> None:
    isolated.paths.pending_dir.mkdir(mode=0o700)
    stale = isolated.paths.pending_dir / f"{wrap.new_wrap_id()}.json"
    stale.write_text("{}")
    old = (now_ms() - 25 * 3_600_000) * 1_000_000
    os.utime(stale, ns=(old, old))
    result = _doctor(installed)
    assert result.status("pending wraps") == ["WARN"] and result.code == 0
    assert stale.exists()

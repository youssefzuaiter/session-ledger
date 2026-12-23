"""M4-CP-A: `session-ledger archive` as a subprocess (docs/M4.md §2, §4.1)."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import stat
from pathlib import Path

import pytest
from conversations import (
    FIRST_MS, MARKER, SID, SID2, archive_cli, archive_once, conversation, copies, counts, fingerprint, grow,
)
from hookrun import LOG_LINE_RE, log_lines, run_cli

from session_ledger import archive

SID3 = "3c3c3c3c-1111-4222-8333-444444444444"


@pytest.fixture
def projects(isolated) -> Path:
    isolated.paths.projects_dir.mkdir()
    return isolated.paths.projects_dir


@pytest.fixture
def folder(isolated) -> Path:
    return isolated.paths.archive_dir


def test_the_result_line(isolated, projects, folder) -> None:
    proc = archive_cli()
    assert (proc.returncode, proc.stdout, proc.stderr) == (
        0, "archive: 0 conversations: 0 new, 0 updated, 0 unchanged, 0 failed\n", "")
    path = conversation(projects)
    conversation(projects, SID2)
    assert archive_cli().stdout == "archive: 2 conversations: 2 new, 0 updated, 0 unchanged, 0 failed\n"
    grow(path)
    (projects / "-Users-USER-proj" / f"{SID2}.jsonl").unlink()
    (projects / "-Users-USER-proj" / f"{SID3}.jsonl").write_bytes(b"")
    proc = archive_cli()
    assert (proc.returncode, proc.stderr) == (0, "")
    assert proc.stdout == ("archive: 1 conversation: 0 new, 1 updated, 0 unchanged, 0 failed "
                           "(1 empty skipped, 1 only in the archive)\n")


def test_the_longest_untouched_conversation_comes_first(isolated, projects) -> None:
    order = [SID2, SID, SID3]
    for i, sid in enumerate(order):
        conversation(projects, sid, mtime_ms=FIRST_MS + i * 1000)
    proc = archive_cli(["--dry-run"])
    assert re.findall(r"(\w{8}) \(", proc.stdout) == [sid[:8] for sid in order]


@pytest.mark.parametrize("args", [["--nope"], ["extra"], ["--rebuild=x"], ["--archive-dir"]])
def test_wrong_usage_exits_2(isolated, projects, folder, args: list[str]) -> None:
    proc = run_cli(["archive", *args])
    assert (proc.returncode, proc.stdout) == (2, "")
    assert "usage:" in proc.stderr and not folder.exists()


def test_other_commands_keep_exit_1_for_wrong_usage(isolated) -> None:
    assert run_cli(["reconcile", "--nope"]).returncode == 1


def test_the_flag_beats_the_environment(isolated, projects, folder) -> None:
    conversation(projects)
    assert archive_cli(["--archive-dir", str(isolated.root / "other")]).returncode == 0
    assert len(copies(isolated.root / "other")) == 1 and not folder.exists()


def test_folders_created_on_the_way_are_private_too(isolated, projects) -> None:
    os.umask(0o022)
    conversation(projects)
    assert archive_cli(["--archive-dir", str(isolated.root / "a" / "b" / "archive")]).returncode == 0
    for path in (isolated.root / "a", *(isolated.root / "a").rglob("*")):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path.name


# ------------------------------------------------------------------ dry run


def test_a_dry_run_writes_nothing(isolated, projects, folder) -> None:
    conversation(projects)
    before = fingerprint(isolated.root)
    proc = archive_cli(["--dry-run"])
    assert (proc.returncode, proc.stderr) == (0, "")
    lines = proc.stdout.splitlines()
    assert re.fullmatch(r"would copy: proj/2026-12-1\d \d{4} d6d2f2e1 \(new, [\d.]+ [kM]B\)", lines[0])
    assert lines[1:] == ["archive (dry run, nothing written): 1 conversation: 1 new, 0 updated, 0 unchanged, 0 failed"]
    assert fingerprint(isolated.root) == before


def test_a_dry_run_on_an_existing_archive(isolated, projects, folder) -> None:
    path = conversation(projects)
    conversation(projects, SID2)
    archive_once(isolated)
    (folder / archive.STATE_NAME).unlink()
    (folder / "proj" / ".session-ledger-tmp-0123456789abcdef").write_text("x")
    grow(path)
    before = fingerprint(folder)
    proc = archive_cli(["--dry-run"])
    assert "0 new, 1 updated, 1 unchanged, 0 failed" in proc.stdout and "d6d2f2e1 (changed, " in proc.stdout
    assert fingerprint(folder) == before


# ------------------------------------------------------------------ failures


def test_one_failure_doesn_t_stop_the_rest(isolated, projects, folder) -> None:
    for sid in (SID, SID2, SID3):
        conversation(projects, sid)
    bad = projects / "-Users-USER-proj" / f"{SID2}.jsonl"
    bad.chmod(0)
    try:
        proc = run_cli(["archive"])
    finally:
        bad.chmod(0o600)
    assert proc.returncode == 1
    assert "2 new, 0 updated, 0 unchanged, 1 failed" in proc.stdout
    assert proc.stderr == "session-ledger archive: 0a1b2c3d not copied: a file can't be read or written\n"
    assert counts(archive_once(isolated)) == (1, 0, 2, 0)


def test_an_unexpected_error_in_one_conversation(isolated, projects, monkeypatch) -> None:
    conversation(projects, SID)
    conversation(projects, SID2)
    real = archive.write_copy

    def sometimes(original, *args, **kw):
        if original.sid == SID:
            raise RuntimeError(MARKER)
        return real(original, *args, **kw)

    monkeypatch.setattr(archive, "write_copy", sometimes)
    report = archive_once(isolated)
    assert (counts(report), report.failed) == ((1, 0, 0, 1), [(SID[:8], "error")])


def test_a_project_folder_that_can_t_be_listed(isolated, projects) -> None:
    conversation(projects)
    closed = projects / "-closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        proc = run_cli(["archive"])
    finally:
        closed.chmod(0o700)
    assert proc.returncode == 1 and "1 new, 0 updated, 0 unchanged, 1 failed" in proc.stdout
    assert "a project folder can't be read" in proc.stderr


def test_too_little_space_stops_before_the_copy(isolated, projects, folder, monkeypatch) -> None:
    for i, sid in enumerate((SID, SID2, SID3)):
        conversation(projects, sid, mtime_ms=FIRST_MS + i)
    size = (projects / "-Users-USER-proj" / f"{SID}.jsonl").stat().st_size
    free = iter([archive.ARCHIVE_RESERVE_BYTES + size, archive.ARCHIVE_RESERVE_BYTES + size - 1])
    monkeypatch.setattr(archive, "free_bytes", lambda _folder: next(free))
    report = archive_once(isolated)
    assert (counts(report), report.stopped, report.not_reached) == ((1, 0, 0, 0), "no_space", 2)
    assert len(copies(folder)) == 1


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
def test_a_disk_that_fills_up_stops_the_run(isolated, projects, folder, monkeypatch, code: int) -> None:
    conversation(projects, SID)
    conversation(projects, SID2)

    def full(*_args, **_kw):
        raise OSError(code, "full")

    monkeypatch.setattr(archive, "write_copy", full)
    report = archive_once(isolated)
    assert (counts(report), report.stopped, report.not_reached) == ((0, 0, 0, 0), "no_space", 2)
    assert copies(folder) == {}


def test_a_full_disk_is_reported_even_if_the_state_can_t_be_saved(isolated, projects, monkeypatch) -> None:
    conversation(projects, SID)
    archive_once(isolated)
    conversation(projects, SID2)

    def full(*_args, **_kw):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(archive, "save_state", full)
    report = archive_once(isolated)
    assert (counts(report), report.stopped, report.not_reached) == ((0, 0, 1, 0), "no_space", 1)


def test_a_stopped_run_says_so_and_exits_1(isolated, projects, capsys) -> None:
    report = archive.Report(new=1, stopped="no_space", not_reached=2)
    assert archive.print_report(report) == 1
    out, err = capsys.readouterr()
    assert out == "archive: 1 conversation: 1 new, 0 updated, 0 unchanged, 0 failed (2 not reached)\n"
    assert err == "session-ledger archive: stopped: less than 1 GB would stay free on the disk\n"


def test_a_missing_projects_folder_exits_1(isolated, folder) -> None:
    proc = archive_cli()
    assert (proc.returncode, proc.stdout, proc.stderr.count("\n")) == (1, "", 1)
    assert not folder.exists()


# ------------------------------------------------------------------ one at a time


def test_a_second_run_says_so_and_exits_0(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    conversation(projects, SID2)
    before = copies(folder)
    fd = os.open(folder / archive.LOCK_NAME, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        proc = archive_cli()
    finally:
        os.close(fd)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "archive: another run is in progress\n", "")
    assert copies(folder) == before
    assert "1 new" in archive_cli().stdout


# ------------------------------------------------------------------ privacy (§2, §7)


def test_the_log_has_no_content_titles_paths_or_messages(isolated, projects, folder) -> None:
    isolated.paths.data_dir.mkdir(mode=0o700)
    private = f"/Users/USER/{MARKER}-folder"
    path = conversation(projects, text=MARKER, cwd=private, project=f"-{MARKER}", beside={f"{MARKER}.txt": b"x"})
    with path.open("a") as f:
        f.write(f'{{"type": "custom-title", "customTitle": "{MARKER}"}}\n')
    conversation(projects, f"{MARKER} odd file name", project=f"-{MARKER}", cwd=private)
    bad = conversation(projects, SID2, project=f"-{MARKER}")
    bad.chmod(0)
    inject = f"import session_ledger.archive as a\ndef boom(*x, **k): raise RuntimeError({MARKER!r})\n"
    try:
        assert run_cli(["archive"]).returncode == 1
        from helpers import run_python

        code = inject + "a.write_copy = boom\nimport sys; sys.argv = ['x', 'archive']\n"
        code += "import runpy; runpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
        grow(path)
        assert run_python(code).returncode == 1
        crash = inject + "a.run = boom\nimport sys; sys.argv = ['x', 'archive']\n"
        crash += "import runpy; runpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
        proc = run_python(crash)
        assert proc.returncode == 1 and MARKER not in proc.stderr + proc.stdout
    finally:
        bad.chmod(0o600)
    assert run_cli(["archive", "--archive-dir", str(isolated.root / MARKER / "x.txt")]).returncode == 0
    assert run_cli(["archive", "--archive-dir", str(isolated.home / ".claude" / MARKER)]).returncode == 1
    lines = log_lines(isolated.paths.log)
    text = "\n".join(lines)
    assert MARKER not in text and str(isolated.root) not in text
    assert all(re.match(LOG_LINE_RE, line) for line in lines)
    assert "archive_done new=2 updated=0 unchanged=0 failed=1" in text
    assert " d6d2f2e1 archive_copied bytes=" in text
    assert "conversation_failed code=io_error type=PermissionError at archive.py:" in text
    assert "ERROR archive - archive_crash RuntimeError" in text
    assert "ERROR archive - archive_refused code=inside_claude" in text


def test_the_command_is_listed_in_help(isolated) -> None:
    proc = run_cli(["--help"])
    assert proc.returncode == 0 and re.search(r"^\s+archive\s", proc.stdout, re.M)
    proc = run_cli(["archive", "--help"])
    assert proc.returncode == 0 and "--dry-run" in proc.stdout and "--rebuild" in proc.stdout

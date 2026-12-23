"""Readable files in the archive: made from the exact copies, after each of them (docs/M4.md §3.3, §4.1)."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import zipfile
from pathlib import Path

import pytest
from conversations import (
    CWD, FIRST_MS, MARKER, SID, SID2, archive_cli, archive_once, conversation, copies, counts, fingerprint, grow, message,
)
from gitrepo import commit_all, git_out, make_repo
from helpers import make_event
from transcripts import write_transcript

from session_ledger import archive, db, readable
from session_ledger.config import resolve_paths

NAME = "proj/2026-12-14 1638 d6d2f2e1"


@pytest.fixture
def projects(isolated) -> Path:
    isolated.paths.projects_dir.mkdir(parents=True)
    return isolated.paths.projects_dir


@pytest.fixture
def folder(isolated) -> Path:
    return isolated.paths.archive_dir


@pytest.fixture(autouse=True)
def utc():
    import time

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


def text_of(folder: Path, name: str = NAME) -> str:
    return (folder / f"{name}.md").read_text()


def state_of(folder: Path) -> dict:
    return json.loads((folder / archive.STATE_NAME).read_text())


def rebuild(isolated, **kw) -> archive.Report:
    projects = isolated.paths.projects_dir
    before = fingerprint(projects) if projects.is_dir() else {}
    report = archive.rebuild(resolve_paths(), isolated.home, **kw)
    assert (fingerprint(projects) if projects.is_dir() else {}) == before
    return report


# ------------------------------------------------------------------ made with each exact copy


def test_a_readable_file_beside_each_copy(isolated, projects, folder) -> None:
    conversation(projects, text="my question")
    report = archive_once(isolated)
    assert (counts(report), report.renewed, report.readable_failed) == ((1, 0, 0, 0), 0, [])
    text = text_of(folder)
    assert text.startswith("# my question 0\n\n- **Folder:** /Users/USER/proj\n- **When:** 14 Dec 2026, 16:38\n")
    assert f"- **Session:** {SID}\n" in text and "- **Exact copy:** 2026-12-14 1638 d6d2f2e1.zip\n" in text
    assert "- **Git:** not available\n" in text  # this test has no ledger
    assert text.endswith("## You, 16:38\nmy question 0\n\n## Claude, 16:38\nmy question 1\n\n## You, 16:38\nmy question 2\n")
    assert stat.S_IMODE((folder / f"{NAME}.md").stat().st_mode) == 0o600


def test_the_folder_is_shown_from_the_home_folder(isolated, projects, folder) -> None:
    conversation(projects, cwd=f"{isolated.home}/code/proj")
    conversation(projects, SID2, cwd=None)
    archive_once(isolated)
    assert "- **Folder:** ~/code/proj\n" in text_of(folder)
    assert "- **Folder:** not known\n" in text_of(folder, "Unknown folder/2026-12-14 1638 0a1b2c3d")


def test_it_follows_the_conversation(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    grow(path, "a later message")
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert text_of(folder).endswith("## You, 17:38\na later message\n")


def test_nothing_is_written_when_nothing_changed(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    before = {p: p.stat().st_mtime_ns for p in folder.rglob("*.md")}
    report = archive_once(isolated)
    assert (counts(report), report.renewed) == ((0, 0, 1, 0), 0)
    assert {p: p.stat().st_mtime_ns for p in folder.rglob("*.md")} == before and len(before) == 2


def test_it_is_made_from_the_copy_not_the_original(isolated, projects, folder, monkeypatch) -> None:
    path = conversation(projects)
    place = archive.put_in_place

    def place_then_grow(*args, **kw) -> None:
        place(*args, **kw)
        grow(path, "written after the copy")

    monkeypatch.setattr(archive, "put_in_place", place_then_grow)
    archive.run(resolve_paths(), isolated.home)
    assert "written after the copy" not in text_of(folder)


def test_a_name_is_never_one_of_the_users_files(isolated, projects, folder) -> None:
    conversation(projects, SID2)
    archive_once(isolated)
    (folder / f"{NAME}.md").write_text("my own notes")
    conversation(projects)
    archive_once(isolated)
    assert text_of(folder) == "my own notes"
    assert f"proj/2026-12-14 1638 {SID}" in copies(folder)


# ------------------------------------------------------------------ made again


def test_a_deleted_readable_file_is_made_again(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    text = text_of(folder)
    (folder / f"{NAME}.md").unlink()
    report = archive_once(isolated)
    assert (counts(report), report.renewed) == ((0, 0, 1, 0), 1) and text_of(folder) == text


def test_new_rules_renew_every_file(isolated, projects, folder, monkeypatch) -> None:
    conversation(projects)
    gone = conversation(projects, SID2)
    archive_once(isolated)
    gone.unlink()
    shutil.rmtree(gone.with_suffix(""), ignore_errors=True)
    monkeypatch.setattr(readable, "RULES", readable.RULES + 1)
    assert archive_once(isolated).renewed == 2  # the one without an original too
    assert archive_once(isolated).renewed == 0


def test_the_ledgers_news_renews_the_file(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    assert "- **Git:** not available\n" in text_of(folder)
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    assert archive_once(isolated).renewed == 1
    assert "- **Git:** not recorded by the ledger\n" in text_of(folder)
    db.insert_event(conn, make_event(SID, is_git_repo=False))
    conn.close()
    assert archive_once(isolated).renewed == 1
    assert "- **Git:** no git repository\n" in text_of(folder)
    assert archive_once(isolated).renewed == 0
    isolated.paths.db.unlink()
    assert archive_once(isolated).renewed == 0  # a missing ledger takes nothing away
    assert "- **Git:** no git repository\n" in text_of(folder)


def test_a_lost_state_is_complete_again_after_one_run(isolated, projects, folder) -> None:
    conversation(projects)
    conversation(projects, SID2, cwd="/x/y").unlink()
    conversation(projects, SID2, cwd="/x/y")
    archive_once(isolated)
    before, text = state_of(folder)["conversations"], text_of(folder)
    (folder / archive.STATE_NAME).unlink()
    report = archive_once(isolated)
    assert (counts(report), report.renewed) == ((0, 0, 2, 0), 2)
    assert state_of(folder)["conversations"] == before and text_of(folder) == text


def test_a_state_from_before_readable_files(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    doc = state_of(folder)
    del doc["conversations"][SID]["readable"]
    (folder / archive.STATE_NAME).write_text(json.dumps(doc))
    (folder / f"{NAME}.md").unlink()
    report = archive_once(isolated)
    assert (counts(report), report.renewed) == ((0, 0, 1, 0), 1)


# ------------------------------------------------------------------ failures


def failing(*_args, **_kw):
    raise RuntimeError(MARKER)


def test_a_failed_readable_file_leaves_the_previous_one(isolated, projects, folder, monkeypatch) -> None:
    path = conversation(projects)
    other = conversation(projects, SID2)
    archive_once(isolated)
    old = text_of(folder)
    grow(path)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable, "render", failing)
        report = archive_once(isolated)
        assert (counts(report), report.readable_failed) == ((0, 1, 1, 0), [(SID[:8], "readable")])
        assert archive.print_report(report) == 0  # the exact copy is there
        assert text_of(folder) == old and b"one more" in copies(folder)[NAME]["conversation.jsonl"]
        assert archive_once(isolated).readable_failed == []  # not tried again for the same content
        grow(path, "and more", FIRST_MS + 7_200_000)
        assert archive_once(isolated).readable_failed == [(SID[:8], "readable")]
    grow(path, "works again", FIRST_MS + 10_800_000)
    archive_once(isolated)
    assert "works again" in text_of(folder) and other.exists()


def test_a_failure_halfway_leaves_nothing_behind(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    old, title = text_of(folder), (folder / "Index.md").read_text()
    grow(path)

    def halfway(*_args):
        yield "# half a file"
        raise RuntimeError(MARKER)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable, "render", halfway)
        report = archive_once(isolated)  # also checks that nothing temporary is left
    assert report.readable_failed == [(SID[:8], "readable")]
    assert text_of(folder) == old and (folder / "Index.md").read_text() == title


def test_a_failed_file_is_tried_again_with_new_rules(isolated, projects, folder, monkeypatch) -> None:
    conversation(projects)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable, "render", failing)
        archive_once(isolated)
    assert not (folder / f"{NAME}.md").exists() and archive_once(isolated).renewed == 0
    monkeypatch.setattr(readable, "RULES", readable.RULES + 1)
    assert archive_once(isolated).renewed == 1 and (folder / f"{NAME}.md").exists()


def test_a_file_that_could_not_be_written_is_tried_at_the_next_run(isolated, projects, folder) -> None:
    conversation(projects)
    write = archive.write_private

    def refuse(path, data):
        if path.suffix == ".md" and path.name != "Index.md":
            raise PermissionError(errno.EACCES, MARKER)
        write(path, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "write_private", refuse)
        report = archive_once(isolated)
    assert (counts(report), report.readable_failed) == ((1, 0, 0, 0), [(SID[:8], "readable_io")])
    assert archive_once(isolated).renewed == 1


def test_a_full_disk_while_writing_the_readable_file(isolated, projects, folder) -> None:
    conversation(projects)
    conversation(projects, SID2, first_ms=FIRST_MS + 1000)
    write = archive.write_private

    def full(path, data):
        if path.suffix == ".md":
            raise OSError(errno.ENOSPC, "full")
        write(path, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "write_private", full)
        report = archive_once(isolated)
    assert (counts(report), report.stopped, report.not_reached) == ((1, 0, 0, 0), "no_space", 1)
    assert report.readable_failed == [] and not (folder / "Index.md").exists()  # nothing more is tried
    report = archive_once(isolated)
    assert (counts(report), report.renewed) == ((1, 0, 1, 0), 1) and len(list(folder.glob("proj/*.md"))) == 2


def test_a_damaged_copy_is_reported_until_it_is_replaced(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    old = text_of(folder)
    path = folder / f"{NAME}.zip"
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as z:
        at = z.getinfo("conversation.jsonl").header_offset + 30 + len("conversation.jsonl") + 20
    data[at] ^= 0xFF
    path.write_bytes(data)
    for _ in range(2):
        report = rebuild(isolated)
        assert (report.rebuilt, report.readable_failed) == (0, [(SID[:8], "copy_damaged")])
        assert archive.print_report(report) == 1 and text_of(folder) == old
    path.unlink()
    assert counts(archive_once(isolated)) == (0, 1, 0, 0) and rebuild(isolated).rebuilt == 1


def test_a_line_too_long_to_read_is_counted_in_the_file(isolated, projects, folder, monkeypatch) -> None:
    monkeypatch.setattr(archive, "MAX_LINE_BYTES", 2000)
    monkeypatch.setattr(archive, "PIECE", 500)
    write_transcript(projects, SID, [message(SID, FIRST_MS, "x" * 9000, cwd=CWD), message(SID, FIRST_MS, "short", cwd=CWD)])
    archive_once(isolated)
    assert text_of(folder).endswith("short\n\n---\n\n*Left out: 1 line that couldn't be read.*\n")


def test_a_line_of_several_megabytes_is_read(isolated, projects, folder) -> None:
    write_transcript(projects, SID, [message(SID, FIRST_MS, "x" * 20_000_000 + " end", cwd=CWD)])
    archive_once(isolated)
    assert text_of(folder).endswith("x end\n")


# ------------------------------------------------------------------ the hourly job


def test_a_run_by_hand_adds_the_commits_the_job_leaves_out(isolated, projects, folder) -> None:
    repo = make_repo(isolated.home / "Desktop" / "repo")
    facts = {"is_git_repo": True, "branch": "main", "head_state": "branch", "worktree_path": str(repo),
             "repo_root": str(repo), "git_common_dir": f"{repo}/.git"}
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    db.insert_event(conn, make_event(SID, "session_start", 1, head_sha=git_out(repo, "rev-parse", "HEAD"), **facts))
    (repo / "x").write_text("x")
    commit_all(repo, "my commit")
    db.insert_event(conn, make_event(SID, "session_end", 2, head_sha=git_out(repo, "rev-parse", "HEAD"), **facts))
    conn.close()
    path = conversation(projects)
    assert counts(archive_once(isolated, job=True)) == (1, 0, 0, 0)
    assert "not looked up by the hourly job" in text_of(folder)
    assert archive_once(isolated, job=True).renewed == 0  # not again every hour
    assert archive_once(isolated).renewed == 1
    assert " my commit\n" in text_of(folder) and "not looked up" not in text_of(folder)
    assert archive_once(isolated, job=True).renewed == 0 and " my commit\n" in text_of(folder)
    grow(path)
    archive_once(isolated, job=True)
    assert "not looked up by the hourly job" in text_of(folder)


def test_the_state_remembers_when_the_job_last_ran(isolated, projects, folder, monkeypatch) -> None:
    conversation(projects)
    archive_once(isolated)
    assert state_of(folder)["last_job_ms"] is None
    monkeypatch.setattr(archive, "now_ms", lambda: 5_000)
    archive_once(isolated, job=True)
    monkeypatch.setattr(archive, "now_ms", lambda: 9_000)
    archive_once(isolated)
    rebuild(isolated)
    doc = state_of(folder)
    assert (doc["last_job_ms"], doc["last_run"]["finished_ms"]) == (5_000, 9_000)
    archive_once(isolated, job=True, dry_run=True)
    assert state_of(folder) == doc
    del doc["last_job_ms"]  # made by an earlier version
    (folder / archive.STATE_NAME).write_text(json.dumps(doc))
    assert counts(archive_once(isolated)) == (0, 0, 1, 0) and state_of(folder)["last_job_ms"] is None


def test_the_jobs_command(isolated, projects, folder) -> None:
    conversation(projects)
    proc = archive_cli(["--job"])
    assert (proc.returncode, proc.stderr) == (0, "") and proc.stdout.startswith("archive: 1 conversation: 1 new,")
    assert state_of(folder)["last_job_ms"] == state_of(folder)["last_run"]["finished_ms"]
    proc = archive_cli(["--job", "--rebuild"])
    assert (proc.returncode, proc.stdout) == (2, "") and "not allowed with" in proc.stderr


# ------------------------------------------------------------------ --rebuild


def test_rebuild_uses_only_the_exact_copies(isolated, projects, folder) -> None:
    path = conversation(projects)
    conversation(projects, SID2)
    archive_once(isolated)
    expected = {p.name: p.read_text() for p in folder.rglob("*.md")}
    grow(path, "not archived yet")
    for p in folder.rglob("*.md"):
        p.write_text("damaged")
    report = rebuild(isolated)
    assert (report.rebuilt, report.readable_failed, counts(report)) == (2, [], (0, 0, 0, 0))
    assert {p.name: p.read_text() for p in folder.rglob("*.md")} == expected
    assert counts(archive_once(isolated)) == (0, 1, 1, 0)  # the new message is still noticed


def test_rebuild_without_the_originals(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    text = text_of(folder)
    shutil.rmtree(projects)
    (folder / archive.STATE_NAME).unlink()
    (folder / f"{NAME}.md").unlink()
    assert rebuild(isolated).rebuilt == 1 and text_of(folder) == text
    assert "only in the archive" in (folder / "Index.md").read_text()


def test_rebuild_needs_an_archive(isolated, projects, folder) -> None:
    for make in (lambda: None, lambda: folder.mkdir(mode=0o700)):
        make()
        with pytest.raises(archive.ArchiveError, match="no archive"):
            rebuild(isolated)
    assert list(folder.iterdir()) == []


def test_the_rebuild_command(isolated, projects, folder) -> None:
    conversation(projects)
    conversation(projects, SID2)
    assert archive_cli().returncode == 0
    before = fingerprint(folder)
    proc = archive_cli(["--rebuild", "--dry-run"])
    assert (proc.returncode, proc.stderr) == (0, "")
    assert proc.stdout == (f"would make again: {NAME.replace('d6d2f2e1', '0a1b2c3d')}.md\nwould make again: {NAME}.md\n"
                           "archive (dry run, nothing written): 2 readable files\n")
    assert fingerprint(folder) == before
    proc = archive_cli(["--rebuild"])
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "archive: 2 readable files made again, 0 failed\n", "")
    (folder / f"{NAME}.zip").unlink()
    assert archive_cli(["--rebuild"]).stdout == "archive: 1 readable file made again, 0 failed\n"


# ------------------------------------------------------------------ output, dry run, log


def test_the_result_line_names_readable_files(capsys) -> None:
    report = archive.Report(new=1, renewed=2, readable_failed=[("0a1b2c3d", "readable"), ("-", "index_io")])
    assert archive.print_report(report) == 0
    out, err = capsys.readouterr()
    assert out == ("archive: 1 conversation: 1 new, 0 updated, 0 unchanged, 0 failed "
                   "(2 readable files made again, 2 readable files failed)\n")
    assert err == ("session-ledger archive: 0a1b2c3d: its readable file couldn't be made; the exact copy isn't affected\n"
                   "session-ledger archive: Index.md can't be written; the next run tries again\n")


def test_a_dry_run_names_files_that_would_be_made_again(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    (folder / f"{NAME}.md").unlink()
    before = fingerprint(folder)
    report = archive_once(isolated, dry_run=True)
    assert report.planned == [f"would make again: {NAME}.md"] and fingerprint(folder) == before


def test_the_log_has_no_titles_texts_or_messages(isolated, projects, folder) -> None:
    isolated.paths.log.parent.mkdir(mode=0o700)
    write_transcript(projects, SID, [
        {"type": "custom-title", "customTitle": MARKER}, message(SID, FIRST_MS, MARKER, cwd=f"/x/{MARKER}"),
    ])
    assert archive_cli().returncode == 0
    code = (
        "from session_ledger import readable\n"
        "def fail(*a, **k): raise RuntimeError('ARCHIVE-PRIVATE-MARKER')\n"
        "readable.render = fail; readable.RULES += 1\n"
        "from session_ledger import cli; import sys; sys.exit(cli.main(['archive']))\n"
    )
    from helpers import run_python

    proc = run_python(code)
    assert proc.returncode == 0 and "its readable file couldn't be made" in proc.stderr and MARKER not in proc.stderr
    text = isolated.paths.log.read_text()
    assert "readable_failed code=readable type=RuntimeError at archive.py:" in text and MARKER not in text


def test_every_file_is_private_even_with_an_open_umask(isolated, projects, folder) -> None:
    conversation(projects)
    old = os.umask(0)
    try:
        assert archive_cli().returncode == 0
    finally:
        os.umask(old)
    assert {stat.S_IMODE(p.stat().st_mode) for p in folder.rglob("*") if p.is_file()} == {0o600}

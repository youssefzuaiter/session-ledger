"""`doctor`'s archive line (docs/M4.md §4.4)."""

from __future__ import annotations

import json
import os
import plistlib
from pathlib import Path

import pytest
from conversations import MARKER, SID, SID2, archive_once, conversation, fingerprint
from gitrepo import make_repo
from settings import ledger_wrapper

from session_ledger import archive, archivejob, doctor, readable
from session_ledger.config import resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.doctor import FAIL, PASS, WARN, Check

HOUR = 3_600_000


@pytest.fixture
def program(isolated) -> Path:
    return ledger_wrapper(isolated.root)


@pytest.fixture
def projects(isolated) -> Path:
    isolated.paths.projects_dir.mkdir()
    return isolated.paths.projects_dir


def install_job(isolated, program: Path, data: bytes | None = None) -> None:
    isolated.paths.job_file.parent.mkdir(parents=True)
    isolated.paths.job_file.write_bytes(archivejob.text(str(program), os.environ) if data is None else data)


def check(isolated, program: Path, later_ms: int = 0) -> Check:
    """The line, and a check that nothing was written."""
    before = fingerprint(isolated.root)
    found = doctor.check_archive(resolve_paths(), os.environ, str(program), now_ms() + later_ms)
    assert fingerprint(isolated.root) == before and found.name == "archive"
    return found


def run_with_unreadable(isolated, path: Path, *, job: bool = False) -> None:
    path.chmod(0)
    archive.run(resolve_paths(), isolated.home, job=job)
    path.chmod(0o600)


def change_state(isolated, **changes) -> None:
    path = isolated.paths.archive_dir / archive.STATE_NAME
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))


# ------------------------------------------------------------------ PASS


def test_not_set_up(isolated, program) -> None:
    assert check(isolated, program) == Check(PASS, "archive", "not set up (optional)")


def test_someone_elses_folder_of_that_name_is_not_an_archive(isolated, program) -> None:
    isolated.paths.archive_dir.mkdir()
    (isolated.paths.archive_dir / "notes.txt").write_text("mine")
    assert check(isolated, program) == Check(PASS, "archive", "not set up (optional)")


def test_the_job_works(isolated, projects, program) -> None:
    conversation(projects)
    conversation(projects, SID2)
    install_job(isolated, program)
    archive_once(isolated, job=True)
    folder = isolated.paths.archive_dir
    assert check(isolated, program) == Check(PASS, "archive", f"2 conversations, the hourly job last ran just now ({folder})")
    assert check(isolated, program, 23 * HOUR).message == f"2 conversations, the hourly job last ran 23h ago ({folder})"


def test_an_archive_without_a_job(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    assert check(isolated, program, 2 * HOUR) == Check(
        PASS, "archive", f"1 conversation, last run 2h ago, no hourly job is installed ({isolated.paths.archive_dir})")


# ------------------------------------------------------------------ WARN


def test_no_run_for_a_day(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    assert check(isolated, program, 49 * HOUR) == Check(WARN, "archive", "last run 2d ago, and no hourly job is installed")
    install_job(isolated, program)
    archive_once(isolated, job=True)
    assert check(isolated, program, 25 * HOUR) == Check(WARN, "archive", "the hourly job last ran 1d ago")


def test_a_run_by_hand_does_not_hide_that_the_job_stopped(isolated, projects, program) -> None:
    conversation(projects)
    install_job(isolated, program)
    archive_once(isolated, job=True)
    change_state(isolated, last_job_ms=now_ms() - 72 * HOUR)
    archive_once(isolated)
    assert check(isolated, program) == Check(WARN, "archive", "the hourly job last ran 3d ago")


def test_a_job_that_never_ran(isolated, projects, program) -> None:
    install_job(isolated, program)
    expected = Check(WARN, "archive", "the hourly job is installed but hasn't run yet; load it with: launchctl bootstrap "
                                      f"gui/$(id -u) {isolated.paths.job_file}".replace(str(isolated.home), "~"))
    assert check(isolated, program).message.replace(str(isolated.home), "~") == expected.message
    conversation(projects)
    archive_once(isolated)  # by hand
    assert check(isolated, program).status == WARN and "hasn't run yet" in check(isolated, program).message


def test_no_finished_run(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    change_state(isolated, last_run=None)
    assert check(isolated, program) == Check(WARN, "archive", "no run has finished yet, and no hourly job is installed")


def test_a_failed_conversation(isolated, projects, program) -> None:
    conversation(projects)
    install_job(isolated, program)
    run_with_unreadable(isolated, conversation(projects, SID2), job=True)
    found = check(isolated, program)
    assert found == Check(WARN, "archive", "1 conversation failed in the last run; `session-ledger archive` says why")


def test_a_failed_readable_file_stays_visible(isolated, projects, program, monkeypatch) -> None:
    conversation(projects)
    install_job(isolated, program)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable, "render", lambda *a: 1 / 0)
        archive_once(isolated, job=True)
    assert archive_once(isolated, job=True).readable_failed == []  # it isn't tried again, but still missing
    assert check(isolated, program) == Check(
        WARN, "archive", "1 readable file couldn't be made; its exact copy isn't affected")


def test_a_full_disk(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    doc = json.loads((isolated.paths.archive_dir / archive.STATE_NAME).read_text())
    change_state(isolated, last_run=doc["last_run"] | {"stopped": "no_space", "not_reached": 3})
    assert check(isolated, program) == Check(WARN, "archive", "the last run stopped: less than 1 GB would stay free on the disk")


def test_a_job_that_differs(isolated, projects, program) -> None:
    conversation(projects)
    job = plistlib.loads(archivejob.text(str(program), os.environ)) | {"StartCalendarInterval": {"Minute": 1}}
    install_job(isolated, program, plistlib.dumps(job))
    archive_once(isolated, job=True)
    assert check(isolated, program) == Check(
        WARN, "archive", "the job's file isn't what `session-ledger archive-job` prints; install it again (docs/INSTALL.md)")


def test_several_problems_in_one_line(isolated, projects, program) -> None:
    install_job(isolated, program, b"")
    run_with_unreadable(isolated, conversation(projects), job=True)
    found = check(isolated, program, 30 * HOUR)
    assert found.status == WARN and found.message.count("; ") >= 2
    assert all(x in found.message for x in ("isn't what", "last ran 1d ago", "1 conversation failed"))


def test_a_job_file_that_is_not_a_file(isolated, program) -> None:
    isolated.paths.job_file.mkdir(parents=True)
    assert check(isolated, program).status == WARN


# ------------------------------------------------------------------ FAIL


def test_a_folder_others_can_open(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    isolated.paths.archive_dir.chmod(0o755)
    found = check(isolated, program)
    assert found.status == FAIL and "other users can open" in found.message and "chmod 700" in found.message


def test_a_folder_that_must_not_be_used(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    make_repo(isolated.root, commit=False)
    found = check(isolated, program)
    assert found.status == FAIL and "is inside a git repository" in found.message


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"format": "other"}'])
def test_a_damaged_state(isolated, projects, program, content) -> None:
    conversation(projects)
    archive_once(isolated)
    (isolated.paths.archive_dir / archive.STATE_NAME).write_text(content)
    assert check(isolated, program) == Check(
        FAIL, "archive", "the archive's state file can't be read; the next run makes it again from the exact copies")


def test_a_newer_archive(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    change_state(isolated, version=archive.VERSION + 1)
    found = check(isolated, program)
    assert found.status == FAIL and "newer version" in found.message


# ------------------------------------------------------------------ robustness and privacy


def test_odd_values_in_the_state(isolated, projects, program) -> None:
    conversation(projects)
    archive_once(isolated)
    change_state(isolated, last_run={"finished_ms": "x", "failed": [1], "stopped": 5})
    assert check(isolated, program).status == WARN
    change_state(isolated, last_run={"finished_ms": now_ms() + 99 * HOUR}, last_job_ms="x")  # the clock was wrong
    assert check(isolated, program).status == PASS


def test_a_damaged_time_of_the_jobs_last_run(isolated, projects, program) -> None:
    conversation(projects)
    install_job(isolated, program)
    archive_once(isolated, job=True)
    change_state(isolated, last_job_ms="x")
    found = check(isolated, program)
    assert found.status == WARN and "hasn't run yet" in found.message


def test_the_line_names_no_conversation(isolated, projects, program) -> None:
    path = conversation(projects, text=MARKER, cwd=f"/x/{MARKER}")
    conversation(projects, SID2, text=MARKER, cwd=f"/x/{MARKER}")
    run_with_unreadable(isolated, path)
    found = check(isolated, program)
    assert found.status == WARN and MARKER not in found.message and SID[:8] not in found.message

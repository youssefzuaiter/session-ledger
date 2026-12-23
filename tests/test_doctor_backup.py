"""`doctor`'s backup line (docs/M5.md §4.4)."""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from agekeys import both_kinds, keys, other_keys  # noqa: F401
from backups import LIST, backup_once, encrypted, give_key, name_of, small_world
from conversations import MARKER, SID, SID2, fingerprint
from restores import restore_once
from settings import ledger_wrapper

from session_ledger import agefile, archivejob, backup, doctor
from session_ledger.config import resolve_paths
from session_ledger.deadline import now_ms
from session_ledger.doctor import FAIL, PASS, WARN, Check

HOUR = 3_600_000
DAY = 24 * HOUR
TEST_IT = "in the Terminal app, run: session-ledger restore --check"


@pytest.fixture
def program(isolated) -> Path:
    return ledger_wrapper(isolated.root)


@pytest.fixture
def path(isolated) -> Path:
    return small_world(isolated)


@pytest.fixture
def good(isolated, path) -> None:
    """A backup, tested with the key."""
    backup_once(isolated)
    restore_once(isolated)


def install_job(isolated, program: Path, data: bytes | None = None) -> None:
    isolated.paths.backup_job_file.parent.mkdir(parents=True)
    isolated.paths.backup_job_file.write_bytes(
        archivejob.text(str(program), os.environ, archivejob.BACKUP) if data is None else data)


def check(isolated, program: Path, later_ms: int = 0, *, drive: bool | None = True) -> Check:
    """The line, and a check that nothing was written."""
    before = fingerprint(isolated.root)
    found = doctor.check_backup(resolve_paths(), os.environ, str(program), now_ms() + later_ms, lambda: drive)
    assert fingerprint(isolated.root) == before and found.name == "backup"
    return found


def warns(isolated, program: Path, message: str, later_ms: int = 0, **options) -> None:
    assert check(isolated, program, later_ms, **options) == Check(WARN, "backup", message)


def change_state(isolated, **changes) -> None:
    doc = json.loads(isolated.paths.backup_state.read_text())
    isolated.paths.backup_state.write_text(json.dumps(doc | changes))


# ------------------------------------------------------------------ PASS


def test_not_set_up(isolated, program) -> None:
    assert check(isolated, program, drive=False) == Check(PASS, "backup", "not set up (optional)")


def test_someone_elses_folder_of_that_name_is_not_a_backup(isolated, program) -> None:
    isolated.paths.backup_dir.mkdir()
    (isolated.paths.backup_dir / "notes.txt").write_text("mine")
    assert check(isolated, program) == Check(PASS, "backup", "not set up (optional)")


def test_everything_works(isolated, good, program) -> None:
    install_job(isolated, program)
    backup.run(resolve_paths(), isolated.home, job=True)
    folder = isolated.paths.backup_dir
    assert check(isolated, program) == Check(
        PASS, "backup", f"7 files, last run just now, tested with your key just now ({folder})")
    assert check(isolated, program, 47 * HOUR).message == (
        f"7 files, last run 1d ago, tested with your key 1d ago ({folder})")


def test_without_a_job(isolated, good, program) -> None:
    assert check(isolated, program, 5 * HOUR) == Check(
        PASS, "backup", "7 files, last run 5h ago, tested with your key 5h ago, "
                        f"no daily job is installed ({isolated.paths.backup_dir})")


def test_a_job_that_has_not_run_yet(isolated, good, program) -> None:
    """It writes nothing while it isn't due, so nobody can tell yet whether it is loaded."""
    install_job(isolated, program)
    assert check(isolated, program, 5 * HOUR) == Check(
        PASS, "backup", "7 files, last run 5h ago, tested with your key 5h ago, "
                        f"the daily job hasn't made a backup yet ({isolated.paths.backup_dir})")


def test_files_with_an_earlier_key_are_no_lasting_warning(isolated, good, program) -> None:
    (isolated.paths.archive_dir / "second").rename(isolated.root / "gone")
    give_key(isolated, other_keys())
    backup_once(isolated, everything=True)
    assert restore_once(isolated, pair=other_keys()).problems  # they don't open with the new key
    assert check(isolated, program).status == PASS


def test_it_isn_t_known_whether_the_app_runs(isolated, good, program) -> None:
    assert check(isolated, program, drive=None).status == PASS


# ------------------------------------------------------------------ WARN: the runs


def test_nothing_backed_up_yet(isolated, path, program) -> None:
    warns(isolated, program, f"nothing has been backed up to {isolated.paths.backup_dir} yet; run: session-ledger backup")


def test_the_folder_was_deleted_or_is_another_one(isolated, good, program) -> None:
    expected = f"nothing has been backed up to {isolated.paths.backup_dir} yet; run: session-ledger backup"
    isolated.paths.backup_dir.rename(isolated.root / "moved")
    warns(isolated, program, expected)
    shutil.copytree(isolated.root / "moved", isolated.paths.backup_dir)
    warns(isolated, program, expected)


def test_no_run_for_two_days(isolated, good, program) -> None:
    warns(isolated, program, "no successful run for 2 days, and no daily job is installed", 49 * HOUR)
    install_job(isolated, program)
    load = ("launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.session-ledger.backup.plist")
    warns(isolated, program, f"no successful run for 3 days; the daily job has never made a backup, load it with: {load}", 3 * DAY)
    backup.run(resolve_paths(), isolated.home, job=True)
    warns(isolated, program, "no successful run for 3 days", 3 * DAY)


def test_a_job_that_can_t_work_isn_t_told_to_be_loaded(isolated, good, program) -> None:
    install_job(isolated, program)
    isolated.paths.backup_key.unlink()
    message = check(isolated, program, 3 * DAY).message
    assert "no successful run for 3 days" in message and "launchctl" not in message


def test_a_failed_file(isolated, good, program) -> None:
    (bad,) = isolated.paths.archive_dir.glob("proj/*.zip")
    bad.write_bytes(b"PK damaged")
    backup_once(isolated)
    warns(isolated, program, "1 file failed in the last run; `session-ledger backup` says why")
    change_state(isolated, last_run={"failed": 3})
    assert check(isolated, program).message.startswith("3 files failed")


def test_the_first_run_failed(isolated, path, program) -> None:
    (bad,) = isolated.paths.archive_dir.glob("proj/*.zip")
    bad.write_bytes(b"PK damaged")
    backup_once(isolated)
    warns(isolated, program, "no successful run yet; 1 file failed in the last run; `session-ledger backup` says why; "
                             f"not tested with your key yet; {TEST_IT}")


def test_a_full_disk(isolated, good, program) -> None:
    change_state(isolated, last_run={"stopped": "no_space"})
    warns(isolated, program, "the last run stopped: less than 1 GB would stay free on the disk")


# ------------------------------------------------------------------ WARN: the test with the key


def test_never_tested(isolated, path, program) -> None:
    backup_once(isolated)
    warns(isolated, program, f"not tested with your key yet; {TEST_IT}")


def test_tested_long_ago(isolated, good, program) -> None:
    change_state(isolated, last_ok_ms=now_ms() + 91 * DAY)
    warns(isolated, program, f"last tested with your key 91d ago; {TEST_IT}", 91 * DAY)
    assert check(isolated, program, 89 * DAY).status == PASS


def test_a_new_key_was_never_tested(isolated, good, program) -> None:
    give_key(isolated, other_keys())
    backup_once(isolated, everything=True)
    warns(isolated, program, f"not tested with your key yet; {TEST_IT}")


def test_the_last_test_found_something(isolated, good, program) -> None:
    (isolated.paths.backup_dir / name_of(SID, "md")).unlink()
    damaged = isolated.paths.backup_dir / name_of(SID2, "zip")
    damaged.write_bytes(damaged.read_bytes()[:-1] + b"?")
    restore_once(isolated)
    warns(isolated, program, "the last test with your key, just now, found a problem with 2 files; to see which, "
                             f"{TEST_IT}")
    backup_once(isolated, everything=True)
    assert check(isolated, program).status == WARN  # until a test shows that it is fine again
    restore_once(isolated)
    assert check(isolated, program).status == PASS


def test_the_last_test_couldn_t_read_the_list(isolated, good, program) -> None:
    (isolated.paths.backup_dir / LIST).unlink()
    restore_once(isolated)
    found = check(isolated, program)
    assert found.status == WARN and "found a problem with the list of names" in found.message


def test_the_last_test_was_stopped(isolated, good, program) -> None:
    change_state(isolated, last_check={"finished_ms": now_ms(), "opened": 2, "list": True, "stopped": True, "problems": {}})
    warns(isolated, program, f"the last test with your key, just now, didn't get through everything; {TEST_IT}")


# ------------------------------------------------------------------ WARN: Google Drive, the key, age, the job


def test_the_google_drive_app_is_not_running(isolated, good, program) -> None:
    warns(isolated, program, "the Google Drive app isn't running, so new files wait on this Mac", drive=False)


def test_without_age(isolated, good, program, monkeypatch) -> None:
    monkeypatch.setattr(agefile, "PLACES", ())
    monkeypatch.setenv("PATH", str(isolated.root))
    warns(isolated, program, "the program age isn't installed; install it with: brew install age")


def test_no_key_yet(isolated, program) -> None:
    install_job(isolated, program)
    found = check(isolated, program)
    assert found.status == WARN and "there is no key yet" in found.message
    assert "age-keygen 2>/dev/null | tee /dev/tty | age-keygen -y > " in found.message


@pytest.mark.parametrize(("content", "what"), [(None, "is missing"), ("", "isn't a public key"), ("hello\n", "isn't a public key")])
def test_the_key_in_use_is_gone(isolated, good, program, content: str | None, what: str) -> None:
    """A new pair would be the wrong advice: the secret key that fits the backup still exists."""
    isolated.paths.backup_key.unlink()
    if content is not None:
        isolated.paths.backup_key.write_text(content)
    warns(isolated, program, f"{isolated.paths.backup_key} {what}; it should hold the key used so far, {keys().public}")


def test_another_key_than_so_far(isolated, good, program) -> None:
    give_key(isolated, other_keys())
    warns(isolated, program, f"{isolated.paths.backup_key} isn't the key used so far; if you did change the key, keep the old "
                             "secret key too and run: session-ledger backup --all")


def test_a_job_that_differs(isolated, good, program) -> None:
    doc = plistlib.loads(archivejob.text(str(program), os.environ, archivejob.BACKUP))
    install_job(isolated, program, plistlib.dumps(doc | {"StartCalendarInterval": {"Minute": 1}}))
    backup.run(resolve_paths(), isolated.home, job=True)
    warns(isolated, program, "the job's file isn't what `session-ledger backup-job` prints; install it again (docs/INSTALL.md)")


def test_a_job_for_a_program_that_is_gone(isolated, good, program) -> None:
    install_job(isolated, program, archivejob.text("/gone/session-ledger", os.environ, archivejob.BACKUP))
    backup.run(resolve_paths(), isolated.home, job=True)
    warns(isolated, program, "the daily job runs /gone/session-ledger, which isn't there; install it again (docs/INSTALL.md)")


def test_only_a_job(isolated, program) -> None:
    """Installed before anything else: it is set up, and both things that are missing are named."""
    install_job(isolated, program)
    found = check(isolated, program)
    assert found.status == WARN and "there is no key yet" in found.message and "nothing has been backed up" in found.message


def test_several_problems_in_one_line(isolated, good, program) -> None:
    give_key(isolated, other_keys())
    change_state(isolated, last_run={"failed": 1}, last_check=None)
    message = check(isolated, program, 3 * DAY, drive=False).message
    parts = ["isn't the key used so far", "no successful run for 3 days", "1 file failed", "not tested with your key",
             "Google Drive app isn't running"]
    places = [message.index(part) for part in parts]
    assert places == sorted(places)


# ------------------------------------------------------------------ FAIL


def test_a_secret_key_in_the_key_file(isolated, good, program) -> None:
    isolated.paths.backup_key.write_text(keys().secret)
    found = check(isolated, program)
    assert found.status == FAIL and "holds a secret key" in found.message and "\n" not in found.message
    assert keys().secret[15:30] not in found.message


def test_a_folder_others_can_open(isolated, good, program) -> None:
    isolated.paths.backup_dir.chmod(0o755)
    found = check(isolated, program)
    assert found.status == FAIL and "other users can open" in found.message


def test_a_folder_that_must_not_be_used(isolated, good, program, monkeypatch) -> None:
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(isolated.paths.archive_dir / "backup"))
    assert check(isolated, program).status == FAIL


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"format": "other"}'])
def test_a_damaged_state(isolated, good, program, content: str) -> None:
    isolated.paths.backup_state.write_text(content)
    assert check(isolated, program) == Check(
        FAIL, "backup", "the backup's state file can't be read; the next run encrypts everything again and keeps what is there")


def test_a_newer_state(isolated, good, program) -> None:
    change_state(isolated, version=99)
    found = check(isolated, program)
    assert found.status == FAIL and "newer version" in found.message


# ------------------------------------------------------------------ odd values, privacy, the real question to macOS


@pytest.mark.parametrize("value", ["x", -1.5, True, [], {}, None])
def test_odd_values_in_the_state(isolated, good, program, value) -> None:
    change_state(isolated, last_run=value, last_check=value, last_ok_ms=value, last_job_ms=value)
    assert check(isolated, program).status == WARN
    change_state(isolated, last_ok_ms=now_ms(), last_run={"failed": value, "stopped": None},
                 last_check={"finished_ms": value, "list": value, "stopped": value, "problems": value})
    assert check(isolated, program).status == WARN
    change_state(isolated, last_check={"finished_ms": now_ms(), "list": True, "stopped": None, "problems": {"damaged": value}})
    assert check(isolated, program).status in (PASS, WARN)


def test_the_line_names_no_conversation(isolated, good, program) -> None:
    (isolated.paths.backup_dir / name_of(SID, "zip")).unlink()
    restore_once(isolated)
    (bad,) = isolated.paths.archive_dir.glob("second/*.zip")
    bad.write_bytes(b"PK damaged")
    backup_once(isolated)
    message = check(isolated, program).message
    for private in (MARKER, SID[:8], "second", "proj", name_of(SID, "zip")[:8], keys().public[4:]):
        assert private not in message


def test_it_never_runs_age(isolated, good, program, monkeypatch) -> None:
    def no(*_args, **_options):
        raise AssertionError("a program was started")

    monkeypatch.setattr(subprocess, "run", no)
    assert check(isolated, program).status == PASS


@contextlib.contextmanager
def a_program_called(isolated, name: str) -> Iterator[None]:
    """A process gets the name of the link that started it."""
    link = isolated.root / name
    link.symlink_to("/bin/sleep")
    process = subprocess.Popen([str(link), "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield
    finally:
        process.kill()
        process.wait()
        link.unlink()


def test_whether_the_app_runs(isolated, monkeypatch) -> None:
    monkeypatch.setattr(doctor, "DRIVE_APP", "Made Up App")
    assert doctor.drive_runs() is False
    with a_program_called(isolated, "Made Up App H"), a_program_called(isolated, "made up app"):
        time.sleep(0.2)
        assert doctor.drive_runs() is False  # its helpers keep running after it has quit
    with a_program_called(isolated, "Made Up App"):
        deadline = time.monotonic() + 5
        while not doctor.drive_runs() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert doctor.drive_runs() is True


@pytest.mark.parametrize("pgrep", ["/nowhere/pgrep", "/bin/sh", "slow"])
def test_if_macos_can_t_say_it(isolated, monkeypatch, pgrep: str) -> None:
    if pgrep == "slow":
        slow = isolated.root / "pgrep"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o700)
        pgrep = str(slow)
        monkeypatch.setattr(doctor, "PGREP_TIMEOUT_S", 0.2)
    monkeypatch.setattr(doctor, "PGREP", pgrep)
    assert doctor.drive_runs() is None


def test_the_name_of_the_app() -> None:
    assert (doctor.DRIVE_APP, doctor.PGREP) == ("Google Drive", "/usr/bin/pgrep")


def test_the_number_of_files(isolated, good, program) -> None:
    assert check(isolated, program).message.startswith(f"{len(encrypted(isolated))} files, ")

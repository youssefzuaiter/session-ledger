"""M5-CP-C: `backup --job`, run every hour and at login, makes a backup about once a day (docs/M5.md §4.1, §4.3)."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest
from agekeys import both_kinds, other_keys  # noqa: F401
from backups import (
    all_files, backup_cli, backup_once, check_complete, counts, encrypted, give_key, small_world, untouched,
)
from conversations import archive_once, fingerprint, grow
from helpers import run_python
from hookrun import RUN_MAIN, log_lines
from settings import ledger_wrapper

from session_ledger import agefile, archive, archivejob, backup
from session_ledger.config import resolve_paths

HOUR = 3_600_000


@pytest.fixture
def path(isolated) -> Path:
    return small_world(isolated)


def state(isolated) -> dict:
    return json.loads(isolated.paths.backup_state.read_text())


def later(isolated, hours: float) -> None:
    """As if so much time had passed since everything that the state remembers."""
    doc = state(isolated)
    for name in ("last_ok_ms", "last_job_ms"):
        if doc[name] is not None:
            doc[name] -= round(hours * HOUR)
    isolated.paths.backup_state.write_text(json.dumps(doc))


def job(isolated) -> str:
    proc = backup_cli(isolated, ["--job"])
    assert (proc.returncode, proc.stderr) == (0, "")
    return proc.stdout


def nothing_happens(isolated) -> bool:
    """Not a file is written or touched, not even the log, and nothing is printed."""
    before = fingerprint(isolated.root)
    return job(isolated) == "" and fingerprint(isolated.root) == before


# ------------------------------------------------------------------ when it is due


def test_the_first_time(isolated, path) -> None:
    assert job(isolated).startswith("backup: 7 files: 7 new, ")
    check_complete(isolated)


def test_once_a_day(isolated, path) -> None:
    job(isolated)
    grow(path)
    archive_once(isolated)
    assert nothing_happens(isolated)
    later(isolated, 19.9)
    assert nothing_happens(isolated)
    later(isolated, 0.2)
    assert "0 new, 3 changed, 4 unchanged, 0 failed" in job(isolated)
    check_complete(isolated)
    assert nothing_happens(isolated)


def test_a_run_by_hand_counts(isolated, path) -> None:
    backup_once(isolated)
    assert nothing_happens(isolated)


def test_a_run_by_hand_is_never_held_back(isolated, path) -> None:
    job(isolated)
    assert "7 unchanged" in backup_cli(isolated).stdout


def test_after_a_failure_it_tries_again_every_hour(isolated, path) -> None:
    job(isolated)
    later(isolated, 21)
    (bad,) = isolated.paths.archive_dir.glob("proj/*.md")
    bad.write_text("changed")
    bad.chmod(0)
    for _ in range(2):
        report = backup.run(resolve_paths(), isolated.home, job=True)
        assert (len(report.failed), report.ok) == (1, False)
        assert backup.is_due(resolve_paths(), backup.now_ms())
    bad.chmod(0o600)
    assert "1 changed" in job(isolated)
    assert nothing_happens(isolated)


@pytest.mark.parametrize("what", ["the list", "space"])
def test_other_failures_are_tried_again_too(isolated, path, monkeypatch, what: str) -> None:
    real = agefile.encrypt

    def fails_for_the_list(age, key, source, size, target):
        if hasattr(source, "getvalue") and not source.getvalue().startswith(b"SQLite format 3"):  # not the ledger
            raise agefile.AgeError("age_failed")
        return real(age, key, source, size, target)

    with monkeypatch.context() as m:
        if what == "space":
            m.setattr(archive, "free_bytes", lambda _folder: 5 * 10**8)
        else:
            m.setattr(agefile, "encrypt", fails_for_the_list)
        report = backup.run(resolve_paths(), isolated.home, job=True)
    assert (report.failed, bool(report.stopped), bool(report.list_failed)) == ([], what == "space", what == "the list")
    assert not report.ok
    assert state(isolated)["last_ok_ms"] is None and "0 failed" in job(isolated)


def test_the_backup_folder_was_deleted(isolated, path) -> None:
    job(isolated)
    shutil.rmtree(isolated.paths.backup_dir)
    assert "7 new" in job(isolated)
    check_complete(isolated)


def test_the_backup_folder_is_another_one(isolated, path) -> None:
    job(isolated)
    isolated.paths.backup_dir.rename(isolated.root / "moved")
    shutil.copytree(isolated.root / "moved", isolated.paths.backup_dir)
    assert "0 failed" in job(isolated)
    assert nothing_happens(isolated)


def test_the_clock_was_wrong(isolated, path) -> None:
    job(isolated)
    later(isolated, -48)  # the last run seems to be in the future
    assert "7 unchanged" in job(isolated)
    assert nothing_happens(isolated)


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"format": "other"}'])
def test_a_damaged_state(isolated, path, content: str) -> None:
    job(isolated)
    isolated.paths.backup_state.write_text(content)
    assert "0 failed" in job(isolated)
    assert nothing_happens(isolated)


def test_a_state_from_before_this_checkpoint(isolated, path) -> None:
    """M5-CP-A and -B didn't remember when a run last succeeded."""
    backup_once(isolated)
    doc = state(isolated)
    del doc["last_ok_ms"], doc["last_job_ms"]
    isolated.paths.backup_state.write_text(json.dumps(doc))
    assert "7 unchanged" in job(isolated)


@pytest.mark.parametrize("value", ["soon", 1.5, True, [], {}])
def test_odd_times_count_as_none(isolated, path, value) -> None:
    job(isolated)
    isolated.paths.backup_state.write_text(json.dumps(state(isolated) | {"last_ok_ms": value, "last_job_ms": value}))
    assert "7 unchanged" in job(isolated)


def test_a_newer_state_is_refused_and_said_so(isolated, path) -> None:
    job(isolated)
    isolated.paths.backup_state.write_text(json.dumps(state(isolated) | {"version": 99}))
    proc = backup_cli(isolated, ["--job"])
    assert proc.returncode == 1 and "newer version" in proc.stderr


def test_a_key_that_is_gone_is_not_noticed_before_it_is_due(isolated, path) -> None:
    job(isolated)
    isolated.paths.backup_key.unlink()
    assert nothing_happens(isolated)
    later(isolated, 21)
    proc = backup_cli(isolated, ["--job"])
    assert proc.returncode == 1 and "no key yet" in proc.stderr
    assert any("backup_refused" in line and "code=no_key" in line for line in log_lines(isolated.paths.log))


def test_an_unexpected_error_before_the_run(isolated, path) -> None:
    code = ("from session_ledger import backup\ndef is_due(*_a): raise RuntimeError('PRIVATE')\n"
            "backup.is_due = is_due\n" + RUN_MAIN)
    proc = run_python(code, "backup", "--job")
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == "session-ledger backup: unexpected error (RuntimeError); nothing backed up was lost\n"
    (line,) = [line for line in log_lines(isolated.paths.log) if "backup_crash" in line]
    assert "RuntimeError" in line and "PRIVATE" not in line


# ------------------------------------------------------------------ what is remembered (§3.5)


def test_what_is_remembered(isolated, path, monkeypatch) -> None:
    times = iter([1000, 2000, 3000, 4000])
    monkeypatch.setattr(backup, "now_ms", lambda: next(times))
    backup_once(isolated)
    assert (state(isolated)["last_ok_ms"], state(isolated)["last_job_ms"]) == (1000, None)
    backup.run(resolve_paths(), isolated.home, job=True)
    assert (state(isolated)["last_ok_ms"], state(isolated)["last_job_ms"]) == (2000, 2000)
    (bad,) = isolated.paths.archive_dir.glob("proj/*.zip")
    bad.write_bytes(b"PK damaged")
    backup.run(resolve_paths(), isolated.home, job=True)
    doc = state(isolated)
    assert (doc["last_ok_ms"], doc["last_job_ms"], doc["last_run"]["finished_ms"], doc["last_run"]["failed"]) == (2000, 3000, 3000, 1)
    shutil.rmtree(isolated.paths.backup_dir)
    backup_once(isolated)  # fails too, and in this folder nothing has succeeded yet
    assert (state(isolated)["last_ok_ms"], state(isolated)["last_job_ms"]) == (None, 3000)


def test_with_a_new_key_nothing_has_succeeded_yet(isolated, path) -> None:
    """So that the job goes on within an hour if the run with `--all` is stopped in the middle."""
    backup_once(isolated)
    give_key(isolated, other_keys())

    def killed(*_args):
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as m:
        m.setattr(backup._Run, "write_list", killed)
        with pytest.raises(KeyboardInterrupt):
            backup.run(resolve_paths(), isolated.home, everything=True)
    assert state(isolated)["key"] == other_keys().public and state(isolated)["last_ok_ms"] is None
    assert "0 failed" in job(isolated)


def test_without_an_archive_the_job_waits_quietly(isolated) -> None:
    give_key(isolated)
    before = all_files(isolated)
    assert "there is no archive" in job(isolated)
    assert all_files(isolated) == before


# ------------------------------------------------------------------ the printed job, run as macOS runs it


def test_the_printed_job_makes_a_backup(isolated, path) -> None:
    wrapper = ledger_wrapper(isolated.root)
    doc = plistlib.loads(archivejob.text(str(wrapper), os.environ, archivejob.BACKUP))
    # What launchd gives a program: no PATH with Homebrew, and no settings of the user's shell.
    env = {"HOME": str(isolated.home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "USER": "USER", "TMPDIR": "/tmp",
           "PYTHONPATH": os.environ.get("PYTHONPATH", ""), **doc["EnvironmentVariables"]}
    env |= {name: value for name, value in os.environ.items() if name.startswith("SESSION_LEDGER_TEST_")}
    env["PYTHONPATH"] = os.pathsep.join([str(Path(backup.__file__).parent.parent), str(Path(__file__).parent / "support")])
    before = untouched(isolated)

    def launch() -> None:
        with open(doc["StandardOutPath"], "wb") as out, open(doc["StandardErrorPath"], "wb") as err:
            done = subprocess.run(doc["ProgramArguments"], env=env, cwd="/", stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                  timeout=120, shell=False, check=False)
        assert done.returncode == 0

    launch()
    assert untouched(isolated) == before and len(encrypted(isolated)) == 7
    check_complete(isolated)
    assert state(isolated)["last_job_ms"] == state(isolated)["last_ok_ms"] is not None
    (line,) = [line for line in log_lines(isolated.paths.log) if "backup_done" in line]
    assert "new=7" in line
    everything = fingerprint(isolated.root)
    launch()
    assert fingerprint(isolated.root) == everything


def test_the_job_can_be_tried_with_a_dry_run(isolated, path) -> None:
    before = all_files(isolated)
    assert "dry run, nothing written" in backup_cli(isolated, ["--job", "--dry-run"]).stdout
    assert all_files(isolated) == before


def test_counts_of_a_quiet_day(isolated, path) -> None:
    job(isolated)
    later(isolated, 24)
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)

"""`archive-job` and `backup-job`: the text of a job, and what differs in an installed one (docs/M4.md §4.2, docs/M5.md §4.3)."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest
from helpers import child_env
from hookrun import run_cli
from settings import ledger_wrapper, run_wrapper

from session_ledger import archivejob
from session_ledger.config import resolve_paths

PATH_SETTINGS = ("CLAUDE_CONFIG_DIR", "SESSION_LEDGER_HOME", "SESSION_LEDGER_DB", "SESSION_LEDGER_LOG",
                 "SESSION_LEDGER_PROJECTS_DIR", "SESSION_LEDGER_ARCHIVE")


@pytest.fixture
def program(isolated) -> Path:
    path = isolated.root / "Tom & Jerry's bin" / "session-ledger"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\n")
    path.chmod(0o700)
    return path


# ------------------------------------------------------------------ the text


def test_the_job(program) -> None:
    assert plistlib.loads(archivejob.text(str(program), {"PATH": "/x", "HOME": "/Users/USER"})) == {
        "Label": "com.session-ledger.archive",
        "ProgramArguments": [str(program), "archive", "--job"],
        "RunAtLoad": True,
        "StartCalendarInterval": {"Minute": 17},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }


def test_the_jobs_file_is_where_launchd_looks() -> None:
    paths = resolve_paths({"HOME": "/Users/USER"}, platform="darwin")
    assert paths.job_file == Path("/Users/USER/Library/LaunchAgents/com.session-ledger.archive.plist")


def test_own_path_settings_are_passed_on(program) -> None:
    env = {"HOME": "/Users/USER", "SESSION_LEDGER_ARCHIVE": "~/My archive", "SESSION_LEDGER_HOME": "data",
           "SESSION_LEDGER_DB": "", "SESSION_LEDGER_DISABLE": "1", "ANTHROPIC_API_KEY": "secret"}
    job = plistlib.loads(archivejob.text(str(program), env))
    assert job["EnvironmentVariables"] == {
        "SESSION_LEDGER_ARCHIVE": "/Users/USER/My archive", "SESSION_LEDGER_HOME": os.path.abspath("data"),
    }


def test_macos_accepts_the_file(isolated, program) -> None:
    file = isolated.root / "job.plist"
    file.write_bytes(archivejob.text(str(program), dict.fromkeys(PATH_SETTINGS, "/a & <b>/ü 🎉")))
    done = subprocess.run(["/usr/bin/plutil", "-lint", str(file)], capture_output=True, text=True, timeout=30,
                          shell=False, check=False)
    assert done.returncode == 0, done.stdout
    assert b"<!DOCTYPE plist" in file.read_bytes() and file.read_bytes().endswith(b"</plist>\n")


# ------------------------------------------------------------------ the command


def test_the_command_prints_the_job(isolated) -> None:
    wrapper = ledger_wrapper(isolated.root)
    done = run_wrapper(wrapper, ["archive-job"], cwd=isolated.root)
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout == archivejob.text(str(wrapper), os.environ)
    assert plistlib.loads(done.stdout)["ProgramArguments"] == [str(wrapper), "archive", "--job"]
    assert set(plistlib.loads(done.stdout)["EnvironmentVariables"]) == set(PATH_SETTINGS)
    assert not isolated.paths.data_dir.exists() and not isolated.paths.job_file.parent.exists()  # writes nothing


def test_a_relative_path_becomes_a_full_one(isolated) -> None:
    wrapper = ledger_wrapper(isolated.root)
    done = subprocess.run([f"./{wrapper.name}", "archive-job"], cwd=wrapper.parent, env=child_env(),
                          capture_output=True, timeout=60, shell=False, check=False)
    assert plistlib.loads(done.stdout)["ProgramArguments"][0] == str(wrapper)


def test_not_from_an_installed_program(isolated) -> None:
    proc = run_cli(["archive-job"])  # python -m session_ledger
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == ("session-ledger archive-job: run the installed session-ledger, "
                           "so that the job gets a path that stays\n")


def test_from_a_program_with_another_name(isolated) -> None:
    other = ledger_wrapper(isolated.root).rename(isolated.root / "bin" / "my-script")
    done = run_wrapper(other, ["archive-job"], cwd=isolated.root)
    assert (done.returncode, done.stdout) == (1, b"") and b"run the installed session-ledger" in done.stderr


def test_a_path_that_does_not_fit_in_the_file(isolated) -> None:
    wrapper = ledger_wrapper(isolated.root)
    done = run_wrapper(wrapper, ["archive-job"], cwd=isolated.root, env={"SESSION_LEDGER_ARCHIVE": "/x/\x01"})
    assert (done.returncode, done.stdout) == (1, b"")
    assert done.stderr == b"session-ledger archive-job: a path has a character that can't be in a job file\n"


# ------------------------------------------------------------------ an installed job

ENV = {"HOME": "/Users/USER"}


def test_the_same_job(program) -> None:
    assert archivejob.difference(archivejob.text(str(program), ENV), str(program), ENV) is None


def test_the_same_program_through_a_link(isolated, program) -> None:
    link = isolated.root / "link" / "session-ledger"
    link.parent.mkdir()
    link.symlink_to(program)
    assert archivejob.difference(archivejob.text(str(link), ENV), str(program), ENV) is None


@pytest.mark.parametrize("data", [b"", b"not a plist", b"bplist00garbage", plistlib.dumps(["a", "list"]),
                                  plistlib.dumps({"Label": "x"}), plistlib.dumps({"ProgramArguments": [1]})])
def test_a_file_that_is_not_the_job(program, data) -> None:
    assert archivejob.difference(data, str(program), ENV) == "the job's file isn't what `session-ledger archive-job` prints"


@pytest.mark.parametrize("change", [
    {"StartCalendarInterval": {"Minute": 18}}, {"RunAtLoad": False}, {"Extra": 1},
    {"EnvironmentVariables": {"SESSION_LEDGER_ARCHIVE": "/elsewhere"}},
])
def test_a_changed_job(program, change) -> None:
    job = plistlib.loads(archivejob.text(str(program), ENV)) | change
    assert archivejob.difference(plistlib.dumps(job), str(program), ENV) == (
        "the job's file isn't what `session-ledger archive-job` prints")


def test_a_job_for_a_program_that_is_gone_or_another_one(isolated, program) -> None:
    data = archivejob.text(str(program), ENV)
    other = ledger_wrapper(isolated.root)
    assert archivejob.difference(data, str(other), ENV) == f"the hourly job runs {program}, not {other}"
    program.unlink()
    assert archivejob.difference(data, str(other), ENV) == f"the hourly job runs {program}, which isn't there"


# ------------------------------------------------------------------ the backup's job (docs/M5.md §4.3)

BACKUP_SETTINGS = (*PATH_SETTINGS, "SESSION_LEDGER_BACKUP")


def test_the_backup_s_job(program) -> None:
    assert plistlib.loads(archivejob.text(str(program), {"PATH": "/x", "HOME": "/Users/USER"}, archivejob.BACKUP)) == {
        "Label": "com.session-ledger.backup",
        "ProgramArguments": [str(program), "backup", "--job"],
        "RunAtLoad": True,
        "StartCalendarInterval": {"Minute": 47},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }


def test_the_backup_s_job_has_a_file_of_its_own() -> None:
    paths = resolve_paths({"HOME": "/Users/USER"}, platform="darwin")
    assert paths.backup_job_file == Path("/Users/USER/Library/LaunchAgents/com.session-ledger.backup.plist")


def test_the_backup_folder_is_only_passed_on_to_the_backup(program) -> None:
    """An archive job that was installed before M5 must stay the same, or `doctor` would warn about it."""
    env = {"HOME": "/Users/USER", "SESSION_LEDGER_BACKUP": "~/My backup", "SESSION_LEDGER_ARCHIVE": "/a"}
    backup = plistlib.loads(archivejob.text(str(program), env, archivejob.BACKUP))
    assert backup["EnvironmentVariables"] == {"SESSION_LEDGER_BACKUP": "/Users/USER/My backup", "SESSION_LEDGER_ARCHIVE": "/a"}
    assert plistlib.loads(archivejob.text(str(program), env))["EnvironmentVariables"] == {"SESSION_LEDGER_ARCHIVE": "/a"}


def test_macos_accepts_the_backup_s_file(isolated, program) -> None:
    file = isolated.root / "job.plist"
    file.write_bytes(archivejob.text(str(program), dict.fromkeys(BACKUP_SETTINGS, "/a & <b>/ü 🎉"), archivejob.BACKUP))
    done = subprocess.run(["/usr/bin/plutil", "-lint", str(file)], capture_output=True, text=True, timeout=30,
                          shell=False, check=False)
    assert done.returncode == 0, done.stdout


def test_the_command_prints_the_backup_s_job(isolated) -> None:
    wrapper = ledger_wrapper(isolated.root)
    done = run_wrapper(wrapper, ["backup-job"], cwd=isolated.root)
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout == archivejob.text(str(wrapper), os.environ, archivejob.BACKUP)
    assert plistlib.loads(done.stdout)["ProgramArguments"] == [str(wrapper), "backup", "--job"]
    assert set(plistlib.loads(done.stdout)["EnvironmentVariables"]) == set(BACKUP_SETTINGS)
    assert not isolated.paths.data_dir.exists() and not isolated.paths.backup_job_file.parent.exists()  # writes nothing


def test_the_backup_s_job_not_from_an_installed_program(isolated) -> None:
    proc = run_cli(["backup-job"])
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr.startswith("session-ledger backup-job: run the installed session-ledger")


def test_what_differs_in_the_backup_s_job(isolated, program) -> None:
    data = archivejob.text(str(program), ENV, archivejob.BACKUP)
    other = ledger_wrapper(isolated.root)
    assert archivejob.difference(data, str(program), ENV, archivejob.BACKUP) is None
    changed = "the job's file isn't what `session-ledger backup-job` prints"
    for wrong in (b"", archivejob.text(str(program), ENV), plistlib.dumps(plistlib.loads(data) | {"RunAtLoad": False})):
        assert archivejob.difference(wrong, str(program), ENV, archivejob.BACKUP) == changed
    assert archivejob.difference(data, str(other), ENV, archivejob.BACKUP) == f"the daily job runs {program}, not {other}"
    program.unlink()
    assert archivejob.difference(data, str(other), ENV, archivejob.BACKUP) == (
        f"the daily job runs {program}, which isn't there")

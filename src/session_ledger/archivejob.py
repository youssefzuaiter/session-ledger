"""The two background jobs: `archive --job` (docs/M4.md §4.2) and `backup --job` (docs/M5.md §4.3).

Only prints a job's text: the user installs it by hand. `doctor` uses `difference`
to compare an installed job with it.
"""

from __future__ import annotations

import os
import plistlib
import sys
from collections.abc import Mapping
from typing import Any, NamedTuple

from session_ledger.config import APP_NAME, BACKUP_JOB_LABEL, JOB_LABEL, expand_home


class Job(NamedTuple):
    label: str
    command: str  # run with `--job`; `<command>-job` prints the job
    often: str  # for the messages
    minute: int
    settings: tuple[str, ...]


# A background job doesn't see the settings of the user's shell, so the ones that name a path go into its file.
_SETTINGS = ("CLAUDE_CONFIG_DIR", "SESSION_LEDGER_HOME", "SESSION_LEDGER_DB", "SESSION_LEDGER_LOG",
             "SESSION_LEDGER_PROJECTS_DIR", "SESSION_LEDGER_ARCHIVE")
ARCHIVE = Job(JOB_LABEL, "archive", "hourly", 17, _SETTINGS)
BACKUP = Job(BACKUP_JOB_LABEL, "backup", "daily", 47, (*_SETTINGS, "SESSION_LEDGER_BACKUP"))


def _job(program: str, env: Mapping[str, str], job: Job) -> dict[str, Any]:
    settings = {name: os.path.abspath(expand_home(env[name], env)) for name in job.settings if env.get(name)}
    return {
        "Label": job.label,
        "ProgramArguments": [program, job.command, "--job"],
        **({"EnvironmentVariables": settings} if settings else {}),
        "RunAtLoad": True,
        "StartCalendarInterval": {"Minute": job.minute},  # every hour; a run missed during sleep happens on waking
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": os.devnull,
        "StandardErrorPath": os.devnull,
    }


def text(program: str, env: Mapping[str, str], job: Job = ARCHIVE) -> bytes:
    """The job's file. Raises ValueError if a path holds a character XML can't."""
    return plistlib.dumps(_job(program, env, job), sort_keys=False)


def _is_program(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def difference(data: bytes, argv0: str, env: Mapping[str, str], job: Job = ARCHIVE) -> str | None:
    """What is wrong with an installed job, or None if it is the one this program would print."""
    changed = f"the job's file isn't what `{APP_NAME} {job.command}-job` prints"
    try:
        found = plistlib.loads(data)
        program = found["ProgramArguments"][0]
    except Exception:  # plistlib raises many kinds for a damaged file
        return changed
    if not isinstance(program, str):
        return changed
    if not _is_program(program):
        return f"the {job.often} job runs {program}, which isn't there"
    if os.path.realpath(program) != os.path.realpath(argv0):
        return f"the {job.often} job runs {program}, not {argv0}"
    return None if found == _job(program, env, job) else changed


def main(argv0: str, job: Job = ARCHIVE) -> int:
    """`session-ledger archive-job` and `backup-job`. Writes no file and logs nothing."""
    def _stop(message: str) -> int:
        sys.stderr.write(f"{APP_NAME} {job.command}-job: {message}\n")
        return 1

    program = os.path.abspath(argv0)
    if os.path.basename(program) != APP_NAME or not _is_program(program):
        return _stop(f"run the installed {APP_NAME}, so that the job gets a path that stays")
    try:
        data = text(program, os.environ, job)
    except ValueError:
        return _stop("a path has a character that can't be in a job file")
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except OSError as exc:
        return _stop(f"cannot write to stdout ({type(exc).__name__})")
    return 0

"""Run the hook commands as real, guarded subprocesses.

`run_hook` runs `session_ledger.__main__` the way `python -m session_ledger`
does, after the isolation guard prelude, so stdout/stderr bytes and the exit
code are real. `inject` is extra Python executed first, used to monkeypatch a
function to raise; production code has no test hooks.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gitrepo import SETUP_ENV
from helpers import child_env, python_argv

from session_ledger.config import DEDUP_WINDOW_MS

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "payloads"
RUN_MAIN = "import runpy\nrunpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
LOG_LINE_RE = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (DEBUG|INFO|WARN|ERROR) (\S+) (\S+) (\S+)(?: (.*))?$"


@dataclass(frozen=True)
class HookRun:
    returncode: int
    stdout: bytes
    stderr: bytes
    wall_ms: float

    @property
    def silent_and_zero(self) -> bool:
        return (self.returncode, self.stdout, self.stderr) == (0, b"", b"")


def hook_argv(cmd: str, args: tuple[str, ...] = (), inject: str | None = None) -> list[str]:
    return python_argv((inject or "") + "\n" + RUN_MAIN, cmd, *args)


def hook_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Child env: the test's isolated env, git config isolation, then `extra`."""
    env = {**SETUP_ENV}
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        env.pop(name)
    env.update(extra or {})
    return child_env(env)


def run_hook(
    cmd: str,
    stdin: bytes | int = b"",
    *,
    env: Mapping[str, str] | None = None,
    args: tuple[str, ...] = (),
    inject: str | None = None,
    timeout: float = 30.0,
) -> HookRun:
    """Run one hook; `stdin` is the payload bytes, or an fd / subprocess constant.

    The wait is a blocking `communicate()` with a kill timer as the timeout, not
    `subprocess.run(timeout=...)`: with a timeout, Popen.wait polls with sleeps of
    up to 50 ms, which would add up to 50 ms to `wall_ms` (the hook closes its
    pipes at startup, so polling starts long before it exits).
    """
    argv = hook_argv(cmd, args, inject)
    payload = stdin if isinstance(stdin, bytes) else None
    started = time.monotonic()
    proc = subprocess.Popen(
        argv,
        env=hook_env(env),
        stdin=subprocess.PIPE if payload is not None else stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    killed = threading.Event()

    def _kill() -> None:
        killed.set()
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    try:
        out, err = proc.communicate(input=payload)
    finally:
        timer.cancel()
    wall_ms = (time.monotonic() - started) * 1000
    if killed.is_set():
        raise subprocess.TimeoutExpired(argv, timeout, out, err)
    return HookRun(proc.returncode, out, err, wall_ms)


def fixture_payload(name: str, home: Path, **override: Any) -> bytes:
    """A CP0 fixture with `/Users/USER` mapped to `home`; an override of None deletes the key."""
    raw = (FIXTURES / name).read_bytes().replace(b"/Users/USER", str(home).encode())
    doc = json.loads(raw)
    for key, value in override.items():
        if value is None:
            doc.pop(key, None)
        else:
            doc[key] = value
    return json.dumps(doc).encode()


def wait_for_fresh_dedup_window(max_offset_ms: int = 200) -> None:
    """Sleep until just after a DEDUP_WINDOW_MS boundary, so a burst of runs shares one window."""
    offset = (time.time_ns() // 1_000_000) % DEDUP_WINDOW_MS
    if offset > max_offset_ms:
        time.sleep((DEDUP_WINDOW_MS - offset + 20) / 1000)


def read_rows(db_path: Path, sql: str = "SELECT * FROM events ORDER BY occurred_ms, id") -> list[dict[str, Any]]:
    """Rows from the ledger, read-only; [] if the DB or table doesn't exist."""
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = conn.execute(sql)
    except sqlite3.OperationalError:
        return []
    else:
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def log_lines(log_path: Path) -> list[str]:
    return log_path.read_text().split("\n")[:-1] if log_path.exists() else []


def spool_files(spool_dir: Path) -> list[Path]:
    return sorted(p for p in spool_dir.glob("*.json")) if spool_dir.is_dir() else []


def project_env(repo: Path, **extra: str) -> dict[str, str]:
    return {"CLAUDE_PROJECT_DIR": str(repo), "CLAUDE_CODE_ENTRYPOINT": "cli", **extra}


def realpath(path: Path | str) -> str:
    return os.path.realpath(path)


def run_cli(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 60.0,
    input: str | None = None,
    stdin: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `python -m session_ledger <args>` as a guarded subprocess (non-hook commands).

    stdin is `input` when given, else the fd `stdin`, else /dev/null.
    """
    return subprocess.run(
        python_argv(RUN_MAIN, *args),
        env=child_env(env),
        cwd=cwd,
        input=input,
        stdin=None if input is not None else (subprocess.DEVNULL if stdin is None else stdin),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        check=False,
    )

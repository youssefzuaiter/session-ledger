"""Temp Claude settings files and a guarded `session-ledger` console script for doctor tests."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from helpers import child_env


def ledger_wrapper(root: Path) -> Path:
    """`<root>/bin/session-ledger`: an absolute, executable entry point that installs the guard first.

    It stands in for the installed console script, so `sys.argv[0]` is the path a
    settings file registers (doctor's executable check compares the two).
    """
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / "session-ledger"
    path.write_text(
        f"#!{sys.executable}\n"
        "import guard; guard.install()\n"
        "from session_ledger.cli import main\n"
        "raise SystemExit(main())\n"
    )
    path.chmod(0o700)
    return path


def run_wrapper(
    wrapper: Path,
    args: Sequence[str],
    *,
    stdin: bytes | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(wrapper), *args],
        input=stdin if stdin is not None else b"",
        env=child_env(env),
        cwd=cwd,
        capture_output=True,
        timeout=timeout,
        shell=False,
        check=False,
    )


def hook_entry(command: str, timeout: int | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"type": "command", "command": command}
    if timeout is not None:
        entry["timeout"] = timeout
    return entry


def write_settings(
    path: Path,
    *,
    start: str | None = None,
    end: str | None = None,
    start_timeout: int | None = 5,
    end_timeout: int | None = None,
    hooks: Mapping[str, Any] | None = None,
) -> Path:
    """Write a settings file registering `start` under SessionStart and `end` under SessionEnd."""
    block: dict[str, Any] = dict(hooks or {})
    if start is not None:
        block["SessionStart"] = [{"hooks": [hook_entry(start, start_timeout)]}]
    if end is not None:
        block["SessionEnd"] = [{"hooks": [hook_entry(end, end_timeout)]}]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": block}, indent=2))
    return path

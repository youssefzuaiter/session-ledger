from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from session_ledger import log
from session_ledger.runkind import RunKind, detect_run_kind

_SPAWN_EVENTS = ("subprocess.Popen", "os.posix_spawn", "os.spawn", "os.fork", "os.exec", "os.system")
_spawns: list[str] = []
_recording = False


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _recording and event in _SPAWN_EVENTS:
        _spawns.append(event)


sys.addaudithook(_audit)


@contextmanager
def no_process_may_start() -> Iterator[None]:
    global _recording
    _spawns.clear()
    _recording = True
    try:
        yield
    finally:
        _recording = False
    assert _spawns == [], f"a process was started: {_spawns}"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"SESSION_LEDGER_RUN_KIND": "headless", "CLAUDE_CODE_ENTRYPOINT": "cli"}, RunKind("headless", "env_override")),
        ({"SESSION_LEDGER_RUN_KIND": "interactive", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, RunKind("interactive", "env_override")),
        ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, RunKind("interactive", "entrypoint")),
        ({"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, RunKind("interactive", "entrypoint")),
        ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, RunKind("headless", "entrypoint")),
        ({}, RunKind("unknown", "none")),
        ({"CLAUDE_CODE_ENTRYPOINT": ""}, RunKind("unknown", "none")),
        ({"CLAUDE_CODE_ENTRYPOINT": "some-future-entrypoint"}, RunKind("unknown", "none")),
        ({"CLAUDE_CODE_ENTRYPOINT": "CLI"}, RunKind("unknown", "none")),
    ],
    ids=["override-headless", "override-interactive", "cli", "desktop", "sdk-cli", "unset", "empty", "unknown-value", "case-sensitive"],
)
def test_t27_run_kind_table(env: dict[str, str], expected: RunKind) -> None:
    with no_process_may_start():
        assert detect_run_kind(env) == expected


def test_t27_invalid_override_falls_through_and_is_logged(tmp_path: Path) -> None:
    log_path = tmp_path / "rk.log"
    log.configure(log_path, "capture-start")
    secret = "s3cret-override-value"
    with no_process_may_start():
        got = detect_run_kind({"SESSION_LEDGER_RUN_KIND": secret, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
        assert got == RunKind("headless", "entrypoint")
        assert detect_run_kind({"SESSION_LEDGER_RUN_KIND": "unknown"}) == RunKind("unknown", "none")
    text = log_path.read_text()
    assert text.count("invalid_run_kind_override") == 2
    assert secret not in text


def test_t27_entrypoint_value_is_never_stored_or_logged(tmp_path: Path) -> None:
    log_path = tmp_path / "rk.log"
    log.configure(log_path, "capture-start")
    value = "weird-entrypoint-value-xyz"
    got = detect_run_kind({"CLAUDE_CODE_ENTRYPOINT": value})
    assert value not in repr(got)
    assert not log_path.exists() or value not in log_path.read_text()


def test_t27_no_ps_subprocess_even_with_ps_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "ps-was-called"
    ps = bin_dir / "ps"
    ps.write_text(f"#!/bin/sh\n: > '{marker}'\n")
    ps.chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    with no_process_may_start():
        for env in ({}, {"CLAUDE_CODE_ENTRYPOINT": "cli"}, dict(os.environ)):
            detect_run_kind(env)
    assert not marker.exists()

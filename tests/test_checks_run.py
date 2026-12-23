"""Running check commands (docs/M2.md §3.5 Running, D-C6). Commands are only `sys.executable -c …`."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from session_ledger import checks


def _spec(code: str, timeout_s: int = 30, name: str = "t") -> checks.CheckSpec:
    return checks.CheckSpec(name, (sys.executable, "-c", code), timeout_s)


def _run(code: str, cwd: Path, *, timeout_s: int = 30, budget_s: float = 300.0) -> checks.CheckResult:
    return checks.run_check(_spec(code, timeout_s), str(cwd), time.monotonic() + budget_s)


def _gone(pid: int, within_s: float = 3.0) -> bool:
    end = time.monotonic() + within_s
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def project(isolated) -> Path:
    path = isolated.root / "project"
    path.mkdir()
    return path


def test_exit_zero(project: Path) -> None:
    r = _run("print('ok')", project)
    assert (r.exit_code, r.timed_out, r.output_tail, r.error) == (0, False, "ok", None)
    assert r.duration_ms >= 0


def test_a_non_zero_exit_code_is_kept(project: Path) -> None:
    r = _run("import sys; print('boom', file=sys.stderr); sys.exit(3)", project)
    assert (r.exit_code, r.timed_out, r.output_tail) == (3, False, "boom")


def test_stdout_and_stderr_are_kept_together_in_order(project: Path) -> None:
    code = (
        "import sys, time\n"
        "for i in range(3):\n"
        "    print(f'out {i}', flush=True); time.sleep(0.15)\n"
        "    print(f'err {i}', file=sys.stderr, flush=True); time.sleep(0.15)\n"
    )
    assert _run(code, project).output_tail.splitlines() == ["out 0", "err 0", "out 1", "err 1", "out 2", "err 2"]


def test_the_tail_is_the_last_40_lines(project: Path) -> None:
    r = _run("for i in range(100): print(f'line {i}')", project)
    assert r.output_tail.splitlines() == [f"line {i}" for i in range(60, 100)]


def test_the_tail_is_at_most_4096_bytes_cut_between_characters(project: Path) -> None:
    r = _run("for i in range(40): print('é' * 300)", project)
    raw = r.output_tail.encode()
    assert len(raw) <= 4096 and len(raw) >= 4090
    assert set(r.output_tail.replace("\n", "")) == {"é"}


def test_huge_output_is_bounded_and_does_not_hang(project: Path) -> None:
    code = "import sys\nfor i in range(200_000): sys.stdout.write(f'{i:099d}\\n')\nprint('last line')"
    started = time.monotonic()
    r = _run(code, project)
    assert time.monotonic() - started < 20
    assert r.exit_code == 0
    assert r.output_tail.splitlines()[-1] == "last line"
    assert len(r.output_tail.encode()) <= 4096


def test_undecodable_output_is_replaced(project: Path) -> None:
    r = _run("import sys; sys.stdout.buffer.write(b'caf\\xe9\\n')", project)
    assert r.output_tail == "caf�"


def test_it_runs_in_the_given_folder_with_stdin_at_eof(project: Path) -> None:
    code = "import os, sys; print(os.getcwd()); print(repr(sys.stdin.read()))"
    started = time.monotonic()
    r = _run(code, project)
    assert time.monotonic() - started < 10
    assert r.output_tail.splitlines() == [os.path.realpath(project), "''"]


def test_a_program_that_does_not_exist_is_an_error(project: Path) -> None:
    spec = checks.CheckSpec("t", (str(project / "no-such-program"),), 30)
    r = checks.run_check(spec, str(project), time.monotonic() + 60)
    assert r.exit_code is None and not r.timed_out
    assert r.error and r.error.startswith("FileNotFoundError")


def test_a_missing_working_folder_is_an_error(project: Path) -> None:
    r = checks.run_check(_spec("pass"), str(project / "gone"), time.monotonic() + 60)
    assert r.exit_code is None and r.error


def test_a_timeout_kills_the_whole_process_group(project: Path) -> None:
    pidfile = project / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(g.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    r = _run(code, project, timeout_s=1)
    elapsed = time.monotonic() - started
    assert r.timed_out and r.exit_code is None
    assert 0.9 <= elapsed < 4
    assert r.output_tail == "started"
    assert _gone(int(pidfile.read_text()))


def test_a_grandchild_holding_the_pipe_does_not_hold_up_a_finished_check(project: Path) -> None:
    pidfile = project / "grandchild.pid"
    code = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(g.pid))\n"
        "print('tests passed')\n"
    )
    started = time.monotonic()
    r = _run(code, project, timeout_s=30)
    assert time.monotonic() - started < 4
    assert (r.exit_code, r.timed_out, r.output_tail) == (0, False, "tests passed")
    assert _gone(int(pidfile.read_text()))


def test_a_command_that_closes_its_output_still_gets_its_timeout(project: Path) -> None:
    code = "import os, time; os.close(1); os.close(2); time.sleep(60)"
    started = time.monotonic()
    r = _run(code, project, timeout_s=1)
    assert r.timed_out and 0.9 <= time.monotonic() - started < 4


def test_the_budget_can_cut_a_check_short(project: Path) -> None:
    r = _run("import time; time.sleep(30)", project, timeout_s=300, budget_s=1.0)
    assert r.timed_out and r.budget_cut


def test_a_check_that_ends_within_the_budget_is_not_cut(project: Path) -> None:
    r = _run("pass", project, timeout_s=300, budget_s=5.0)
    assert not r.timed_out and not r.budget_cut


def test_tail_text_rules() -> None:
    assert checks.tail_text(b"") == ""
    assert checks.tail_text(b"a\nb\n") == "a\nb"
    assert checks.tail_text(b"a\n\n") == "a\n"
    assert checks.tail_text(b"x" * 5000 + b"\n") == "x" * 4096

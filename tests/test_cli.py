from __future__ import annotations

import pytest
from helpers import run_python

from session_ledger import __version__
from session_ledger.capture import parse_hook_args
from session_ledger.cli import hook_command


def test_python_m_session_ledger_version() -> None:
    code = "import runpy\nrunpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
    result = run_python(code, "--version")
    assert (result.returncode, result.stdout.strip(), result.stderr) == (0, f"session-ledger {__version__}", "")


def test_hook_path_loads_no_command_modules() -> None:
    """The capture path stays lean: list, doctor, reconcile and transcript load only for their commands."""
    code = (
        "import sys, session_ledger.cli, session_ledger.capture\n"
        "print(','.join(sorted(m for m in sys.modules if m.startswith('session_ledger'))))\n"
        "print('argparse' in sys.modules, 'zipfile' in sys.modules)\n"
    )
    proc = run_python(code)
    assert proc.returncode == 0, proc.stderr
    modules, others = proc.stdout.strip().split("\n")
    loaded = set(modules.split(","))
    assert "session_ledger.capture" in loaded
    assert not loaded & {f"session_ledger.{m}" for m in ("listing", "doctor", "reconcile", "transcript")}
    # docs/M2.md MD9; docs/M3.md §8: the start note's modules load only for `start-note`
    assert not loaded & {f"session_ledger.{m}" for m in ("wrap", "wrapctx", "checks", "tasks", "items", "startnote", "text")}
    assert not loaded & {f"session_ledger.{m}" for m in ("archive", "readable", "ledgerfacts", "archivejob")}  # docs/M4.md §8
    assert not loaded & {"session_ledger.backup", "session_ledger.restore", "session_ledger.agefile"}  # docs/M5.md §8
    assert others == "False False"


def test_start_note_loads_no_command_modules() -> None:
    """docs/M3.md §8: it has 600 ms in all, so it never pays for /wrap's modules or argparse."""
    proc = run_python("import sys, session_ledger.cli, session_ledger.startnote\nprint('\\n'.join(sys.modules))\n")
    assert proc.returncode == 0, proc.stderr
    loaded = set(proc.stdout.split("\n"))
    assert {"session_ledger.startnote", "session_ledger.items"} <= loaded
    commands = ("wrap", "wrapctx", "checks", "tasks", "listing", "doctor", "reconcile", "transcript", "archive",
                "readable", "ledgerfacts", "archivejob", "backup", "restore", "agefile")
    assert not loaded & {"argparse", "tomllib", "zipfile", *(f"session_ledger.{m}" for m in commands)}


def test_start_note_is_listed_in_help() -> None:
    code = "import runpy\nrunpy.run_module('session_ledger', run_name='__main__', alter_sys=True)\n"
    proc = run_python(code, "--help")
    assert (proc.returncode, proc.stderr) == (0, "")
    assert "start-note" in proc.stdout


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["start-note"], "start-note"),
        (["--data-dir", "/x", "start-note"], "start-note"),
        (["list", "--project", "start-note"], None),
    ],
)
def test_start_note_is_a_hook_command(argv: list[str], expected: str | None) -> None:
    assert hook_command(argv) == expected


def test_parse_hook_args_for_another_command() -> None:
    got = parse_hook_args(["--data-dir", "/d", "start-note", "--db=/b.db", "--x"], commands=("start-note",))
    assert (got.command, got.data_dir, got.db, got.unknown) == ("start-note", "/d", "/b.db", 1)
    with pytest.raises(ValueError):  # the capture hooks still accept only their own two commands
        parse_hook_args(["start-note"])

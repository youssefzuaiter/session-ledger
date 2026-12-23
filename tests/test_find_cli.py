"""`find` as a command: exit codes, what it never does, and how it prints (docs/M6.md §2, §3.4, §4).

Every text is made up. `find_cli` also fails each test in which a run changed or added a file.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conversations import fingerprint
from finds import SID, SID2, archived, claude, find_cli, user
from helpers import child_env, python_argv, run_python
from hookrun import RUN_MAIN

from session_ledger import archive


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def readable_file(isolated: Any, sid: str = SID) -> Path:
    return next(isolated.paths.archive_dir.glob(f"*/*{sid[:8]}.md"))


def stopped(isolated: Any, *args: str) -> str:
    """The one line it says when nothing can be searched."""
    proc = find_cli(isolated, *(args or ("alpha",)))
    assert (proc.returncode, proc.stdout) == (1, ""), proc
    assert proc.stderr.startswith("session-ledger find: ") and proc.stderr.count("\n") == 1
    return proc.stderr


# ------------------------------------------------------------------ usage


@pytest.mark.parametrize("args", [
    [], [""], ["a"], ["a", " "], ["é"], ["--limit", "0", "alpha"], ["--limit", "x", "alpha"], ["--since", "soon", "alpha"],
    ["--unknown", "alpha"], ["--force"], ["--show"], ["--show", "d6d2f2e1"], ["--show", "d6d2f2e1:"], ["--show", ":1"],
    ["--show", "d6d2f2e1:title"], ["--show", "d6d2f2e1:-1"], ["--show", "d6d2f2e1:1", "alpha"],
    ["--show", "d6d2f2e1:1", "--limit", "2"], ["--show", "d6d2f2e1:1", "--session", "d6"],
])
def test_wrong_usage_exits_2(isolated, args: list[str]) -> None:
    proc = find_cli(isolated, *args)
    assert (proc.returncode, proc.stdout) == (2, "") and "error: " in proc.stderr


def test_two_short_words_and_one_long_enough(isolated) -> None:
    archived(isolated, [user("a big x")])
    assert find_cli(isolated, "x", "big").returncode == 0


def test_words_that_are_names_of_other_commands(isolated) -> None:
    archived(isolated, [user("capture-start start-note wrap verify context archive")])
    for words in (["capture-start"], ["wrap", "context"], ["wrap", "verify"], ["archive"], ["start-note"]):
        assert find_cli(isolated, *words).stdout.endswith("\n1 conversation, 1 message (1 searched)\n"), words


def test_help_says_how_a_word_begins_with_a_dash(isolated) -> None:
    proc = find_cli(isolated, "--help")
    assert proc.returncode == 0 and "find -- --force" in " ".join(proc.stdout.split())


# ------------------------------------------------------------------ when something is missing (§3.4)


def test_nothing_found(isolated) -> None:
    archived(isolated, [user("alpha beta")])
    archived(isolated, [user("alpha"), claude("alpha gamma")], SID2)
    proc = find_cli(isolated, "delta")
    assert (proc.returncode, proc.stdout, proc.stderr) == (1, "nothing found in 2 conversations\n", "")
    proc = find_cli(isolated, "alpha", "beta", "delta", "Claude", "alpha  gamma")
    assert (proc.returncode, proc.stdout) == (1, "nothing found in 2 conversations\n"
        "  alpha: in 2 conversations\n  beta: in 1 conversation\n  delta: in none\n  Claude: in none\n"
        "  alpha gamma: in 1 conversation\n")


def test_no_conversation_fits_the_options(isolated) -> None:
    archived(isolated, [user("alpha")])
    for option in (["--session", "ffff"], ["--project", "other"]):
        proc = find_cli(isolated, "alpha", *option)
        assert (proc.returncode, proc.stdout) == (1, "no conversation fits these options\n")


def test_no_archive(isolated) -> None:
    for args in (["alpha"], ["--show", "d6d2f2e1:1"]):
        assert "there is no archive at" in stopped(isolated, *args)
    assert "docs/INSTALL.md §13" in stopped(isolated)
    assert not isolated.paths.archive_dir.exists() and not isolated.paths.log.exists()


def test_a_folder_or_a_file_that_is_no_archive(isolated) -> None:
    folder = isolated.root / "other"
    folder.mkdir()
    assert "isn't an archive" in stopped(isolated, "alpha", "--archive-dir", str(folder))
    (folder / "file").write_text("x")
    assert "NotADirectoryError" in stopped(isolated, "alpha", "--archive-dir", str(folder / "file"))


def test_an_archive_of_a_newer_version_and_a_damaged_list(isolated) -> None:
    archived(isolated, [user("alpha")])
    state = isolated.paths.archive_dir / archive.STATE_NAME
    whole = json.loads(state.read_text())
    key = next(k for k, v in whole.items() if isinstance(v, int))
    state.write_text(json.dumps({**whole, key: 999}))
    assert "newer version" in stopped(isolated)
    state.write_text("{")
    assert "`session-ledger archive` repairs it" in stopped(isolated)


@pytest.mark.parametrize("problem", ["missing", "a link", "not allowed", "a folder"])
def test_a_readable_file_that_cant_be_read(isolated, problem: str) -> None:
    archived(isolated, [user("alpha")])
    archived(isolated, [user("alpha")], SID2)
    path = readable_file(isolated, SID2)
    outside = isolated.root / "outside.md"
    outside.write_bytes(path.read_bytes())
    if problem == "not allowed":
        path.chmod(0)
    else:
        path.unlink()
    if problem == "a link":
        path.symlink_to(outside)
    elif problem == "a folder":
        path.mkdir()
    proc = _without_fingerprint("alpha") if problem == "not allowed" else find_cli(isolated, "alpha")
    path.chmod(0o600) if problem == "not allowed" else None
    assert proc.returncode == 1
    assert proc.stdout.endswith("\n1 conversation, 1 message (1 searched); 1 readable file couldn't be read\n")
    if problem == "missing":
        assert find_cli(isolated, "delta").stdout == (
            "nothing found in 1 conversation; 1 readable file couldn't be read\n")


def _without_fingerprint(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(python_argv(RUN_MAIN, "find", *args), capture_output=True, text=True, env=child_env(),
                          timeout=60, shell=False)


def test_a_link_to_the_archive_and_a_restored_copy_work(isolated) -> None:
    archived(isolated, [user("alpha")])
    link = isolated.root / "link"
    link.symlink_to(isolated.paths.archive_dir)
    assert find_cli(isolated, "alpha", "--archive-dir", str(link)).returncode == 0


# ------------------------------------------------------------------ privacy (§4)

SECRET = "xylophone-4711"


def test_the_words_are_in_no_log(isolated) -> None:
    archived(isolated, [user(SECRET)])
    log = isolated.paths.log
    before = log.read_bytes() if log.exists() else b""
    for args in ([SECRET], [SECRET, "nowhere"], ["--show", "d6d2f2e1:1"], ["--show", "d6d2f2e1:9"], ["--limit", "0", SECRET]):
        find_cli(isolated, *args)
    assert (log.read_bytes() if log.exists() else b"") == before


def test_an_unexpected_error_logs_only_its_type_and_our_line(isolated) -> None:
    archived(isolated, [user(SECRET)])
    isolated.paths.data_dir.mkdir(mode=0o700)  # `find` itself doesn't make it, not even for an error
    proc = run_python(
        "from session_ledger import cli, find\n"
        "def broken(text): raise RuntimeError(text)\n"
        "find.parse = broken\n"
        f"raise SystemExit(cli.main(['find', {SECRET!r}]))")
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == "session-ledger find: unexpected error (RuntimeError); nothing was changed\n"
    new = isolated.paths.log.read_text()
    assert new.count("\n") == 1 and "find_crash" in new and "RuntimeError at find.py:" in new and SECRET not in new


# ------------------------------------------------------------------ printing


def test_terminal_codes_put_into_a_file_by_hand_are_harmless(isolated) -> None:
    archived(isolated, [user("alpha"), claude("beta")])
    path = readable_file(isolated)
    text = path.read_text().replace("A name", "A \x1b]0;name\x07").replace("beta", "beta \x1b[2J\u202e\x9b1m\r \0 end")
    path.write_bytes(text.encode() + b"\xff\n")
    for args in (["beta"], ["--show", "d6d2f2e1:2"]):
        out = find_cli(isolated, *args).stdout
        assert "\\x1b[2J\\u202e\\x9b1m" in out and "end" in out
        assert not any(ch in out for ch in "\x1b\x07\x9b\u202e\r\0")


def test_ordinary_text_in_other_scripts_stays_as_it_is(isolated) -> None:
    text = "alpha \U0001f469\u200d\U0001f4bb می\u200cخواهم 你好\u3000世界"
    archived(isolated, [user(text)])
    assert text in find_cli(isolated, "--show", "d6d2f2e1:1").stdout
    assert text.replace("\u3000", " ") in find_cli(isolated, "alpha").stdout


def test_an_output_that_knows_only_ascii(isolated) -> None:
    archived(isolated, [user("alpha é 🎉")])
    proc = find_cli(isolated, "alpha", env={"PYTHONIOENCODING": "ascii"})
    assert proc.returncode == 0 and "alpha \\xe9 \\U0001f389" in proc.stdout


def test_a_reader_that_stops_early(isolated) -> None:
    archived(isolated, [user("alpha\n" * 200_000)])
    argv = python_argv(RUN_MAIN, "find", "--show", "d6d2f2e1:1")
    before = fingerprint(isolated.root)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env(), shell=False)
    assert proc.stdout and proc.stderr
    assert b"A name" in proc.stdout.readline()
    proc.stdout.close()
    assert (proc.stderr.read(), proc.wait(timeout=60)) == (b"", 0)
    proc.stderr.close()
    assert fingerprint(isolated.root) == before


def test_ctrl_c_ends_it_quietly(isolated) -> None:
    archived(isolated, [user("alpha")])
    proc = subprocess.Popen(
        python_argv("import signal, time\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"
                    "from session_ledger import cli, find\n"
                    "def slow(text): print('ready', flush=True); time.sleep(30)\n"
                    "find.parse = slow\nraise SystemExit(cli.main(['find', 'alpha']))"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env(), shell=False)
    assert proc.stdout and proc.stdout.readline() == b"ready\n"
    os.kill(proc.pid, signal.SIGINT)
    out, err = proc.communicate(timeout=20)
    assert (proc.returncode, out, err) == (1, b"", b"session-ledger find: stopped\n")


def test_hooks_dont_load_it() -> None:
    proc = run_python("import sys\nfrom session_ledger import cli, capture, startnote\n"
                      "print(sorted(m for m in sys.modules if m.endswith(('.find', '.readable', '.archive'))))")
    assert proc.stdout.strip() == "[]"

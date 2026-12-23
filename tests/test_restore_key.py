"""M5-CP-B: asking for the secret key (docs/M5.md §2, §4.2, §7).

The key must never be shown, stored or passed as an argument, also when it is mistyped.
"""

from __future__ import annotations

import subprocess

import pytest
from agekeys import age, both_kinds, fake_age, keys, other_keys  # noqa: F401
from backups import backup_once, small_world
from conversations import fingerprint
from helpers import child_env, python_argv
from hookrun import RUN_MAIN
from restores import Typed, restore_cli, restore_once
from terminal import PROMPT, Shown

from session_ledger import agefile, doctor
from session_ledger.deadline import now_ms

PREFIX = "AGE-SECRET-KEY-"  # the new kind has PQ- after it


def no_part_of_the_key(text: str, secret: str | None = None) -> None:
    body = (secret or keys().secret)[-58:]
    assert not any(body[i:i + 6].lower() in text.lower() for i in range(len(body) - 5)), "a part of the key is shown"


# ------------------------------------------------------------------ what was typed


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s,
        lambda s: s.lower(),
        lambda s: s.removeprefix(PREFIX),
        lambda s: s.removeprefix(PREFIX).lower(),
        lambda s: s[-59:],  # what a double-click selects. The key's checksum shows of which kind it is
        lambda s: s[-59:].lower(),
        lambda s: f"  {s}\t\r",
        lambda s: " ".join(s[i:i + 4] for i in range(0, len(s), 4)),
        lambda s: s.replace("-", "\u2011"),  # some programs turn hyphens into longer ones
        lambda s: s.replace("AGE-", "\u200bAGE-"),
        lambda s: f"My key: {s}",
        lambda s: s + s,  # pasted twice
        lambda s: s.replace("SECRET", "SECERT"),  # the beginning is always the same, so a mistake there doesn't matter
    ],
)
def test_a_key_is_completed(change) -> None:
    assert agefile.complete_secret_key(change(keys().secret)) == keys().secret


def _swap(text: str, index: int) -> str:
    return text[:index] + ("Q" if text[index] != "Q" else "P") + text[index + 1:]


@pytest.mark.parametrize(
    ("change", "sentence"),
    [
        (lambda s: "", "Nothing was entered."),
        (lambda s: "  -- ", "Nothing was entered."),
        (lambda s: keys().public, "This is the public key. The secret one begins with AGE-SECRET-KEY-."),
        (lambda s: keys().public[:50], "This is the public key. The secret one begins with AGE-SECRET-KEY-."),
        (lambda s: s[:-15], "This isn't a complete key: 15 characters are missing. Select its whole line with a triple-click."),
        (lambda s: s[:-1], "This isn't a complete key: 1 character is missing. Select its whole line with a triple-click."),
        (lambda s: s.removeprefix(PREFIX)[:-19], "This isn't a complete key: 19 characters are missing. "
                                                 "Select its whole line with a triple-click."),
        (lambda s: s[-59:-19], "This isn't a complete key: 19 characters are missing. "
                               "Select its whole line with a triple-click."),
        (lambda s: s + "Q", "This is 1 character longer than a key."),
        (lambda s: s + "QQQ", "This is 3 characters longer than a key."),
        (lambda s: s[:-1] + "O", "This has a character that never occurs in a key. "
                                 "There is no B, I or O in one: look for 8, L or 0 instead."),
        (lambda s: s[:30] + "1" + s[31:], "This has a character that never occurs in a key. "
                                          "There is only one 1, at the beginning: look for L instead."),
        (lambda s: s[:30] + "é" + s[31:], "This has a character that never occurs in a key."),
        (lambda s: _swap(s, 40), "There is a typing mistake somewhere in this key."),
        (lambda s: _swap(s, 73), "There is a typing mistake somewhere in this key."),
        (lambda s: s[:40] + s[41] + s[40] + s[42:] if s[40] != s[41] else _swap(s, 40),
         "There is a typing mistake somewhere in this key."),
    ],
)
def test_what_is_wrong_is_said_in_plain_words(change, sentence: str) -> None:
    with pytest.raises(agefile.AgeError) as info:
        agefile.complete_secret_key(change(keys().secret))
    assert info.value.code == "bad_secret" and str(info.value) == sentence


# ------------------------------------------------------------------ in the terminal


@pytest.fixture
def backed_up(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)


def refused_quietly(isolated, code: str) -> None:
    """A refusal is on the screen already: an ordinary line, so `doctor` doesn't warn about it for a day."""
    lines = [line.split(" ", 1)[1] for line in isolated.paths.log.read_text().splitlines() if " restore " in line]
    assert lines == [f"INFO restore - restore_refused code={code}"]
    assert doctor.check_errors(isolated.paths.log, now_ms()).status == doctor.PASS


def clean(isolated, shown: Shown, *, secret: str | None = None) -> None:
    """Nothing of the key anywhere, and the terminal is as before."""
    no_part_of_the_key(shown.everything, secret)
    assert shown.echo and not shown.left_over
    body = (secret or keys().secret)[-58:-39].encode()
    for path in isolated.root.rglob("*"):
        if path.is_file():
            assert body.lower() not in path.read_bytes().lower(), path


def test_asked_again_until_it_is_right(isolated, backed_up) -> None:
    secret = keys().secret
    shown = restore_cli(isolated, ["--check"], [f"{secret[:-15]}\r", f"{_swap(secret, 40)}\r", f"{secret.lower()}\r"])
    assert (shown.returncode, shown.stderr) == (0, "") and "7 files can be restored" in shown.stdout
    assert shown.screen.replace("\r\n", "\n") == (
        f"{PROMPT}\nThis isn't a complete key: 15 characters are missing. Select its whole line with a triple-click.\n"
        f"{PROMPT}\nThere is a typing mistake somewhere in this key.\n"
        f"{PROMPT}\nThe key is right. Opening 7 files...\n")
    clean(isolated, shown)


def test_three_tries(isolated, backed_up) -> None:
    before = fingerprint(isolated.paths.data_dir)
    shown = restore_cli(isolated, ["--to", str(isolated.root / "Restored")],
                        ["\r", f"{other_keys().secret}\r", f"{other_keys().secret}\r"])
    assert (shown.returncode, shown.stdout) == (1, "")
    assert shown.stderr == "session-ledger restore: stopped after three tries; nothing was written\n"
    assert shown.screen.count("This key is complete, but it doesn't open this backup.") == 2
    assert not (isolated.root / "Restored").exists()
    clean(isolated, shown, secret=other_keys().secret)
    after = fingerprint(isolated.paths.data_dir)
    assert {n for n in after if after[n] != before.get(n)} <= {"ledger.log"}
    refused_quietly(isolated, "three_tries")


def test_the_right_key_after_another_one(isolated, backed_up) -> None:
    typed = Typed(other_keys().secret, keys().secret)
    report = restore_once(isolated, typed=typed)
    assert (report.opened, report.list_problem, report.complete) == (7, None, True)
    assert typed.said == ["This key is complete, but it doesn't open this backup.", "The key is right. Opening 7 files..."]


def test_an_impatient_second_paste_stays_hidden(isolated, backed_up) -> None:
    secret = keys().secret
    shown = restore_cli(isolated, ["--check"], [f"{secret}\r{secret}\r{secret}"])
    assert shown.returncode == 0 and shown.screen.count(PROMPT) == 1
    clean(isolated, shown)


def test_the_rest_of_a_paste_isn_t_the_next_answer(isolated, backed_up) -> None:
    secret = keys().secret
    shown = restore_cli(isolated, ["--check"], ["some\rother\rlines\r", f"{secret}\r"])
    assert shown.returncode == 0 and shown.screen.count("characters are missing") == 1
    clean(isolated, shown)


@pytest.mark.parametrize(
    "typed",
    [lambda s: f"{s[:20]}QQ\x7f\b{s[20:]}\r", lambda s: f"nonsense\x15{s}\r", lambda s: f"{s}\x04"],
    ids=["backspace", "Ctrl+U", "Ctrl+D at the end"],
)
def test_typing_mistakes_can_be_taken_back(isolated, backed_up, typed) -> None:
    shown = restore_cli(isolated, ["--check"], [typed(keys().secret)])
    assert shown.returncode == 0 and shown.screen.count(PROMPT) == 1
    clean(isolated, shown)


def test_the_public_key_by_mistake(isolated, backed_up) -> None:
    """One of the new kind is longer than the 1,024 characters a terminal holds in one line."""
    shown = restore_cli(isolated, ["--check"], [f"{keys().public}\r", f"{keys().secret}\r"])
    assert shown.returncode == 0 and shown.screen.count("This is the public key.") == 1 and shown.screen.count(PROMPT) == 2
    clean(isolated, shown)


def test_all_three_lines_of_age_keygen(isolated, backed_up) -> None:
    text = f"# created: 2026-12-19T12:00:00+01:00\r# public key: {keys().public}\r{keys().secret}\r"
    shown = restore_cli(isolated, ["--check"], [text])
    assert shown.returncode == 0 and shown.screen.count(PROMPT) == 1
    clean(isolated, shown)


@pytest.mark.parametrize(("typed", "message"), [("\x03", "stopped"), ("\x04", "stopped"), ("AGE-SECRET\x03", "stopped")])
def test_ctrl_c_and_ctrl_d(isolated, backed_up, typed: str, message: str) -> None:
    shown = restore_cli(isolated, ["--check"], [typed])
    assert (shown.returncode, shown.stdout, shown.stderr) == (1, "", f"session-ledger restore: {message}; nothing was written\n")
    assert shown.echo and not shown.left_over
    refused_quietly(isolated, "stopped")


def test_ctrl_c_while_it_works(isolated, backed_up) -> None:
    """The files that were finished stay, and nothing unfinished."""
    target, count = isolated.root / "Restored", isolated.root / "count"
    program = fake_age(isolated.root / "bin", f'echo x >> {count}\n[ "$(wc -l < {count})" -gt 4 ] && echo begun && exec sleep 30\n'
                                              f'exec {age()} "$@"')
    inject = (f"from session_ledger import agefile\nfrom pathlib import Path\nagefile.find = lambda: Path({str(program)!r})\n"
              "real = agefile.decrypt\n"
              "def decrypt(*args):\n"
              f"    if Path({str(count)!r}).exists() and Path({str(count)!r}).read_text().count('x') == 4:\n"
              "        open('/dev/tty', 'w').write('now')\n"
              "    return real(*args)\n"
              "agefile.decrypt = decrypt\n")
    shown = restore_cli(isolated, ["--to", str(target)], target=target, inject=inject, later=("now", "\x03"))
    assert (shown.returncode, shown.stdout) == (1, "")
    assert shown.stderr.startswith("session-ledger restore: stopped; the files written so far stay in /")
    files = [p for p in target.rglob("*") if p.is_file()]
    assert len(files) == 3 and not [p for p in files if p.name.startswith(".session-ledger-tmp-")]
    clean(isolated, shown)


def test_without_a_terminal(isolated, backed_up) -> None:
    """As when Claude runs it, or a job. A key on stdin isn't taken."""
    proc = subprocess.run(
        python_argv(RUN_MAIN, "restore", "--check"), input=keys().secret, env=child_env(), capture_output=True, text=True,
        timeout=60, shell=False, check=False, start_new_session=True,
    )
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == ("session-ledger restore: the secret key has to be typed in, so run this yourself in the Terminal app; "
                           "nothing was written\n")
    refused_quietly(isolated, "no_terminal")


def test_the_key_in_no_argument_or_variable(isolated, backed_up) -> None:
    """Looked at from inside the program that gets it."""
    seen = isolated.root / "seen"
    program = fake_age(isolated.root / "bin", f'{{ echo "$@"; env; }} >> {seen}\nexec {age()} "$@"')
    inject = f"from session_ledger import agefile\nfrom pathlib import Path\nagefile.find = lambda: Path({str(program)!r})\n"
    shown = restore_cli(isolated, ["--check"], inject=inject)
    assert shown.returncode == 0 and seen.read_text().count("-d -i - ") == 8
    clean(isolated, shown)


def test_an_unexpected_error_is_one_line(isolated, backed_up) -> None:
    inject = ("from session_ledger import agefile\n"
              "def bad(age, secret, *rest): raise RuntimeError(secret)\n"
              "agefile.decrypt = bad\n")
    shown = restore_cli(isolated, ["--check"], inject=inject)
    assert (shown.returncode, shown.stdout) == (1, "")
    assert shown.stderr == "session-ledger restore: unexpected error (RuntimeError); the backup wasn't changed\n"
    assert "restore_crash RuntimeError at " in isolated.paths.log.read_text()
    clean(isolated, shown)

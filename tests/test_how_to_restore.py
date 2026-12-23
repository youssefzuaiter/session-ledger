"""M5-CP-B: `HOW TO RESTORE.txt` works on its own, with `age` and without session-ledger (docs/M5.md §3.1, §4.2, §7).

The commands are taken out of the text and pasted into a real shell in a made-up terminal.
"""

from __future__ import annotations

import os
import pwd
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from agekeys import STARTS, age, both_kinds, keys, opens, other_keys  # noqa: F401
from backups import LIST, backup_once, by_path, name_of, opened, small_world, the_list
from conversations import MARKER, SID, SID2, fingerprint
from restores import change_list, restore_cli, restored, spoil
from terminal import SHELLS, in_shell
from test_restore_key import _swap, no_part_of_the_key

from session_ledger import backup

ROOT = Path(__file__).resolve().parents[1]
NAME = "HOW TO RESTORE.txt"
TEXT = ROOT / "src" / "session_ledger" / "how-to-restore.txt"


def blocks() -> list[str]:
    """The commands: the paragraphs that are indented by four spaces."""
    parts = TEXT.read_text().split("\n\n")
    return ["\n".join(line[4:] for line in part.strip("\n").split("\n")) for part in parts if part.strip("\n").startswith("    ")]


def block(begins: str) -> str:
    (found,) = [b for b in blocks() if b.startswith(begins)]
    return found


def asked(secret: str, then: str) -> list[tuple[str, str]]:
    """The first command on its own, then the key at its hidden prompt."""
    return [(block("read -rs KEY") + "\n", "\n"), (secret + "\n", "ready> "), (block("(") + "\n", then), ("echo over$?\n", "over0")]


@pytest.fixture
def copy(isolated) -> Path:
    """Only a copy of the backup folder, as on another computer."""
    small_world(isolated)
    backup_once(isolated)
    folder = isolated.root / "Downloads" / "Claude backup"
    shutil.copytree(isolated.paths.backup_dir, folder)
    return folder


def key_is_nowhere(isolated, screen: str) -> None:
    no_part_of_the_key(screen)
    for path in isolated.root.rglob("*"):
        assert not path.is_file() or keys().secret[15:40].encode() not in path.read_bytes(), path


# ------------------------------------------------------------------ the commands


@pytest.mark.parametrize("shell", SHELLS)
def test_everything_by_hand(isolated, copy, shell: str) -> None:
    expected, before = by_path(isolated), fingerprint(copy)
    screen = in_shell(shell, copy, asked(keys().secret, "Finished. The files are in /"))
    target = isolated.home / "Restored"
    assert restored(target) == expected and len(expected) == 7
    assert screen.count("Not whole: ") == screen.count("Not whole: $file")  # only in the pasted command
    assert screen.count("Skipped: ") == screen.count("Skipped: $file")
    assert all(p.stat().st_mode & 0o077 == 0 for p in (target, *target.rglob("*")))
    assert fingerprint(copy) == before
    key_is_nowhere(isolated, screen)


@pytest.mark.parametrize("shell", SHELLS)
def test_damaged_files_and_bad_paths_by_hand(isolated, copy, shell: str) -> None:
    lines, bad = the_list(isolated), name_of(SID, "zip")
    change_list(isolated, lambda lines: {**lines, name_of(SID2, "zip"): lines[name_of(SID2, "zip")]._replace(path="../../evil.zip")})
    shutil.copy(isolated.paths.backup_dir / LIST, copy / LIST)
    spoil(copy / bad)
    screen = in_shell(shell, copy, asked(keys().secret, "Finished. The files are in /"))
    assert f"Not whole: {lines[bad].path}" in screen and "Skipped: ../../evil.zip" in screen
    assert not list(isolated.root.rglob("evil.zip"))
    good = restored(isolated.home / "Restored")
    assert len(good) == 6 and all(good[path] == data for path, data in by_path(isolated).items()
                                  if path in good and path != lines[bad].path)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_wrong_key_by_hand(isolated, copy, shell: str) -> None:
    """Nothing is created, so the same commands work when they are repeated with the right key."""
    steps = [*asked(other_keys().secret, "age:")[:3], ("echo over\n", "over\r\n")]
    in_shell(shell, copy, steps)
    assert not (isolated.home / "Restored").exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_one_file_by_hand(isolated, copy, shell: str) -> None:
    """Scenario B5 of the trial."""
    name = name_of(SID, "zip")
    lines = block("printf").split("\n")
    assert len(lines) == 2
    screen = in_shell(shell, copy, [
        *asked(keys().secret, "")[:2], (lines[0] + "\n", "Claude archive/Index.md"),
        (lines[1].replace("NAME.age", name) + "\n", "ready> "), ("echo over$?\n", "over0"),
    ])
    (made,) = [p for p in isolated.home.rglob("*.zip")]
    assert made.read_bytes() == opened(isolated)[name]
    assert f"{name}\tClaude archive/" in screen and keys().public[:30] not in screen  # the list shows only names
    key_is_nowhere(isolated, screen)


TYPED = {
    "small letters": str.lower,
    "without its beginning": lambda s: s.removeprefix("AGE-SECRET-KEY-"),
    "with spaces": lambda s: " ".join(s[i:i + 4] for i in range(0, len(s), 4)),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("change", TYPED.values(), ids=TYPED.keys())
def test_the_key_is_tidied(isolated, copy, shell: str, change) -> None:
    """Trial B5: as typed from paper. It says how long the key is then, without showing it."""
    names = block("printf").split("\n")[0]
    screen = in_shell(shell, copy, [*asked(change(keys().secret), "")[:2], (names + "\n", "Claude archive/Index.md")])
    assert f"{len(keys().secret)} characters" in screen.replace("${#KEY} characters", "")
    key_is_nowhere(isolated, screen)


MISTAKES = {
    "another window": (None, "no identities found"),
    "nothing typed": (lambda s: "", "unknown identity type"),
    "the first 1 typed as I": (lambda s: s[:-59] + "I" + s[-58:], "unknown identity type"),
    "a wrong character": (lambda s: _swap(s, 40), "invalid checksum"),
    "a missing character": (lambda s: s[:40] + s[41:], "invalid checksum"),
    "an O for a zero": (lambda s: s[:40] + "O" + s[41:], "invalid character"),
    "another key": (lambda s: other_keys().secret, "no identity matched"),
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(("change", "message"), MISTAKES.values(), ids=MISTAKES.keys())
def test_what_age_says_is_explained(isolated, copy, shell: str, change, message: str) -> None:
    """Trial B5: the message `age` really gives for each mistake is in the text, with what to do."""
    names = block("printf").split("\n")[0]
    first = [] if change is None else asked(change(keys().secret), "")[:2]
    screen = in_shell(shell, copy, [*first, (names + "\n", message)])
    assert "Claude archive/Index.md" not in screen
    assert message in " ".join(TEXT.read_text().split())
    key_is_nowhere(isolated, screen)


@pytest.mark.parametrize("shell", SHELLS)
def test_only_the_last_59_characters(isolated, copy, both_kinds: str, shell: str) -> None:
    """The commands add the old kind's beginning. For the new kind the text says to type PQ- first."""
    names = block("printf").split("\n")[0]
    steps = [*asked(keys().secret[-59:], "")[:2], (names + "\n", "Claude archive/Index.md" if both_kinds == "old" else "invalid checksum")]
    if both_kinds == "new":
        steps += [*asked("PQ-" + keys().secret[-59:], "")[:2], (names + "\n", "Claude archive/Index.md")]
    key_is_nowhere(isolated, in_shell(shell, copy, steps))


def test_the_commands_for_windows(isolated, copy) -> None:
    """Their `age` part, run here, since the same program runs there."""
    (isolated.home / "key.txt").write_text(keys().secret + "\n")
    name = name_of(SID, "zip")
    lines = block('age -d -i "$HOME\\key.txt"').split("\n")
    for line in lines:
        argv = shlex.split(line.replace("$HOME\\", f"{isolated.home}/").replace("NAME.age", name))
        assert argv[0] == "age"
        assert subprocess.run([str(age()), *argv[1:]], cwd=copy, capture_output=True, timeout=30, check=False).returncode == 0
    contents = {p.suffix: p.read_bytes() for p in isolated.home.iterdir() if p.name != "key.txt"}
    assert len(lines) == 2 and contents == {".txt": opens(copy / LIST), ".zip": opened(isolated)[name]}


def test_the_command_of_session_ledger(isolated, copy) -> None:
    argv = shlex.split(block("session-ledger restore").replace("$HOME", str(isolated.home)))
    assert argv[:2] == ["session-ledger", "restore"]
    target = isolated.home / "Restored"
    shown = restore_cli(isolated, argv[2:], target=target, folder=copy, cwd=copy)
    assert shown.returncode == 0 and restored(target) == by_path(isolated)


# ------------------------------------------------------------------ the text


def test_what_it_says() -> None:
    text = " ".join(TEXT.read_text().split())
    for wanted in ("brew install age", "winget install FiloSottile.age", "more than one ZIP file", "AGE-SECRET-KEY-",
                   "Don't save the secret key or the opened files in this folder", "index.age",
                   "in one terminal window", "It should then say: 74 characters, or 77 for a key with PQ- in it",
                   *STARTS.values(), "age 1.3 or newer", "future quantum computer"):
        assert wanted in text, wanted


def test_it_is_plain_and_names_nobody() -> None:
    data = TEXT.read_bytes()
    assert data.isascii() and b"\r" not in data and data.endswith(b"\n") and max(map(len, data.split(b"\n"))) <= 100
    assert not any(word.encode() in data.lower() for word in (pwd.getpwuid(os.getuid()).pw_name.lower(), "/users/", "age1", "session-ledger/"))


def test_it_is_in_the_package() -> None:
    files = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["session_ledger"]
    assert files == ["skill/SKILL.md", "how-to-restore.txt"]


# ------------------------------------------------------------------ `backup` puts it into the folder


def test_backup_writes_it(isolated) -> None:
    small_world(isolated)
    assert backup_once(isolated, dry_run=True).new == 7
    assert not isolated.paths.backup_dir.exists()
    backup_once(isolated)
    file = isolated.paths.backup_dir / NAME
    assert file.read_bytes() == TEXT.read_bytes() and file.stat().st_mode & 0o777 == 0o600
    assert MARKER.encode() not in file.read_bytes()


def test_backup_renews_it_only_if_needed(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    file = isolated.paths.backup_dir / NAME
    before = fingerprint(isolated.paths.backup_dir)
    report = backup_once(isolated)
    assert fingerprint(isolated.paths.backup_dir) == before and report.not_in_list == 0
    for change in (lambda: file.write_text("an older text"), file.unlink):
        change()
        assert backup_once(isolated).unchanged == 7
        assert file.read_bytes() == TEXT.read_bytes()


def test_a_dry_run_doesn_t_renew_it(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    (isolated.paths.backup_dir / NAME).unlink()
    backup_once(isolated, dry_run=True)
    assert not (isolated.paths.backup_dir / NAME).exists()
    assert backup.HOW_TO_NAME == NAME

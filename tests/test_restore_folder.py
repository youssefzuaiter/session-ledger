"""M5-CP-B: which folders `restore` reads from and writes to (docs/M5.md §4.2, §7)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from agekeys import both_kinds, keys  # noqa: F401
from backups import backup_cli, backup_once, small_world
from conversations import fingerprint
from hookrun import run_cli
from restores import restore_cli, restore_once, restored

from session_ledger import agefile, archive, backup, restore
from session_ledger.config import resolve_paths


@pytest.fixture(autouse=True)
def backed_up(isolated, both_kinds) -> None:
    small_world(isolated)
    backup_once(isolated)


def refused(isolated, *, to: Path | None = None, source: Path | None = None) -> str:
    """It must be refused with one line, before anything is asked or written."""
    def terminal():
        raise AssertionError("asked for the key in vain")

    before = fingerprint(isolated.root)
    with pytest.raises(backup.BackupError) as info:
        restore.run(resolve_paths(), isolated.home, terminal, to=to, source=source)
    assert fingerprint(isolated.root) == before, "something was written"
    assert len(str(info.value).splitlines()) == 1
    return str(info.value)


# ------------------------------------------------------------------ where to


@pytest.mark.parametrize("name", [None, ".DS_Store", ".localized"])
def test_an_empty_folder_is_used(isolated, name: str | None) -> None:
    target = isolated.root / "Restored"
    target.mkdir(mode=0o755)
    if name:
        (target / name).write_bytes(b"x")
    assert restore_once(isolated, target).opened == 7
    assert target.stat().st_mode & 0o777 == 0o700


def test_a_new_folder_in_a_new_folder(isolated) -> None:
    target = isolated.root / "a" / "b" / "Restored"
    assert restore_once(isolated, target).opened == 7 and len(restored(target)) == 7


@pytest.mark.parametrize("name", ["letter.txt", ".hidden", "ledger.db", "folder/"])
def test_a_folder_that_isn_t_empty_is_refused(isolated, name: str) -> None:
    target = isolated.root / "Restored"
    target.mkdir()
    (target / name).mkdir() if name.endswith("/") else (target / name).write_text("x")
    assert "isn't empty; choose a new or an empty folder" in refused(isolated, to=target)


@pytest.mark.parametrize("below", ["", "folder", "folder/deeper"])
def test_a_file_is_refused(isolated, below: str) -> None:
    (isolated.root / "file").write_text("x")
    assert "isn't a folder" in refused(isolated, to=isolated.root / "file" / below)


def test_another_users_folder_is_refused(isolated, monkeypatch) -> None:
    target = isolated.root / "Restored"
    target.mkdir()
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    assert "belongs to another user" in refused(isolated, to=target)


@pytest.mark.parametrize("exists", [True, False])
def test_a_folder_that_can_t_be_used(isolated, exists: bool) -> None:
    """Such as a new folder at the top of the disk."""
    place = isolated.root / "locked"
    target = place if exists else place / "Restored"
    place.mkdir(mode=0)
    if not exists:
        place.chmod(0o500)
    try:
        with pytest.raises(backup.BackupError) as info:
            restore.run(resolve_paths(), isolated.home, _typed, to=target)
    finally:
        place.chmod(0o700)
    assert str(info.value) == f"{target} can't be used (PermissionError); choose another folder"


@pytest.mark.parametrize(
    ("place", "what"),
    [
        ("backup_dir", "the backup folder"), ("archive_dir", "the archive"), ("data_dir", "session-ledger's own data folder"),
        ("projects_dir", "Claude Code's own folder"), ("claude", "Claude Code's own folder"),
        ("home/.claude", "Claude Code's own folder"), ("home/Library/CloudStorage", "a folder that is copied to a cloud"),
        ("home/Library/Mobile Documents", "a folder that is copied to a cloud"),
    ],
)
def test_a_folder_inside_one_of_these_is_refused(isolated, place: str, what: str) -> None:
    """Above all the backup folder: Google's app would upload everything unencrypted."""
    folder = getattr(isolated.paths, place, None) or isolated.root / place
    assert f"is inside {what}" in refused(isolated, to=folder / "Restored")
    assert f"is inside {what}" in refused(isolated, to=Path(str(folder).upper()) / "Restored")


def test_a_link_to_one_of_these_is_refused(isolated) -> None:
    (isolated.root / "link").symlink_to(isolated.paths.backup_dir)
    assert "is inside the backup folder" in refused(isolated, to=isolated.root / "link" / "Restored")


def test_a_git_repository_is_refused(isolated) -> None:
    (isolated.root / "repo" / ".git").mkdir(parents=True)
    assert "is inside a git repository" in refused(isolated, to=isolated.root / "repo" / "Restored")


def test_inside_the_copy_is_refused(isolated) -> None:
    """The copy can be the folder that is uploaded."""
    copy = isolated.root / "copy"
    isolated.paths.backup_dir.rename(copy)
    assert "is inside the backup folder" in refused(isolated, to=copy / "Restored", source=copy)


# ------------------------------------------------------------------ where from


def test_no_backup_yet(isolated) -> None:
    isolated.paths.backup_dir.rename(isolated.root / "elsewhere")
    assert f"there is no backup at {isolated.paths.backup_dir} yet" in refused(isolated)


def test_the_wrong_folder(isolated) -> None:
    assert "isn't a folder" in refused(isolated, source=isolated.root / "missing")
    (isolated.root / "Downloads" / "Claude backup").mkdir(parents=True)
    assert "there are no encrypted files in" in refused(isolated, source=isolated.root / "Downloads")
    assert "the folder that holds index.age" in refused(isolated, source=isolated.root / "Downloads")


def test_a_backup_made_by_a_newer_version(isolated) -> None:
    (isolated.paths.backup_dir / ".session-ledger-backup.json").write_text('{"format": "session-ledger-backup", "version": 2}')
    message = refused(isolated)
    assert "newer version" in message and "HOW TO RESTORE.txt" in message


def test_without_age(isolated, monkeypatch) -> None:
    monkeypatch.setattr(agefile, "find", lambda: None)
    assert "brew install age" in refused(isolated)


# ------------------------------------------------------------------ at the same time as a backup


def test_not_while_a_backup_runs(isolated) -> None:
    with archive.locked(isolated.paths.backup_tmp):
        shown = restore_cli(isolated, ["--check"])
        assert (shown.returncode, shown.stdout) == (1, "")
        assert shown.stderr == "session-ledger restore: a backup is running; try again in a minute\n"
        copy = isolated.paths.backup_dir
        assert restore_cli(isolated, ["--check", "--from", str(copy)]).returncode == 0


def test_no_backup_while_it_works(isolated, monkeypatch) -> None:
    real, seen = agefile.decrypt, []

    def decrypt(*args):
        if not seen:
            seen.append(backup_cli(isolated).stdout)
        return real(*args)

    monkeypatch.setattr(agefile, "decrypt", decrypt)
    assert restore.run(resolve_paths(), isolated.home, lambda: _typed()).opened == 7
    assert seen == ["backup: another run is in progress\n"]


def _typed():
    from restores import Typed

    return Typed(keys().secret)


# ------------------------------------------------------------------ usage


@pytest.mark.parametrize("args", [[], ["--check", "--to", "x"], ["--to"], ["--check", "--what"], ["--check", "extra"], ["--from", "x"]])
def test_wrong_usage_exits_2(isolated, args: list[str]) -> None:
    proc = run_cli(["restore", *args])
    assert (proc.returncode, proc.stdout) == (2, "") and "usage:" in proc.stderr


def test_it_is_in_the_help(isolated) -> None:
    assert " restore " in run_cli(["--help"]).stdout
    text = run_cli(["restore", "--help"]).stdout
    assert all(option in text for option in ("--check", "--to FOLDER", "--from PATH"))


def test_a_home_path_is_expanded_and_shortened(isolated) -> None:
    shown = restore_cli(isolated, ["--to", "~/Restored"], target=isolated.home / "Restored")
    assert shown.returncode == 0 and "restored to ~/Restored, " in shown.stdout
    assert len(restored(isolated.home / "Restored")) == 7

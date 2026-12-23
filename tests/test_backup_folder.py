"""M5-CP-A: which folder `backup` agrees to use (docs/M5.md §2)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from backups import MARK, backup_once, counts, small_world
from conversations import fingerprint

from session_ledger import backup


@pytest.fixture(autouse=True)
def world(isolated) -> None:
    small_world(isolated)


def refused(isolated, folder: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run with `folder`; it must be refused, with one line and nothing written anywhere."""
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(folder))
    for dry_run in (True, False):
        before = fingerprint(isolated.root)
        with pytest.raises(backup.BackupError) as info:
            backup_once(isolated, dry_run=dry_run)
        assert fingerprint(isolated.root) == before, "something was written"
        assert len(str(info.value).splitlines()) == 1
    return str(info.value)


def test_a_missing_folder_is_created_private(isolated, monkeypatch) -> None:
    os.umask(0o022)
    folder = isolated.root / "a" / "b" / "backup"
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(folder))
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


@pytest.mark.parametrize("name", [None, ".DS_Store", ".localized"])
def test_an_empty_folder_is_used(isolated, name: str | None) -> None:
    isolated.paths.backup_dir.mkdir(mode=0o700)
    if name:
        (isolated.paths.backup_dir / name).write_bytes(b"x")
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)


@pytest.mark.parametrize("name", ["letter.txt", ".hidden", "0123456789abcdef0123456789abcdef.age"])
def test_a_folder_with_other_files_is_refused(isolated, monkeypatch, name: str) -> None:
    folder = isolated.root / "letters"
    folder.mkdir(mode=0o700)
    (folder / name).write_text("x")
    assert "isn't empty and isn't a backup" in refused(isolated, folder, monkeypatch)


@pytest.mark.parametrize("mark", ["", "{", "[]", '{"format": "other", "version": 1}', '{"format": "session-ledger-backup"}'])
def test_a_folder_with_another_program_s_mark_is_refused(isolated, monkeypatch, mark: str) -> None:
    folder = isolated.root / "other"
    folder.mkdir(mode=0o700)
    (folder / MARK).write_text(mark)
    assert "isn't a backup" in refused(isolated, folder, monkeypatch)


def test_a_backup_made_by_a_newer_version_is_refused(isolated, monkeypatch) -> None:
    backup_once(isolated)
    (isolated.paths.backup_dir / MARK).write_text(json.dumps({"format": "session-ledger-backup", "version": 2}))
    assert "newer version" in refused(isolated, isolated.paths.backup_dir, monkeypatch)


def test_a_state_of_a_newer_version_is_refused(isolated, monkeypatch) -> None:
    backup_once(isolated)
    isolated.paths.backup_state.write_text(json.dumps({"format": "session-ledger-backup-state", "version": 2}))
    assert "newer version" in refused(isolated, isolated.paths.backup_dir, monkeypatch)


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o701, 0o770])
def test_a_folder_others_can_open_is_refused(isolated, monkeypatch, mode: int) -> None:
    folder = isolated.root / "shared"
    folder.mkdir()
    folder.chmod(mode)
    assert "chmod 700" in refused(isolated, folder, monkeypatch)


def test_another_users_folder_is_refused(isolated, monkeypatch) -> None:
    folder = isolated.root / "theirs"
    folder.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: 12345)
    assert "another user" in refused(isolated, folder, monkeypatch)


@pytest.mark.parametrize("below", ["", "folder", "folder/deeper"])
def test_a_file_is_refused(isolated, monkeypatch, below: str) -> None:
    (isolated.root / "file").write_text("x")
    assert "isn't a folder" in refused(isolated, isolated.root / "file" / below, monkeypatch)


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("place", ["archive", "data", "home/.claude", "claude", "projects", "home/Library/CloudStorage/GoogleDrive-x"])
def test_a_folder_inside_one_of_ours_is_refused(isolated, monkeypatch, place: str, exists: bool) -> None:
    folder = isolated.root / place / "deep" / "backup"
    if exists:
        folder.mkdir(parents=True, mode=0o700)
    assert "inside" in refused(isolated, folder, monkeypatch)


@pytest.mark.parametrize("place", ["archive", "data", "claude", "projects"])
def test_one_of_our_folders_itself_is_refused(isolated, monkeypatch, place: str) -> None:
    assert "inside" in refused(isolated, isolated.root / place, monkeypatch)


def test_a_folder_that_contains_ours_is_refused(isolated, monkeypatch) -> None:
    assert "contains" in refused(isolated, isolated.root, monkeypatch)
    assert "contains" in refused(isolated, isolated.root / "DATA" / "..", monkeypatch)


def test_ours_is_recognised_in_another_case(isolated, monkeypatch) -> None:
    assert "inside" in refused(isolated, isolated.root / "ARCHIVE" / "backup", monkeypatch)


@pytest.mark.parametrize("marker", ["folder", "file"])
def test_a_folder_inside_a_git_repository_is_refused(isolated, monkeypatch, marker: str) -> None:
    repo = isolated.root / "work"
    repo.mkdir()
    if marker == "folder":
        (repo / ".git").mkdir()
    else:  # a worktree or submodule
        (repo / ".git").write_text("gitdir: /elsewhere\n")
    assert "git repository" in refused(isolated, repo / "sub" / "backup", monkeypatch)


def test_a_link_to_a_refused_place_is_refused(isolated, monkeypatch) -> None:
    (isolated.root / "link").symlink_to(isolated.paths.archive_dir)
    assert "inside" in refused(isolated, isolated.root / "link" / "backup", monkeypatch)


def test_another_disk_is_refused(isolated, monkeypatch) -> None:
    monkeypatch.setattr(backup, "disk_of", lambda path: 1 if path.is_relative_to(isolated.paths.data_dir) else 2)
    assert "another disk" in refused(isolated, isolated.root / "stick" / "backup", monkeypatch)


def test_the_disk_of_a_missing_folder(isolated) -> None:
    here = isolated.root.stat().st_dev
    assert backup.disk_of(isolated.root / "not" / "there") == backup.disk_of(isolated.root) == here


def test_the_default_is_claude_backup_in_the_home_folder(isolated, monkeypatch) -> None:
    monkeypatch.delenv("SESSION_LEDGER_BACKUP")
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)
    assert (isolated.home / "Claude backup" / MARK).exists()

"""M4-CP-A: which folder `archive` agrees to use (docs/M4.md §2)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from conversations import SID, archive_cli, archive_once, conversation, copies, counts, fingerprint

from session_ledger import archive
from session_ledger.config import resolve_paths


@pytest.fixture
def projects(isolated) -> Path:
    conversation(isolated.paths.projects_dir)
    return isolated.paths.projects_dir


def refused(isolated, folder: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run with `folder`; it must be refused with nothing written anywhere near it."""
    monkeypatch.setenv("SESSION_LEDGER_ARCHIVE", str(folder))
    around = isolated.root
    before = fingerprint(around)
    with pytest.raises(archive.ArchiveError) as info:
        archive_once(isolated)
    assert fingerprint(around) == before, "something was written"
    return str(info.value)


def test_a_missing_folder_is_created_private(isolated, projects) -> None:
    os.umask(0o022)
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    for path in (isolated.paths.archive_dir, *isolated.paths.archive_dir.rglob("*")):
        want = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == want, path.name


@pytest.mark.parametrize("name", [None, ".DS_Store", ".localized"])
def test_an_empty_folder_is_used(isolated, projects, name: str | None) -> None:
    isolated.paths.archive_dir.mkdir(mode=0o700)
    if name:
        (isolated.paths.archive_dir / name).write_bytes(b"x")
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)


def test_a_folder_with_other_files_is_refused(isolated, projects, monkeypatch) -> None:
    folder = isolated.root / "letters"
    folder.mkdir(mode=0o700)
    (folder / "letter.txt").write_text("x")
    assert "isn't empty" in refused(isolated, folder, monkeypatch)


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o701, 0o770])
def test_a_folder_others_can_open_is_refused(isolated, projects, monkeypatch, mode: int) -> None:
    folder = isolated.root / "shared"
    folder.mkdir()
    folder.chmod(mode)
    assert "chmod 700" in refused(isolated, folder, monkeypatch)


def test_another_users_folder_is_refused(isolated, projects, monkeypatch) -> None:
    folder = isolated.root / "theirs"
    folder.mkdir(mode=0o700)
    monkeypatch.setattr(os, "getuid", lambda: 12345)
    assert "another user" in refused(isolated, folder, monkeypatch)


def test_a_file_is_refused(isolated, projects, monkeypatch) -> None:
    (isolated.root / "file").write_text("x")
    assert "isn't a folder" in refused(isolated, isolated.root / "file", monkeypatch)


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize(
    "place",
    ["home/.claude", "claude", "projects", "home/Library/Mobile Documents/com~apple~CloudDocs",
     "home/Library/CloudStorage/GoogleDrive-x"],
)
def test_claude_and_cloud_folders_are_refused(isolated, projects, monkeypatch, place: str, exists: bool) -> None:
    folder = isolated.root / place / "deep" / "archive"
    if exists:
        folder.mkdir(parents=True, mode=0o700)
    assert "inside" in refused(isolated, folder, monkeypatch)


def test_claude_s_own_folder_is_refused_in_another_case(isolated, projects, monkeypatch) -> None:
    assert "inside" in refused(isolated, isolated.root / "HOME" / ".Claude" / "archive", monkeypatch)


@pytest.mark.parametrize("marker", ["folder", "file"])
def test_a_folder_inside_a_git_repository_is_refused(isolated, projects, monkeypatch, marker: str) -> None:
    repo = isolated.root / "work"
    repo.mkdir()
    if marker == "folder":
        (repo / ".git").mkdir()
    else:  # a worktree or submodule
        (repo / ".git").write_text("gitdir: /elsewhere\n")
    assert "git repository" in refused(isolated, repo / "sub" / "archive", monkeypatch)


def test_a_link_to_a_refused_place_is_refused(isolated, projects, monkeypatch) -> None:
    target = isolated.home / "Library" / "CloudStorage" / "x"
    target.mkdir(parents=True, mode=0o700)
    (isolated.root / "link").symlink_to(target)
    assert "inside" in refused(isolated, isolated.root / "link", monkeypatch)


def test_a_missing_projects_folder_writes_nothing(isolated) -> None:
    with pytest.raises(archive.ArchiveError):
        archive.run(resolve_paths(), isolated.home)
    assert not isolated.paths.archive_dir.exists()


def test_the_default_is_claude_archive_in_the_home_folder(isolated, projects, monkeypatch) -> None:
    monkeypatch.delenv("SESSION_LEDGER_ARCHIVE")
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    assert len(copies(isolated.home / "Claude archive")) == 1


def test_a_refused_folder_exits_1_with_one_line(isolated, projects) -> None:
    folder = isolated.home / "shared"
    folder.mkdir()
    folder.chmod(0o755)
    proc = archive_cli(["--archive-dir", str(folder)])
    assert (proc.returncode, proc.stdout, proc.stderr.count("\n")) == (1, "", 1)
    assert "~/shared" in proc.stderr and str(isolated.home) not in proc.stderr
    assert SID[:8] not in proc.stderr

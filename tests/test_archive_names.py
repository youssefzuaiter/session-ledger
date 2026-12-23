"""M4-CP-A: names in the archive (docs/M4.md §3.1)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from conversations import (
    CWD, FIRST_MS, SID, archive_once, conversation, copies, counts, grow, message, the_copy,
)
from transcripts import set_mtime, write_transcript


@pytest.fixture(autouse=True)
def set_zone() -> Iterator[Callable[[str], None]]:
    """UTC, until a test sets another time zone. Its own patch: undoing the shared one would end the isolation."""
    with pytest.MonkeyPatch.context() as patch:

        def choose(name: str) -> None:
            patch.setenv("TZ", name)
            time.tzset()

        choose("UTC")
        yield choose
    time.tzset()


@pytest.fixture
def projects(isolated) -> Path:
    return isolated.paths.projects_dir


@pytest.fixture
def folder(isolated) -> Path:
    return isolated.paths.archive_dir


def test_folder_date_time_and_short_id(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-14 1638 d6d2f2e1"


def test_the_time_is_local(isolated, projects, folder, set_zone) -> None:
    set_zone("Asia/Tokyo")
    conversation(projects)
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-15 0138 d6d2f2e1"


def test_without_a_message_the_first_time_of_any_record_counts(isolated, projects, folder) -> None:
    write_transcript(projects, SID, [{"type": "mode"}, message(SID, FIRST_MS + 7_200_000, kind="system", cwd=CWD)])
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-14 1838 d6d2f2e1"


def test_the_first_message_wins_over_an_earlier_record(isolated, projects, folder) -> None:
    write_transcript(projects, SID, [message(SID, FIRST_MS - 7_200_000, kind="system"), message(SID, FIRST_MS, cwd=CWD)])
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-14 1638 d6d2f2e1"


def test_the_first_message_counts_even_if_the_folder_is_recorded_later(isolated, projects, folder) -> None:
    later = FIRST_MS + 7_200_000
    write_transcript(projects, SID, [message(SID, None), message(SID, FIRST_MS), message(SID, later, cwd=CWD)])
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-14 1638 d6d2f2e1"


def test_a_folder_name_with_a_broken_character(isolated, projects, folder) -> None:
    """JSON can hold half a character pair, which no file name and no UTF-8 text can."""
    conversation(projects, cwd="/Users/USER/pro\ud83dj")
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    assert the_copy(folder)[0] == "pro_j/2026-12-14 1638 d6d2f2e1"
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)


@pytest.mark.parametrize("lines", [[{"type": "mode"}], [b"not json", b"[1]", b'"x"'], [{"type": "user", "timestamp": 5}]])
def test_without_any_time_the_file_s_own_time_counts(isolated, projects, folder, lines) -> None:
    write_transcript(projects, SID, lines, mtime_ms=FIRST_MS + 60_000)
    archive_once(isolated)
    assert the_copy(folder)[0] == "Unknown folder/2026-12-14 1639 d6d2f2e1"


def test_home_unknown_and_odd_folders(isolated, projects, folder) -> None:
    home = str(isolated.home)
    cases = {
        home: "Home",
        home + "/": "Home",
        None: "Unknown folder",
        "/": "Unknown folder",
        "relative/path": "Unknown folder",
        "/Users/USER/.config": "config",
        "/Users/USER/My Project ": "My Project",
        "/Users/USER/a\nb\x1b[31m": "a_b_[31m",
        "/Users/USER/Grüße 🎉": "Grüße 🎉",
        "/Users/USER/Index.md": "Index.md (USER)",
    }
    for i, cwd in enumerate(cases):
        conversation(projects, f"{i:08d}-0000-4000-8000-000000000000", cwd=cwd)
    assert counts(archive_once(isolated)) == (len(cases), 0, 0, 0)
    got = {name.split(" ")[-1]: name.split("/")[0] for name in copies(folder)}
    assert got == {f"{i:08d}": sub for i, sub in enumerate(cases.values())}


def test_a_very_long_folder_name_is_cut(isolated, projects, folder) -> None:
    conversation(projects, cwd="/Users/USER/" + "é" * 120)
    assert counts(archive_once(isolated)) == (1, 0, 0, 0)
    assert the_copy(folder)[0].startswith("é" * 40)


def test_two_folders_with_the_same_last_part(isolated, projects, folder) -> None:
    """Upper and lower case count as the same: they would be one folder on this disk."""
    for i, cwd in enumerate(["/a/one/app", "/a/two/App", "/b/two/app", "/a/one/app"]):
        conversation(projects, f"{i:08d}-0000-4000-8000-000000000000", cwd=cwd, first_ms=FIRST_MS + i)
    archive_once(isolated)
    got = {name.split(" ")[-1]: name.split("/")[0] for name in copies(folder)}
    assert got == {"00000000": "app", "00000001": "App (two)", "00000002": "app (two) 2", "00000003": "app"}


def test_the_same_short_id_in_the_same_minute(isolated, projects, folder) -> None:
    other = "d6d2f2e1-9999-4222-8333-444444444444"
    conversation(projects)
    conversation(projects, other, first_ms=FIRST_MS + 5000)
    archive_once(isolated)
    assert set(copies(folder)) == {"proj/2026-12-14 1638 d6d2f2e1", f"proj/2026-12-14 1638 {other}"}


def test_a_name_never_changes(isolated, projects, folder, set_zone) -> None:
    """Moved to another project folder, continued elsewhere, and in another time zone."""
    path = conversation(projects)
    archive_once(isolated)
    moved = projects / "-Users-USER-renamed" / path.name
    moved.parent.mkdir()
    path.rename(moved)
    with moved.open("ab") as f:
        f.write(b'{"type": "relocated", "relocatedCwd": "/Users/USER/renamed"}\n')
    grow(moved)
    set_zone("Asia/Tokyo")
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    name, files = the_copy(folder)
    assert (name, files["conversation.jsonl"]) == ("proj/2026-12-14 1638 d6d2f2e1", moved.read_bytes())


def test_a_move_alone_needs_no_new_copy(isolated, projects) -> None:
    path = conversation(projects)
    archive_once(isolated)
    moved = projects / "-elsewhere" / path.name
    moved.parent.mkdir()
    path.rename(moved)
    assert counts(archive_once(isolated)) == (0, 0, 1, 0)
    assert archive_once(isolated).only_in_archive == 0


def test_a_huge_line_before_the_first_message(isolated, projects, folder) -> None:
    path = write_transcript(projects, SID, [b'{"x": "' + b"a" * 20_000_000 + b'"}', message(SID, FIRST_MS, cwd=CWD)])
    set_mtime(path, FIRST_MS)
    archive_once(isolated)
    assert the_copy(folder)[0] == "proj/2026-12-14 1638 d6d2f2e1"

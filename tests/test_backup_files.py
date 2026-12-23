"""M5-CP-A: what is backed up, under which name, and when again (docs/M5.md §3, §4.1)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile
from pathlib import Path

import pytest
from agekeys import both_kinds, keys, opens  # noqa: F401
from backups import (
    ARCHIVE, BESIDE, EARLIER, LEDGER, LIST, MARK, add_events, archived, backup_once, by_path, check_complete, counts,
    encrypted, give_key, ledger_rows, name_of, opened, readable_outside, small_world, the_list,
)
from conversations import FIRST_MS, MARKER, SID, SID2, archive_once, conversation, grow, put_beside
from transcripts import set_mtime

from session_ledger import agefile, backup, db


def stamps(isolated) -> dict[str, int]:
    return {p.name: p.stat().st_mtime_ns for p in isolated.paths.backup_dir.iterdir()}


# ------------------------------------------------------------------ everything, once


def test_everything_is_there_and_identical(isolated) -> None:
    small_world(isolated)
    report = backup_once(isolated)
    assert counts(report) == (7, 0, 0, 0)  # two conversations with two files each, Index.md, the state, the ledger
    check_complete(isolated)
    assert set(by_path(isolated)) == {*archived(isolated), LEDGER}
    assert readable_outside(isolated) == []


def test_the_names_say_nothing(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    names = {p.name for p in isolated.paths.backup_dir.iterdir()}
    assert names == {
        LIST, MARK, backup.HOW_TO_NAME, "ledger.age", "archive-index.age", "archive-state.age",
        *(name_of(sid, what) for sid in (SID, SID2) for what in ("zip", "md")),
    }
    mark = json.loads((isolated.paths.backup_dir / MARK).read_text())
    assert mark == {"format": "session-ledger-backup", "version": 1}


def test_private_files(isolated) -> None:
    os.umask(0o022)
    small_world(isolated)
    backup_once(isolated)
    places = (isolated.paths.backup_dir, isolated.paths.backup_tmp)
    for path in (*places, *(p for place in places for p in place.iterdir()), isolated.paths.backup_state):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path.name


def test_the_list_can_be_read_without_session_ledger(isolated) -> None:
    """§3.4: one line per file, tabs between."""
    small_world(isolated)
    backup_once(isolated)
    lines = the_list(isolated)
    (path,) = isolated.paths.archive_dir.glob("proj/*.zip")
    line = lines[name_of(SID, "zip")]
    data = path.read_bytes()
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime))
    assert tuple(line)[1:] == (
        hashlib.sha256(data).hexdigest(), str(len(data)), when, keys().public, f"{ARCHIVE}proj/{path.name}")
    ledger = lines["ledger.age"]
    assert ledger.path == LEDGER and re.fullmatch(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ", ledger.date)
    assert [line.path for line in lines.values()] == sorted(line.path for line in lines.values())


def test_names_with_spaces_accents_and_emoji(isolated) -> None:
    give_key(isolated)
    for index, cwd in enumerate(("/Users/USER/Über Größe", "/Users/USER/🎉 party", "/Users/USER/  two  spaces")):
        conversation(isolated.paths.projects_dir, f"{index}{SID[1:]}", cwd=cwd, project=f"-p{index}")
    archive_once(isolated)
    (isolated.paths.archive_dir / "🎉 party").rename(isolated.paths.archive_dir / "👩‍💻 e\u0301té")  # renamed by the user
    archive_once(isolated)
    assert counts(backup_once(isolated))[3] == 0
    add_events(isolated)
    backup_once(isolated)
    check_complete(isolated)


def test_a_name_can_t_break_the_list(isolated) -> None:
    small_world(isolated)
    (isolated.paths.archive_dir / "second").rename(isolated.paths.archive_dir / "a\tb\nc")
    backup_once(isolated)
    lines = the_list(isolated)
    assert len(lines) == 7 and lines[name_of(SID2, "md")].path.startswith(f"{ARCHIVE}a_b_c/")


def test_big_files_and_exact_blocks(isolated) -> None:
    small_world(isolated)
    (path,) = isolated.paths.archive_dir.glob("proj/*.md")
    for size in (0, 65536, 65537, 3_000_000):
        path.write_bytes(os.urandom(size))
        assert counts(backup_once(isolated))[3] == 0
        assert counts(backup_once(isolated)) == (0, 0, 7, 0), size
        assert opens(isolated.paths.backup_dir / name_of(SID, "md")) == path.read_bytes()


def test_without_a_ledger(isolated) -> None:
    give_key(isolated)
    conversation(isolated.paths.projects_dir)
    archive_once(isolated)
    assert counts(backup_once(isolated)) == (4, 0, 0, 0)
    assert set(by_path(isolated)) == set(archived(isolated))


# ------------------------------------------------------------------ only what changed


def test_a_second_run_changes_nothing(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    before = stamps(isolated)
    report = backup_once(isolated)
    assert counts(report) == (0, 0, 7, 0) and report.encrypted_bytes == 0
    assert stamps(isolated) == before


def test_only_changed_files_are_encrypted_again(isolated) -> None:
    path = small_world(isolated)
    backup_once(isolated)
    before = stamps(isolated)
    grow(path)
    archive_once(isolated)
    assert counts(backup_once(isolated)) == (0, 3, 4, 0)  # its two files and the archive's state
    after = stamps(isolated)
    changed = {name for name in after if after[name] != before.get(name)}
    assert changed == {name_of(SID, "zip"), name_of(SID, "md"), "archive-state.age", LIST}
    check_complete(isolated)


def test_a_new_date_alone_isn_t_a_change(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    (path,) = isolated.paths.archive_dir.glob("proj/*.zip")
    set_mtime(path, FIRST_MS)
    before = stamps(isolated)
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)
    changed = {name for name, when in stamps(isolated).items() if when != before[name]}
    assert changed == {LIST} and the_list(isolated)[name_of(SID, "zip")].date == "2026-12-14T16:38:00Z"
    before = stamps(isolated)
    assert counts(backup_once(isolated)) == (0, 0, 7, 0) and stamps(isolated) == before


def test_the_ledger_s_newest_events_are_in_it(isolated) -> None:
    """They can still be in `ledger.db-wal`, which another process keeps open."""
    small_world(isolated)
    backup_once(isolated)
    with contextlib.closing(db.connect(isolated.paths.db, busy_timeout_ms=5000)):
        add_events(isolated, 2)
        assert Path(f"{isolated.paths.db}-wal").stat().st_size > 0
        assert counts(backup_once(isolated)) == (0, 1, 6, 0)
        assert ledger_rows(by_path(isolated)[LEDGER])["events"] == 5
        assert counts(backup_once(isolated)) == (0, 0, 7, 0)


def test_the_newest_events_after_a_crash_of_the_mac(isolated) -> None:
    """`ledger.db-wal` can then be there without `ledger.db-shm`. Neither is touched."""
    small_world(isolated)
    saved = isolated.root / "saved"
    saved.mkdir()
    with contextlib.closing(db.open_readonly(isolated.paths.db, busy_timeout_ms=1000)) as reader:
        reader.execute("SELECT count(*) FROM events").fetchone()  # keeps the write-ahead log from being emptied
        add_events(isolated, 2)
        for suffix in ("", "-wal"):
            shutil.copy2(f"{isolated.paths.db}{suffix}", saved / f"ledger.db{suffix}")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{isolated.paths.db}{suffix}").unlink(missing_ok=True)
    for path in saved.iterdir():
        shutil.move(path, isolated.paths.data_dir / path.name)
    assert Path(f"{isolated.paths.db}-wal").stat().st_size > 0
    before = {p.name: p.read_bytes() for p in isolated.paths.data_dir.glob("ledger.db*")}
    assert counts(backup.run(isolated.paths, isolated.home))[3] == 0
    after = {p.name: p.read_bytes() for p in isolated.paths.data_dir.glob("ledger.db*") if not p.name.endswith("-shm")}
    assert after == before
    assert ledger_rows(by_path(isolated)[LEDGER])["events"] == 5


def test_the_ledger_opens_as_a_file(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    path = isolated.root / "restored.db"
    path.write_bytes(by_path(isolated)[LEDGER])
    with contextlib.closing(db.connect(path, busy_timeout_ms=5000)) as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 3
        assert db.user_version(conn) == 3


@pytest.mark.parametrize("how", ["missing", "shorter"])
def test_an_encrypted_file_that_is_missing_or_has_another_size_is_made_again(isolated, how: str) -> None:
    small_world(isolated)
    backup_once(isolated)
    path = isolated.paths.backup_dir / name_of(SID, "md")
    if how == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes()[:-1])
    report = backup_once(isolated)
    assert counts(report) == (0, 0, 7, 0) and report.again == 1
    check_complete(isolated)
    assert backup_once(isolated).again == 0


def test_a_missing_list_is_written_again(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    lines = the_list(isolated)
    (isolated.paths.backup_dir / LIST).unlink()
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)
    assert the_list(isolated) == lines


def test_everything_again(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    before = stamps(isolated)
    report = backup_once(isolated, everything=True)
    assert counts(report) == (0, 0, 7, 0) and report.again == 7 and report.kept == 0
    assert all(when != before[name] for name, when in stamps(isolated).items() if name not in (MARK, LIST, backup.HOW_TO_NAME))
    check_complete(isolated)
    assert len(encrypted(isolated)) == 7


def test_the_order(isolated, monkeypatch) -> None:
    """§4.1: the archive's older copies first, then the smallest first, then the ledger."""
    path = small_world(isolated)
    conversation(isolated.paths.projects_dir, SID2, text="long " * 2000, cwd="/Users/USER/second")
    path.write_bytes(b'{"rewritten": true}\n')
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    order: list[str] = []
    real = agefile.encrypt

    def spy(program, key, source, size, target):
        order.append(getattr(source, "name", "ledger") if size else "")
        return real(program, key, source, size, target)

    monkeypatch.setattr(agefile, "encrypt", spy)
    backup_once(isolated)
    names = [os.path.basename(str(name)) for name in order[:-1]]  # the last one is the list
    sizes = [(isolated.paths.archive_dir / p).stat().st_size
             for name in names[:-1] for p in isolated.paths.archive_dir.rglob(name)]
    assert [" older-1.zip" in name for name in names] == [True, True, *[False] * 7]
    assert sizes == [*sorted(sizes[:2]), *sorted(sizes[2:])] and len(sizes) == 8 and names[-1] == "ledger"


# ------------------------------------------------------------------ what belongs to what


def test_older_copies_have_their_own_name(isolated) -> None:
    path = small_world(isolated)
    path.write_bytes(b'{"rewritten": true}\n')
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    backup_once(isolated)
    assert (isolated.paths.backup_dir / name_of(SID, "older-1")).exists()
    check_complete(isolated)
    assert re.fullmatch(rf"{ARCHIVE}proj/2026-12-14 \d{{4}} {SID[:8]} older-1\.zip", the_list(isolated)[name_of(SID, "older-1")].path)


def test_the_names_are_found_again_without_the_archive_s_state(isolated) -> None:
    path = small_world(isolated)
    path.write_bytes(b'{"rewritten": true}\n')
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    backup_once(isolated)
    names = {p.name for p in encrypted(isolated)} - {"archive-state.age"}
    for data in (None, b"{damaged"):
        state = isolated.paths.archive_dir / ".session-ledger-archive.json"
        state.unlink() if data is None else state.write_bytes(data)
        shutil.rmtree(isolated.paths.backup_dir)
        assert counts(backup_once(isolated))[3] == 0
        assert {p.name for p in encrypted(isolated)} - {"archive-state.age"} == names


def test_an_older_copy_whose_conversation_is_gone(isolated) -> None:
    """Its own `archive.json` says which conversation it belongs to."""
    path = small_world(isolated)
    path.write_bytes(b'{"rewritten": true}\n')
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    (isolated.paths.archive_dir / ".session-ledger-archive.json").unlink()
    for p in isolated.paths.archive_dir.glob("proj/*"):
        if " older-" not in p.name:
            p.unlink()
    report = backup_once(isolated)
    assert report.others == 0 and (isolated.paths.backup_dir / name_of(SID, "older-1")).exists()


def test_other_files_are_only_counted(isolated) -> None:
    small_world(isolated)
    folder = isolated.paths.archive_dir
    (folder / "notes.txt").write_text("x")
    (folder / "proj" / "deeper").mkdir()
    (folder / "proj" / "deeper" / "x.zip").write_text("x")
    (folder / "proj" / "mine.md").write_text("x")
    (folder / "proj" / "link.zip").symlink_to(folder / "notes.txt")
    (folder / "proj" / ".DS_Store").write_text("x")  # not worth mentioning
    (folder / "proj" / ".session-ledger-tmp-0123456789abcdef").write_text("x")  # a run of `archive` at this moment
    report = backup_once(isolated)
    assert counts(report) == (7, 0, 0, 0) and report.others == 4


def test_a_second_zip_of_the_same_conversation_is_only_counted(isolated) -> None:
    small_world(isolated)
    (path,) = isolated.paths.archive_dir.glob("proj/*.zip")
    shutil.copy2(path, path.with_name("a copy.zip"))
    report = backup_once(isolated)
    assert counts(report) == (7, 0, 0, 0) and report.others == 1
    assert opened(isolated)[name_of(SID, "zip")] == path.read_bytes()


def test_a_renamed_folder_changes_only_the_list(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    (isolated.paths.archive_dir / "proj").rename(isolated.paths.archive_dir / "Renamed")
    before = stamps(isolated)
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)
    assert {name for name, when in stamps(isolated).items() if when != before[name]} == {LIST}
    assert the_list(isolated)[name_of(SID, "zip")].path.startswith(f"{ARCHIVE}Renamed/")


def test_a_file_that_left_the_archive_stays_in_the_list(isolated) -> None:
    """As long as its encrypted file is there (§3.4)."""
    small_world(isolated)
    backup_once(isolated)
    held = opened(isolated)
    (isolated.paths.projects_dir / "-Users-USER-proj" / f"{SID2}.jsonl").unlink()
    shutil.rmtree(isolated.paths.archive_dir / "second")
    archive_once(isolated)
    report = backup_once(isolated)
    assert counts(report) == (0, 2, 3, 0) and report.only_in_backup == 2
    lines = the_list(isolated)
    for what in ("zip", "md"):
        assert name_of(SID2, what) in lines and opened(isolated)[name_of(SID2, what)] == held[name_of(SID2, what)]
        (isolated.paths.backup_dir / name_of(SID2, what)).unlink()  # the user removes it for good (§5)
    assert backup_once(isolated).only_in_backup == 0
    assert not {name_of(SID2, what) for what in ("zip", "md")} & the_list(isolated).keys()


def test_a_file_that_leaves_the_archive_during_the_run_is_no_failure(isolated, monkeypatch) -> None:
    small_world(isolated)
    real = backup.find_items

    def then_one_leaves(*args):
        items, others = real(*args)
        next(item.source for item in items if item.source.suffix == ".md" and item.sid is None
             and item.path.count("/") == 2).unlink()
        return items, others

    monkeypatch.setattr(backup, "find_items", then_one_leaves)
    assert counts(backup.run(isolated.paths, isolated.home)) == (6, 0, 0, 0)


def test_a_temporary_file_that_disappears_is_a_failure(isolated, monkeypatch) -> None:
    """The same kind of error as a file that left the archive, but here something is missing from the backup."""
    small_world(isolated)
    real, calls = agefile.encrypt, []

    def then_remove(*args):
        digest = real(*args)
        calls.append(args)
        if len(calls) == 1:
            args[-1].unlink()
        return digest

    monkeypatch.setattr(agefile, "encrypt", then_remove)
    report = backup.run(isolated.paths, isolated.home)
    assert counts(report) == (6, 0, 0, 1) and report.failed[0][1] == "io_error"
    assert counts(backup_once(isolated)) == (1, 0, 6, 0)


def test_the_backup_folder_disappears_during_the_run(isolated, monkeypatch) -> None:
    small_world(isolated)
    real = backup.find_items

    def then_remove(*args):
        shutil.rmtree(isolated.paths.backup_dir)
        return real(*args)

    monkeypatch.setattr(backup, "find_items", then_remove)
    report = backup.run(isolated.paths, isolated.home)
    assert counts(report) == (0, 0, 0, 7) and {code for _, code in report.failed} == {"io_error"}
    assert report.list_failed == "io_error"
    monkeypatch.setattr(backup, "find_items", real)
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)
    check_complete(isolated)


def test_files_in_the_backup_that_nobody_knows(isolated) -> None:
    small_world(isolated)
    backup_once(isolated)
    (isolated.paths.backup_dir / "0123456789abcdef0123456789abcdef.age").write_bytes(b"x")
    report = backup_once(isolated)
    assert report.not_in_list == 1 and len(the_list(isolated)) == 7
    assert (isolated.paths.backup_dir / "0123456789abcdef0123456789abcdef.age").exists()


def test_a_zip_is_compared_by_its_files(isolated) -> None:
    """The state remembers the files inside, for §3.5."""
    small_world(isolated)
    backup_once(isolated)
    entry = backup.load_state(isolated.paths).files[name_of(SID, "zip")]
    (path,) = isolated.paths.archive_dir.glob("proj/*.zip")
    with zipfile.ZipFile(path) as z:
        wanted = {i.filename: i.file_size for i in z.infolist() if i.filename != "archive.json"}
    assert dict(entry.holds or {}) == wanted and BESIDE.keys() < wanted.keys()


def test_the_state_is_private_and_without_content(isolated) -> None:
    path = small_world(isolated)
    put_beside(path, "tool-results/more.txt", MARKER.encode())
    archive_once(isolated)
    backup_once(isolated)
    text = isolated.paths.backup_state.read_text()
    assert MARKER not in text and keys().secret not in text and EARLIER not in text

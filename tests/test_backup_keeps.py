"""M5-CP-A: a poorer version never replaces a fuller one (docs/M5.md §3.5, BD14, §7)."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from agekeys import both_kinds_and_a_change, keys, opens, other_keys  # noqa: F401
from backups import (
    EARLIER, LEDGER, LIST, MARK, add_events, backup_once, by_path, check_complete, counts, encrypted, give_key,
    ledger_rows, name_of, opened, small_world, the_list, untouched, zip_holds,
)
from conversations import FIRST_MS, SID, SID2, archive_once, current, grow, put_beside
from transcripts import set_mtime

from session_ledger import agefile, backup


@pytest.fixture
def path(isolated) -> Path:
    """A finished backup of the small archive; returns the first conversation's original."""
    path = small_world(isolated)
    backup_once(isolated)
    return path


def lose_archive(isolated) -> None:
    shutil.rmtree(isolated.paths.archive_dir)


def lose_ledger(isolated) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{isolated.paths.db}{suffix}").unlink(missing_ok=True)


def zip_bytes(isolated) -> bytes:
    return opened(isolated)[name_of(SID, "zip")]


# ------------------------------------------------------------------ conversations


@pytest.mark.parametrize("loss", ["a file inside", "a shorter output", "a shorter conversation"])
def test_an_archive_made_again_with_less(isolated, path, loss: str) -> None:
    """The case this rule is for: Claude Code's files have less than the lost archive had."""
    full, held = current(path), zip_bytes(isolated)
    if loss == "a file inside":
        (path.with_suffix("") / "tool-results" / "out.txt").unlink()
    elif loss == "a shorter output":
        put_beside(path, "tool-results/out.txt", b"out")
    else:
        path.write_bytes(b"\n".join(path.read_bytes().split(b"\n")[:2]) + b"\n")
    lose_archive(isolated)
    archive_once(isolated)
    report = backup_once(isolated)
    assert report.kept == 1 and counts(report)[3] == 0
    kept = isolated.paths.backup_dir / name_of(SID, "zip:kept-1")
    assert opens(kept) == held and zip_holds(held, full)
    line = the_list(isolated)[kept.name]
    stem = next(isolated.paths.archive_dir.glob("proj/*.zip")).stem
    assert line.path == f"{EARLIER}proj/{stem} kept-1.zip" and line.size == str(len(held)) and line.key == keys().public
    check_complete(isolated)
    assert backup_once(isolated).kept == 0


def test_every_poorer_version_is_kept_once(isolated, path) -> None:
    versions = [zip_bytes(isolated)]
    for left in (2, 1):
        path.write_bytes(b"".join(line + b"\n" for line in path.read_bytes().split(b"\n")[:left]))
        lose_archive(isolated)
        archive_once(isolated)
        assert backup_once(isolated).kept == 1
        versions.append(zip_bytes(isolated))
    files = opened(isolated)
    assert [files[name_of(SID, what)] for what in ("zip:kept-1", "zip:kept-2", "zip")] == versions


def test_a_small_settings_file_may_shrink(isolated, path) -> None:
    put_beside(path, "custom-title.json", b"{}")
    lose_archive(isolated)
    archive_once(isolated)
    assert backup_once(isolated).kept == 0


def test_an_archive_made_again_with_the_same(isolated, path) -> None:
    lose_archive(isolated)
    archive_once(isolated)
    assert backup_once(isolated).kept == 0
    check_complete(isolated)


@pytest.mark.parametrize("between", [False, True])
def test_nothing_is_kept_twice_when_the_archive_has_its_own_older_copy(isolated, path, between: bool) -> None:
    """`between`: the archive, which runs more often, has a fuller copy than the backup ever saw."""
    if between:
        grow(path)
        archive_once(isolated)
    full = current(path)
    (path.with_suffix("") / "tool-results" / "out.txt").unlink()
    archive_once(isolated)
    report = backup_once(isolated)
    assert report.kept == 0 and counts(report)[0] == 1
    assert zip_holds(opened(isolated)[name_of(SID, "older-1")], full)
    check_complete(isolated)


def test_an_older_copy_counts_only_once_it_is_in_the_backup(isolated, path, monkeypatch) -> None:
    held = zip_bytes(isolated)
    (path.with_suffix("") / "tool-results" / "out.txt").unlink()
    archive_once(isolated)
    real = agefile.encrypt

    def fail_for_older(program, key, source, size, target):
        if " older-1.zip" in str(getattr(source, "name", "")):
            raise agefile.AgeError("age_failed")
        return real(program, key, source, size, target)

    monkeypatch.setattr(agefile, "encrypt", fail_for_older)
    report = backup_once(isolated)
    assert report.kept == 1 and [code for _, code in report.failed] == ["age_failed"]
    assert opened(isolated)[name_of(SID, "zip:kept-1")] == held
    monkeypatch.setattr(agefile, "encrypt", real)
    assert counts(backup_once(isolated)) == (1, 0, 7, 0)


def test_an_older_copy_itself_can_be_replaced_by_a_poorer_one(isolated, path) -> None:
    path.write_bytes(b'{"rewritten": true}\n')
    set_mtime(path, FIRST_MS + 99_000)
    archive_once(isolated)
    backup_once(isolated)
    held = opened(isolated)[name_of(SID, "older-1")]
    lose_archive(isolated)
    archive_once(isolated)
    path.write_bytes(b'{"again": true}\n')
    set_mtime(path, FIRST_MS + 999_000)
    archive_once(isolated)  # now `older-1` is another, poorer one
    assert backup_once(isolated).kept >= 1
    assert held in opened(isolated).values()


# ------------------------------------------------------------------ damage


def damage(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[60] ^= 0xFF
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("everything", [False, True])
def test_a_damaged_zip_never_replaces_a_good_one(isolated, path, everything: bool) -> None:
    held = zip_bytes(isolated)
    (source,) = isolated.paths.archive_dir.glob("proj/*.zip")
    good = source.read_bytes()
    damage(source)
    for _ in range(2):  # reported every time, not only once
        report = backup_once(isolated, everything=everything)
        assert [code for _, code in report.failed] == ["damaged"] and report.kept == 0
        assert zip_bytes(isolated) == held
    source.write_bytes(good)
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)


def test_a_new_damaged_zip_isn_t_backed_up(isolated) -> None:
    small_world(isolated)
    (source,) = isolated.paths.archive_dir.glob("proj/*.zip")
    damage(source)
    report = backup_once(isolated)
    assert counts(report) == (6, 0, 0, 1) and name_of(SID, "zip") not in opened(isolated)


def test_a_zip_whose_content_doesn_t_match_its_list(isolated, path) -> None:
    """It opens, but isn't what the archive wrote."""
    import zipfile

    (source,) = isolated.paths.archive_dir.glob("proj/*.zip")
    with zipfile.ZipFile(source) as z:
        files = {name: z.read(name) for name in z.namelist()}
    files["conversation.jsonl"] += b"{}\n"
    with zipfile.ZipFile(source, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    assert [code for _, code in backup_once(isolated).failed] == ["damaged"]


# ------------------------------------------------------------------ the ledger


def test_a_ledger_made_again_with_less(isolated, path) -> None:
    for number, rows in ((1, 3), (2, 2)):
        lose_ledger(isolated)
        add_events(isolated, rows - 1)
        assert backup_once(isolated).kept == 1
        found = by_path(isolated)
        assert ledger_rows(found[f"{EARLIER}ledger kept-{number}.db"])["events"] == rows
        assert ledger_rows(found[LEDGER])["events"] == rows - 1
    assert (isolated.paths.backup_dir / "ledger-kept-2.age").exists()
    add_events(isolated, 5)
    assert backup_once(isolated).kept == 0


@pytest.mark.parametrize("how", ["not a database", "a broken page"])
def test_a_damaged_ledger_isn_t_backed_up(isolated, path, how: str) -> None:
    held = by_path(isolated)[LEDGER]
    data = bytearray(isolated.paths.db.read_bytes())
    data[:] = b"x" * len(data) if how == "not a database" else data[:4096] + b"\xff" * (len(data) - 4096)
    lose_ledger(isolated)
    isolated.paths.db.write_bytes(bytes(data))
    report = backup_once(isolated)
    assert [code for _, code in report.failed] == ["ledger_damaged"] and report.kept == 0
    assert by_path(isolated)[LEDGER] == held


@pytest.mark.parametrize("why", ["busy", "not allowed"])
def test_a_ledger_that_can_t_be_read_now(isolated, path, monkeypatch, why: str) -> None:
    """It isn't called damaged, and the next run tries again."""
    held = by_path(isolated)[LEDGER]
    monkeypatch.setattr(backup, "_LEDGER_TIMEOUT_MS", 50)
    with contextlib.closing(sqlite3.connect(isolated.paths.db, isolation_level=None)) as conn:
        if why == "busy":
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
        else:
            isolated.paths.db.chmod(0)
        report = backup.run(isolated.paths, isolated.home)
        isolated.paths.db.chmod(0o600)
    assert [code for _, code in report.failed] == ["ledger_unreadable"]
    assert by_path(isolated)[LEDGER] == held
    assert counts(backup_once(isolated))[3] == 0


def test_a_missing_ledger_keeps_its_backup(isolated, path) -> None:
    held = by_path(isolated)[LEDGER]
    lose_ledger(isolated)
    report = backup_once(isolated)
    assert counts(report) == (0, 0, 6, 0) and report.only_in_backup == 1
    assert by_path(isolated)[LEDGER] == held


# ------------------------------------------------------------------ what session-ledger remembers


@pytest.mark.parametrize("state", [None, b"", b"{", b"[]", b'{"format": "session-ledger-backup-state", "version": 1, "files": 3}'])
def test_a_lost_or_damaged_state_loses_nothing(isolated, path, state: bytes | None) -> None:
    before = opened(isolated)
    grow(path)
    archive_once(isolated)
    if state is None:
        isolated.paths.backup_state.unlink()
    else:
        isolated.paths.backup_state.write_bytes(state)
    report = backup_once(isolated)
    assert report.kept == 3 and counts(report)[3] == 0  # two zips and the ledger
    after = opened(isolated)
    for kept, name in ((name_of(SID, "zip:kept-1"), name_of(SID, "zip")), (name_of(SID2, "zip:kept-1"), name_of(SID2, "zip")),
                       ("ledger-kept-1.age", "ledger.age")):
        assert after[kept] == before[name]
        line = the_list(isolated)[kept]
        assert (line.sha256, line.date, line.key) == ("-", "-", "-") and line.path.startswith(EARLIER)
    check_complete(isolated)
    report = backup_once(isolated)
    assert (report.kept, counts(report)) == (0, (0, 0, 7, 0))


def test_kept_versions_are_found_again_too(isolated, path) -> None:
    for number in (1, 2):
        isolated.paths.backup_state.unlink()
        assert backup_once(isolated).kept == 3
    report = backup_once(isolated)
    assert (report.kept, report.not_in_list) == (0, 0)
    assert {name_of(SID, f"zip:kept-{n}") for n in (1, 2)} | {"ledger-kept-1.age", "ledger-kept-2.age"} <= the_list(isolated).keys()


def test_a_file_of_another_size_than_remembered_is_kept(isolated, path) -> None:
    """Nobody knows what it holds. It could be an earlier version that the user brought back."""
    target = isolated.paths.backup_dir / name_of(SID, "zip")
    target.write_bytes(b"something else")
    report = backup_once(isolated)
    assert (report.kept, report.again) == (1, 1)
    assert (isolated.paths.backup_dir / name_of(SID, "zip:kept-1")).read_bytes() == b"something else"


def test_another_folder_gets_everything_and_the_first_one_is_not_mixed_up(isolated, path, monkeypatch) -> None:
    first = isolated.paths.backup_dir
    (md,) = isolated.paths.archive_dir.glob("proj/*.md")
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(isolated.root / "second backup"))
    md.write_bytes(bytes(reversed(md.read_bytes())))  # the same size
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)
    assert opens(isolated.root / "second backup" / name_of(SID, "md")) == md.read_bytes()
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(first))
    report = backup_once(isolated)
    assert counts(report)[3] == 0 and report.kept == 3
    check_complete(isolated)


def test_a_moved_folder_is_the_same_backup(isolated, path, monkeypatch) -> None:
    isolated.paths.backup_dir.rename(isolated.root / "moved")
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(isolated.root / "moved"))
    assert counts(backup_once(isolated)) == (0, 0, 7, 0)


def test_a_deleted_backup_is_made_again(isolated, path) -> None:
    shutil.rmtree(isolated.paths.backup_dir)
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)
    check_complete(isolated)


def test_without_an_archive_nothing_is_touched(isolated, path) -> None:
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated.paths.backup_dir.iterdir()}
    state = isolated.paths.backup_state.read_bytes()
    for prepare in (lambda: lose_archive(isolated), lambda: isolated.paths.archive_dir.mkdir(mode=0o700)):
        prepare()
        assert backup_once(isolated).no_archive
        assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in isolated.paths.backup_dir.iterdir()} == before
        assert isolated.paths.backup_state.read_bytes() == state


# ------------------------------------------------------------------ a new key


def test_a_new_key_needs_all(isolated, path) -> None:
    (isolated.paths.projects_dir / "-Users-USER-proj" / f"{SID2}.jsonl").unlink()
    shutil.rmtree(isolated.paths.archive_dir / "second")  # from now on only in the backup
    archive_once(isolated)
    backup_once(isolated)
    give_key(isolated, other_keys())
    before = {p.name: p.read_bytes() for p in isolated.paths.backup_dir.iterdir()}
    state = isolated.paths.backup_state.read_bytes()
    with pytest.raises(backup.BackupError) as info:
        backup_once(isolated)
    assert info.value.code == "new_key" and "--all" in str(info.value) and "old" in str(info.value)
    assert {p.name: p.read_bytes() for p in isolated.paths.backup_dir.iterdir()} == before
    assert isolated.paths.backup_state.read_bytes() == state

    report = backup_once(isolated, everything=True)
    assert (counts(report), report.again, report.kept, report.earlier_key) == ((0, 0, 5, 0), 5, 0, 2)
    lines = the_list(isolated, other_keys())
    left = {name_of(SID2, "zip"), name_of(SID2, "md")}
    assert {name for name, line in lines.items() if line.key == keys().public} == left
    for file in encrypted(isolated):
        assert opens(file, keys() if file.name in left else other_keys()) is not None
    report = backup_once(isolated)
    assert (counts(report), report.earlier_key) == ((0, 0, 5, 0), 2)


def test_a_file_that_failed_with_the_new_key_is_tried_again(isolated, path) -> None:
    (source,) = isolated.paths.archive_dir.glob("proj/*.zip")
    good = source.read_bytes()
    damage(source)
    give_key(isolated, other_keys())
    report = backup_once(isolated, everything=True)
    assert len(report.failed) == 1 and report.earlier_key == 1
    source.write_bytes(good)
    report = backup_once(isolated)
    assert (counts(report), report.again, report.earlier_key) == ((0, 0, 7, 0), 1, 0)
    check_complete(isolated, other_keys())


def test_a_list_for_the_new_key(isolated, path) -> None:
    give_key(isolated, other_keys())
    backup_once(isolated, everything=True)
    assert opens(isolated.paths.backup_dir / LIST) is None and the_list(isolated, other_keys())
    assert (isolated.paths.backup_dir / MARK).exists()


def test_the_key_can_change_when_there_is_no_backup_yet(isolated, path) -> None:
    shutil.rmtree(isolated.paths.backup_dir)
    give_key(isolated, other_keys())
    assert counts(backup_once(isolated)) == (7, 0, 0, 0)


# ------------------------------------------------------------------ changes during a run


def test_an_archive_run_at_the_same_moment(isolated, path, monkeypatch) -> None:
    """`archive` replaces a zip by a poorer one and adds `older-1` after `backup` has looked at the folder."""
    held = zip_bytes(isolated)
    real = backup.find_items

    def then_archive(*args):
        found = real(*args)
        (path.with_suffix("") / "tool-results" / "out.txt").unlink()
        archive_once(isolated)
        return found

    monkeypatch.setattr(backup, "find_items", then_archive)
    backup.run(isolated.paths, isolated.home)
    assert held in opened(isolated).values()
    monkeypatch.setattr(backup, "find_items", real)
    assert counts(backup_once(isolated))[3] == 0
    check_complete(isolated)


def test_a_file_that_disappears_during_a_run(isolated, path, monkeypatch) -> None:
    real = backup.find_items

    def then_delete(*args):
        found = real(*args)
        os.unlink(next(isolated.paths.archive_dir.glob("second/*.md")))
        return found

    grow(isolated.paths.projects_dir / "-Users-USER-proj" / f"{SID2}.jsonl")
    archive_once(isolated)
    monkeypatch.setattr(backup, "find_items", then_delete)
    report = backup.run(isolated.paths, isolated.home)
    assert counts(report)[3] == 0 and name_of(SID2, "md") in the_list(isolated)


def test_untouched_means_untouched(isolated, path) -> None:
    """The check that every other test here relies on."""
    before = untouched(isolated)
    next(isolated.paths.archive_dir.glob("proj/*.md")).touch()
    assert untouched(isolated) != before
    before = untouched(isolated)
    add_events(isolated)
    assert untouched(isolated) != before

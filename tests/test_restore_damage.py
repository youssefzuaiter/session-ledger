"""M5-CP-B: damaged, missing and unexpected files are noticed, and the rest is restored (docs/M5.md §4.2, §7)."""

from __future__ import annotations

import errno
import shutil
from pathlib import Path

import pytest
from agekeys import both_kinds_and_a_change, keys, other_keys  # noqa: F401
from backups import LIST, Line, archived, backup_once, by_path, give_key, name_of, opened, small_world, the_list
from conversations import SID, SID2, archive_once, grow
from restores import Typed, change_list, kinds, lock, restore_cli, restore_once, restored, spoil

from session_ledger import archive, backup, restore
from session_ledger.config import ARCHIVE_RESERVE_BYTES, resolve_paths

ZIP, MD = name_of(SID, "zip"), name_of(SID, "md")


@pytest.fixture
def target(isolated) -> Path:
    return isolated.root / "Restored"


@pytest.fixture
def path(isolated) -> Path:
    found = small_world(isolated)
    backup_once(isolated)
    return found


def in_backup(isolated, name: str) -> Path:
    return isolated.paths.backup_dir / name


# ------------------------------------------------------------------ single files


@pytest.mark.parametrize("how", ["one byte", "the beginning", "shortened", "empty"])
def test_a_damaged_file(isolated, path, target, how: str) -> None:
    expected, line = by_path(isolated), the_list(isolated)[ZIP]
    file = in_backup(isolated, ZIP)
    if how in ("one byte", "the beginning"):
        spoil(file, None if how == "one byte" else 60)
    else:
        file.write_bytes(file.read_bytes()[:-50] if how == "shortened" else b"")
    assert restore_once(isolated).problems == [("damaged", line.path)]
    report = restore_once(isolated, target)
    assert (report.opened, report.problems) == (6, [("damaged", line.path)])
    del expected[line.path]
    assert restored(target) == expected  # nothing of the damaged one, not even its beginning


def test_a_missing_file(isolated, path, target) -> None:
    expected, line = by_path(isolated), the_list(isolated)[MD]
    in_backup(isolated, MD).unlink()
    report = restore_once(isolated, target)
    assert (report.opened, report.problems) == (6, [("missing", line.path)])
    del expected[line.path]
    assert restored(target) == expected


def test_two_swapped_files(isolated, path, target) -> None:
    """Each one opens, so only the list can show it."""
    other = name_of(SID2, "zip")
    lines, held = the_list(isolated), opened(isolated)
    a, b = in_backup(isolated, ZIP), in_backup(isolated, other)
    a.rename(isolated.root / "a")
    b.rename(a)
    (isolated.root / "a").rename(b)
    report = restore_once(isolated, target)
    assert report.opened == 7 and sorted(report.problems) == sorted(("differs", lines[n].path) for n in (ZIP, other))
    files = restored(target)
    assert files[lines[ZIP].path] == held[other] and files[lines[other].path] == held[ZIP]


def test_a_file_that_can_t_be_read(isolated, path, target) -> None:
    in_backup(isolated, ZIP).chmod(0)  # `restore_once` couldn't compare it either
    report = restore.run(resolve_paths(), isolated.home, lambda: Typed(keys().secret), to=target)
    assert kinds(report) == {"unreadable": 1} and report.opened == 6


def test_nobody_knows_a_file(isolated, path, target) -> None:
    """It isn't in the list. If it opens, it is restored under its name in the backup."""
    lock(in_backup(isolated, f"{'a' * 32}.age"), b"PK\x03\x04 a zip")
    lock(in_backup(isolated, f"{'b' * 32}.age"), b"# Text\n")
    lock(in_backup(isolated, "ledger-kept-7.age"), b"SQLite format 3\x00 and so on")
    in_backup(isolated, "notes.txt").write_text("x")
    report = restore_once(isolated, target)
    assert (report.opened, report.unlisted, report.problems) == (10, 3, [])
    files = restored(target)
    assert {"a" * 32 + ".zip", "b" * 32 + ".md", "ledger-kept-7.db"} == files.keys() - by_path_of(files)
    lock(in_backup(isolated, f"{'c' * 32}.age"), b"x", other_keys())
    shown = restore_cli(isolated, ["--check"])
    assert shown.returncode == 0  # everything in the list was opened and matched
    assert shown.stdout == ("restore: 10 files can be restored, 0 damaged, 0 missing, 3 not in the list, "
                            "1 that doesn't open with this key\n")
    assert f"session-ledger restore: {'c' * 32}.age: it isn't in the list and doesn't open with this key" in shown.stderr


def test_hidden_files_are_left_alone(isolated, path) -> None:
    """A Mac puts a `._` file beside each file on a USB stick."""
    for name in (ZIP, LIST):
        in_backup(isolated, f"._{name}").write_bytes(b"\x00\x05\x16\x07")
    report = restore_once(isolated)
    assert (report.opened, report.problems) == (7, [])


@pytest.mark.parametrize("date", ["-", "soon", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"])
def test_a_date_that_can_t_be_used_is_no_problem(isolated, path, target, date: str) -> None:
    change_list(isolated, lambda lines: {**lines, ZIP: lines[ZIP]._replace(date=date)})
    report = restore_once(isolated, target)
    assert (report.opened, report.problems) == (7, [])


def by_path_of(files) -> set[str]:
    return {name for name in files if "/" in name or name == "ledger.db"}


# ------------------------------------------------------------------ the list


def older_list(isolated, path) -> dict[str, bytes]:
    """A run that was killed before it wrote the list. Returns what the files hold now, by path."""
    before = in_backup(isolated, LIST).read_bytes()
    grow(path)
    archive_once(isolated)
    backup_once(isolated)
    now = by_path(isolated)
    in_backup(isolated, LIST).write_bytes(before)
    return now


def test_files_newer_than_the_list(isolated, path, target) -> None:
    """The newest versions are restored, not thrown away as damaged."""
    now = older_list(isolated, path)
    report = restore_once(isolated, target)
    assert report.opened == 7 and kinds(report) == {"differs": 3}
    assert restored(target) == now
    shown = restore_cli(isolated, ["--check"])
    assert shown.returncode == 1 and "restore: 7 files can be restored, 0 damaged, 0 missing, 3 not as in the list\n" == shown.stdout
    assert "it opens, but isn't the version in the list" in shown.stderr and "an interrupted backup can cause this" in shown.stderr


@pytest.mark.parametrize("how", ["missing", "damaged", "at its beginning", "another file", "not text", "too few columns",
                                 "a name that isn't one", "a name twice"])
def test_without_a_usable_list(isolated, path, target, how: str) -> None:
    held, file = opened(isolated), in_backup(isolated, LIST)
    if how == "missing":
        file.unlink()
    elif how in ("damaged", "at its beginning"):
        spoil(file, 60 if how == "at its beginning" else None)
    elif how == "another file":
        shutil.copy(in_backup(isolated, MD), file)
    elif how == "not text":
        lock(file, b"\xff\xfe\x00")
    elif how == "too few columns":
        lock(file, f"{ZIP}\tabc\n".encode())
    elif how == "a name that isn't one":
        change_list(isolated, lambda lines: {"x": lines[ZIP]._replace(name="../x.age")})
    else:
        change_list(isolated, lambda lines: {**lines, "x": lines[ZIP]})
    report = restore_once(isolated, target)
    assert report.list_problem == {"missing": "missing", "damaged": "closed", "at its beginning": "closed"}.get(how, "damaged")
    assert (report.opened, report.problems) == (7, [])
    assert restored(target) == {
        "ledger.db": held["ledger.age"],
        "Claude archive/Index.md": held["archive-index.age"],
        "Claude archive/.session-ledger-archive.json": held["archive-state.age"],
        **{name.replace(".age", ".zip"): held[name] for name in (ZIP, name_of(SID2, "zip"))},
        **{name.replace(".age", ".md"): held[name] for name in (MD, name_of(SID2, "md"))},
    }


def test_without_a_list_the_user_is_told(isolated, path) -> None:
    in_backup(isolated, LIST).unlink()
    shown = restore_cli(isolated, ["--check"])
    assert shown.returncode == 1 and shown.stdout == "restore: 7 files can be restored, 0 damaged, 0 missing\n"
    assert shown.stderr.startswith("session-ledger restore: the list of names (index.age) is missing, so ")


@pytest.mark.parametrize(
    "bad",
    ["../evil.zip", "/tmp/evil.zip", "Claude archive/../../evil.zip", "Claude archive//evil.zip", "Claude archive/./evil.zip",
     "Claude archive/", "Claude archive", "evil.zip", "Documents/evil.zip", "ledger.db/evil.zip", "Claude archive/a\\0b.zip", ""],
)
def test_a_path_that_leads_outside_is_refused(isolated, path, target, bad: str) -> None:
    held = opened(isolated)[ZIP]
    change_list(isolated, lambda lines: {**lines, ZIP: lines[ZIP]._replace(path=bad.replace("\\0", "\0"))})
    everything = {p for p in isolated.root.rglob("*")}
    report = restore_once(isolated, target)
    assert report.opened == 7 and kinds(report) == {"renamed": 1}
    assert restored(target)[ZIP.replace(".age", ".zip")] == held and len(restored(target)) == 7
    assert {p for p in isolated.root.rglob("*") if not p.is_relative_to(target)} == everything


def test_two_files_with_the_same_path(isolated, path, target) -> None:
    """Also when only the case differs, which is the same file on a Mac. Nothing is overwritten."""
    held, same = opened(isolated), {}

    def change(lines: dict[str, Line]) -> dict[str, Line]:
        same["path"] = lines[ZIP].path
        return {**lines, MD: lines[MD]._replace(path=lines[ZIP].path.replace("Claude archive/proj", "Claude archive/PROJ"))}

    change_list(isolated, change)
    report = restore_once(isolated, target)
    assert report.opened == 7 and kinds(report) == {"renamed": 1}
    assert sorted(restored(target).values()) == sorted(held.values())


# ------------------------------------------------------------------ an earlier key


@pytest.fixture
def two_keys(isolated, path) -> dict[str, bytes]:
    """One conversation left the archive before the key was changed. Returns what is locked with the old key."""
    (isolated.paths.projects_dir / "-Users-USER-proj" / f"{SID2}.jsonl").unlink()
    shutil.rmtree(isolated.paths.archive_dir / "second")
    archive_once(isolated)
    give_key(isolated, other_keys())
    assert backup_once(isolated, everything=True).earlier_key == 2
    return {name: data for name, data in opened(isolated, keys(), other_keys()).items()
            if name in (name_of(SID2, "zip"), name_of(SID2, "md"))}


def test_the_new_key_opens_the_rest(isolated, two_keys, target) -> None:
    report = restore_once(isolated, target, pair=other_keys())
    assert report.opened == 5 and kinds(report) == {"other_key": 2}
    files = restored(target)
    assert {n: d for n, d in files.items() if n != "ledger.db"} == archived(isolated) and len(files) == 5
    shown = restore_cli(isolated, ["--check"], [f"{other_keys().secret}\r"])
    assert shown.returncode == 1
    assert shown.stdout == "restore: 5 files can be restored, 0 damaged, 0 missing, 2 locked with another key\n"


def test_the_old_key_opens_what_it_locked(isolated, two_keys, target) -> None:
    typed = Typed(keys().secret)
    report = restore_once(isolated, target, typed=typed)
    assert (report.opened, report.list_problem, kinds(report)) == (2, "closed", {"closed": 5})
    assert typed.said == ["This key doesn't open the list of names, but it opens other files. Opening 7 files..."]
    shown = restore_cli(isolated, ["--check"])
    assert "(index.age) doesn't open with this key; it is damaged, or this is an earlier key, so " in shown.stderr
    assert restored(target) == {name.replace(".age", ".zip" if data[:2] == b"PK" else ".md"): data
                                for name, data in two_keys.items()}


def test_the_old_key_doesn_t_count_as_a_test(isolated, two_keys) -> None:
    restore_once(isolated, pair=keys())
    assert backup.load_state(isolated.paths).last_check is None
    restore_once(isolated, pair=other_keys())
    assert backup.load_state(isolated.paths).last_check["problems"] == {"other_key": 2}


def test_a_damaged_list_counts_as_a_failed_test(isolated, path) -> None:
    """The state knows which key is in use, so this can be told from the old key."""
    spoil(in_backup(isolated, LIST))
    restore_once(isolated)
    assert backup.load_state(isolated.paths).last_check["list"] is False


def test_a_damaged_file_locked_with_the_new_key(isolated, two_keys) -> None:
    spoil(in_backup(isolated, ZIP))
    assert kinds(restore_once(isolated, pair=other_keys())) == {"damaged": 1, "other_key": 2}


def test_only_damaged_files(isolated, path) -> None:
    """Nothing that opened shows which key they were locked with, so it isn't guessed."""
    for name in the_list(isolated):
        spoil(in_backup(isolated, name))
    assert kinds(restore_once(isolated)) == {"closed": 7}
    shown = restore_cli(isolated, ["--check"])
    assert shown.returncode == 1 and "0 missing, 7 that don't open with this key\n" in shown.stdout
    assert "it doesn't open with this key; it is damaged, or locked with another one" in shown.stderr


# ------------------------------------------------------------------ the disk


def test_too_little_space_stops_before_the_file(isolated, path, target, monkeypatch, capsys) -> None:
    calls: list[Path] = []

    def free(folder: Path) -> int:
        calls.append(folder)
        return ARCHIVE_RESERVE_BYTES + (10**9 if len(calls) < 4 else 10)

    monkeypatch.setattr(archive, "free_bytes", free)
    report = restore_once(isolated, target)
    assert (report.opened, report.not_reached, report.stopped, set(calls)) == (3, 4, True, {target})
    assert len(restored(target)) == 3 and restore.print_report(report) == 1
    out = capsys.readouterr()
    assert "3 files restored" in out.out and "4 not reached" in out.out and "less than 1 GB would stay free" in out.err


def test_a_full_disk(isolated, path, target, monkeypatch) -> None:
    real, calls = restore.os.fsync, []

    def fsync(fd: int) -> None:
        calls.append(fd)
        if len(calls) == 3:  # the second file; each one is followed by its folder
            raise OSError(errno.ENOSPC, "No space left on device")
        real(fd)

    monkeypatch.setattr(restore.os, "fsync", fsync)
    report = restore_once(isolated, target)
    monkeypatch.undo()
    assert report.stopped and report.opened < 7 and report.opened + report.not_reached == 7
    assert len(restored(target)) == report.opened  # no unfinished file stays


def test_one_file_that_can_t_be_written(isolated, path, target, monkeypatch) -> None:
    real, calls = restore.os.rename, []

    def rename(a, b) -> None:
        calls.append(b)
        if len(calls) == 2:
            raise OSError(errno.EIO, "Input/output error")
        real(a, b)

    monkeypatch.setattr(restore.os, "rename", rename)
    report = restore_once(isolated, target)
    assert (report.opened, kinds(report)) == (6, {"not_written": 1}) and len(restored(target)) == 6


def test_a_result_that_can_t_be_noted(isolated, path, target, monkeypatch) -> None:
    """What was restored counts, not the note for `doctor`."""
    def save_state(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(backup, "save_state", save_state)
    report = restore_once(isolated, target)
    assert (report.opened, report.complete) == (7, True)


# ------------------------------------------------------------------ what is printed


def test_each_problem_has_its_line_and_a_hint(isolated, path) -> None:
    lines = the_list(isolated)
    spoil(in_backup(isolated, ZIP))
    in_backup(isolated, MD).unlink()
    shown = restore_cli(isolated, ["--check"])
    assert shown.returncode == 1 and shown.stdout == "restore: 5 files can be restored, 1 damaged, 1 missing\n"
    assert shown.stderr == (
        f"session-ledger restore: {lines[MD].path}: it isn't in the backup folder\n"
        f"session-ledger restore: {lines[ZIP].path}: it is damaged\n"
        "session-ledger restore: what the archive still has can be made again with: session-ledger backup --all\n")
    assert backup_once(isolated, everything=True).again == 7 and kinds(restore_once(isolated)) == {}


def test_a_copy_gets_another_hint(isolated, path) -> None:
    """Google packs a big folder into more than one ZIP file."""
    copy = isolated.root / "copy"
    shutil.copytree(isolated.paths.backup_dir, copy)
    (copy / ZIP).unlink()
    shown = restore_cli(isolated, ["--check", "--from", str(copy)], folder=copy)
    assert shown.returncode == 1 and "--all" not in shown.stderr
    assert "if Google Drive made more than one ZIP file, unpack all of them into the same folder" in shown.stderr


def test_only_twenty_lines_for_many_problems(isolated, path, capsys) -> None:
    report = restore.Report(opened=1, problems=[("missing", f"Claude archive/{i:02d}.zip") for i in range(33)])
    assert restore.print_report(report) == 1
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 22 and err[20] == "session-ledger restore: and 13 more"

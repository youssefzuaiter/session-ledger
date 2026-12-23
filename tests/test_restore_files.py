"""M5-CP-B: everything comes back as it was (docs/M5.md §4.2, §7)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
from pathlib import Path

import pytest
from agekeys import both_kinds, keys, other_keys  # noqa: F401
from backups import (
    EARLIER, LEDGER, add_events, archived, backup_once, by_path, give_key, name_of, small_world, the_list,
)
from conversations import SID, SID2, archive_once, conversation, counts, fingerprint, put_beside
from restores import Typed, kinds, restore_cli, restore_once, restored

from session_ledger import db

BLOCK = 65536


@pytest.fixture
def target(isolated) -> Path:
    return isolated.root / "Restored"


@pytest.fixture
def path(isolated) -> Path:
    """The original of the first conversation; everything is backed up."""
    found = small_world(isolated)
    backup_once(isolated)
    return found


# ------------------------------------------------------------------ there and back


def test_everything_comes_back_identical(isolated, path, target) -> None:
    report = restore_once(isolated, target)
    assert (report.opened, report.problems, report.unlisted, report.list_problem) == (7, [], 0, None)
    assert restored(target) == by_path(isolated)
    assert {name: data for name, data in restored(target).items() if name != LEDGER} == archived(isolated)


def test_the_check_writes_nothing_readable(isolated, path) -> None:
    before = {name: facts for name, facts in fingerprint(isolated.root).items() if "backup-state" not in name}
    report = restore_once(isolated)
    assert (report.opened, report.problems) == (7, [])
    after = {name: facts for name, facts in fingerprint(isolated.root).items() if "backup-state" not in name}
    assert {n for n in before if before[n] != after.get(n)} <= {"data", "data/backup-tmp"} and after.keys() == before.keys()


def test_names_with_spaces_accents_and_emoji(isolated, target) -> None:
    give_key(isolated)
    conversation(isolated.paths.projects_dir, SID, cwd="/Users/USER/Café ☕️ und Küche")
    conversation(isolated.paths.projects_dir, SID2, cwd="/Users/USER/日本語 (old) & 'new'")
    archive_once(isolated)
    backup_once(isolated)
    assert kinds(restore_once(isolated, target)) == {} and restored(target) == archived(isolated)
    assert {p.name for p in (target / "Claude archive").iterdir() if p.is_dir()} == {
        "Café ☕️ und Küche", "日本語 (old) & 'new'"}


def test_empty_files_and_exact_blocks(isolated, path, target) -> None:
    folder = isolated.paths.archive_dir / "proj"
    for size in (0, BLOCK - 1, BLOCK, 2 * BLOCK):
        next(folder.glob("*.md")).write_bytes(os.urandom(size))
        backup_once(isolated)
        shutil.rmtree(target, ignore_errors=True)
        assert kinds(restore_once(isolated, target)) == {} and restored(target) == by_path(isolated)


def test_kept_versions_are_beside_the_archive(isolated, path, target) -> None:
    (path.with_suffix("") / "tool-results" / "out.txt").unlink()
    shutil.rmtree(isolated.paths.archive_dir)
    archive_once(isolated)
    assert backup_once(isolated).kept == 1
    assert kinds(restore_once(isolated, target)) == {}
    files = restored(target)
    assert files == by_path(isolated) and sum(name.startswith(EARLIER) for name in files) == 1


def test_what_isn_t_known_about_a_kept_version_is_no_problem(isolated, path, target) -> None:
    isolated.paths.backup_state.unlink()
    assert backup_once(isolated).kept == 3
    assert sum(line.sha256 == "-" for line in the_list(isolated).values()) == 3
    report = restore_once(isolated, target)
    assert (report.opened, report.problems) == (10, []) and restored(target) == by_path(isolated)


def test_private_files_with_their_dates(isolated, path, target) -> None:
    os.umask(0o022)
    originals = sorted(p for p in isolated.paths.archive_dir.rglob("*") if p.suffix in (".zip", ".md"))
    for number, original in enumerate(originals):
        os.utime(original, (1_700_000_000 + number, 1_700_000_000 + number))
    assert backup_once(isolated).failed == []
    shown = restore_cli(isolated, ["--to", str(target)], target=target)
    assert shown.returncode == 0, shown.stderr
    for p in (target, *target.rglob("*")):
        assert stat.S_IMODE(p.stat().st_mode) == (0o700 if p.is_dir() else 0o600), p
    again = [target / "Claude archive" / p.relative_to(isolated.paths.archive_dir) for p in originals]
    assert [p.stat().st_mtime for p in again] == [1_700_000_000 + number for number in range(5)]
    assert not [p for p in target.rglob(".session-ledger-tmp-*")]


# ------------------------------------------------------------------ usable at once


def test_the_restored_archive_and_ledger_work(isolated, path, target, monkeypatch) -> None:
    restore_once(isolated, target)
    with contextlib.closing(db.connect(target / LEDGER, busy_timeout_ms=5000)) as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 3
    monkeypatch.setenv("SESSION_LEDGER_ARCHIVE", str(target / "Claude archive"))
    assert counts(archive_once(isolated)) == (0, 0, 2, 0)


def test_on_a_new_mac(isolated, path, target) -> None:
    """With only a copy of the folder, as from a ZIP file: no archive, ledger, state or data folder."""
    expected = by_path(isolated)
    copy = isolated.root / "Downloads" / "Claude backup"
    shutil.copytree(isolated.paths.backup_dir, copy)
    for p in (copy, *copy.iterdir()):
        p.chmod(0o755 if p.is_dir() else 0o644)
    for gone in (isolated.paths.archive_dir, isolated.paths.data_dir, isolated.paths.backup_dir, isolated.paths.projects_dir):
        shutil.rmtree(gone)
    before = fingerprint(isolated.root)
    shown = restore_cli(isolated, ["--to", str(target), "--from", str(copy)], target=target, folder=copy)
    assert (shown.returncode, shown.stderr) == (0, "") and restored(target) == expected
    after = {n: f for n, f in fingerprint(isolated.root).items() if not n.startswith("Restored")}
    assert after.keys() == before.keys() and all(after[n] == before[n] for n in before if before[n][2] != "-")
    shown = restore_cli(isolated, ["--check", "--from", str(copy)], folder=copy)
    assert shown.stdout == "restore: 7 files can be restored, 0 damaged, 0 missing\n"
    assert not isolated.paths.data_dir.exists()


def test_another_backup_leaves_no_trace_here(isolated, path) -> None:
    """With `--from`, not even the result is noted (§4.2)."""
    copy = isolated.root / "copy"
    shutil.copytree(isolated.paths.backup_dir, copy)
    before = fingerprint(isolated.paths.data_dir)
    assert restore_cli(isolated, ["--check", "--from", str(copy)], folder=copy).returncode == 0
    assert fingerprint(isolated.paths.data_dir) == before


# ------------------------------------------------------------------ the result of the test


def last_check(isolated) -> dict | None:
    return json.loads(isolated.paths.backup_state.read_text())["last_check"]


def test_the_result_is_noted(isolated, path, target) -> None:
    assert last_check(isolated) is None
    restore_once(isolated)
    noted = last_check(isolated)
    assert noted.pop("finished_ms") > 1_700_000_000_000
    assert noted == {"opened": 7, "list": True, "stopped": False, "problems": {}}
    (isolated.paths.backup_dir / name_of(SID2, "md")).unlink()
    restore_once(isolated, target)
    assert last_check(isolated)["problems"] == {"missing": 1}


def test_a_backup_doesn_t_forget_the_result(isolated, path) -> None:
    restore_once(isolated)
    noted = last_check(isolated)
    add_events(isolated)
    backup_once(isolated)
    backup_once(isolated, everything=True)
    assert last_check(isolated) == noted


def test_a_new_key_forgets_the_result(isolated, path) -> None:
    """Nobody has tried whether the new secret key was saved correctly."""
    restore_once(isolated)
    give_key(isolated, other_keys())
    backup_once(isolated, everything=True)
    assert last_check(isolated) is None
    restore_once(isolated, pair=other_keys())
    assert last_check(isolated)["opened"] == 7


def test_another_folder_forgets_the_result(isolated, path, monkeypatch) -> None:
    restore_once(isolated)
    monkeypatch.setenv("SESSION_LEDGER_BACKUP", str(isolated.root / "other"))
    backup_once(isolated)
    assert last_check(isolated) is None


def test_the_result_about_a_folder_the_state_doesn_t_know_isn_t_noted(isolated, path) -> None:
    copy = isolated.root / "copy"
    shutil.copytree(isolated.paths.backup_dir, copy)
    shutil.rmtree(isolated.paths.backup_dir)
    copy.rename(isolated.paths.backup_dir)
    assert restore_once(isolated).opened == 7 and last_check(isolated) is None


def test_without_a_state_nothing_is_noted(isolated, path) -> None:
    isolated.paths.backup_state.unlink()
    assert restore_once(isolated).opened == 7 and not isolated.paths.backup_state.exists()


# ------------------------------------------------------------------ what is printed


def test_what_the_user_sees(isolated, path, target) -> None:
    shown = restore_cli(isolated, ["--check"])
    assert (shown.returncode, shown.stderr) == (0, "")
    assert shown.stdout == "restore: 7 files can be restored, 0 damaged, 0 missing\n"
    assert shown.screen.replace("\r\n", "\n") == (
        "Secret key (it stays hidden): \nThe key is right. Opening 7 files...\n")
    shown = restore_cli(isolated, ["--to", str(target)], target=target)
    assert (shown.returncode, shown.stderr) == (0, "")
    assert shown.stdout == (
        f"restore: 7 files restored to {target}, 0 damaged, 0 missing\n"
        "Everyone who can open that folder can read them. Don't keep it where an app uploads it, "
        "such as a folder that Google Drive syncs.\n")


def test_one_file(isolated, target) -> None:
    give_key(isolated)
    conversation(isolated.paths.projects_dir)
    archive_once(isolated)
    backup_once(isolated)
    for p in isolated.paths.backup_dir.glob("*.age"):
        if p.name not in ("index.age", "archive-index.age"):
            p.unlink()
    (isolated.paths.archive_dir / "proj").rename(isolated.root / "elsewhere")
    (isolated.paths.archive_dir / ".session-ledger-archive.json").write_text(
        '{"format": "session-ledger-archive", "version": 1, "conversations": {}, "last_run": null}')
    shown = restore_cli(isolated, ["--check"])
    assert "Opening 1 file...\r\n" in shown.screen and shown.stdout.startswith("restore: 1 file can be restored, 0 damaged, 3 missing")


def test_the_log_says_nothing_private(isolated, path, target) -> None:
    restore_cli(isolated, ["--to", str(target)], target=target)
    lines = [line for line in isolated.paths.log.read_text().splitlines() if " restore " in line]
    assert len(lines) == 1 and "restore_done mode=to opened=7 list=ok bytes=" in lines[0]
    assert keys().secret[15:] not in lines[0] and "Restored" not in lines[0] and "proj" not in lines[0]


def test_big_files_are_read_in_pieces(isolated, target) -> None:
    give_key(isolated)
    original = conversation(isolated.paths.projects_dir)
    put_beside(original, "tool-results/big.bin", os.urandom(5_000_000))
    archive_once(isolated)
    backup_once(isolated)
    assert kinds(restore_once(isolated, target)) == {} and restored(target) == by_path(isolated)


def test_the_typed_answers_are_all_used(isolated, path) -> None:
    typed = Typed(keys().secret)
    restore_once(isolated, typed=typed)
    assert typed.answers == [] and typed.said == ["The key is right. Opening 7 files..."]

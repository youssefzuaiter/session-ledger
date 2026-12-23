"""M5-CP-A: `session-ledger backup` as a subprocess (docs/M5.md §2, §4.1)."""

from __future__ import annotations

import errno
import fcntl
import re
import shutil
from pathlib import Path

import pytest
from agekeys import both_kinds, fake_age, keys, other_keys  # noqa: F401
from backups import (
    ARCHIVE, LIST, all_files, backup_cli, backup_once, check_complete, counts, encrypted, give_key, name_of, small_world,
    the_list,
)
from conversations import MARKER, SID, SID2, archive_once, fingerprint, grow
from helpers import run_python
from hookrun import LOG_LINE_RE, RUN_MAIN, log_lines, run_cli

from session_ledger import agefile, archive, backup


@pytest.fixture
def path(isolated) -> Path:
    return small_world(isolated)


# ------------------------------------------------------------------ the result


def test_the_result_line(isolated, path) -> None:
    proc = backup_cli(isolated)
    assert (proc.returncode, proc.stderr) == (0, "")
    assert re.fullmatch(r"backup: 7 files: 7 new, 0 changed, 0 unchanged, 0 failed \(\d+\.\d kB encrypted\)\n", proc.stdout)
    check_complete(isolated)
    proc = backup_cli(isolated)
    assert proc.stdout == "backup: 7 files: 0 new, 0 changed, 7 unchanged, 0 failed (nothing encrypted)\n"
    grow(path)
    archive_once(isolated)
    assert "0 new, 3 changed, 4 unchanged, 0 failed (" in backup_cli(isolated).stdout


def test_the_extras(isolated, path) -> None:
    backup_once(isolated)
    (isolated.paths.archive_dir / "notes.txt").write_text("x")
    (isolated.paths.backup_dir / "0123456789abcdef0123456789abcdef.age").write_bytes(b"x")
    (isolated.paths.projects_dir / "-Users-USER-proj" / f"{SID2}.jsonl").unlink()
    shutil.rmtree(isolated.paths.archive_dir / "second")
    path.write_bytes(b'{"less": true}\n')
    shutil.rmtree(isolated.paths.archive_dir / "proj")
    archive_once(isolated)
    (isolated.paths.backup_dir / "archive-index.age").unlink()
    proc = backup_cli(isolated)
    assert (proc.returncode, proc.stderr) == (0, "")
    assert re.search(r" encrypted, 1 earlier version kept, 2 only in the backup, 1 other file not backed up, "
                     r"1 unknown file in the backup folder\)\n$", proc.stdout)


@pytest.mark.parametrize(("size", "text"), [(0, "0.0 kB"), (2_340, "2.3 kB"), (2_340_000, "2.3 MB"), (61_400_000, "61 MB")])
def test_sizes(size: int, text: str) -> None:
    assert backup.size_text(size) == text


# ------------------------------------------------------------------ options


def test_a_dry_run_writes_nothing(isolated, path) -> None:
    before = all_files(isolated)
    proc = backup_cli(isolated, ["--dry-run"])
    assert (proc.returncode, proc.stderr) == (0, "")
    *planned, result = proc.stdout.splitlines()
    assert len(planned) == 7 and all(re.fullmatch(r"would encrypt: .+ \(new, [\d.]+ kB\)", line) for line in planned)
    assert planned[-1].startswith("would encrypt: ledger.db (")
    assert re.fullmatch(r"backup \(dry run, nothing written\): 7 files: 7 new, 0 changed, 0 unchanged, 0 failed "
                        r"\([\d.]+ kB to encrypt\)", result)
    assert all_files(isolated) == before


def test_a_dry_run_on_an_existing_backup(isolated, path) -> None:
    backup_once(isolated)
    (isolated.paths.backup_dir / name_of(SID2, "md")).unlink()
    grow(path)
    archive_once(isolated)
    before = all_files(isolated)
    proc = backup_cli(isolated, ["--dry-run"])
    kinds = re.findall(r"\((new|changed|again), ", proc.stdout)
    assert sorted(kinds) == ["again", "changed", "changed", "changed"]
    assert "0 new, 3 changed, 4 unchanged, 0 failed" in proc.stdout
    assert re.findall(r"\((new|changed|again), ", backup_cli(isolated, ["--dry-run", "--all"]).stdout).count("again") == 4
    assert all_files(isolated) == before


def test_everything_again(isolated, path) -> None:
    backup_once(isolated)
    proc = backup_cli(isolated, ["--all"])
    assert proc.returncode == 0 and "7 unchanged, 0 failed (" in proc.stdout and ", 7 made again)" in proc.stdout


def test_the_list_command(isolated, path) -> None:
    assert backup_cli(isolated, ["--list"]).stdout == "backup: nothing has been backed up yet\n"
    backup_once(isolated)
    lines = the_list(isolated)
    isolated.paths.backup_key.unlink()  # needs neither the key nor the archive
    before = fingerprint(isolated.root)
    proc = backup_cli(isolated, ["--list"])
    assert (proc.returncode, proc.stderr) == (0, "")
    assert proc.stdout.splitlines() == [f"{line.name}  {line.path}" for line in lines.values()]
    assert f"{name_of(SID, 'zip')}  {ARCHIVE}proj/" in proc.stdout
    assert fingerprint(isolated.root) == before


def test_the_flag_beats_the_environment(isolated, path) -> None:
    assert backup_cli(isolated, ["--backup-dir", str(isolated.root / "other")]).returncode == 0
    assert (isolated.root / "other" / LIST).exists() and not isolated.paths.backup_dir.exists()


@pytest.mark.parametrize("args", [["--nope"], ["extra"], ["--list", "--all"], ["--list", "--dry-run"], ["--backup-dir"],
                                  ["--job", "--all"], ["--job", "--list"]])
def test_wrong_usage_exits_2(isolated, path, args: list[str]) -> None:
    proc = backup_cli(isolated, args)
    assert (proc.returncode, proc.stdout) == (2, "") and "usage:" in proc.stderr
    assert not isolated.paths.backup_dir.exists()


def test_it_is_in_the_help(isolated) -> None:
    assert re.search(r"^ +backup +\w", run_cli(["--help"]).stdout, re.MULTILINE)


# ------------------------------------------------------------------ when it can't


def stopped(isolated, proc, text: str) -> None:
    assert (proc.returncode, proc.stdout) == (1, "")
    assert re.fullmatch(r"session-ledger backup: [^\n]+\n", proc.stderr) and text in proc.stderr
    assert not isolated.paths.backup_dir.exists()


def test_without_a_key(isolated, path) -> None:
    isolated.paths.backup_key.unlink()
    stopped(isolated, backup_cli(isolated), "there is no key yet")


def test_a_secret_key_in_the_key_file(isolated, path) -> None:
    isolated.paths.backup_key.write_text(f"# public key: {keys().public}\n{keys().secret}\n")
    proc = backup_cli(isolated)
    stopped(isolated, proc, "holds a secret key")
    shown = proc.stderr + isolated.paths.log.read_text()
    assert keys().secret[15:30] not in shown and "code=secret_key" in shown


def test_a_mistyped_key(isolated, path) -> None:
    last = keys().public[-1]
    isolated.paths.backup_key.write_text(keys().public[:-1] + ("q" if last != "q" else "p"))
    stopped(isolated, backup_cli(isolated), "doesn't work with the key")


def test_without_age(isolated, path, monkeypatch) -> None:
    code = "from session_ledger import agefile\nagefile.PLACES = ()\n" + RUN_MAIN
    monkeypatch.setenv("PATH", str(isolated.root))
    stopped(isolated, run_python(code, "backup"), "brew install age")


def test_with_a_broken_age(isolated, path) -> None:
    folder = isolated.root / "bin"
    fake_age(folder, "echo PRIVATE >&2; exit 1")
    proc = run_python(f"from session_ledger import agefile\nagefile.PLACES = ({str(folder)!r},)\n" + RUN_MAIN, "backup")
    stopped(isolated, proc, "doesn't work with the key")
    assert "PRIVATE" not in proc.stderr + isolated.paths.log.read_text()


def test_without_an_archive(isolated, path) -> None:
    shutil.rmtree(isolated.paths.archive_dir)
    proc = run_cli(["backup"])
    assert (proc.returncode, proc.stderr) == (0, "")
    assert re.fullmatch(r"backup: there is no archive at \S+ yet, so there is nothing to back up\n", proc.stdout)
    assert not isolated.paths.backup_dir.exists()


def test_a_new_key_is_explained(isolated, path) -> None:
    backup_once(isolated)
    give_key(isolated, other_keys())
    proc = backup_cli(isolated)
    assert (proc.returncode, proc.stdout) == (1, "") and "backup --all" in proc.stderr


def test_another_run_at_the_same_time(isolated, path) -> None:
    isolated.paths.backup_tmp.mkdir(mode=0o700)
    with open(isolated.paths.backup_tmp / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        proc = backup_cli(isolated)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "backup: another run is in progress\n", "")
    assert not isolated.paths.backup_dir.exists()


def test_it_doesn_t_wait_for_the_archive_s_lock(isolated, path) -> None:
    with open(isolated.paths.archive_dir / ".lock", "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert backup_cli(isolated).returncode == 0


def test_one_failure_doesn_t_stop_the_rest(isolated, path) -> None:
    (bad,) = isolated.paths.archive_dir.glob("proj/*.md")
    bad.chmod(0)
    try:
        proc = run_cli(["backup"])
    finally:
        bad.chmod(0o600)
    assert proc.returncode == 1 and "7 files: 6 new, 0 changed, 0 unchanged, 1 failed (" in proc.stdout
    assert proc.stderr == f"session-ledger backup: {ARCHIVE}proj/{bad.name}: {backup.REASONS['io_error']}\n"
    assert counts(backup_once(isolated)) == (1, 0, 6, 0)


# ------------------------------------------------------------------ space


def test_too_little_space_stops_before_the_file(isolated, path, monkeypatch, capsys) -> None:
    free = iter([10**12, 10**12, 5 * 10**8])
    monkeypatch.setattr(archive, "free_bytes", lambda _folder: next(free))
    report = backup_once(isolated)
    assert (report.new, report.stopped, report.not_reached) == (2, "no_space", 5)
    assert backup.print_report(report) == 1
    out = capsys.readouterr()
    assert ", 5 not reached)" in out.out and "less than 1 GB would stay free" in out.err
    monkeypatch.undo()


def test_a_full_disk(isolated, path, monkeypatch) -> None:
    backup_once(isolated)
    before = {p.name: p.read_bytes() for p in encrypted(isolated)}
    grow(path)
    archive_once(isolated)
    with monkeypatch.context() as m:
        def full(*_args):
            raise OSError(errno.ENOSPC, "no space")

        m.setattr(agefile, "encrypt", full)
        report = backup_once(isolated)
    assert report.stopped == "no_space" and {p.name: p.read_bytes() for p in encrypted(isolated)} == before
    assert counts(backup_once(isolated)) == (0, 3, 4, 0)


# ------------------------------------------------------------------ privacy


def test_the_log_says_nothing_private(isolated, path) -> None:
    backup_cli(isolated)
    (zip_path,) = isolated.paths.archive_dir.glob("proj/*.zip")
    zip_path.write_bytes(b"PK damaged")
    backup_cli(isolated, ["--all"])
    isolated.paths.backup_key.write_text(keys().secret)
    backup_cli(isolated)
    lines = log_lines(isolated.paths.log)
    assert all(re.match(LOG_LINE_RE, line) for line in lines)
    ours = [line for line in lines if " backup " in line]
    codes = {line.split(" ")[4] for line in ours}
    assert codes == {"backup_encrypted", "backup_done", "backup_failed", "backup_refused"}
    text = "\n".join(ours)
    assert f"file={name_of(SID, 'zip')[:8]} " in text and "code=damaged" in text
    for private in (MARKER, SID[:8], "proj", "second", "Claude archive", str(isolated.root), keys().public[4:20],
                    keys().secret[15:30], name_of(SID, "zip")[:9], "age-keygen"):
        assert private not in text, private


def test_an_unexpected_error_is_one_line(isolated, path) -> None:
    code = ("from session_ledger import backup\ndef find_items(*_a): raise RuntimeError('PRIVATE')\n"
            "backup.find_items = find_items\n" + RUN_MAIN)
    proc = run_python(code, "backup")
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr == "session-ledger backup: unexpected error (RuntimeError); nothing backed up was lost\n"
    assert "PRIVATE" not in isolated.paths.log.read_text()

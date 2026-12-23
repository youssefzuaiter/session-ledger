"""CP-F: docs/INSTALL.md and packaging metadata stay consistent with the spec and with `doctor`."""

from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import re
import shlex
import shutil
import time
import tomllib
from pathlib import Path

import guard
import pytest
from agekeys import age, keys, new_keys
from backups import BESIDE, MARK, add_events, archived, backup_once, by_path, small_world
from conversations import MARKER, SID, SID2, archive_once, conversation, fingerprint
from finds import DAY, MIN, T0, claude, find_cli, user
from finds import archived as put_in_archive
from helpers import SRC, SUPPORT
from hookrun import fixture_payload, run_hook
from restores import restored
from settings import ledger_wrapper, run_wrapper
from terminal import PROMPT, in_shell

from session_ledger import __version__, archive, archivejob, backup, doctor
from session_ledger.config import resolve_paths
from session_ledger.doctor import PASS

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "docs" / "INSTALL.md"
SPEC = ROOT / "docs" / "M1.md"
M3_SPEC = ROOT / "docs" / "M3.md"
PLACEHOLDER = "/Users/USER/.local/bin/session-ledger"
_FENCE = re.compile(r"```(\w*)\n(.*?)\n[ \t]*```", re.DOTALL)


def _blocks(path: Path, lang: str) -> list[str]:
    return [body for kind, body in _FENCE.findall(path.read_text()) if kind == lang]


def _hook_snippet(path: Path) -> str:
    (snippet,) = [b for b in _blocks(path, "json") if "session-ledger capture-start" in b]
    return snippet


def _commands(prefix: str) -> list[str]:
    lines = [line.strip() for block in _blocks(INSTALL, "bash") for line in block.splitlines()]
    return [line for line in lines if line.startswith(prefix)]


def test_hook_snippet_matches_the_spec() -> None:
    assert json.loads(_hook_snippet(INSTALL)) == json.loads(_hook_snippet(SPEC))


def test_hook_snippet_passes_doctor(isolated) -> None:
    exe = isolated.root / "bin" / "session-ledger"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o700)
    settings = isolated.root / "settings.json"
    settings.write_text(_hook_snippet(INSTALL).replace(PLACEHOLDER, str(exe)))
    scan = doctor.scan_settings([settings])
    checks = doctor.check_hooks(scan)
    assert [(c.status, c.name) for c in checks] == [(PASS, "hooks SessionStart"), (PASS, "hooks SessionEnd")]
    assert doctor.check_executable(str(exe), scan).status == PASS
    (start,) = scan.for_event("SessionStart")
    (end,) = scan.for_event("SessionEnd")
    assert (start.has_timeout, end.has_timeout) == (True, False)


def test_install_and_upgrade_commands_are_non_editable() -> None:
    installs = _commands("uv tool install")
    where = "git+https://github.com/youssefzuaiter/session-ledger"
    assert installs == [f"uv tool install --python 3.12 {where}", f"uv tool install --reinstall --python 3.12 {where}"]
    for command in installs:
        assert not re.search(r"(^|\s)(-e|--editable)(\s|$)", command), command
    assert _commands("uv tool uninstall") == ["uv tool uninstall session-ledger"]


def test_the_guide_has_no_checks_or_notes_for_the_author() -> None:
    text = INSTALL.read_text()
    for old in ("before M2", "ledger-scratch", "findings.md", "O3", "**From 0.", "(since 0.", "/path/to/"):
        assert old not in text, old
    assert re.findall(r"^## (\d+)\. ", text, re.MULTILINE) == [str(n) for n in range(1, 16)]


def test_is_it_recording(isolated) -> None:
    """§8 as it stands, after a session."""
    exe = ledger_wrapper(isolated.root)
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=SID)
    assert run_hook("capture-start", payload).silent_and_zero
    commands = [body for kind, body in _FENCE.findall(section(8)) if kind == "bash"]
    assert commands == ["session-ledger list", "session-ledger doctor"]
    listed = run_wrapper(exe, shlex.split(commands[0])[1:], cwd=isolated.home)
    assert listed.returncode == 0 and SID[:8] in listed.stdout.decode()


@pytest.mark.parametrize("phrase", [
    "`session-ledger: command not found`", "uv tool update-shell", "--include-headless", "session-ledger reconcile",
    "SESSION_LEDGER_DISABLE", "sessions in the cloud", "ledger.log", "Don't copy anything from your archive into one",
])
def test_what_to_do_if_something_does_not_work(phrase: str) -> None:
    assert phrase in section(9)


def test_pyproject_entry_point_and_runtime_dependencies() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["scripts"] == {"session-ledger": "session_ledger.cli:main"}
    assert project["requires-python"] == ">=3.11"
    assert project["dependencies"] == []  # standard library only at runtime (CLAUDE.md rule 1)


def test_the_version_is_the_same_everywhere() -> None:
    packaged = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    expected = re.findall(r"# expect: session-ledger (\S+)", INSTALL.read_text())
    assert (packaged, expected) == (__version__, [__version__])


# ------------------------------------------------------------ the optional start note (docs/M3.md §4.6, §6)


def _note_entry(path: Path) -> dict:
    (snippet,) = [b for b in _blocks(path, "json") if "session-ledger start-note" in b]
    return json.loads(snippet)


def test_the_start_note_entry_matches_the_spec() -> None:
    assert _note_entry(INSTALL) == _note_entry(M3_SPEC)


def test_the_start_note_entry_beside_the_hooks_passes_doctor(isolated) -> None:
    exe = isolated.root / "bin" / "session-ledger"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o700)
    merged = json.loads(_hook_snippet(INSTALL))
    merged["hooks"]["SessionStart"].append(_note_entry(INSTALL))
    settings = isolated.root / "settings.json"
    settings.write_text(json.dumps(merged).replace(PLACEHOLDER, str(exe)))
    scan = doctor.scan_settings([settings])
    checks = [*doctor.check_hooks(scan), *doctor.check_start_note(scan), doctor.check_executable(str(exe), scan)]
    assert [(c.status, c.name) for c in checks] == [
        (PASS, "hooks SessionStart"), (PASS, "hooks SessionEnd"), (PASS, "start note"), (PASS, "executable")]
    (note,) = scan.start_notes()
    assert "registered" not in checks[2].message and note.event == "SessionStart"


@pytest.mark.parametrize("phrase", ["session-ledger tasks --open --repo .", "`closures`", "startup|clear|compact"])
def test_the_start_note_and_closing_items_are_documented(phrase: str) -> None:
    assert phrase in INSTALL.read_text()


def section(number: int) -> str:
    return INSTALL.read_text().partition(f"\n## {number}. ")[2].partition("\n## ")[0]


JOB = "~/Library/LaunchAgents/com.session-ledger.archive.plist"


@pytest.mark.parametrize("phrase", [
    "session-ledger archive --dry-run", "mkdir -p ~/Library/LaunchAgents", f"session-ledger archive-job > {JOB}",
    f"launchctl bootstrap gui/$(id -u) {JOB}", "launchctl bootout gui/$(id -u)/com.session-ledger.archive", f"rm {JOB}",
    "may ask whether Terminal",
])
def test_the_archive_and_its_job_are_documented(phrase: str) -> None:
    assert phrase in section(13)


def test_the_jobs_are_turned_off_before_the_tool_is_removed() -> None:
    before, tool, _ = section(7).partition("uv tool uninstall session-ledger")
    assert tool and "Turn the hourly job off" in before and "Turn the daily job off" in before
    assert "Keep your secret key as long as you keep the backup" in before


# ------------------------------------------------------------ the optional backup (docs/M5.md §4)

BACKUP_JOB = "~/Library/LaunchAgents/com.session-ledger.backup.plist"


def backup_commands() -> list[tuple[str, str]]:
    """(kind of block, command) of §14, in order. Each block is one command."""
    return [(kind, body.strip()) for kind, body in _FENCE.findall(section(14))]


def test_the_backup_s_commands() -> None:
    assert [command for _, command in backup_commands()] == [
        "brew install age",
        "age-keygen 2>/dev/null | tee /dev/tty | age-keygen -y > ~/Library/Application\\ Support/session-ledger/backup.pub",
        "session-ledger backup --dry-run",
        "session-ledger backup",
        "session-ledger restore --check",
        "mkdir -p ~/Library/LaunchAgents",
        f"session-ledger backup-job > {BACKUP_JOB}",
        f"launchctl bootstrap gui/$(id -u) {BACKUP_JOB}",
        "session-ledger doctor",
        "session-ledger restore --from ~/Downloads/Claude\\ backup --to ~/Restored",
        "mv ~/Restored/Claude\\ archive ~/",
        "session-ledger backup --all",
        "session-ledger backup --list | grep d6d2f2e1",
        "launchctl bootout gui/$(id -u)/com.session-ledger.backup",
        f"rm {BACKUP_JOB}",
    ]


def test_no_run_button_for_the_commands_with_the_secret_key() -> None:
    """The Claude app offers to run the blocks marked `bash`, and Claude can read its Terminal panel."""
    for kind, command in backup_commands():
        assert kind == ("text" if "age-keygen" in command or " restore " in command else "bash"), command
    assert "**not** in the Terminal panel of the Claude app" in section(14)


def test_the_key_command_is_the_one_backup_and_the_spec_name() -> None:
    command = backup_commands()[1][1]
    assert command in (ROOT / "docs" / "M5.md").read_text()
    home = {"HOME": "/Users/USER"}
    paths = resolve_paths(home, platform="darwin")
    assert command.endswith("> " + str(paths.backup_key).replace("/Users/USER", "~").replace(" ", "\\ "))


@pytest.mark.parametrize("phrase", [
    "First quit any program that remembers what you copy", "**Not `Claude archive`,** which is next to it and isn't encrypted", "Select the whole last line with a triple-click", "Save it in your password manager, and write it on paper", "Press Cmd+K",
    "Never paste the key into a Claude conversation", "nobody can open it any more", "**choose** the folder `Claude backup`",
    "is uploaded too, and not encrypted", "under Computers", "HOW TO RESTORE.txt", "Run `doctor` about once a week",
    "Google may make more than one ZIP file", "Keep the old key too", "With `age` 1.4 or newer, a long block",
    "if it has no `PQ-` in it", "It is the **last** line and begins with `AGE-SECRET-KEY-`", "current version of the [Google Drive app]",
])
def test_what_the_user_must_know_about_the_backup(phrase: str) -> None:
    assert phrase in section(14)


def usual_places(isolated, monkeypatch):
    """Everything in its usual place under the made-up home folder, as on a real Mac: the guide writes the paths out."""
    for name in [n for n in os.environ if n.startswith("SESSION_LEDGER_") and n != guard.REPORT_ENV]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    there = dataclasses.replace(isolated, paths=resolve_paths())
    assert there.paths.backup_dir == isolated.home / "Claude backup"
    return there


def shell_env(isolated) -> dict[str, str]:
    """The installed command is on PATH. It can't tell whether the real Google Drive app runs."""
    wrapper = ledger_wrapper(isolated.root)
    wrapper.write_text(wrapper.read_text().replace(
        "raise SystemExit", "from session_ledger import doctor; doctor.PGREP = '/nowhere'\nraise SystemExit"))
    return {"PATH": f"{wrapper.parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONPATH": f"{SRC}:{SUPPORT}", guard.REPORT_ENV: os.environ[guard.REPORT_ENV]}


def secret_on(screen: str) -> str:
    """The last key that was shown."""
    return re.findall(r"^AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{58}(?=\r?$)", screen, re.MULTILINE)[-1]


def old_then_new(folder: Path, bin_dir: Path) -> None:
    """An `age-keygen` that makes a key of the old kind first and then one of the new kind, as before and after
    an update of `age`. It prints what the real one prints. The keys are made here, outside of the home folder."""
    for number, kind in enumerate(("old", "new"), 1):
        pair = new_keys(kind)
        (folder / f"{number}.txt").write_text(f"# created: today\n# public key: {pair.public}\n{pair.secret}\n")
    shim = bin_dir / "age-keygen"
    shim.write_text(f'#!/bin/sh\n[ $# -gt 0 ] && exec {age().with_name("age-keygen")} "$@"\n'
                    f"cd {folder} && for n in 1 2; do [ -e $n.txt ] && cat $n.txt && rm $n.txt && exit; done\n")
    shim.chmod(0o700)


@pytest.mark.parametrize("kinds", ["as installed", "old, then new"])
def test_the_backup_step_by_step(isolated, monkeypatch, tmp_path_factory, kinds: str) -> None:
    """The commands of §14 as they stand, typed in order. Only Homebrew, launchctl and Google are left out."""
    at_home = usual_places(isolated, monkeypatch)
    paths = at_home.paths
    paths.data_dir.mkdir(mode=0o700, parents=True)
    assert not paths.backup_job_file.parent.exists()  # as on a new Mac
    conversation(paths.projects_dir, text=MARKER, beside=BESIDE)
    conversation(paths.projects_dir, SID2, text=MARKER, cwd="/Users/USER/second")
    add_events(at_home, 3)
    archive_once(at_home)
    commands = [command for _, command in backup_commands()]
    key, dry_run, first, check, folder, job, _load, look, _from, _mv, again, find, _unload, remove = commands[1:]
    secrets: list[str] = []

    def paste(screen: str) -> str:
        secrets.append(secret_on(screen))
        return secrets[-1] + "\n"

    file, env = paths.backup_job_file, shell_env(at_home)
    if kinds != "as installed":
        old_then_new(tmp_path_factory.mktemp("keys"), at_home.root / "bin")
    screen = in_shell("zsh", at_home.home, [
        (key + "\n", "ready> "), (dry_run + "\n", "ready> "), (first + "\n", "ready> "),
        (check + "\n", PROMPT), (paste, "ready> "), (folder + "\n", "ready> "), (job + "\n", "ready> "), (look + "\n", "ready> "),
        # later: a new key
        (key + "\n", "ready> "), (first + "\n", "ready> "), (again + "\n", "ready> "), (check + "\n", PROMPT), (paste, "ready> "),
        (look + "\n", "ready> "), (find + "\n", "ready> "), (f"cp {file} ~/job.plist && {remove}\n", "ready> "),
    ], env=env)

    assert "backup (dry run, nothing written): 7 files: 7 new, 0 changed, 0 unchanged, 0 failed" in screen
    assert "backup: 7 files: 7 new, 0 changed, 0 unchanged, 0 failed" in screen
    assert screen.count("7 files can be restored, 0 damaged, 0 missing") == 2
    lines = re.findall(r"^(PASS|WARN|FAIL)  backup +(.*?)\r?$", screen, re.MULTILINE)
    assert lines == [("PASS", "7 files, last run just now, tested with your key just now, "
                              "the daily job hasn't made a backup yet (~/Claude backup)")] * 2
    assert "isn't the key used so far" in screen and "7 made again" in screen  # after the new key
    assert len(re.findall(r"^[0-9a-f]{32}\.age  Claude archive/proj/.* d6d2f2e1\.(?:md|zip)\r?$", screen, re.MULTILINE)) == 2
    assert "command not found" not in screen and "no such file" not in screen

    job_text = archivejob.text(str(at_home.root / "bin" / "session-ledger"), {"HOME": str(at_home.home)}, archivejob.BACKUP)
    assert (at_home.home / "job.plist").read_bytes() == job_text and not file.exists()
    assert "EnvironmentVariables" not in plistlib.loads(job_text)
    assert len(set(secrets)) == 2 and all(screen.count(secret) == 1 for secret in secrets)  # shown once each, when made
    for path in at_home.root.rglob("*"):
        assert not path.is_file() or not any(s[15:40].encode() in path.read_bytes() for s in secrets), path


def test_everything_back_on_a_new_mac(isolated, monkeypatch) -> None:
    small_world(isolated)
    backup_once(isolated)
    expected, before = by_path(isolated), archived(isolated)
    downloaded = isolated.home / "Downloads" / "Claude backup"
    shutil.copytree(isolated.paths.backup_dir, downloaded)
    there, folder = usual_places(isolated, monkeypatch), fingerprint(downloaded)
    get, move = [command for _, command in backup_commands()][9:11]
    screen = in_shell("zsh", isolated.home, [
        (get + "\n", PROMPT), (keys().secret + "\n", "ready> "), (move + "\n", "ready> ")], env=shell_env(isolated))
    assert "7 files restored to ~/Restored" in screen and fingerprint(downloaded) == folder
    assert restored(isolated.home / "Restored") == {"ledger.db": expected["ledger.db"]}

    # The archive goes on there: it knows every conversation, and adds the new Mac's own.
    assert archived(there) == before
    conversation(there.paths.projects_dir, "77777777-1111-4222-8333-444444444444")
    archive_once(there)
    state = archive.read_state(there.paths.archive_dir)
    assert state is not None and {SID, SID2} < state.conversations.keys() and len(state.conversations) == 3
    assert all(archived(there)[path] == data for path, data in before.items() if path.endswith(".zip"))


def test_one_conversation_removed_for_good(isolated) -> None:
    """The order of §13 and §14: the original, the archive's files, then the backup's."""
    original = small_world(isolated)
    backup_once(isolated)
    shutil.rmtree(original.with_suffix(""))
    original.unlink()
    for file in isolated.paths.archive_dir.glob(f"*/*{SID[:8]}*"):
        file.unlink()
    archive_once(isolated)
    backup_once(isolated)
    names = [name for name, entry in backup.load_state(isolated.paths).files.items() if SID[:8] in entry.path]
    assert len(names) == 2  # what `backup --list | grep` shows
    for name in names:
        (isolated.paths.backup_dir / name).unlink()
    assert backup_once(isolated).new == 0
    assert not any(SID[:8] in path for path in by_path(isolated))
    assert (isolated.paths.backup_dir / MARK).exists()


# ------------------------------------------------------------ searching the archive (docs/M6.md §3, §4)


def test_every_search_command_does_what_the_table_says(isolated) -> None:
    now = (time.time() * 1000 - T0) / MIN
    put_in_archive(isolated, [user("Which learning rate?", now - DAY), claude("The rate of learning", minute=now - DAY),
                              user("git push --force", now - DAY)], SID, folder="/Users/USER/thesis")
    put_in_archive(isolated, [user("My learning rate", now - 40 * DAY)], SID2)
    table = re.findall(r"^\| ([^|]+) \| `(session-ledger find [^`]+)` \|$", section(15), re.M)
    got = {}
    for wish, command in table:
        proc = find_cli(isolated, *shlex.split(command)[2:])
        assert (proc.returncode, proc.stderr) == (0, ""), command
        got[wish] = re.findall(r"^ *([0-9a-f]{8}:\d+)  ", proc.stdout, re.M)
    first, second, third, other = (*(f"{SID[:8]}:{n}" for n in (1, 2, 3)), f"{SID2[:8]}:1")
    assert got == {
        "Messages with both words, in any order": [first, second, other],
        "Only the two words together": [first, other],
        "Only one project": [first, second],
        "Only the last 30 days": [first, second],
        "One message in full, with its question or answer": [third],
        "A word that begins with a dash": [third],
    }


@pytest.mark.parametrize("phrase", [
    "Use it in the Terminal app.", "that text goes to Anthropic", "It only reads", "parts of words count",
    "no synonyms, typing mistakes or other languages", "The output of tools isn't searched", "run `session-ledger archive` first",
    "stay in the Terminal's history", "can be found and shown", "Make the window wide",
])
def test_what_the_user_must_know_about_searching(phrase: str) -> None:
    assert phrase in section(15)


def test_updating_the_skill_and_the_jobs_too() -> None:
    assert "session-ledger skill-text > ~/.claude/skills/wrap/SKILL.md" in section(6)
    assert "`doctor` warns" in section(6)


def test_uninstalling_removes_the_start_note_entry_too() -> None:
    uninstall = INSTALL.read_text().partition("## 7. Uninstall")[2].partition("\n## ")[0]
    assert "start-note" in uninstall

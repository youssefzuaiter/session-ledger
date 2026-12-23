"""README.md: every example is what the program prints, and every command works (docs/M8.md §3). All made up."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from checksfile import write_checks
from finds import SID, archived, claude, find_cli, user
from gitrepo import commit_all, make_repo
from helpers import child_env
from hookrun import fixture_payload, project_env, run_cli, run_hook
from settings import ledger_wrapper, run_wrapper

from session_ledger import __version__
from session_ledger.config import resolve_paths

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
GUIDE = ROOT / "docs" / "INSTALL.md"
HOME = "https://github.com/youssefzuaiter/session-ledger"
_FENCE = re.compile(r"^```(\w*)\n(.*?)\n```$", re.DOTALL | re.MULTILINE)


def blocks(path: Path, kind: str) -> list[str]:
    return [body for found, body in _FENCE.findall(path.read_text()) if found == kind]


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_the_wrap_example_is_what_the_program_prints(isolated) -> None:
    """A real session in a made-up repository: one change made, one only claimed, one left open."""
    repo = make_repo(isolated.root / "tool")
    for name in ("src/cli.py", "README.md"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("first\n")
    commit_all(repo, "Start")
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "unit tests", "argv": [sys.executable, "-c", "pass"]}]})
    time.sleep(0.05)
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=SID, cwd=str(repo))
    assert run_hook("capture-start", payload, env=project_env(repo)).silent_and_zero
    time.sleep(0.01)
    (repo / "src/cli.py").write_text("second\n")
    commit_all(repo, "Add the --since flag")

    env = {**project_env(repo), "CLAUDE_CODE_SESSION_ID": SID}
    claims = [
        {"text": "Added the --since flag", "checks": [{"kind": "file_changed", "path": "src/cli.py"},
                                                      {"kind": "check_command", "name": "unit tests"}]},
        {"text": "Updated the README", "checks": [{"kind": "file_changed", "path": "README.md"}]},
        {"text": "Left the docs as a draft"},
    ]
    verified = run_cli(["wrap", "verify", "--session", SID], env=env, cwd=repo, input=json.dumps({"claims": claims}))
    wrap_id = json.loads(verified.stdout)["wrap_id"]
    tasks = [{"claim_index": n, "label": label} for n, label in enumerate(("verified", "failed", "open"))]
    saved = run_cli(["wrap", "save", "--session", SID, "--wrap", wrap_id], env=env, cwd=repo, input=json.dumps({"tasks": tasks}))
    assert (saved.returncode, saved.stderr) == (0, "")
    example = blocks(README, "text")[0]
    assert re.sub(r"^Wrap [0-9a-f]{8} ", f"Wrap {wrap_id[:8]} ", example) + "\n" == saved.stdout


def test_the_find_example_is_what_the_program_prints(isolated) -> None:
    archived(isolated, [
        user("Training gets worse after epoch 3. Why?"),
        claude("The learning rate is too high, so the loss jumps over the minimum.", minute=1),
        user("Then lower it, please", 3),
        claude("With a learning rate of 0.001 the loss goes down again in every epoch.", minute=14),
    ], title="Loss goes up after epoch 3")
    command, _, output = blocks(README, "text")[1].partition("\n")
    assert command == "$ session-ledger find learning rate"
    assert find_cli(isolated, *shlex.split(command)[3:]).stdout == output + "\n"


def test_these_are_all_the_commands() -> None:
    """The others below, and the tests themselves, which are run like this in the trial of M8-CP-A."""
    install, *rest = blocks(README, "bash")
    assert install == f"uv tool install --python 3.12 git+{HOME}"
    assert install in blocks(GUIDE, "bash")
    assert rest == ["session-ledger list", "session-ledger doctor",
                    "python3 -m venv .venv && .venv/bin/pip install pytest && .venv/bin/python -m pytest"]


def test_the_start_as_it_stands(isolated) -> None:
    """The hooks from the README, run by a shell like Claude Code does it, then the two commands."""
    (snippet,) = blocks(README, "json")
    assert json.loads(snippet) in [json.loads(block) for block in blocks(GUIDE, "json")]
    exe = ledger_wrapper(isolated.root)
    settings = isolated.home / ".claude" / "settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(snippet.replace("/Users/USER/.local/bin/session-ledger", str(exe)))
    env = {"CLAUDE_CONFIG_DIR": str(settings.parent)}
    repo = make_repo(isolated.root / "tool")
    for event, payload in (("SessionStart", "s11b-start-startup.json"), ("SessionEnd", "s11b-end-prompt-input-exit.json")):
        (entry,) = json.loads(settings.read_text())["hooks"][event]
        done = subprocess.run(["/bin/sh", "-c", entry["hooks"][0]["command"]], shell=False, capture_output=True, timeout=30,
                              input=fixture_payload(payload, isolated.home, session_id=SID, cwd=str(repo)),
                              env=child_env({**env, **project_env(repo)}), check=False)
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    listed, checked = (run_wrapper(exe, shlex.split(command)[1:], env=env, cwd=isolated.home)
                       for command in blocks(README, "bash")[1:3])
    assert listed.returncode == 0 and SID[:8] in listed.stdout.decode() and "ended" in listed.stdout.decode()
    assert checked.returncode == 0 and "FAIL" not in checked.stdout.decode(), checked.stdout.decode()
    assert "PASS  hooks SessionStart" in checked.stdout.decode()


def test_the_places_are_the_real_ones() -> None:
    paths = resolve_paths({"HOME": "/Users/USER"}, platform="darwin")
    for place in (paths.data_dir, paths.archive_dir, paths.backup_dir):
        assert f"`{str(place).replace('/Users/USER', '~')}`" in README.read_text()


@pytest.mark.parametrize("page", [README, GUIDE], ids=lambda p: p.name)
def test_every_link_to_a_file_leads_somewhere(page: Path) -> None:
    links = [link.partition("#")[0] for link in re.findall(r"\]\(([^)]+)\)", page.read_text()) if "://" not in link]
    assert all((page.parent / link).exists() for link in links), links


def test_it_stays_short() -> None:
    assert len(README.read_text().splitlines()) < 150


def test_the_licence_and_the_address_in_the_package() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert (project["readme"], project["license"], project["license-files"]) == ("README.md", "MIT", ["LICENSE"])
    assert project["urls"] == {"Homepage": HOME}
    assert "M1" not in project["description"] and project["version"] == __version__
    assert (ROOT / "LICENSE").read_text().startswith("MIT License\n\nCopyright (c) 2026 youssefzuaiter\n")

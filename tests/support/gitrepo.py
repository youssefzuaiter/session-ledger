"""Real temporary git repositories and a recording `git` shim for tests.

Setup git runs the real binary directly (not the shim), so the shim's record
holds only the calls made by the code under test. Every repository lives
under the test's tmp_path.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

REAL_GIT = shutil.which("git") or "/usr/bin/git"

# Test-setup identity and config isolation; never reads the user's git config.
SETUP_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Ledger Test",
    "GIT_AUTHOR_EMAIL": "ledger-test@example.invalid",
    "GIT_COMMITTER_NAME": "Ledger Test",
    "GIT_COMMITTER_EMAIL": "ledger-test@example.invalid",
}
_LOCAL_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")

UNSET = "<unset>"
RECORDED_ENV = ("GIT_OPTIONAL_LOCKS", "GIT_TERMINAL_PROMPT", "LC_ALL", "GIT_DIR", "GIT_NO_LAZY_FETCH")


def git(repo: Path, *args: str, check: bool = True, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run setup git in `repo` (shell=False, timeout, captured)."""
    env = {k: v for k, v in os.environ.items() if k not in _LOCAL_VARS}
    env.update(SETUP_ENV)
    if env_extra:
        env.update(env_extra)
    result = subprocess.run(
        [REAL_GIT, "-C", str(repo), *args],
        shell=False,
        timeout=30,
        capture_output=True,
        check=False,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace')}")
    return result


def git_out(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.decode().strip()


def make_repo(path: Path, *, commit: bool = True) -> Path:
    """`git init -b main` at `path`, with one commit unless `commit=False`."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    if commit:
        (path / "README").write_text("hello\n")
        git(path, "add", "README")
        git(path, "commit", "-q", "-m", "init")
    return path


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def make_worktree(repo: Path, path: Path, branch: str = "side") -> Path:
    """Setup git `worktree add -b <branch> <path>` (a second worktree of `repo`)."""
    git(repo, "worktree", "add", "-q", "-b", branch, str(path))
    return path


_SHIM = """#!/bin/sh
[ "$1" = "--shim-warmup" ] && exit 0
{{
  printf 'CALL'
  for a in "$@"; do printf '\\037%s' "$a"; done
  printf '\\036%s\\037%s\\037%s\\037%s\\037%s\\n' \\
    "${{GIT_OPTIONAL_LOCKS-{unset}}}" "${{GIT_TERMINAL_PROMPT-{unset}}}" "${{LC_ALL-{unset}}}" "${{GIT_DIR-{unset}}}" \\
    "${{GIT_NO_LAZY_FETCH-{unset}}}"
}} >> '{record}'
if [ -n "$SHIM_SLEEP_ON" ]; then
  for a in "$@"; do
    if [ "$a" = "$SHIM_SLEEP_ON" ]; then exec /bin/sleep "${{SHIM_SLEEP_S:-5}}"; fi
  done
fi
if [ -n "$SHIM_FAIL_ON" ]; then
  for a in "$@"; do
    if [ "$a" = "$SHIM_FAIL_ON" ]; then echo "fatal: shim failure" >&2; exit 128; fi
  done
fi
exec '{real}' "$@"
"""


@dataclass(frozen=True)
class GitCall:
    argv: tuple[str, ...]
    env: dict[str, str]


@dataclass(frozen=True)
class GitShim:
    bin_dir: Path
    record_path: Path

    def calls(self) -> list[GitCall]:
        if not self.record_path.exists():
            return []
        result: list[GitCall] = []
        # Not splitlines(): it also splits on the \x1e separator used below.
        for line in self.record_path.read_text().split("\n"):
            if not line:
                continue
            argv_part, _, env_part = line.partition("\x1e")
            argv = tuple(argv_part.split("\x1f")[1:])
            env = dict(zip(RECORDED_ENV, env_part.split("\x1f")))
            result.append(GitCall(argv, env))
        return result


def write_shim(root: Path) -> GitShim:
    """Write `<root>/shim-bin/git` (0700); the caller puts it first on PATH."""
    bin_dir = root / "shim-bin"
    bin_dir.mkdir()
    record = root / "git-shim-calls.txt"
    for value in (str(record), REAL_GIT):
        assert "'" not in value
    shim = bin_dir / "git"
    shim.write_text(_SHIM.format(record=record, real=REAL_GIT, unset=UNSET))
    shim.chmod(stat.S_IRWXU)
    # macOS checks a newly written executable on its first run (com.apple.provenance); that took
    # 0.3-3 s here. Run it once now, recording nothing, so no timed git step pays for the check.
    subprocess.run([str(shim), "--shim-warmup"], check=True, timeout=30, capture_output=True)
    return GitShim(bin_dir, record)

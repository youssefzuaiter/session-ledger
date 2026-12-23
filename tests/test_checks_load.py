"""checks.toml: loading, validation, guards and matching (docs/M2.md §3.5, D-C1, D-C2, D-C7)."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest
from gitrepo import commit_all, make_repo, make_worktree

from session_ledger import checks

GOOD = """
[[repo]]
root = "{root}"

[[repo.check]]
name = "unit tests"
argv = ["python3", "-m", "pytest", "-q"]

[[repo.check]]
name = "lint"
argv = ["ruff", "check", "."]
timeout_s = 60
"""


def _write(path: Path, text: str | bytes, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    os.chmod(path, mode)
    return path


def _changed_ms(path: Path) -> int:
    st = os.stat(path)
    return max(st.st_mtime_ns, st.st_ctime_ns) // 1_000_000


def _load(path: Path, *, baseline_ms: int | None = None, **kw) -> checks.ChecksFile:
    """Load with a baseline just after the file's last change, unless one is given."""
    if baseline_ms is None and path.exists() and not path.is_symlink():
        baseline_ms = _changed_ms(path) + 1
    return checks.load_checks(path, baseline_ms if baseline_ms is not None else 0, **kw)


@pytest.fixture
def cfile(isolated) -> Path:
    return isolated.paths.data_dir / "checks.toml"


# ---------------------------------------------------------------- a valid file


def test_a_valid_file_is_parsed_with_defaults(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/Users/you/code/project"))
    cf = _load(cfile)
    assert (cf.status, cf.problem) == ("valid", None)
    assert cf.sha256 == hashlib.sha256(cfile.read_bytes()).hexdigest()
    (repo,) = cf.repos
    assert repo.root == "/Users/you/code/project"
    assert repo.checks == (
        checks.CheckSpec("unit tests", ("python3", "-m", "pytest", "-q"), 300),
        checks.CheckSpec("lint", ("ruff", "check", "."), 60),
    )


@pytest.mark.parametrize("text", ["", "# only a comment\n", '[[repo]]\nroot = "/a"\n'])
def test_files_with_nothing_to_run_are_valid(cfile: Path, text: str) -> None:
    cf = _load(_write(cfile, text))
    assert cf.status == "valid"
    assert all(not r.checks for r in cf.repos)


def test_limits_are_allowed_exactly(cfile: Path) -> None:
    repos = []
    for i in range(checks.MAX_REPOS):
        body = "".join(
            f'[[repo.check]]\nname = "{"n" * 59}{j}"\nargv = ["x"]\ntimeout_s = {1 if j % 2 else 540}\n'
            for j in range(checks.MAX_CHECKS_PER_REPO if i == 0 else 1)
        )
        repos.append(f'[[repo]]\nroot = "/r/{i}"\n{body}')
    cf = _load(_write(cfile, "\n".join(repos)))
    assert cf.status == "valid", cf.problem
    assert len(cf.repos) == 50 and len(cf.repos[0].checks) == 10


def test_the_same_name_in_two_repositories_is_fine(cfile: Path) -> None:
    text = '[[repo]]\nroot = "/a"\n[[repo.check]]\nname = "t"\nargv = ["x"]\n' \
           '[[repo]]\nroot = "/b"\n[[repo.check]]\nname = "t"\nargv = ["x"]\n'
    assert _load(_write(cfile, text)).status == "valid"


def test_an_empty_string_argument_is_allowed_after_the_program(cfile: Path) -> None:
    text = '[[repo]]\nroot = "/a"\n[[repo.check]]\nname = "t"\nargv = ["x", ""]\n'
    assert _load(_write(cfile, text)).status == "valid"


# ---------------------------------------------------------------- validation (§3.5, D-C7)

CHECK = '[[repo.check]]\nname = "{name}"\nargv = ["x"]\n'


def _repo(root: str = "/a", body: str = "") -> str:
    return f'[[repo]]\nroot = "{root}"\n{body}'


INVALID = {
    "syntax": ("[[repo]\n", "not valid TOML"),
    "unknown top key": ('x = 1\n' + _repo(), "unknown key 'x'"),
    "repo not a table array": ('repo = 1\n', "[[repo]]"),
    "repo items not tables": ('repo = [1, 2]\n', "[[repo]]"),
    "too many repos": ("".join(_repo(f"/r/{i}") for i in range(51)), "more than 50"),
    "unknown repo key": ('[[repo]]\nroot = "/a"\nroots = "/b"\n', "unknown key 'roots'"),
    "root missing": ('[[repo]]\n' + CHECK.format(name="t"), "root"),
    "root not a string": ('[[repo]]\nroot = 1\n', "root"),
    "root relative": (_repo("project"), "absolute"),
    "root with tilde": (_repo("~/project"), "absolute"),
    "root empty": (_repo(""), "absolute"),
    "duplicate roots": (_repo("/a") + _repo("/a/"), "same root"),
    "check not a table array": ('[[repo]]\nroot = "/a"\ncheck = 1\n', "[[repo.check]]"),
    "too many checks": (_repo(body="".join(CHECK.format(name=f"c{i}") for i in range(11))), "more than 10"),
    "unknown check key": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ncmd = "x"\n'), "unknown key 'cmd'"),
    "name missing": (_repo(body='[[repo.check]]\nargv = ["x"]\n'), "name"),
    "name not a string": (_repo(body='[[repo.check]]\nname = 3\nargv = ["x"]\n'), "name"),
    "name empty": (_repo(body=CHECK.format(name="")), "name"),
    "name blank": (_repo(body=CHECK.format(name="   ")), "name"),
    "name too long": (_repo(body=CHECK.format(name="n" * 61)), "60"),
    "name with a tab": (_repo(body=CHECK.format(name="a\\tb")), "control"),
    "name with a newline": (_repo(body=CHECK.format(name="a\\nb")), "control"),
    "duplicate names": (_repo(body=CHECK.format(name="t") + CHECK.format(name="t")), "duplicate"),
    "argv missing": (_repo(body='[[repo.check]]\nname = "t"\n'), "argv"),
    "argv empty": (_repo(body='[[repo.check]]\nname = "t"\nargv = []\n'), "argv"),
    "argv a string": (_repo(body='[[repo.check]]\nname = "t"\nargv = "pytest -q"\n'), "argv"),
    "argv with a number": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x", 1]\n'), "argv"),
    "argv program empty": (_repo(body='[[repo.check]]\nname = "t"\nargv = [""]\n'), "argv"),
    "argv with NUL": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x", "a\\u0000b"]\n'), "NUL"),
    "timeout 0": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ntimeout_s = 0\n'), "timeout_s"),
    "timeout 541": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ntimeout_s = 541\n'), "timeout_s"),
    "timeout bool": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ntimeout_s = true\n'), "timeout_s"),
    "timeout float": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ntimeout_s = 1.5\n'), "timeout_s"),
    "timeout string": (_repo(body='[[repo.check]]\nname = "t"\nargv = ["x"]\ntimeout_s = "300"\n'), "timeout_s"),
}


@pytest.mark.parametrize("case", sorted(INVALID))
def test_each_validation_rule_makes_the_whole_file_invalid(cfile: Path, case: str) -> None:
    text, fragment = INVALID[case]
    cf = _load(_write(cfile, text))
    assert cf.status == "invalid", case
    assert fragment in cf.problem
    assert cf.repos == ()
    assert cf.sha256 == hashlib.sha256(cfile.read_bytes()).hexdigest()  # kept for the audit (MD1)
    assert "\n" not in cf.problem


def test_the_first_problem_names_its_entry(cfile: Path) -> None:
    text = _repo("/a", CHECK.format(name="ok")) + _repo("/b", '[[repo.check]]\nname = "t"\nargv = []\n')
    assert _load(_write(cfile, text)).problem.startswith("repo 2, check 1:")


def test_text_that_is_not_utf8_is_invalid(cfile: Path) -> None:
    cf = _load(_write(cfile, b'[[repo]]\nroot = "/caf\xe9"\n'))
    assert (cf.status, cf.problem) == ("invalid", "not UTF-8 text")


def test_a_file_over_256_kib_is_invalid(cfile: Path) -> None:
    cf = _load(_write(cfile, "#" * (checks.FILE_MAX_BYTES + 1)))
    assert cf.status == "invalid" and "larger than 256 KiB" in cf.problem
    assert cf.sha256 is None
    assert _load(_write(cfile, "#" * checks.FILE_MAX_BYTES)).status == "valid"


# ---------------------------------------------------------------- guards (§3.5, D-C1, D-C2)


def test_no_file_is_absent(cfile: Path) -> None:
    assert checks.load_checks(cfile, 10**13) == checks.ChecksFile("absent")


def test_a_symlink_is_invalid_even_to_a_good_file(cfile: Path, isolated) -> None:
    target = _write(isolated.root / "elsewhere.toml", GOOD.format(root="/a"))
    cfile.parent.mkdir(parents=True, exist_ok=True)
    cfile.symlink_to(target)
    cf = checks.load_checks(cfile, _changed_ms(target) + 10_000)
    assert (cf.status, cf.problem) == ("invalid", "checks.toml is a symbolic link")


def test_a_directory_is_invalid(cfile: Path) -> None:
    cfile.mkdir(parents=True)
    assert checks.load_checks(cfile, 10**13).problem == "checks.toml is not a regular file"


def test_a_fifo_is_invalid_and_does_not_block(cfile: Path) -> None:
    cfile.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(cfile, 0o600)
    started = time.monotonic()
    cf = checks.load_checks(cfile, 10**13)
    assert time.monotonic() - started < 2
    assert (cf.status, cf.problem) == ("invalid", "checks.toml is not a regular file")


def test_a_file_owned_by_someone_else_is_invalid(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/a"))
    cf = _load(cfile, owner_uid=os.getuid() + 1)
    assert (cf.status, cf.problem) == ("invalid", "checks.toml is not owned by you")
    assert cf.sha256 is not None


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o660, 0o666, 0o622])
def test_a_file_writable_by_group_or_others_is_invalid(cfile: Path, mode: int) -> None:
    cf = _load(_write(cfile, GOOD.format(root="/a"), mode))
    assert (cf.status, cf.problem) == ("invalid", "checks.toml is writable by group or others")


@pytest.mark.parametrize("mode", [0o600, 0o644, 0o400, 0o444])
def test_readable_by_others_is_fine(cfile: Path, mode: int) -> None:
    assert _load(_write(cfile, GOOD.format(root="/a"), mode)).status == "valid"


def test_a_file_changed_after_the_baseline_is_ignored(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/a"))
    cf = _load(cfile, baseline_ms=_changed_ms(cfile) - 1)
    assert (cf.status, cf.problem) == ("ignored_changed", "changed after the baseline")
    assert cf.repos == ()
    assert cf.sha256 == hashlib.sha256(cfile.read_bytes()).hexdigest()


def test_a_change_in_the_baseline_millisecond_is_ignored(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/a"))
    assert _load(cfile, baseline_ms=_changed_ms(cfile)).status == "ignored_changed"
    assert _load(cfile, baseline_ms=_changed_ms(cfile) + 1).status == "valid"


def test_an_old_mtime_set_by_touch_does_not_hide_a_change(cfile: Path) -> None:
    """D-C2: `touch -t` can set mtime back, not ctime."""
    _write(cfile, GOOD.format(root="/a"))
    baseline_ms = _changed_ms(cfile) - 1  # the file was edited after this baseline...
    an_hour_ago = time.time_ns() - 3600 * 10**9
    os.utime(cfile, ns=(an_hour_ago, an_hour_ago))  # ...then its mtime was set back
    assert os.stat(cfile).st_mtime_ns // 1_000_000 < baseline_ms
    assert _load(cfile, baseline_ms=baseline_ms).status == "ignored_changed"


def test_a_chmod_after_the_baseline_also_counts_as_a_change(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/a"))
    baseline_ms = _changed_ms(cfile) + 1
    time.sleep(0.01)
    os.chmod(cfile, 0o400)
    assert _load(cfile, baseline_ms=baseline_ms).status == "ignored_changed"


def test_with_no_baseline_the_file_is_ignored(cfile: Path) -> None:
    """D-C1: its time can't be compared with anything."""
    _write(cfile, GOOD.format(root="/a"))
    cf = checks.load_checks(cfile, None)
    assert (cf.status, cf.problem) == ("ignored_changed", "no baseline to compare its time with")
    assert cf.sha256 is not None


def test_permissions_are_checked_before_the_time(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/a"), 0o666)
    assert checks.load_checks(cfile, None).status == "invalid"


def test_the_time_is_checked_before_the_content(cfile: Path) -> None:
    _write(cfile, "[[repo]\n")
    assert checks.load_checks(cfile, _changed_ms(cfile) - 1).status == "ignored_changed"


# ---------------------------------------------------------------- matching (§3.5)


def _valid(cfile: Path, *roots: str) -> checks.ChecksFile:
    text = "".join(_repo(root, CHECK.format(name=f"check {i}")) for i, root in enumerate(roots))
    cf = _load(_write(cfile, text))
    assert cf.status == "valid", cf.problem
    return cf


def test_an_entry_for_the_worktree_root_is_used(cfile: Path, repo: Path) -> None:
    real = os.path.realpath(repo)
    view = checks.checks_for(_valid(cfile, "/elsewhere", str(repo)), real, real)
    assert view.status == "used"
    assert [c.name for c in view.checks] == ["check 1"]
    assert view.sha256 is not None


def test_a_root_reached_through_a_symlink_matches(cfile: Path, repo: Path, isolated) -> None:
    link = isolated.root / "link-to-repo"
    link.symlink_to(repo)
    real = os.path.realpath(repo)
    assert checks.checks_for(_valid(cfile, str(link)), real, real).status == "used"


def test_the_main_worktree_entry_applies_in_another_worktree(cfile: Path, isolated) -> None:
    main = make_repo(isolated.root / "main")
    (main / "a.txt").write_text("a\n")
    commit_all(main, "a")
    other = make_worktree(main, isolated.root / "other")
    worktree, repo_root = os.path.realpath(other), os.path.realpath(main)
    assert checks.checks_for(_valid(cfile, str(main)), worktree, repo_root).status == "used"
    assert checks.checks_for(_valid(cfile, str(other)), worktree, repo_root).status == "used"


def test_no_matching_entry(cfile: Path, repo: Path) -> None:
    real = os.path.realpath(repo)
    view = checks.checks_for(_valid(cfile, "/elsewhere"), real, real)
    assert (view.status, view.checks) == ("no_entry", ())


def test_outside_git_no_entry_applies(cfile: Path, isolated) -> None:
    folder = isolated.root / "plain"
    folder.mkdir()
    view = checks.checks_for(_valid(cfile, str(folder)), None, None)
    assert view.status == "no_entry"


@pytest.mark.parametrize("status", ["absent", "ignored_changed", "invalid"])
def test_other_statuses_pass_through_with_no_checks(status: str) -> None:
    cf = checks.ChecksFile(status, sha256="ab" * 32 if status != "absent" else None, problem="why")
    view = checks.checks_for(cf, "/r", "/r")
    assert (view.status, view.checks, view.problem, view.sha256) == (status, (), "why", cf.sha256)


# ---------------------------------------------------------------- doctor reads it without the time guard (D-E2)


def test_without_the_time_guard_a_file_newer_than_any_baseline_is_valid(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/Users/you/code/project"))
    assert checks.load_checks(cfile, None).status == "ignored_changed"  # the default is unchanged
    cf = checks.load_checks(cfile, None, time_guard=False)
    assert (cf.status, len(cf.repos), cf.sha256) == ("valid", 1, hashlib.sha256(cfile.read_bytes()).hexdigest())


def test_without_the_time_guard_the_other_guards_still_apply(cfile: Path) -> None:
    _write(cfile, GOOD.format(root="/Users/you/code/project"), mode=0o620)
    cf = checks.load_checks(cfile, None, time_guard=False)
    assert (cf.status, cf.problem) == ("invalid", checks.UNSAFE_MODE)
    _write(cfile, GOOD.format(root="/Users/you/code/project"))
    cf = checks.load_checks(cfile, None, time_guard=False, owner_uid=os.getuid() + 1)
    assert (cf.status, cf.problem) == ("invalid", checks.NOT_OWNED)
    assert set(checks.UNSAFE_PROBLEMS) == {checks.NOT_OWNED, checks.UNSAFE_MODE}

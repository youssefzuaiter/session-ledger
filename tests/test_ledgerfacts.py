"""What the ledger adds to a readable file (docs/M4.md §4.3)."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import time

import pytest
from gitrepo import commit_all, git, git_out, make_repo, make_worktree
from helpers import make_event, make_v1_db, make_v2_db
from wrapdata import T_VERIFY, ev, saved_wrap

from session_ledger import db, ledgerfacts
from session_ledger.ledgerfacts import Ledger

SID = "d6d2f2e1-1111-4222-8333-444444444444"
OTHER = "0a1b2c3d-1111-4222-8333-444444444444"
COMMITS = "- **Commits in this repository during the conversation"
UNAVAILABLE = ("- **Git:** not available", "- **/wrap:** not available")


@pytest.fixture(autouse=True)
def utc():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def conn(isolated):
    conn = db.connect(isolated.paths.db, busy_timeout_ms=1000)
    yield conn
    conn.close()


def facts(isolated, sid: str = SID) -> tuple[str, ...]:
    with Ledger(isolated.paths.db) as ledger:
        return ledger.lines(sid)


def event(conn, repo, sha: str | None, ms: int = 1, kind: str = "session_start", **over) -> None:
    fields = {"is_git_repo": True, "branch": "main", "head_state": "branch" if sha else "unborn", "head_sha": sha,
              "worktree_path": str(repo), "repo_root": str(repo), "git_common_dir": f"{repo}/.git"}
    db.insert_event(conn, make_event(SID, kind, ms, **{**fields, **over}))


def commit(repo, subject: str) -> str:
    (repo / "README").write_text(subject)
    commit_all(repo, subject)
    return git_out(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(isolated):
    return make_repo(isolated.root / "repo")


# ------------------------------------------------------------------ git and commits


def test_branch_heads_and_commits(isolated, conn, repo) -> None:
    first = git_out(repo, "rev-parse", "HEAD")
    event(conn, repo, first)
    a, b = commit(repo, "Fix the <loop>\n\nbody"), commit(repo, "Add x\x1b[31m")
    event(conn, repo, b, 2, "session_end")
    commit(repo, "after the conversation")
    assert facts(isolated) == (
        f"- **Git:** main, {first[:7]} to {b[:7]}",
        f"{COMMITS}** (other sessions' may be among them):",
        f"  - {b[:7]} Add x",
        f"  - {a[:7]} Fix the \\<loop>",
        "- **/wrap:** none saved",
    )


def test_no_commits(isolated, conn, repo, git_shim) -> None:
    head = git_out(repo, "rev-parse", "HEAD")
    event(conn, repo, head)
    event(conn, repo, head, 2, "session_end")
    assert facts(isolated)[:2] == (f"- **Git:** main, {head[:7]} (unchanged)", f"{COMMITS}:** none")
    assert git_shim.calls() == []  # nothing to ask git


def test_at_most_50_commits(isolated, conn, repo) -> None:
    first = git_out(repo, "rev-parse", "HEAD")
    event(conn, repo, first)
    for i in range(51):
        git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"), 2)
    lines = facts(isolated)
    assert len([x for x in lines if x.startswith("  - ")]) == 51
    assert lines[2].endswith(" c50") and lines[52] == "  - and more"


def test_git_is_called_once_read_only(isolated, conn, repo, git_shim) -> None:
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"))
    event(conn, repo, commit(repo, "x"), 2)
    facts(isolated)
    (call,) = git_shim.calls()
    assert call.argv[:4] == ("-C", str(repo), "--no-optional-locks", "log") and call.argv[-1] == "--"
    assert (call.env["GIT_OPTIONAL_LOCKS"], call.env["GIT_TERMINAL_PROMPT"]) == ("0", "0")
    assert call.env["GIT_NO_LAZY_FETCH"] == "1"


def test_the_branch_changed_or_there_is_none(isolated, conn, repo) -> None:
    first = git_out(repo, "rev-parse", "HEAD")
    event(conn, repo, first)
    last = commit(repo, "x")
    event(conn, repo, last, 2, branch="feature")
    assert facts(isolated)[0] == f"- **Git:** main to feature, {first[:7]} to {last[:7]}"
    event(conn, repo, last, 3, branch=None, head_state="detached")
    assert facts(isolated)[0] == f"- **Git:** main to no branch, {first[:7]} to {last[:7]}"


def test_a_repository_without_commits(isolated, conn) -> None:
    repo = make_repo(isolated.root / "new", commit=False)
    event(conn, repo, None)
    assert facts(isolated)[:2] == ("- **Git:** main, no commits yet", f"{COMMITS}:** none")
    last = commit(repo, "the first")
    event(conn, repo, last, 2)
    assert facts(isolated)[0] == f"- **Git:** main, no commits yet to {last[:7]}"
    assert facts(isolated)[2] == f"  - {last[:7]} the first"


@pytest.mark.parametrize("gone", ["repository", "commit", "git fails", "git hangs"])
def test_commits_that_cannot_be_listed(isolated, conn, repo, gone, git_shim, monkeypatch) -> None:
    first = git_out(repo, "rev-parse", "HEAD")
    last = commit(repo, "x")
    event(conn, repo, first)
    event(conn, repo, "a" * 40 if gone == "commit" else last, 2)
    if gone == "repository":
        shutil.rmtree(repo)
    if gone == "git fails":
        monkeypatch.setenv("SHIM_FAIL_ON", "log")
    if gone == "git hangs":
        monkeypatch.setenv("SHIM_SLEEP_ON", "log")
        monkeypatch.setattr(ledgerfacts, "GIT_TIMEOUT_S", 0.3)
    lines = facts(isolated)
    assert lines[0].startswith("- **Git:** main, ") and lines[1] == f"{COMMITS}:** not available"


def test_a_removed_worktree_uses_the_repository(isolated, conn, repo) -> None:
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"), worktree_path=str(isolated.root / "gone"))
    last = commit(repo, "x")
    event(conn, repo, last, 2, worktree_path=str(isolated.root / "gone"))
    assert facts(isolated)[2] == f"  - {last[:7]} x"


def test_two_repositories(isolated, conn, repo) -> None:
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"))
    other = make_repo(isolated.root / "other")
    head = git_out(other, "rev-parse", "HEAD")
    event(conn, other, head, 2)
    assert facts(isolated)[:2] == (f"- **Git:** main, {head[:7]}, after a move from another repository",
                                   f"{COMMITS}:** not available")


def test_no_git_repository(isolated, conn) -> None:
    db.insert_event(conn, make_event(SID, is_git_repo=False))
    assert facts(isolated) == ("- **Git:** no git repository", "- **/wrap:** none saved")


def test_an_incomplete_snapshot_is_not_no_repository(isolated, conn, repo) -> None:
    db.insert_event(conn, make_event(SID, occurred_ms=1, is_git_repo=None))
    assert facts(isolated) == ("- **Git:** not available", "- **/wrap:** none saved")
    event(conn, repo, None, 2, head_state=None, branch=None)  # `git status` didn't finish
    assert facts(isolated)[0] == "- **Git:** not available"


def test_a_folder_that_became_a_repository(isolated, conn, repo) -> None:
    db.insert_event(conn, make_event(SID, occurred_ms=1, is_git_repo=False))
    head = git_out(repo, "rev-parse", "HEAD")
    event(conn, repo, head, 2)
    assert facts(isolated)[0] == f"- **Git:** main, {head[:7]} (unchanged)"


def test_a_sha_that_is_not_one_never_reaches_git(isolated, conn, repo, git_shim) -> None:
    event(conn, repo, "--output=/tmp/x")
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"), 2)
    assert facts(isolated)[1] == f"{COMMITS}:** not available" and git_shim.calls() == []


# ------------------------------------------------------------------ places the hourly job stays out of

STAYED_OUT = (f"{COMMITS}:** not looked up by the hourly job (macOS protects this folder; "
              "`session-ledger archive` adds them)")


def as_the_job(isolated, home=None) -> Ledger:
    return Ledger(isolated.paths.db, stay_out_of=ledgerfacts.protected_places(home or isolated.home))


def with_a_commit(conn, repo, **over) -> None:
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"), **over)
    event(conn, repo, commit(repo, "x"), 2, **over)


@pytest.mark.parametrize("place", ["Desktop", "Documents", "Downloads", "Library"])
def test_the_job_never_opens_a_repository_in_a_protected_folder(isolated, conn, git_shim, place) -> None:
    repo = make_repo(isolated.home / place / "a" / "repo")
    with_a_commit(conn, repo)
    with as_the_job(isolated) as ledger:
        assert ledger.lines(SID)[1] == STAYED_OUT
    assert git_shim.calls() == []
    assert facts(isolated)[2].endswith(" x") and len(git_shim.calls()) == 1  # a run by hand looks


def test_the_job_does_not_even_check_whether_the_folder_exists(isolated, conn, monkeypatch) -> None:
    repo = make_repo(isolated.home / "Desktop" / "repo")
    with_a_commit(conn, repo)
    looked: list[str] = []
    real = ledgerfacts.os.path.isdir
    monkeypatch.setattr(ledgerfacts.os.path, "isdir", lambda p: looked.append(str(p)) or real(p))
    with as_the_job(isolated) as ledger:
        ledger.lines(SID)
    assert [p for p in looked if "Desktop" in p] == []


def test_a_worktree_elsewhere_whose_repository_is_protected(isolated, conn, git_shim) -> None:
    repo = make_repo(isolated.home / "Documents" / "repo")
    worktree = make_worktree(repo, isolated.home / "worktree")
    with_a_commit(conn, worktree, repo_root=str(worktree), git_common_dir=str(repo / ".git"))
    with as_the_job(isolated) as ledger:
        assert ledger.lines(SID)[1] == STAYED_OUT
    assert git_shim.calls() == []


def test_which_places_are_protected(isolated) -> None:
    home = isolated.home
    places = ledgerfacts.protected_places(home)
    for inside in (home / "Desktop", home / "Desktop" / "x", f"{home}/desktop/X", "/Volumes/Disk/repo",
                   f"{home}/code/../Documents/x"):
        assert ledgerfacts.is_protected(str(inside), places), inside
    for outside in (home, home / "Desktop-old" / "x", home / "code" / "Desktop", "/Users/other/code"):
        assert not ledgerfacts.is_protected(str(outside), places), outside


def test_a_home_folder_behind_a_link(isolated) -> None:
    link = isolated.root / "link"
    link.symlink_to(isolated.home)
    assert ledgerfacts.is_protected(f"{isolated.home}/Desktop/x", ledgerfacts.protected_places(link))


def test_the_job_does_look_elsewhere(isolated, conn, repo) -> None:
    with_a_commit(conn, repo)
    with as_the_job(isolated) as ledger:
        assert ledger.lines(SID)[2].endswith(" x")


def test_only_a_run_by_hand_has_something_to_add(isolated, conn) -> None:
    with_a_commit(conn, make_repo(isolated.home / "Desktop" / "repo"))
    with as_the_job(isolated) as job:
        ledger_lines, seen = job.lines(SID), job.mark(SID)
        assert STAYED_OUT in ledger_lines and not job.has_news(SID, seen)
    with as_the_job(isolated) as next_job, Ledger(isolated.paths.db) as by_hand:
        assert not next_job.has_news(SID, seen) and by_hand.has_news(SID, seen)
        by_hand.lines(SID)
        complete = by_hand.mark(SID)
        assert complete != seen and not by_hand.has_news(SID, complete)
        assert not next_job.has_news(SID, complete)  # the job leaves the complete file alone
    event(conn, isolated.home / "Desktop" / "repo", "a" * 40, 3)
    with as_the_job(isolated) as ledger:
        assert ledger.has_news(SID, complete) and ledger.has_news(SID, seen)


def test_a_ledger_that_is_not_available_has_no_news(isolated, conn) -> None:
    db.insert_event(conn, make_event(SID))
    with Ledger(isolated.root / "none.db") as ledger:
        assert not ledger.has_news(SID, "1.0") and not ledger.has_news(SID, None)
    with Ledger(isolated.paths.db) as ledger:
        assert ledger.has_news(SID, None)


# ------------------------------------------------------------------ /wrap


def test_the_latest_wrap(isolated, conn) -> None:
    db.insert_event(conn, make_event(SID, is_git_repo=False))
    saved_wrap(conn, [("old claim", [])], ["open"], session_id=SID, created_ms=T_VERIFY)
    saved_wrap(conn, [("The loss\ngoes <down>", [ev(), ev("file_exists")]), ("Docs", [])], ["verified", "claimed_only"],
               session_id=SID, created_ms=T_VERIFY + 3_600_000)
    for other in (OTHER, f"{SID}-2"):
        saved_wrap(conn, [("not mine", [])], ["open"], session_id=other, created_ms=T_VERIFY + 7_200_000)
    when = ledgerfacts.moment(T_VERIFY + 3_600_000)
    assert facts(isolated)[1:] == (f"- **/wrap:** {when}", "  - verified: The loss goes \\<down> (2 pass)",
                                   "  - claimed only: Docs (no evidence)")


def test_a_wrap_without_claims(isolated, conn) -> None:
    db.insert_event(conn, make_event(SID, is_git_repo=False))
    saved_wrap(conn, [], [], session_id=SID, created_ms=T_VERIFY)
    assert facts(isolated)[1:] == (f"- **/wrap:** {ledgerfacts.moment(T_VERIFY)}", "  - no claims")


# ------------------------------------------------------------------ the ledger itself


def test_a_session_the_ledger_does_not_know(isolated, conn) -> None:
    db.insert_event(conn, make_event(OTHER))
    assert facts(isolated) == ("- **Git:** not recorded by the ledger", "- **/wrap:** not recorded by the ledger")


def test_no_ledger(isolated) -> None:
    assert facts(isolated) == UNAVAILABLE
    assert not isolated.paths.db.exists()


def test_a_ledger_that_is_damaged_older_or_newer(isolated) -> None:
    isolated.paths.db.parent.mkdir(mode=0o700)
    isolated.paths.db.write_bytes(b"not a database" * 100)
    assert facts(isolated) == UNAVAILABLE
    for make in (make_v1_db, make_v2_db):
        isolated.paths.db.unlink()
        make(isolated.paths.db, [make_event(SID)])
        assert facts(isolated) == UNAVAILABLE
        assert sqlite3.connect(isolated.paths.db).execute("PRAGMA user_version").fetchone()[0] < 3  # not migrated
    with sqlite3.connect(isolated.paths.db) as raw:
        raw.execute("PRAGMA user_version = 4")
    assert facts(isolated) == UNAVAILABLE


def test_a_busy_ledger_costs_one_wait_for_the_whole_run(isolated, conn, monkeypatch) -> None:
    db.insert_event(conn, make_event(SID))
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(ledgerfacts, "BUSY_TIMEOUT_MS", 200)
    started = time.monotonic()
    with Ledger(isolated.paths.db) as ledger:
        assert [ledger.lines(SID) for _ in range(20)] == [UNAVAILABLE] * 20 and ledger.mark(SID) is None
    assert time.monotonic() - started < 2
    conn.execute("ROLLBACK")


def test_the_ledger_is_only_read(isolated, conn, repo) -> None:
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"))
    saved_wrap(conn, [("c", [])], ["open"], session_id=SID)
    conn.close()
    before = hashlib.sha256(isolated.paths.db.read_bytes()).hexdigest()
    facts(isolated)
    assert hashlib.sha256(isolated.paths.db.read_bytes()).hexdigest() == before


def test_the_mark_changes_when_the_ledger_has_something_new(isolated, conn) -> None:
    def mark(sid: str = SID) -> str | None:
        with Ledger(isolated.paths.db) as ledger:
            return ledger.mark(sid)

    unknown = mark()
    assert unknown is not None and unknown == mark(OTHER)
    db.insert_event(conn, make_event(SID))
    started = mark()
    db.insert_event(conn, make_event(SID, "session_end"))
    ended = mark()
    saved_wrap(conn, [], [], session_id=SID)
    assert len({unknown, started, ended, mark()}) == 4 and mark(OTHER) == unknown


def test_problems_are_logged_without_paths_or_messages(isolated, conn, repo, git_shim, monkeypatch) -> None:
    from session_ledger import log

    log.configure(isolated.paths.log, "archive")
    event(conn, repo, git_out(repo, "rev-parse", "HEAD"))
    event(conn, repo, commit(repo, "x"), 2)
    monkeypatch.setenv("SHIM_FAIL_ON", "log")
    facts(isolated)
    with Ledger(isolated.root / "MARKER" / "ledger.db"):
        pass
    text = isolated.paths.log.read_text()
    assert "commits_failed code=exit" in text and "ledger_unavailable type=LedgerDBError" in text
    assert "shim failure" not in text and str(repo) not in text and "MARKER" not in text

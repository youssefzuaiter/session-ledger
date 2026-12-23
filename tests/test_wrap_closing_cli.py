"""Closing open items with the real commands, from one session's `/wrap` to the next session's note
(docs/M3.md §4.2 to §4.5). Every run sets CLAUDE_PROJECT_DIR, so git only ever sees folders under tmp_path.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from checksfile import marker_code, py_argv, write_checks
from gitrepo import GitShim, commit_all, make_worktree
from helpers import child_env, python_argv
from hookrun import RUN_MAIN, fixture_payload, project_env, realpath, run_cli, run_hook

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
S3 = "33333333-3333-4333-8333-333333333333"
CLAIM = "SECRET push main to a remote"
NOTE = "SECRET no remote is set up"
ROOMY = ("import session_ledger.config as _c\n"
         "_c.HOOK_BUDGET_NOTE_MS = 30_000\n"
         "_c.GIT_BUDGET_NOTE_MS = 20_000\n")
EARLIER = "Open items from earlier sessions in this repository:"
OWN = "Items this session's current wrap left open or failed:"
YES = {"question": "Is main pushed?", "answer": "Yes, SECRET", "result": "pass", "claims": [0]}


@pytest.fixture(autouse=True)
def _git_isolation(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", realpath(isolated.root))


def start(isolated, workdir: Path, sid: str) -> None:
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(workdir))
    assert run_hook("capture-start", payload, env=project_env(workdir)).silent_and_zero
    time.sleep(0.01)


def end(isolated, workdir: Path, sid: str) -> None:
    payload = fixture_payload("s11b-end-prompt-input-exit.json", isolated.home, session_id=sid, cwd=str(workdir))
    assert run_hook("capture-end", payload, env=project_env(workdir)).silent_and_zero


def note(isolated, workdir: Path) -> str:
    """What a new session in `workdir` would be told."""
    payload = fixture_payload("s11b-start-startup.json", isolated.home, cwd=str(workdir), source="startup")
    run = run_hook("start-note", payload, env=project_env(workdir), inject=ROOMY)
    assert (run.returncode, run.stderr) == (0, b"")
    return run.stdout.decode()


def step(workdir: Path, sid: str, name: str, doc=None, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return run_cli(["wrap", name, "--session", sid, *args], cwd=workdir, timeout=120,
                   env=project_env(workdir, CLAUDE_CODE_SESSION_ID=sid, **extra),
                   input=None if doc is None else json.dumps(doc))


def ok(cp: subprocess.CompletedProcess[str]) -> str:
    assert (cp.returncode, cp.stderr) == (0, ""), cp.stderr
    return cp.stdout


def verify(workdir: Path, sid: str, *claims) -> dict:
    return json.loads(ok(step(workdir, sid, "verify", {"claims": list(claims)})))


def refused(cp: subprocess.CompletedProcess[str]) -> str:
    assert (cp.returncode, cp.stdout) == (2, "") and cp.stderr.count("\n") == 1, cp
    assert cp.stderr.startswith("wrap-verify-error: invalid input: ")
    assert cp.stderr.endswith("Fix the claims and run wrap verify again.\n")
    return cp.stderr


def save(workdir: Path, sid: str, wrap_id: str, *task_labels: str, answers=None, notes=None) -> str:
    doc: dict = {"tasks": [{"claim_index": i, "label": label, "note": (notes or {}).get(i)}
                           for i, label in enumerate(task_labels)]}
    if answers:
        doc["answers"] = answers
    return ok(step(workdir, sid, "save", doc, "--wrap", wrap_id))


def leave_open(isolated, workdir: Path, sid: str = S1, claim: str = CLAIM) -> str:
    """A whole earlier session that leaves one item open; returns the item's full task id."""
    start(isolated, workdir, sid)
    save(workdir, sid, verify(workdir, sid, {"text": claim})["wrap_id"], "open", notes={0: NOTE})
    with_claim = [r for r in rows(isolated, "SELECT id, claim, session_id FROM tasks") if r[1:] == (claim, sid)]
    return with_claim[-1][0]


def rows(isolated, sql: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{isolated.paths.db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def section(text: str, header: str) -> list[str]:
    lines = text.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(header))
    found = [lines[at]]
    for line in lines[at + 1:]:
        if not line.startswith("  "):
            break
        found.append(line)
    return found


# ------------------------------------------------------------ from open to closed


def test_an_item_is_shown_closed_by_evidence_and_then_gone(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    end(isolated, repo, S1)  # or it counts as overlapping, and nothing could be verified
    assert f'"{CLAIM}" (note: {NOTE})' in note(isolated, repo)

    start(isolated, repo, S2)
    context = section(ok(step(repo, S2, "context")), EARLIER)
    assert context[0] == f"{EARLIER} 1" and len(context) == 2
    assert re.fullmatch(rf"  {item[:8]}  open    \S+  {CLAIM} \(note: {NOTE}\)", context[1])

    (repo / "pushed.txt").write_text("x\n")
    commit_all(repo, "Push")
    out = verify(repo, S2, {"text": "Pushed main", "checks": [{"kind": "file_created", "path": "pushed.txt"}],
                            "closes": [item[:8]]}, {"text": "Read the docs", "closes": []})
    assert out["claims"][0]["closes"] == [{"id": item[:8], "label": "open", "text": CLAIM}]
    assert "closes" not in out["claims"][1]
    assert "closes its items only if" in out["reminder"]
    pending = json.loads((isolated.paths.pending_dir / f"{out['wrap_id']}.json").read_text())
    assert pending["claims"][0]["closes"] == [item] and "closes" not in pending["claims"][1]

    summary = save(repo, S2, out["wrap_id"], "verified", "claimed_only").splitlines()
    at = summary.index("verified           Pushed main · file_created pushed.txt pass")
    assert summary[at + 1] == f'  closes {item[:8]} (open): "{CLAIM}"'
    assert "Open items in this repository now: 0" in summary
    ((task_id, _, wrap_id),) = rows(isolated, "SELECT task_id, closed_by_task_id, wrap_id FROM closures")
    assert (task_id, wrap_id) == (item, out["wrap_id"])

    assert note(isolated, repo) == ""
    start(isolated, repo, S3)
    assert section(ok(step(repo, S3, "context")), EARLIER) == [f"{EARLIER} none"]
    again = step(repo, S3, "verify", {"claims": [{"text": "Pushed main again", "closes": [item[:8]]}]})
    assert f"claims[0].closes: {item[:8]}: no open item" in refused(again)


def test_an_unsettled_claim_leaves_the_item_in_the_note(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    start(isolated, repo, S2)
    out = verify(repo, S2, {"text": "Pushed main", "closes": [item]})
    summary = save(repo, S2, out["wrap_id"], "claimed_only")
    assert f'  still open {item[:8]}: "{CLAIM}" (a claimed only claim closes nothing)\n' in summary
    assert rows(isolated, "SELECT * FROM closures") == []
    assert f'"{CLAIM}"' in note(isolated, repo)


def test_a_linked_worktree_can_close_the_repositorys_item(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    side = make_worktree(repo, isolated.root / "side")
    start(isolated, side, S2)
    assert section(ok(step(side, S2, "context")), EARLIER)[0] == f"{EARLIER} 1"
    out = verify(side, S2, {"text": "Pushed main", "closes": [item[:8]]})
    assert f"closes {item[:8]} (open)" in save(side, S2, out["wrap_id"], "confirmed_by_user", answers=[YES])
    assert note(isolated, repo) == ""


def test_two_saves_at_once_close_an_item_once(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    wraps = {}
    for sid in (S2, S3):
        start(isolated, repo, sid)
        wraps[sid] = verify(repo, sid, {"text": "Pushed main", "closes": [item]})["wrap_id"]
    doc = json.dumps({"answers": [YES], "tasks": [{"claim_index": 0, "label": "confirmed_by_user"}]})
    running = [subprocess.Popen(
        python_argv(RUN_MAIN, "wrap", "save", "--session", sid, "--wrap", wrap_id), cwd=repo, text=True, shell=False,
        env=child_env(project_env(repo, CLAUDE_CODE_SESSION_ID=sid)), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE) for sid, wrap_id in wraps.items()]
    for process in running:
        process.stdin.write(doc)
        process.stdin.close()
        process.stdin = None
    results = [process.communicate(timeout=60) for process in running]
    assert [p.returncode for p in running] == [0, 0], results
    found = sorted(re.search(rf"^  (closes|already closed) {item[:8]}", out, re.M).group(1) for out, _ in results)
    assert found == ["already closed", "closes"]
    assert len(rows(isolated, "SELECT * FROM closures")) == 1 and len(rows(isolated, "SELECT * FROM wraps")) == 3


# ------------------------------------------------------------ this session's own earlier items


def test_a_second_wrap_shows_what_the_first_one_left_open(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    text = ok(step(repo, S1, "context"))
    assert section(text, EARLIER) == [f"{EARLIER} none"]
    assert section(text, OWN) == [
        f"{OWN} 1",
        f"  open    {CLAIM} (note: {NOTE})",
        "  Saving a new wrap replaces that wrap: state again any of these that still holds.",
    ]
    assert item[:8] not in text
    message = refused(step(repo, S1, "verify", {"claims": [{"text": "x", "closes": [item[:8]]}]}))
    assert f"claims[0].closes: {item[:8]}: this session's own earlier wrap left it open" in message


def test_without_own_items_there_is_no_such_section(isolated, repo: Path) -> None:
    leave_open(isolated, repo)
    start(isolated, repo, S2)
    assert OWN not in ok(step(repo, S2, "context"))


# ------------------------------------------------------------ outside git, and when git fails


def test_outside_git_nothing_can_be_closed(isolated, repo: Path) -> None:
    item = leave_open(isolated, repo)
    plain = isolated.root / "plain"
    plain.mkdir()
    own = leave_open(isolated, plain, S2, "SECRET own item outside git")
    text = ok(step(plain, S2, "context"))
    assert section(text, EARLIER) == [f"{EARLIER} not available (not a git repository)"]
    assert section(text, OWN)[:2] == [f"{OWN} 1", f"  open    SECRET own item outside git (note: {NOTE})"]
    for given in (item, own):
        message = refused(step(plain, S2, "verify", {"claims": [{"text": "x", "closes": [given]}]}))
        assert "open items are not available (not a git repository)" in message
    out = verify(plain, S2, {"text": "Read the notes"})
    assert "Open items in this repository now: not available (no git repository found)\n" in save(
        plain, S2, out["wrap_id"], "claimed_only")


def test_when_git_fails_its_reason_is_given(isolated, repo: Path, git_shim: GitShim) -> None:
    item = leave_open(isolated, repo)
    start(isolated, repo, S2)
    text = ok(step(repo, S2, "context", SHIM_FAIL_ON="--git-common-dir"))
    assert section(text, EARLIER) == [f"{EARLIER} not available (git rev-parse failed)"]
    cp = step(repo, S2, "verify", {"claims": [{"text": "x", "closes": [item]}]}, SHIM_FAIL_ON="--git-common-dir")
    assert "open items are not available (git rev-parse failed)" in refused(cp)


# ------------------------------------------------------------ order and privacy


@pytest.mark.parametrize("closes", [["ffffffff"], ["nonsense"]], ids=["unknown", "badly formed"])
def test_a_bad_id_stops_before_any_check_runs(isolated, repo: Path, closes: list[str]) -> None:
    marker = isolated.root / "ran.txt"
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "tests", "argv": py_argv(marker_code(marker))}]})
    start(isolated, repo, S2)
    claim = {"text": "Tests pass", "checks": [{"kind": "check_command", "name": "tests"}]}
    refused(step(repo, S2, "verify", {"claims": [claim, {"text": "x", "closes": closes}]}))
    assert not marker.exists()
    assert not isolated.paths.pending_dir.exists() or list(isolated.paths.pending_dir.iterdir()) == []
    verify(repo, S2, claim)
    assert marker.exists()


def test_the_log_counts_items_and_names_none(isolated, repo: Path) -> None:
    item, kept = leave_open(isolated, repo), leave_open(isolated, repo, S3, "SECRET write the docs")
    start(isolated, repo, S2)
    ok(step(repo, S2, "context"))
    refused(step(repo, S2, "verify", {"claims": [{"text": "x", "closes": [item, item]}]}))
    out = verify(repo, S2, {"text": "SECRET pushed", "closes": [item]}, {"text": "SECRET wrote", "closes": [kept]})
    save(repo, S2, out["wrap_id"], "confirmed_by_user", "claimed_only", answers=[YES])
    text = isolated.paths.log.read_text()
    assert re.search(r" wrap_context .*\bearlier_items=2 own_items=0\b", text)
    assert re.search(r" wrap_verify .*\bcloses=2\b", text)
    assert re.search(r" wrap_save .*\bclosed=1 still_open=1 already_closed=0 replaced=0\b", text)
    for leak in ("SECRET", item[:8], kept[:8], str(repo), S2):
        assert leak not in text, leak

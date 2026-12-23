"""T41 latency benchmark (docs/M1.md §7), `start-note` (docs/M3.md §7), the migration timing (docs/M3.md §3.2),
`wrap context` (docs/M2.md §2), `wrap verify` (report only: the spec sets no threshold for it), `archive`
(docs/M4.md §7), `backup` and `restore` (docs/M5.md §7), and `find` (docs/M6.md §2).

They fail only above the spec's p95 thresholds.

Run alone with `python -m pytest -v -m bench`; the table is printed in the
terminal summary of any run that includes these tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from benchtable import ROWS, Row, p95
from backups import backup_cli, backup_once, by_path, check_complete, give_key
from conversations import FIRST_MS, SID, archive_once, conversation, copies, current, fingerprint, put_beside
from finds import claude, user, written
from gitrepo import commit_all, make_repo
from helpers import child_env, make_event, make_v1_db, make_v2_db, python_argv
from hookrun import RUN_MAIN, fixture_payload, log_lines, project_env, read_rows, realpath, run_cli, run_hook
from restores import restore_cli, restored
from rows import insert_evidence, insert_task, insert_wrap

from session_ledger import db

pytestmark = pytest.mark.bench

# In front of the command: its own peak memory, and that of the biggest program it ran, are written into a file.
PEAK_MEMORY = """
import atexit, resource, sys
unit = 1 if sys.platform == 'darwin' else 1024  # ru_maxrss: bytes on macOS, kilobytes on Linux
used = lambda who: resource.getrusage(who).ru_maxrss * unit
atexit.register(lambda: open({out!r}, 'w').write(str(used(resource.RUSAGE_SELF) + used(resource.RUSAGE_CHILDREN))))
"""
RUNS = 30
FAIL_P95_MS = {"capture-start": 800, "capture-end": 1200}
TARGET_P50_MS = {"capture-start": 300, "capture-end": 400}  # reported, never failed on
FIXTURES = {"capture-start": "s11b-start-startup.json", "capture-end": "s11b-end-prompt-input-exit.json"}
EVENT_TYPES = {"capture-start": "session_start", "capture-end": "session_end"}
MIGRATION_RUNS = 20
MIGRATION_EVENTS = 2000
MIGRATION_FAIL_P95_MS = 20  # docs/M3.md §3.2: the migration's DDL takes under 20 ms
CONTEXT_RUNS = 5
CONTEXT_CHANGED_FILES = 2000
CONTEXT_FAIL_P95_MS = 2000  # docs/M2.md §2: wrap context under 2 s with 2,000 changed files
VERIFY_RUNS = 5
ARCHIVE_RUNS = 10
ARCHIVE_UNCHANGED = 500
ARCHIVE_UNCHANGED_FAIL_P95_MS = 1000  # docs/M4.md §7
ARCHIVE_NEW_RUNS = 3
ARCHIVE_NEW_BYTES = 100_000_000
ARCHIVE_NEW_FAIL_MS = 15_000
ARCHIVE_NEW_FAIL_BYTES = 300_000_000  # of memory
BACKUP_FILES = 1000
BACKUP_UNCHANGED_FAIL_P95_MS = 1000  # docs/M5.md §7
BACKUP_NEW_FAIL_MS = 10_000
BACKUP_NOT_DUE_FAIL_P95_MS = 300
FIND_CONVERSATIONS = 1000
FIND_RUNS = 10
FIND_FAIL_P95_MS = 2_000
FIND_FAIL_BYTES = 150_000_000  # of memory
FIND_SEARCHES = [
    ("a word that is nowhere", ["gradient"], 1),
    ("a phrase in every message", ["the learning rate"], 0),
    ("3 words in every message", ["rate", "learning", "CAF\u00c9"], 0),
    ("3 words, 1 is nowhere", ["rate", "learning", "gradient"], 1),
]
NOTE_WRAPS = 2000
NOTE_FAIL_P95_MS = 600  # docs/M3.md §7
NOTE_TARGET_P50_MS = 200  # reported, never failed on


def _rows(config: pytest.Config) -> list[Row]:
    return config.stash.setdefault(ROWS, [])


@pytest.fixture
def small_repo(isolated) -> Path:
    """A small real repo: one commit, one modified and one untracked file."""
    repo = make_repo(isolated.root / "repo")
    (repo / "README").write_text("hello\nchanged\n")
    (repo / "notes.txt").write_text("new\n")
    return repo


def _data_env(data: Path) -> dict[str, str]:
    return {
        "SESSION_LEDGER_HOME": str(data),
        "SESSION_LEDGER_DB": str(data / "ledger.db"),
        "SESSION_LEDGER_LOG": str(data / "ledger.log"),
        "SESSION_LEDGER_SPOOL": str(data / "spool"),
    }


def _timed_python(code: str) -> float:
    started = time.monotonic()
    proc = subprocess.run(
        python_argv(code), env=child_env(), capture_output=True, timeout=30, shell=False, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return (time.monotonic() - started) * 1000


def test_t41_baseline_interpreter_start(pytestconfig: pytest.Config) -> None:
    walls = [_timed_python("pass") for _ in range(RUNS)]
    _rows(pytestconfig).append(Row("baseline: python -c pass (+ guard)", walls))


def test_t41_argparse_cost_hooks_skip(isolated, pytestconfig: pytest.Config) -> None:
    """§10: hooks never build argparse; this measures what that saves, in-process."""
    code = (
        "import time, sys\nimport session_ledger.cli as cli\n"
        "t = time.perf_counter_ns(); cli.build_parser(); ms = (time.perf_counter_ns() - t) / 1e6\n"
        "assert 'argparse' in sys.modules\nopen(sys.argv[1], 'a').write(f'{ms}\\n')\n"
    )
    out = isolated.root / "argparse-ms.txt"
    for _ in range(RUNS):
        proc = subprocess.run(
            python_argv(code, str(out)), env=child_env(), capture_output=True, timeout=30, shell=False, check=False
        )
        assert proc.returncode == 0, proc.stderr
    costs = [float(x) for x in out.read_text().split()]
    _rows(pytestconfig).append(Row("argparse import + build_parser (hooks skip it)", costs))


@pytest.mark.parametrize("db_state", ["fresh", "warm"])
@pytest.mark.parametrize("cmd", ["capture-start", "capture-end"])
def test_t41_hook_latency(isolated, small_repo: Path, pytestconfig: pytest.Config, cmd: str, db_state: str) -> None:
    env = {"CLAUDE_PROJECT_DIR": str(small_repo), "CLAUDE_CODE_ENTRYPOINT": "cli"}
    warm_dir = isolated.root / "warm"
    if db_state == "warm":  # initialise once, unmeasured
        warm_payload = fixture_payload(FIXTURES[cmd], isolated.home, cwd=str(small_repo), session_id="bench-warmup")
        assert run_hook(cmd, warm_payload, env={**env, **_data_env(warm_dir)}).silent_and_zero

    walls: list[float] = []
    data_dirs: list[Path] = []
    for i in range(RUNS):
        data = isolated.root / f"fresh-{i}" if db_state == "fresh" else warm_dir
        payload = fixture_payload(FIXTURES[cmd], isolated.home, cwd=str(small_repo), session_id=f"bench-{cmd}-{i}")
        run = run_hook(cmd, payload, env={**env, **_data_env(data)})
        assert run.silent_and_zero
        walls.append(run.wall_ms)
        data_dirs.append(data)

    events = [ev for d in dict.fromkeys(data_dirs) for ev in read_rows(d / "ledger.db")]
    measured = [ev for ev in events if ev["session_id"].startswith(f"bench-{cmd}-")]
    assert len(measured) == RUNS
    assert {(ev["event_type"], ev["capture_quality"], ev["is_git_repo"]) for ev in measured} == {
        (EVENT_TYPES[cmd], "complete", 1)
    }
    assert all(ev["dirty_count"] == 2 for ev in measured)
    in_hook = [json.loads(ev["timings_json"])["total"] for ev in measured]

    target = TARGET_P50_MS[cmd]
    label = f"{cmd}, {db_state} DB (p50 target < {target})"
    _rows(pytestconfig).append(Row(label, walls, in_hook))
    assert p95(walls) <= FAIL_P95_MS[cmd], (
        f"{cmd} {db_state}: p95 {p95(walls):.0f} ms > {FAIL_P95_MS[cmd]} ms "
        f"(p50 {statistics.median(walls):.0f}, max {max(walls):.0f})"
    )


def _ledger_with_many_wraps(path: Path, repo: Path) -> None:
    """2,000 wraps of six tasks each, half of them in `repo`: 2,000 open or failed items there."""
    labels = ("verified", "confirmed_by_user", "claimed_only", "failed", "open", "dropped")
    now = time.time_ns() // 1_000_000
    conn = db.connect(path, busy_timeout_ms=5000)
    try:
        with db.transaction(conn):
            for w in range(NOTE_WRAPS):
                place = realpath(repo) if w % 2 else f"/other/{w % 20}"
                insert_wrap(conn, f"w{w}", session_id=f"s{w}", repo_root=place, git_common_dir=f"{place}/.git",
                            created_ms=now - (NOTE_WRAPS - w) * 60_000)
                insert_evidence(conn, f"e{w}", wrap_id=f"w{w}", kind="check_command", target="unit tests", result="fail")
                for i, label in enumerate(labels):
                    insert_task(conn, f"{w:08x}{i:024x}", wrap_id=f"w{w}", session_id=f"s{w}", claim_index=i,
                                label=label, claim=f"Claim {i} of wrap {w}, as long as claims usually are",
                                evidence_ids_json=f'["e{w}"]')
    finally:
        conn.close()


def _note_times(log_path: Path) -> list[int]:
    return [int(m.group(1)) for line in log_lines(log_path) if " start-note " in line and (m := re.search(r" ms=(\d+)$", line))]


def _check_notes(outputs: list[bytes]) -> int:
    """Each output is one whole note or nothing (the budget ran out); how many were notes."""
    notes = [out for out in outputs if out]
    assert all(n.startswith(b"session-ledger: 2000 items") and n.endswith(b"--open --repo .\n") for n in notes)
    assert len(notes) > len(outputs) / 2, f"only {len(notes)} of {len(outputs)} runs printed a note"
    return len(notes)


def test_m3_start_note_latency(isolated, small_repo: Path, pytestconfig: pytest.Config) -> None:
    """`start-note` as Claude Code runs it, with 2,000 wraps in the ledger."""
    _ledger_with_many_wraps(isolated.paths.db, small_repo)
    payload = fixture_payload(FIXTURES["capture-start"], isolated.home, cwd=str(small_repo))
    runs = [run_hook("start-note", payload, env=project_env(small_repo)) for _ in range(RUNS)]
    assert {(r.returncode, r.stderr) for r in runs} == {(0, b"")}
    printed = _check_notes([r.stdout for r in runs])
    walls = [r.wall_ms for r in runs]
    label = f"start-note, {NOTE_WRAPS} wraps, {printed}/{RUNS} notes (p50 < {NOTE_TARGET_P50_MS})"
    _rows(pytestconfig).append(Row(label, walls, _note_times(isolated.paths.log)))
    assert p95(walls) <= NOTE_FAIL_P95_MS, f"start-note p95 {p95(walls):.0f} ms (max {max(walls):.0f})"


def test_m3_capture_start_beside_start_note(isolated, small_repo: Path, pytestconfig: pytest.Config) -> None:
    """Claude Code starts both SessionStart hooks at once; `capture-start` must still meet T41."""
    _ledger_with_many_wraps(isolated.paths.db, small_repo)
    env = project_env(small_repo)
    captures, notes = [], []
    with ThreadPoolExecutor(2) as pool:
        for i in range(RUNS):
            payload = fixture_payload(FIXTURES["capture-start"], isolated.home, cwd=str(small_repo), session_id=f"both-{i}")
            both = [pool.submit(run_hook, cmd, payload, env=env) for cmd in ("capture-start", "start-note")]
            captures.append(both[0].result())
            notes.append(both[1].result())
    assert all(r.silent_and_zero for r in captures)
    assert {(r.returncode, r.stderr) for r in notes} == {(0, b"")}
    printed = _check_notes([r.stdout for r in notes])
    events = read_rows(isolated.paths.db)
    assert [e["capture_quality"] for e in events] == ["complete"] * RUNS
    walls = [r.wall_ms for r in captures]
    target = TARGET_P50_MS["capture-start"]
    _rows(pytestconfig).append(Row(f"capture-start beside start-note (p50 < {target})", walls,
                                   [json.loads(e["timings_json"])["total"] for e in events]))
    _rows(pytestconfig).append(Row(f"start-note beside capture-start, {printed}/{RUNS} notes",
                                   [r.wall_ms for r in notes], _note_times(isolated.paths.log)))
    assert p95(walls) <= FAIL_P95_MS["capture-start"], f"p95 {p95(walls):.0f} ms (max {max(walls):.0f})"


@pytest.mark.parametrize(("make_old", "version"), [(make_v1_db, 1), (make_v2_db, 2)], ids=["v1", "v2"])
def test_migration_of_an_old_ledger(isolated, pytestconfig: pytest.Config, make_old, version: int) -> None:
    """The migration as a hook would run it on the real ledger: one `ensure_schema` on an old DB."""
    template = isolated.root / "template" / "ledger.db"
    events = [
        make_event(
            f"bench-{i // 2}", "session_start" if i % 2 == 0 else "session_end", 1_796_000_000_000 + i * 1000,
            run_kind="interactive", source="startup" if i % 2 == 0 else None,
            end_reason=None if i % 2 == 0 else "other",
        )
        for i in range(MIGRATION_EVENTS)
    ]
    make_old(template, events)
    durations: list[float] = []
    for i in range(MIGRATION_RUNS):
        copy = isolated.root / f"copy-{i}" / "ledger.db"
        copy.parent.mkdir(mode=0o700)
        shutil.copyfile(template, copy)
        conn = sqlite3.connect(str(copy), isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            started = time.perf_counter_ns()
            db.ensure_schema(conn)
            durations.append((time.perf_counter_ns() - started) / 1e6)
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == MIGRATION_EVENTS
        finally:
            conn.close()
    _rows(pytestconfig).append(Row(f"v{version} -> v3 migration, in-process, {MIGRATION_EVENTS} events", durations))
    assert p95(durations) <= MIGRATION_FAIL_P95_MS, (
        f"migration p95 {p95(durations):.1f} ms > {MIGRATION_FAIL_P95_MS} ms (max {max(durations):.1f})"
    )


def test_m2_wrap_context_with_2000_changed_files(isolated, pytestconfig: pytest.Config) -> None:
    """`wrap context` as the skill runs it (a subprocess), on a repository with 2,000 changed files."""
    sid = "b3c1a7e0-0000-4000-8000-000000000001"
    repo = make_repo(isolated.root / "big")
    half = CONTEXT_CHANGED_FILES // 2
    for i in range(half):
        (repo / "tracked" / f"{i:04d}.txt").parent.mkdir(exist_ok=True)
        (repo / "tracked" / f"{i:04d}.txt").write_text(f"{i}\n")
    commit_all(repo, "tracked files")
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(repo))
    assert run_hook("capture-start", payload, env=project_env(repo)).silent_and_zero
    for i in range(half):
        (repo / "tracked" / f"{i:04d}.txt").write_text(f"{i} changed\n")
        (repo / "new" / f"{i:04d}.txt").parent.mkdir(exist_ok=True)
        (repo / "new" / f"{i:04d}.txt").write_text("new\n")
    env = project_env(repo, CLAUDE_CODE_SESSION_ID=sid)
    durations: list[float] = []
    for _ in range(CONTEXT_RUNS):
        started = time.perf_counter_ns()
        cp = run_cli(["wrap", "context", "--session", sid], env=env, cwd=repo)
        durations.append((time.perf_counter_ns() - started) / 1e6)
        assert (cp.returncode, cp.stderr) == (0, "")
        assert f"Changed files since the baseline: {CONTEXT_CHANGED_FILES}" in cp.stdout
    _rows(pytestconfig).append(Row(f"wrap context, {CONTEXT_CHANGED_FILES} changed files (p95 < 2000)", durations))
    assert p95(durations) < CONTEXT_FAIL_P95_MS, f"wrap context p95 {p95(durations):.0f} ms (max {max(durations):.0f})"


def test_m2_wrap_verify_with_300_checks(isolated, pytestconfig: pytest.Config) -> None:
    """`wrap verify` with 30 claims × 10 file and commit checks on the 2,000-file repository. Report only."""
    sid = "b3c1a7e0-0000-4000-8000-000000000002"
    repo = make_repo(isolated.root / "big")
    half = CONTEXT_CHANGED_FILES // 2
    (repo / "tracked").mkdir()
    for i in range(half):
        (repo / "tracked" / f"{i:04d}.txt").write_text(f"{i}\n")
    commit_all(repo, "tracked files")
    payload = fixture_payload("s11b-start-startup.json", isolated.home, session_id=sid, cwd=str(repo))
    assert run_hook("capture-start", payload, env=project_env(repo)).silent_and_zero
    (repo / "new").mkdir()
    for i in range(half):
        (repo / "tracked" / f"{i:04d}.txt").write_text(f"{i} changed\n")
        (repo / "new" / f"{i:04d}.txt").write_text("new\n")
    commit_all(repo, "session work")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                         timeout=30, check=True, shell=False).stdout.strip()
    kinds = ("file_changed", "file_created", "file_exists")
    claims = [{"text": f"claim {c}", "checks": [
        {"kind": "commit", "sha": sha[:12]} if j == 9 else
        {"kind": kinds[j % 3], "path": f"{'new' if j % 2 else 'tracked'}/{(c * 10 + j) % half:04d}.txt"}
        for j in range(10)]} for c in range(30)]
    env = project_env(repo, CLAUDE_CODE_SESSION_ID=sid)
    durations: list[float] = []
    for _ in range(VERIFY_RUNS):
        started = time.perf_counter_ns()
        cp = run_cli(["wrap", "verify", "--session", sid], env=env, cwd=repo, input=json.dumps({"claims": claims}))
        durations.append((time.perf_counter_ns() - started) / 1e6)
        assert (cp.returncode, cp.stderr) == (0, "")
        assert len(json.loads(cp.stdout)["claims"]) == 30
    _rows(pytestconfig).append(Row("wrap verify, 30 claims x 10 checks (report only)", durations))


def _timed_archive() -> tuple[float, str]:
    started = time.monotonic()
    proc = run_cli(["archive"], timeout=120)
    wall = (time.monotonic() - started) * 1000
    assert (proc.returncode, proc.stderr) == (0, "")
    return wall, proc.stdout


def test_archive_with_nothing_to_do(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M4.md §7: a run with 500 unchanged conversations, p95 under 1 s."""
    for i in range(ARCHIVE_UNCHANGED):
        conversation(
            isolated.paths.projects_dir, f"{i:08d}-0000-4000-8000-000000000000", project=f"-p{i % 12}",
            cwd=f"/Users/USER/p{i % 12}", first_ms=FIRST_MS + i, beside={"subagents/agent-1.jsonl": b"{}\n"},
        )
    assert "500 new" in _timed_archive()[1]
    walls = []
    for _ in range(ARCHIVE_RUNS):
        wall, out = _timed_archive()
        assert "500 unchanged, 0 failed" in out
        walls.append(wall)
    _rows(pytestconfig).append(Row("archive, 500 unchanged conversations", walls))
    assert p95(walls) < ARCHIVE_UNCHANGED_FAIL_P95_MS


def test_backup_with_nothing_to_do(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M5.md §7: a run with 1,000 unchanged files, p95 under 1 s."""
    for i in range(BACKUP_FILES // 2 - 1):  # two files each, and Index.md and the archive's state
        conversation(isolated.paths.projects_dir, f"{i:08d}-0000-4000-8000-000000000000", project=f"-p{i % 12}",
                     cwd=f"/Users/USER/p{i % 12}", first_ms=FIRST_MS + i, beside={"subagents/agent-1.jsonl": b"{}\n"})
    assert "0 failed" in _timed_archive()[1]
    give_key(isolated)
    started = time.monotonic()
    first = backup_cli(isolated)
    _rows(pytestconfig).append(Row("backup, 1,000 new files (report only)", [(time.monotonic() - started) * 1000]))
    assert first.stdout.startswith(f"backup: {BACKUP_FILES} files: {BACKUP_FILES} new, "), first.stderr
    walls = []
    for _ in range(ARCHIVE_RUNS):
        started = time.monotonic()
        proc = run_cli(["backup"], timeout=120)
        walls.append((time.monotonic() - started) * 1000)
        assert f" {BACKUP_FILES} unchanged, 0 failed (nothing encrypted)" in proc.stdout
    _rows(pytestconfig).append(Row("backup, 1,000 unchanged files", walls))
    _backup_job_that_is_not_due(isolated, pytestconfig)
    assert p95(walls) < BACKUP_UNCHANGED_FAIL_P95_MS


def _backup_job_that_is_not_due(isolated, config: pytest.Config) -> None:
    """What the job does 23 times a day."""
    before, walls = fingerprint(isolated.root), []
    for _ in range(RUNS):
        started = time.monotonic()
        proc = run_cli(["backup", "--job"])
        walls.append((time.monotonic() - started) * 1000)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    assert fingerprint(isolated.root) == before
    _rows(config).append(Row("backup --job, not due, 1,000 files", walls))
    assert p95(walls) < BACKUP_NOT_DUE_FAIL_P95_MS, f"backup --job p95 {p95(walls):.0f} ms (max {max(walls):.0f})"


def test_backup_of_a_new_100_mb_file(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M5.md §7: under 10 s and under 300 MB of memory, `age` included."""
    path = conversation(isolated.paths.projects_dir, SID)
    put_beside(path, "tool-results/big.bin", os.urandom(ARCHIVE_NEW_BYTES))
    archive_once(isolated)
    give_key(isolated)
    (zip_path,) = isolated.paths.archive_dir.glob("*/*.zip")
    assert zip_path.stat().st_size > ARCHIVE_NEW_BYTES
    walls, peaks = [], []
    for _ in range(ARCHIVE_NEW_RUNS):
        shutil.rmtree(isolated.paths.backup_dir, ignore_errors=True)
        wall, peak = _with_peak_memory(isolated.root / "peak", "backup")
        walls.append(wall)
        peaks.append(peak)
    check_complete(isolated)
    _rows(pytestconfig).append(Row(f"backup, new 100 MB (peak {max(peaks) / 1e6:.0f} MB of memory with age)", walls))
    assert max(walls) < BACKUP_NEW_FAIL_MS and max(peaks) < ARCHIVE_NEW_FAIL_BYTES


def test_restore_of_a_100_mb_file(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M5.md §7: in pieces, so under 300 MB of memory. No limit for the time, which is only reported."""
    give_key(isolated)
    put_beside(conversation(isolated.paths.projects_dir), "tool-results/big.bin", os.urandom(100_000_000))
    archive_once(isolated)
    backup_once(isolated)
    target, out = isolated.root / "Restored", isolated.root / "peak"
    started = time.monotonic()
    shown = restore_cli(isolated, ["--to", str(target)], target=target, inject=PEAK_MEMORY.format(out=str(out)), timeout=120)
    wall = (time.monotonic() - started) * 1000
    assert shown.returncode == 0 and restored(target) == by_path(isolated)
    peak = int(out.read_text())
    _rows(pytestconfig).append(Row(f"restore, 100 MB (report only; peak {peak / 1e6:.0f} MB of memory with age)", [wall]))
    assert peak < ARCHIVE_NEW_FAIL_BYTES


def _with_peak_memory(out: Path, *args: str, code: int = 0) -> tuple[float, int]:
    """Milliseconds, and the peak memory of the command and of the biggest program it ran."""
    started = time.monotonic()
    proc = subprocess.run(
        python_argv(PEAK_MEMORY.format(out=str(out)) + RUN_MAIN, *args), env=child_env(), capture_output=True, text=True,
        timeout=120, shell=False, check=False,
    )
    wall = (time.monotonic() - started) * 1000
    assert (proc.returncode, proc.stderr) == (code, "")
    return wall, int(out.read_text())


def test_archive_of_a_new_100_mb_conversation(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M4.md §7: under 15 s and under 300 MB of memory."""
    path = conversation(isolated.paths.projects_dir, SID)
    line = json.dumps({"type": "assistant", "message": {"content": "x"}})[:-3]
    with path.open("ab") as f:
        written = 0
        while written < ARCHIVE_NEW_BYTES:
            data = (line + os.urandom(200_000).hex() + " some ordinary text" * 20_000 + '"}}\n').encode()
            written += f.write(data)
    walls, peaks = [], []
    for run in range(ARCHIVE_NEW_RUNS):
        folder, out = isolated.root / f"archive-{run}", isolated.root / f"peak-{run}"
        wall, peak = _with_peak_memory(out, "archive", "--archive-dir", str(folder))
        walls.append(wall)
        peaks.append(peak)
    assert list(copies(isolated.root / "archive-0").values()) == [current(path)]
    _rows(pytestconfig).append(Row(f"archive, new 100 MB (peak {max(peaks) / 1e6:.0f} MB of memory)", walls))
    assert max(walls) < ARCHIVE_NEW_FAIL_MS and max(peaks) < ARCHIVE_NEW_FAIL_BYTES


def _archive_of_100_mb(isolated) -> None:
    """1,000 made-up conversations with 100 MB of readable text, one of them with 5 MB. They have code
    blocks, bold words, lists and accents, and the same phrase in every message. `readable` writes
    the text once, and each readable file gets a copy of it, because 1,000 times would take 20 s."""
    prose = "Then the **learning rate** goes down, caf\u00e9 by caf\u00e9, and `x < 3` stays as it is. "
    code = "```python\nfor step in range(10):\n    loss = train(step)\n```"
    answer = f"Here is what I found.\n\n- one\n- two\n\n{prose * 12}\n\n{code}\n\n{prose * 12}"
    long, usual = (written([r for n in range(pairs) for r in (
        user(f"Question {n}: what about the learning rate? {prose}", n), claude(answer, minute=n))])[0] for pairs in (2_100, 44))
    for i in range(FIND_CONVERSATIONS):
        conversation(isolated.paths.projects_dir, f"{i:08x}{SID[8:]}", project=f"-Users-USER-proj{i % 9}")
    archive_once(isolated)
    files = sorted(isolated.paths.archive_dir.glob("*/*.md"))
    for i, path in enumerate(files):
        path.write_text(usual if i else long)
    size = sum(path.stat().st_size for path in files)
    assert len(files) == FIND_CONVERSATIONS and 100_000_000 < size < 115_000_000, size


def test_find_in_100_mb(isolated, pytestconfig: pytest.Config) -> None:
    """docs/M6.md §2: p95 under 2 s and under 150 MB of memory."""
    _archive_of_100_mb(isolated)
    slow = []
    for what, words, code in FIND_SEARCHES:
        walls, peaks = zip(*(_with_peak_memory(isolated.root / "peak", "find", *words, code=code) for _ in range(FIND_RUNS)))
        _rows(pytestconfig).append(Row(f"find, {what} (peak {max(peaks) / 1e6:.0f} MB)", walls))
        if p95(walls) >= FIND_FAIL_P95_MS or max(peaks) >= FIND_FAIL_BYTES:
            slow.append(f"{what}: p95 {p95(walls):.0f} ms, {max(peaks) / 1e6:.0f} MB")
    assert not slow

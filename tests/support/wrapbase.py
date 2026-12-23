"""Baselines for the /wrap tests: from a real M1 snapshot of a repository, or built by hand."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from session_ledger import gitsnap
from session_ledger.deadline import Deadline
from session_ledger.wrapctx import Baseline, dirty_paths_from

T_BASE = 1_796_000_000_000


def make_baseline(**over: Any) -> Baseline:
    """A plausible baseline of a clean repository at /r; override any field."""
    fields: dict[str, Any] = {
        "id": "ev-baseline",
        "occurred_ms": T_BASE,
        "source": "startup",
        "capture_quality": "complete",
        "is_git_repo": True,
        "cwd": "/r",
        "worktree_path": "/r",
        "repo_root": "/r",
        "git_common_dir": "/r/.git",
        "head_sha": "a" * 40,
        "branch": "main",
        "head_state": "branch",
        "dirty_count": 0,
        "dirty_truncated": False,
        "dirty_paths": frozenset(),
        "transcript_path": None,
        "run_kind": "interactive",
        "earlier_conversation_starts": 0,
    }
    fields.update(over)
    return Baseline(**fields)


def baseline_from_repo(workdir: Path, **over: Any) -> Baseline:
    """The baseline M1's capture would record now in `workdir` (its real git snapshot)."""
    snap = gitsnap.snapshot(workdir, Deadline(20_000), 20_000)
    assert not snap.missing_fields, snap.missing_fields
    fields: dict[str, Any] = {
        "capture_quality": snap.quality,
        "is_git_repo": snap.is_git_repo,
        "cwd": str(workdir),
        "worktree_path": snap.worktree_path,
        "repo_root": snap.repo_root,
        "git_common_dir": snap.git_common_dir,
        "head_sha": snap.head_sha,
        "branch": snap.branch,
        "head_state": snap.head_state,
        "dirty_count": snap.dirty_count,
        "dirty_truncated": snap.dirty_truncated,
        "dirty_paths": dirty_paths_from(snap.dirty_files or ()),
    }
    fields.update(over)
    return make_baseline(**fields)

"""No check command ever runs from a hook or a read-only command (CLAUDE.md rule 5; docs/M2.md §3.5, §7)."""

from __future__ import annotations

from pathlib import Path

from checksfile import marker_code, py_argv, write_checks
from hookrun import fixture_payload, project_env, run_cli, run_hook

SID = "6a1175e6-5dda-42a6-bbc2-eb269d8f4ef0"


def test_hooks_and_other_commands_never_run_a_check(isolated, repo: Path) -> None:
    counter = isolated.root / "runs.txt"
    write_checks(isolated.paths.data_dir, {str(repo): [{"name": "t", "argv": py_argv(marker_code(counter))}]})
    env = project_env(repo)
    start = fixture_payload("s11b-start-startup.json", isolated.home, session_id=SID, cwd=str(repo))
    end = fixture_payload("s11b-end-prompt-input-exit.json", isolated.home, session_id=SID, cwd=str(repo))
    assert run_hook("capture-start", start, env=env).silent_and_zero
    (repo / "change.txt").write_text("x\n")
    assert run_hook("capture-end", end, env=env).silent_and_zero
    for args in (["list"], ["doctor"], ["reconcile"],
                 ["wrap", "context", "--session", SID]):
        run_cli(args, env={**env, "CLAUDE_CODE_SESSION_ID": SID}, cwd=repo)
    assert not counter.exists()

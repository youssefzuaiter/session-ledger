"""M2-CP-E: `session-ledger skill-text` (docs/M2.md §4.6, D-E4)."""

from __future__ import annotations

import importlib.resources
import io
import subprocess
from types import SimpleNamespace

from helpers import child_env, python_argv
from hookrun import RUN_MAIN, run_cli

from session_ledger import wrap


def _run(*args: str, cwd) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(python_argv(RUN_MAIN, *args), env=child_env(None), cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=60, shell=False, check=False)


def test_prints_the_packaged_skill_byte_for_byte(isolated) -> None:
    packaged = importlib.resources.files("session_ledger").joinpath("skill", "SKILL.md").read_bytes()
    cp = _run("skill-text", cwd=isolated.root)
    assert (cp.returncode, cp.stderr) == (0, b"")
    assert cp.stdout == packaged
    assert not isolated.paths.data_dir.exists()  # no log line, no data dir


def test_help(isolated) -> None:
    cp = run_cli(["skill-text", "--help"], cwd=isolated.root)
    assert cp.returncode == 0 and "SKILL.md" in cp.stdout
    assert "skill-text" in run_cli(["--help"], cwd=isolated.root).stdout


def test_extra_arguments_are_a_usage_error(isolated) -> None:
    cp = run_cli(["skill-text", "extra"], cwd=isolated.root)
    assert cp.returncode == 1 and cp.stdout == "" and "usage:" in cp.stderr


class _Out:
    def __init__(self, fail: bool = False) -> None:
        self.buffer = io.BytesIO() if not fail else _Broken()


class _Broken:
    def write(self, data: bytes) -> int:
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self) -> None:
        pass


def test_a_missing_packaged_file_exits_1(monkeypatch, capsys) -> None:
    def missing() -> bytes:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(wrap, "skill_bytes", missing)
    assert wrap.skill_text_main(SimpleNamespace()) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith("session-ledger skill-text: cannot read the packaged SKILL.md")


def test_a_closed_stdout_exits_1(capsys, monkeypatch) -> None:
    # The autouse `isolated` fixture sets monkeypatch up before capsys, so a plain setattr would be
    # undone after capsys closed its stream, leaving sys.stdout closed for the rest of the run.
    # The context undoes it here, while capsys is still active.
    with monkeypatch.context() as m:
        m.setattr("sys.stdout", _Out(fail=True))
        assert wrap.skill_text_main(SimpleNamespace()) == 1
    assert capsys.readouterr().err.startswith("session-ledger skill-text: cannot write")


def test_writes_bytes_not_text(monkeypatch) -> None:
    out = _Out()
    monkeypatch.setattr("sys.stdout", out)
    assert wrap.skill_text_main(SimpleNamespace()) == 0
    assert out.buffer.getvalue() == wrap.skill_bytes()

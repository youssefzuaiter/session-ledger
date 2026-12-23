"""Writing checks.toml for tests (docs/M2.md §3.5). Commands are only `sys.executable -c …`."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path


def py_argv(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def marker_code(marker: Path, text: str = "ran") -> str:
    """Python that appends one line to `marker`: proof that a check command ran."""
    return f"open({str(marker)!r}, 'a').write({text + chr(10)!r})"


def toml_text(repos: Mapping[str, Sequence[Mapping[str, object]]]) -> str:
    """`{root: [{"name": …, "argv": […], "timeout_s": …}]}` as checks.toml (JSON strings are TOML strings)."""
    out: list[str] = []
    for root, checks in repos.items():
        out.append(f"[[repo]]\nroot = {json.dumps(str(root))}\n")
        for check in checks:
            out.append("[[repo.check]]\n")
            for key, value in check.items():
                out.append(f"{key} = {json.dumps(value)}\n")
    return "".join(out)


def write_checks(data_dir: Path, repos: Mapping[str, Sequence[Mapping[str, object]]] | str, mode: int = 0o600) -> Path:
    """Write `<data dir>/checks.toml` the way a user would (0600, in a 0700 data dir)."""
    if not data_dir.exists():
        data_dir.mkdir(parents=True)
        os.chmod(data_dir, 0o700)
    path = data_dir / "checks.toml"
    path.write_text(repos if isinstance(repos, str) else toml_text(repos))
    os.chmod(path, mode)
    return path

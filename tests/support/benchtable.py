"""T41 latency rows: collected by tests/test_bench.py, printed in the pytest terminal summary."""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

import pytest


@dataclass(frozen=True)
class Row:
    label: str
    wall_ms: Sequence[float]  # what Claude Code waits for: spawn + interpreter + hook
    hook_ms: Sequence[float] = ()  # the hook's own timings.total (process entry → insert)


ROWS = pytest.StashKey[list[Row]]()


def p95(values: Sequence[float]) -> float:
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=20, method="inclusive")[18]


def _cells(values: Sequence[float]) -> str:
    if not values:
        return f"{'':>7} {'':>7} {'':>7}"
    digits = 1 if max(values) < 10 else 0  # sub-10 ms rows (the in-process migration) keep a decimal
    return f"{statistics.median(values):7.{digits}f} {p95(values):7.{digits}f} {max(values):7.{digits}f}"


def format_table(rows: Sequence[Row]) -> list[str]:
    head = f"{'':48} {'n':>3}   {'wall p50':>7} {'p95':>7} {'max':>7}   {'in-hook p50':>7} {'p95':>7} {'max':>7}"
    lines = [head, "-" * len(head)]
    for row in rows:
        lines.append(f"{row.label:48} {len(row.wall_ms):>3}   {_cells(row.wall_ms)}       {_cells(row.hook_ms)}")
    lines.append("ms. Wall = subprocess spawn to exit, with the test isolation guard installed in the child.")
    lines.append("In-hook = timings.total recorded in the event (process entry to just before the insert);")
    lines.append("for start-note, the ms in its log line (process entry to just after printing).")
    lines.append("In-process rows time a function call only, with no subprocess.")
    return lines

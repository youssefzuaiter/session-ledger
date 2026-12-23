"""Shared monotonic deadline (docs/M1.md §5.3) and the wall clock in epoch ms."""

from __future__ import annotations

import time
from collections.abc import Callable

from session_ledger.config import RESERVE_MS

# Hooks wait for SQLite locks in short slices (§5.3): SQLite applies busy_timeout to
# each lock wait separately and counts nominal sleeps, so one long timeout can run
# past the deadline. Each slice is re-checked against this monotonic deadline.
BUSY_SLICE_MS = 50
BUSY_SLICE_MIN_MS = 10
BUSY_MARGIN_MS = 100


def now_ms() -> int:
    """Current UTC time as integer epoch milliseconds."""
    return time.time_ns() // 1_000_000


class Deadline:
    """One budget for a whole hook invocation, measured on a monotonic clock."""

    def __init__(
        self,
        total_ms: int,
        *,
        clock: Callable[[], int] = time.monotonic_ns,
        start_ns: int | None = None,
    ) -> None:
        """`start_ns` (same clock) backdates the start, e.g. to process entry before imports."""
        self._clock = clock
        self._start_ns = clock() if start_ns is None else start_ns
        self.total_ms = total_ms

    def elapsed_ms(self) -> int:
        return (self._clock() - self._start_ns) // 1_000_000

    def remaining_ms(self) -> int:
        return max(0, self.total_ms - self.elapsed_ms())

    def expired(self) -> bool:
        return self.remaining_ms() <= 0

    def budget_ms(self, step_ms: int, reserve_ms: int = RESERVE_MS) -> int:
        """Budget for one step: min(step budget, remaining - reserve), never negative."""
        return max(0, min(step_ms, self.remaining_ms() - reserve_ms))

    def busy_slice_ms(self, *, first: bool = False) -> int | None:
        """SQLite busy_timeout for one hook lock attempt: min(50, remaining - 100) ms.

        None once that is under 10 ms (stop waiting; spool). The first attempt
        always runs, with at least 10 ms.
        """
        slice_ms = min(BUSY_SLICE_MS, self.remaining_ms() - BUSY_MARGIN_MS)
        if slice_ms >= BUSY_SLICE_MIN_MS:
            return slice_ms
        return BUSY_SLICE_MIN_MS if first else None

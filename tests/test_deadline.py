from __future__ import annotations

import pytest

from session_ledger.deadline import Deadline, now_ms


class FakeClock:
    def __init__(self) -> None:
        self.ns = 1_000_000_000

    def __call__(self) -> int:
        return self.ns

    def advance_ms(self, ms: int) -> None:
        self.ns += ms * 1_000_000


def test_remaining_and_expiry() -> None:
    clock = FakeClock()
    d = Deadline(800, clock=clock)
    assert (d.elapsed_ms(), d.remaining_ms(), d.expired()) == (0, 800, False)
    clock.advance_ms(300)
    assert (d.elapsed_ms(), d.remaining_ms()) == (300, 500)
    clock.advance_ms(600)
    assert (d.remaining_ms(), d.expired()) == (0, True)


def test_step_budget_keeps_the_reserve() -> None:
    clock = FakeClock()
    d = Deadline(800, clock=clock)
    assert d.budget_ms(400) == 400  # min(400, 800 - 150)
    clock.advance_ms(500)
    assert d.budget_ms(400) == 150  # min(400, 300 - 150)
    clock.advance_ms(200)
    assert d.budget_ms(400) == 0  # never negative
    assert d.budget_ms(400, reserve_ms=0) == 100


@pytest.mark.parametrize(
    ("spent_ms", "later", "first"),
    [
        (0, 50, 50),  # min(50, 1000)
        (960, 40, 40),  # remaining 140
        (990, 10, 10),  # remaining 110: the smallest slice
        (991, None, 10),  # remaining 109: stop waiting, but a first attempt still runs
        (1100, None, 10),  # nothing left
        (5000, None, 10),
    ],
)
def test_busy_slice_is_min_50_remaining_minus_100(spent_ms: int, later: int | None, first: int) -> None:
    clock = FakeClock()
    d = Deadline(1100, clock=clock)
    clock.advance_ms(spent_ms)
    assert d.busy_slice_ms() == later
    assert d.busy_slice_ms(first=True) == first


def test_start_ns_counts_time_already_spent() -> None:
    clock = FakeClock()
    started = clock()
    clock.advance_ms(120)  # e.g. imports before the hook built its Deadline
    d = Deadline(800, clock=clock, start_ns=started)
    assert (d.elapsed_ms(), d.remaining_ms()) == (120, 680)


def test_now_ms_is_epoch_milliseconds() -> None:
    value = now_ms()
    assert isinstance(value, int) and value > 1_700_000_000_000

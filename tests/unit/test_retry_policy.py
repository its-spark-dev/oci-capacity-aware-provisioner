"""Retry pacing, availability-domain rotation, and run deadlines."""

from __future__ import annotations

import random

import pytest

from oci_capacity_provisioner.constants import (
    MIN_RETRY_INTERVAL_SECONDS,
    TRANSIENT_BACKOFF_MAX_SECONDS,
    TRANSIENT_MAX_ATTEMPTS,
)
from oci_capacity_provisioner.retry_policy import (
    AvailabilityDomainRotation,
    RetryPlan,
    RunDeadline,
    should_retry_transient,
    transient_backoff,
)

# ---------------------------------------------------------------------------
# Interval floor
# ---------------------------------------------------------------------------


def test_interval_is_clamped_up_to_the_floor():
    """Even a programmatic caller cannot poll faster than the floor."""
    plan = RetryPlan.build(interval_seconds=5, jitter_seconds=0, max_runtime_hours=1)
    assert plan.interval_seconds == MIN_RETRY_INTERVAL_SECONDS


def test_interval_above_the_floor_is_preserved():
    plan = RetryPlan.build(interval_seconds=900, jitter_seconds=0, max_runtime_hours=1)
    assert plan.interval_seconds == 900


def test_jitter_only_ever_lengthens_the_wait():
    plan = RetryPlan.build(interval_seconds=600, jitter_seconds=30, max_runtime_hours=1)
    rng = random.Random(1234)
    for _ in range(200):
        delay = plan.next_delay(rng)
        assert 600.0 <= delay <= 630.0


def test_zero_jitter_gives_an_exact_interval():
    plan = RetryPlan.build(interval_seconds=600, jitter_seconds=0, max_runtime_hours=1)
    assert plan.next_delay() == 600.0


# ---------------------------------------------------------------------------
# Deadline
# ---------------------------------------------------------------------------


def test_deadline_expires_after_the_budget():
    deadline = RunDeadline(max_runtime_seconds=3600.0, started_at=0.0)
    assert not deadline.expired(now=3599.0)
    assert deadline.expired(now=3600.0)
    assert deadline.expired(now=7200.0)


def test_deadline_reports_remaining_time():
    deadline = RunDeadline(max_runtime_seconds=3600.0, started_at=0.0)
    assert deadline.remaining(now=600.0) == 3000.0
    assert deadline.remaining(now=99999.0) == 0.0


def test_the_loop_stops_rather_than_sleeping_past_the_deadline():
    """Waiting 10 minutes only to wake up and give up wastes the user's time."""
    deadline = RunDeadline(max_runtime_seconds=3600.0, started_at=0.0)
    assert deadline.allows_wait(600.0, now=0.0)
    assert not deadline.allows_wait(600.0, now=3100.0)


# ---------------------------------------------------------------------------
# Transient backoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("attempt", [1, 2, 3, 4, 10])
def test_transient_backoff_stays_within_its_cap(attempt: int):
    """The short backoff must never grow into the long capacity interval."""
    for _ in range(50):
        delay = transient_backoff(attempt)
        assert 0.0 <= delay <= TRANSIENT_BACKOFF_MAX_SECONDS
        assert delay < MIN_RETRY_INTERVAL_SECONDS


def test_transient_backoff_tolerates_a_zero_attempt():
    assert transient_backoff(0) >= 0.0


def test_transient_retries_are_bounded():
    assert should_retry_transient(1)
    assert not should_retry_transient(TRANSIENT_MAX_ATTEMPTS)
    assert not should_retry_transient(TRANSIENT_MAX_ATTEMPTS + 5)


# ---------------------------------------------------------------------------
# Availability domain rotation
# ---------------------------------------------------------------------------


def test_rotation_visits_every_domain_once_per_round():
    rotation = AvailabilityDomainRotation(["a", "b", "c"])
    assert rotation.round_order() == ["a", "b", "c"]


def test_rotation_shifts_the_starting_domain_between_rounds():
    """Otherwise a permanently full AD-1 absorbs the first attempt every round."""
    rotation = AvailabilityDomainRotation(["a", "b", "c"])
    orders = []
    for _ in range(4):
        orders.append(rotation.round_order())
        rotation.advance()
    assert orders == [["a", "b", "c"], ["b", "c", "a"], ["c", "a", "b"], ["a", "b", "c"]]


def test_preferred_order_wins_but_still_covers_every_domain():
    """The capacity report can reorder the round; it can never shorten it."""
    rotation = AvailabilityDomainRotation(["a", "b", "c"])
    order = rotation.round_order(preferred=["c"])
    assert order[0] == "c"
    assert sorted(order) == ["a", "b", "c"]


def test_preferred_order_ignores_unknown_domains():
    rotation = AvailabilityDomainRotation(["a", "b"])
    assert sorted(rotation.round_order(preferred=["z", "b"])) == ["a", "b"]


def test_empty_domain_list_is_rejected():
    with pytest.raises(ValueError, match="At least one"):
        AvailabilityDomainRotation([])

"""Machine-wide locking and stale-lock diagnosis."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from typing import Any

import pytest

from oci_capacity_provisioner.errors import LockHeldError
from oci_capacity_provisioner.locking import (
    LockHolder,
    RunLock,
    lock_looks_stale,
    process_command,
    process_is_alive,
)
from oci_capacity_provisioner.state import utc_now


def holder(**overrides: Any) -> LockHolder:
    defaults: dict[str, Any] = {
        "pid": os.getpid(),
        "hostname": platform.node(),
        "started_at": utc_now().isoformat(),
        "command": process_command(os.getpid()) or "pytest",
        "display_name": "demo",
    }
    defaults.update(overrides)
    return LockHolder(**defaults)


# ---------------------------------------------------------------------------
# Acquire / release
# ---------------------------------------------------------------------------


def test_lock_can_be_taken_and_released(tmp_path: Path):
    lock = RunLock(tmp_path, display_name="demo")
    lock.acquire()
    # Read through locals: asserting on the property directly narrows its type
    # for the rest of the function and hides the post-release state.
    held, holder_while_held = lock.is_locked, lock.read_holder()
    lock.release()
    released, holder_after = lock.is_locked, lock.read_holder()

    assert held
    assert holder_while_held is not None
    assert not released
    assert holder_after is None


def test_second_acquisition_is_refused_with_an_explanation(tmp_path: Path):
    first = RunLock(tmp_path, display_name="demo")
    second = RunLock(tmp_path, display_name="demo")
    first.acquire()
    try:
        with pytest.raises(LockHeldError) as excinfo:
            second.acquire()
        assert str(os.getpid()) in excinfo.value.message
        assert excinfo.value.remedy
    finally:
        first.release()


def test_context_manager_releases_on_error(tmp_path: Path):
    lock = RunLock(tmp_path)
    with pytest.raises(RuntimeError), lock.held():
        raise RuntimeError("boom")
    assert not lock.is_locked


def test_holder_metadata_is_owner_only(tmp_path: Path):
    lock = RunLock(tmp_path)
    lock.acquire()
    try:
        assert lock.meta_path.stat().st_mode & 0o077 == 0
    finally:
        lock.release()


def test_corrupt_metadata_is_tolerated(tmp_path: Path):
    lock = RunLock(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    lock.meta_path.write_text("{ broken", encoding="utf-8")
    assert lock.read_holder() is None


def test_metadata_with_missing_fields_is_tolerated(tmp_path: Path):
    lock = RunLock(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    lock.meta_path.write_text(json.dumps({"nothing": "useful"}), encoding="utf-8")
    assert lock.read_holder() is None


# ---------------------------------------------------------------------------
# Staleness
# ---------------------------------------------------------------------------


def test_no_metadata_is_never_declared_stale():
    stale, reason = lock_looks_stale(None)
    assert not stale
    assert reason


def test_a_live_process_running_the_recorded_command_is_not_stale():
    """The holder recorded this process's real command line, so it still matches."""
    stale, reason = lock_looks_stale(holder())
    assert not stale
    assert "still running" in reason


def test_a_recycled_pid_running_something_else_is_stale():
    """PID reuse is the failure mode; a changed command line reveals it."""
    stale, reason = lock_looks_stale(holder(command="/usr/bin/some-unrelated-daemon --serve"))
    assert stale
    assert "different program" in reason


def test_a_holder_with_no_recorded_command_is_not_declared_stale():
    stale, _ = lock_looks_stale(holder(command=""))
    assert not stale


def test_a_dead_pid_is_stale():
    stale, reason = lock_looks_stale(holder(pid=2**22 - 1))
    assert stale
    assert "no longer running" in reason


def test_a_lock_from_another_host_is_never_declared_stale():
    """A shared state directory must not let one host clear another's lock."""
    stale, reason = lock_looks_stale(holder(hostname="some-other-host"))
    assert not stale
    assert "other-host" in reason


def test_stale_detection_never_deletes_anything(tmp_path: Path):
    """Diagnosis only. Removing a lock is always a human decision."""
    lock = RunLock(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    lock.meta_path.write_text(json.dumps(holder(pid=2**22 - 1).to_dict()), encoding="utf-8")
    lock_looks_stale(lock.read_holder())
    assert lock.meta_path.exists()


def test_process_liveness_probe():
    assert process_is_alive(os.getpid())
    assert not process_is_alive(2**22 - 1)
    assert not process_is_alive(0)
    assert not process_is_alive(-1)


def test_holder_age_is_computed_from_the_timestamp():
    assert holder().age_seconds() is not None
    assert holder(started_at="nonsense").age_seconds() is None

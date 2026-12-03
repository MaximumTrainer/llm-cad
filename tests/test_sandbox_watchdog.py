"""The footprint watchdog that holds the memory cap on macOS (issue #38).

Darwin accepts RLIMIT_AS/RLIMIT_DATA and does not enforce them, so on
macOS the parent samples the worker's physical footprint and kills the
process tree past the cap. These tests drive the watchdog with a fake
reader and a real, harmless child, and assert the effect: the child is
dead, and the trip is recorded so `run()` can report MemoryError.

The end-to-end proof -- a touched allocation past the cap reported as
MemoryError rather than ok=true -- is in test_sandbox_containment.py.
"""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from cad_mcp import sandbox

MB = 1024 * 1024

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows holds the cap with a Job Object, not the watchdog",
)


def _sleeper() -> subprocess.Popen[str]:
    """A child that would outlive the test if nothing killed it."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        text=True,
        start_new_session=True,
    )


def test_a_footprint_past_the_cap_kills_the_worker() -> None:
    proc = _sleeper()
    try:
        with sandbox._MemoryWatchdog(
            proc, 100 * MB, lambda _pid: 101 * MB, interval_s=0.01
        ) as dog:
            proc.wait(timeout=10)

        assert proc.returncode is not None, "the worker was left running"
        assert dog.tripped
        assert dog.observed_bytes == 101 * MB
    finally:
        proc.kill()
        proc.wait()


def test_a_footprint_under_the_cap_is_left_alone() -> None:
    proc = _sleeper()
    try:
        with sandbox._MemoryWatchdog(
            proc, 100 * MB, lambda _pid: 99 * MB, interval_s=0.01
        ) as dog:
            time.sleep(0.2)

        assert proc.poll() is None, "a worker under its cap was killed"
        assert not dog.tripped
    finally:
        proc.kill()
        proc.wait()


def test_an_unreadable_footprint_is_not_a_trip() -> None:
    """A reader that cannot see the process (it exited, or the call
    failed) must not be mistaken for an overrun."""
    proc = _sleeper()
    try:
        with sandbox._MemoryWatchdog(
            proc, 100 * MB, lambda _pid: None, interval_s=0.01
        ) as dog:
            time.sleep(0.1)

        assert proc.poll() is None
        assert not dog.tripped
    finally:
        proc.kill()
        proc.wait()


def test_the_watchdog_stops_sampling_when_the_block_exits() -> None:
    calls: list[int] = []

    def reader(pid: int) -> int:
        calls.append(pid)
        return 0

    proc = _sleeper()
    try:
        with sandbox._MemoryWatchdog(proc, 100 * MB, reader, interval_s=0.01):
            time.sleep(0.1)
        settled = len(calls)
        time.sleep(0.1)
        assert len(calls) == settled, "the sampler outlived its run"
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_macos_has_a_footprint_reader_that_sees_this_process() -> None:
    """The real reader, not a fake: it must return a plausible figure for
    a live process, or the cap is silently absent on macOS again."""
    import os

    read = sandbox._footprint_reader()
    assert read is not None
    footprint = read(os.getpid())
    assert footprint is not None
    assert 1 * MB < footprint < 64 * 1024 * MB


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has a reader")
def test_platforms_with_an_enforced_rlimit_use_no_watchdog() -> None:
    assert sandbox._footprint_reader() is None

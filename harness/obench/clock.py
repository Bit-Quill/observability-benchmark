# SPDX-License-Identifier: Apache-2.0
"""Clocks. Drivers only read time and wait through a clock object, so the same driver code runs against real engines
(RealClock: time.monotonic_ns) and against the fake backend in simulated time (VirtualClock), where a full smoke plan
with sweeps, dashboards and a soak finishes in seconds."""
from __future__ import annotations

import threading
import time

MAX_WAIT_S = 0.05   # the open-loop scheduler never sleeps longer than this in one wait (test-plan section 9)


class RealClock:
    virtual = False

    def now_ns(self) -> int:
        return time.monotonic_ns()

    def wall_s(self) -> float:
        return time.time()

    def sleep(self, s: float) -> None:
        if s > 0:
            time.sleep(s)

    def wait_until_ns(self, t_ns: int, max_wait_s: float = MAX_WAIT_S, sleep=None) -> int:
        """Wait until t_ns in slices of at most max_wait_s; returns the lateness in ns (>= 0)."""
        sleep = sleep or time.sleep
        while True:
            d = t_ns - time.monotonic_ns()
            if d <= 0:
                return -d
            sleep(min(d / 1e9, max_wait_s))


class VirtualClock:
    """Simulated time. sleep() advances it; set_ns() moves it (used by the event simulation of open-loop drivers)."""
    virtual = True

    def __init__(self, start_ns: int = 10**12, wall_base_s: float = 1767830400.0):
        self._t = start_ns
        self._start = start_ns
        self._wall_base = wall_base_s
        self._lock = threading.Lock()

    def now_ns(self) -> int:
        return self._t

    def wall_s(self) -> float:
        return self._wall_base + (self._t - self._start) / 1e9

    def sleep(self, s: float) -> None:
        if s > 0:
            with self._lock:
                self._t += int(s * 1e9)

    def set_ns(self, t_ns: int) -> None:
        with self._lock:
            self._t = int(t_ns)

    def wait_until_ns(self, t_ns: int, max_wait_s: float = MAX_WAIT_S, sleep=None) -> int:
        late = max(0, self._t - t_ns)
        if t_ns > self._t:
            self.set_ns(t_ns)
        return late


def make(env: dict):
    c = env.get("_clock")
    if c is not None:
        return c
    return VirtualClock() if env.get("clock") == "virtual" else RealClock()

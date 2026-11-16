# SPDX-License-Identifier: Apache-2.0
"""Memory guard of the conductor (D-110).

The conductor samples its own resident size (VmRSS of /proc/self/status) and the host's MemTotal and MemAvailable
(/proc/meminfo). The progress writer calls `sample()` at each progress write (every 10 s, so at least once a minute)
and puts the reading in progress.json (`memory`) and in the unit's live counters (`conductor_rss_mb`,
`mem_available_mb`). When the conductor's resident size crosses `fraction` of the host's memory (default 0.8,
env key `memory_guard_fraction`) the guard returns a warning once per crossing; the conductor logs it as a
`memory_warning` event and the campaign engine raises an alert from progress.json. The guard reads only; it never
frees, kills or changes anything that is measured."""
from __future__ import annotations

import os
import time

DEFAULT_FRACTION = 0.8
REARM = 0.95            # a warning re-arms once the resident size falls below REARM x the limit


def _kb(text: str, key: str):
    for line in text.splitlines():
        if line.startswith(key + ":"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def proc_reader(pid: int | str = "self"):
    """-> (rss_kb, mem_total_kb, mem_available_kb); None for a value that cannot be read."""
    def read(p):
        try:
            with open(p) as f:
                return f.read()
        except OSError:
            return ""
    st, mi = read("/proc/%s/status" % pid), read("/proc/meminfo")
    return _kb(st, "VmRSS"), _kb(mi, "MemTotal"), _kb(mi, "MemAvailable")


class MemGuard:
    """`reader()` -> (rss_kb, total_kb, available_kb) (tests pass a fake); `clock()` -> epoch seconds."""

    def __init__(self, fraction: float | None = None, reader=None, clock=None):
        self.fraction = float(fraction) if fraction else DEFAULT_FRACTION
        self.reader = reader or proc_reader
        self.clock = clock or time.time
        self.last = None
        self.peak_rss_mb = None
        self.warnings = 0
        self._armed = True

    def sample(self) -> dict | None:
        """Take a reading. -> a warning dict when the resident size has just crossed the limit, else None."""
        rss, total, avail = self.reader()
        mb = (lambda kb: round(kb / 1024.0, 1) if kb is not None else None)
        frac = round(rss / total, 4) if rss is not None and total else None
        over = frac is not None and frac >= self.fraction
        if mb(rss) is not None:
            self.peak_rss_mb = max(self.peak_rss_mb or 0.0, mb(rss))
        self.last = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())), "pid": os.getpid(),
                     "rss_mb": mb(rss), "mem_total_mb": mb(total), "mem_available_mb": mb(avail),
                     "rss_fraction": frac, "limit_fraction": self.fraction, "over": over,
                     "peak_rss_mb": self.peak_rss_mb, "warnings": self.warnings}
        if over and self._armed:
            self._armed = False
            self.warnings += 1
            self.last["warnings"] = self.warnings
            return dict(self.last)
        if frac is not None and frac < self.fraction * REARM:
            self._armed = True
        return None

    def snapshot(self) -> dict | None:
        return dict(self.last) if self.last else None


def line(m: dict | None) -> str | None:
    """One line for an operator: 'conductor 3.2 GB of 15.6 GB (21%), 9.8 GB available, peak 4.0 GB'."""
    if not isinstance(m, dict) or m.get("rss_mb") is None:
        return None
    gb = (lambda v: "%.1f GB" % (v / 1024.0) if v is not None else "-")
    out = "conductor %s of %s" % (gb(m.get("rss_mb")), gb(m.get("mem_total_mb")))
    if m.get("rss_fraction") is not None:
        out += " (%.0f%%)" % (100 * m["rss_fraction"])
    out += ", %s available, peak %s" % (gb(m.get("mem_available_mb")), gb(m.get("peak_rss_mb")))
    if m.get("over"):
        out += ", OVER the %.0f%% guard" % (100 * float(m.get("limit_fraction") or DEFAULT_FRACTION))
    return out

# SPDX-License-Identifier: Apache-2.0
"""Small helpers shared by the harness, the campaign engine, Mission Control and the reports: UTC time stamps, file digests, JSON readers with a default, the
nearest-rank percentile and the geometric mean. Each keeps the exact semantics of the copies it replaced."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import time

ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"
STATE_LOCK = "state.lock"     # a run folder's state lock file (rundir): no run data, so never archived


def iso(t=None) -> str:
    """UTC time stamp to the second, YYYY-MM-DDTHH:MM:SSZ: now (None, read from time.time()), an epoch time in
    seconds, or a datetime (formatted as it is: pass a UTC datetime)."""
    if isinstance(t, dt.datetime):
        return t.strftime(ISO_FMT)
    return time.strftime(ISO_FMT, time.gmtime(time.time() if t is None else t))


def sha256_file(path) -> str:
    """SHA-256 of a file, read in 1 MiB blocks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_json(path, default=None, *, missing_only: bool = False):
    """A JSON file's content, or `default` when it cannot be read: when the file is missing or unreadable or not
    JSON, or only when it is missing with `missing_only` (then a broken file raises)."""
    errors = FileNotFoundError if missing_only else (OSError, ValueError)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except errors:
        return default


def read_jsonl(path, *, missing_only: bool = False) -> list:
    """The records of a JSON-lines file (blank lines skipped); [] when it cannot be read (see read_json)."""
    errors = FileNotFoundError if missing_only else (OSError, ValueError)
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except errors:
        return []


def pct_nearest(values, q: float):
    """Nearest-rank percentile (q in 0..100) of the sorted values: the value at round(q/100 x (n - 1)); None when
    there are none. (stats.pct interpolates; it is the one the readings use.)"""
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q / 100.0 * (len(v) - 1))))]


def poll_stable(read, *, settle_s: float, poll_s: float, max_s: float, sleep, clock, fail) -> tuple:
    """Read every `poll_s` until two readings in a row agree and `settle_s` has passed since the start; past
    `max_s` raise fail(). -> (the reading, number of reads, start time on `clock`)."""
    t0 = clock()
    prev, reads = None, 0
    while True:
        sleep(poll_s)
        got = read()
        reads += 1
        if prev is not None and got == prev and clock() - t0 >= settle_s:
            return got, reads, t0
        if clock() - t0 > max_s:
            raise fail()
        prev = got


def geomean(values, empty=float("nan")):
    """Geometric mean of the positive finite values (zero, negative, None, inf and nan are left out); `empty` when
    none is left."""
    v = [x for x in values if x and x > 0 and math.isfinite(x)]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else empty

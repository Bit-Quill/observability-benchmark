# SPDX-License-Identifier: Apache-2.0
"""Builders shared by the tests: a fake run-folder unit and the clock and step records of the sweep tests."""
import json
import os


def write_unit(run, name, manifest, files, attempt=1):
    """A fake run-folder unit: <run>/<name>/manifest.json holds `manifest`; <run>/<name>/a<attempt>/ holds one file
    per entry of `files`, in order (file name -> JSON value, or for a .parquet name a list of row dicts).
    -> the attempt directory."""
    d = os.path.join(str(run), name)
    ad = os.path.join(d, "a%d" % attempt)
    os.makedirs(ad, exist_ok=True)
    with open(os.path.join(d, "manifest.json"), "w") as f:
        f.write(json.dumps(manifest))
    for fn, v in files.items():
        if fn.endswith(".parquet"):
            import pyarrow as pa
            import pyarrow.parquet as pq
            pq.write_table(pa.Table.from_pylist(v), os.path.join(ad, fn))
        else:
            with open(os.path.join(ad, fn), "w") as f:
                f.write(json.dumps(v))
    return ad


class Clock:
    """The sweep tests' clock: now_ns() and sleep(s), starting at 0."""

    def __init__(self):
        self.t = 0

    def now_ns(self):
        return self.t

    def sleep(self, s):
        self.t += int(s * 1e9)


def sweep_step(name, rate, p99, err=0.0, cap=False, ach=None):
    """One sweep step record at `rate` (achieved `ach`, default the rate) with the given p99 and error rate."""
    return {"step": name, "offered_rps": rate, "achieved_rps": rate if ach is None else ach, "p99_ms": p99,
            "error_rate": err, "lag_p99_ms": 0.3, "inflight_cap_full": cap, "client_cpu_pct": 5.0}

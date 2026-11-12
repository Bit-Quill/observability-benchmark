# SPDX-License-Identifier: Apache-2.0
"""H-35: G-06 on a dashboard step judges each refresh burst (requests one stream schedules at the same time) by its
first send. One driver process sends a burst's panels one after another, so the later panels trail the first by the
process's dispatch time even on an idle client; that spread is recorded, not judged. A burst whose first send is
late, and requests outside a stream, are judged as before. All values are synthetic."""
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import gates
from obench.backends.base import Result
from obench.rundir import Requests, write_json


def _unit(ad, first_ms, step_ms, panels=6, bursts=60, stream=True):
    rq = Requests()
    for b in range(bursts):
        t = 1_000_000_000 + b * 30_000_000_000
        for k in range(panels):
            late = int((first_ms + k * step_ms) * 1e6)
            rq.add(Result(status="ok", t_start_ns=t + late, t_end_ns=t + late + 50_000_000, columns=[], rows=None,
                          n_rows=0, n_bytes=0), qid="Q%d" % k, query_id="q%d-%d" % (b, k), purpose="dash",
                   step="u50", stream=("d.u%d.r0" % b) if stream else "", t_sched_ns=t)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"steps": [{"step": "u50"}], "step_order": ["u50"],
                                                 "lateness_limit_ms": 5.0, "reading": {"best": {"step": "u50"}}})
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    pq.write_table(pa.table({"cpu_pct": [1.0] * 20}), os.path.join(ad, "telemetry", "client-cli-a.parquet"))
    return next(x for x in gates.evaluate(ad, {"type": "dashboard", "client": "cli-a"}) if x["gate"] == "G-06")


def test_burst_dispatch_spread_on_an_idle_client_passes(tmp_path):
    g = _unit(str(tmp_path), first_ms=0.5, step_ms=1.0)        # panels at 0.5 .. 5.5 ms after the refresh time
    assert g["status"] == "pass", g
    v = g["values"]
    assert v["lag_p99_ms"]["u50"] < 1.0 and v["burst_spread_p99_ms"]["u50"] >= 4.9
    assert v["lag_judged"].startswith("first send of each burst")


def test_a_late_burst_start_still_fails(tmp_path):
    g = _unit(str(tmp_path), first_ms=8.0, step_ms=0.1)
    assert g["status"] == "fail" and g["values"]["lag_p99_ms"]["u50"] >= 8.0


def test_requests_outside_a_stream_are_judged_one_by_one(tmp_path):
    g = _unit(str(tmp_path), first_ms=0.5, step_ms=1.0, stream=False)
    assert g["status"] == "fail" and "burst_spread_p99_ms" not in g["values"]

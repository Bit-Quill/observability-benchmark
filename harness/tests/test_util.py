# SPDX-License-Identifier: Apache-2.0
"""obench.util keeps the semantics of the helper copies it replaced (time stamps, digests, JSON readers,
nearest-rank percentile, geometric mean)."""
import datetime as dt
import hashlib
import math

import pytest

from obench import rundir, stats, tuning, util


def test_iso_formats_now_epoch_and_datetime():
    assert util.iso(0) == "1970-01-01T00:00:00Z"
    assert util.iso(dt.datetime(2026, 11, 12, 20, 57, 5, 999, tzinfo=dt.timezone.utc)) == "2026-11-12T20:57:05Z"
    assert len(util.iso()) == 20 and rundir.now_iso()[:4] == util.iso()[:4]


def test_sha256_and_json_readers(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"x" * (3 << 20))
    assert util.sha256_file(p) == hashlib.sha256(b"x" * (3 << 20)).hexdigest()
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert util.read_json(bad, {}) == {} and util.read_json(tmp_path / "none.json") is None
    with pytest.raises(ValueError):
        rundir.read_json(str(bad))                   # the run directory's reader treats a broken file as an error
    assert rundir.read_json(str(tmp_path / "none.json"), 5) == 5
    jl = tmp_path / "x.jsonl"
    jl.write_text('{"a": 1}\n\n{"a": 2}\n')
    assert util.read_jsonl(jl) == [{"a": 1}, {"a": 2}] == rundir.read_jsonl(str(jl))
    assert util.read_jsonl(tmp_path / "none.jsonl") == []


def test_nearest_rank_percentile_and_geomean():
    v = [5.0, 1.0, 3.0, 2.0, 4.0]
    assert [util.pct_nearest(v, q) for q in (0, 50, 90, 99, 100)] == [1.0, 3.0, 5.0, 5.0, 5.0]
    assert util.pct_nearest([], 50) is None
    assert stats.geomean([1, 4, 0, None, math.inf]) == pytest.approx(2.0)
    assert math.isnan(stats.geomean([])) and tuning.geomean([]) is None and tuning.geomean(x for x in [2, 8]) == pytest.approx(4.0)


def test_one_time_stamp_and_json_reader_for_campaign_mc_and_reports(monkeypatch):
    import time

    from obench.campaign import commands, helpers, quick, quickreport, quicksum, registry, rerun
    from obench.mc import common, truthcheck
    from obench.report import campaign_tests, mmix, readings
    assert helpers.iso is common.iso is truthcheck.iso is util.iso
    assert commands._iso is quick._iso is quickreport._iso is registry._iso is rerun._iso is util.iso
    assert common.read_json is campaign_tests._rj is mmix._rj is readings._rj is quicksum._json is util.read_json
    assert quickreport._sha is util.sha256_file
    monkeypatch.setattr(time, "time", lambda: 1_794_000_000.5)     # "now" is time.time(), as the copies read it
    assert util.iso() == helpers.iso() == "2026-11-06T21:20:00Z"


def test_executor_type_sets_come_from_one_table():
    """Every executor type set is derived from drivers.TRAITS and equals the literal set it replaced."""
    from obench import drivers, gates, saturation, select
    from obench.campaign import quick
    from obench.mc import explain, failures
    from obench.report import readings
    assert set(drivers.TRAITS) == set(drivers.EXECUTORS)
    assert gates.OPEN_LOOP == {"sweep", "under_ingest", "dashboard", "alerts", "isolation", "soak", "saturation_probe",
                               "sweep_ingest", "hold", "peak"}
    assert gates.SERIAL == {"serial", "aa", "first_run", "cold", "window", "scaling"} and gates.RESTARTS == {"cold"}
    assert drivers.WINDOW_SHIFT_TYPES == {"sweep", "under_ingest", "dashboard", "isolation", "soak", "saturation_probe",
                                          "sweep_ingest", "hold", "peak", "scaling"}
    assert saturation.SAT_TYPES == {"sweep", "sweep_ingest", "hold", "peak", "saturation_probe"}
    assert select.JOINT_TYPES == {"validate", "capability"} and select.STACK_TYPES == {"qualify", "calibrate", "compat"}
    assert quick.STACK_TYPES == {"qualify", "calibrate", "compat"}
    assert failures.SWEEP_TYPES == {"sweep", "hold", "peak"}
    assert readings.WINDOW_SHIFT_TYPES == {"sweep", "hold", "peak", "dashboard"}
    assert explain.SERIAL_LIKE == {"first_run": "serial", "aa": "serial", "cold": "serial", "window": "serial",
                                   "limits": "serial", "scaling": "serial"}

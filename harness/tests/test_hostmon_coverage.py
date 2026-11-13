# SPDX-License-Identifier: Apache-2.0
"""A failed host-monitor read is recorded in coverage.json with the collectors' window, and G-10 fails the unit on it,
the same way on both systems."""
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import gates
from obench.telemetry.collect import EngTelemetry

T0 = 1_800_000_000.0
SPAN_S = 80


def test_a_failed_host_monitor_read_is_recorded_with_the_collectors_window(tmp_path, monkeypatch):
    def no_bucket(self, settle_s=12.0):
        raise KeyError("bucket")
    monkeypatch.setattr(EngTelemetry, "_hostmon", no_bucket)
    tel = EngTelemetry()
    tel.start({"run_id": "r"}, str(tmp_path))
    tel.stop()
    cov = json.loads((tmp_path / "telemetry" / "coverage.json").read_text())
    assert cov["t0"] <= cov["t1"] and cov["hostmon"] == {"error": "KeyError: 'bucket'"}


def _unit(tmp_path, hostmon):
    """An OS-OPT unit whose poller covered T0..T0+80 s; its wall-clock window also holds the 12 s host-monitor wait."""
    ad = tmp_path / "a1"
    (ad / "telemetry").mkdir(parents=True)
    pq.write_table(pa.table({"t": [T0 + i for i in range(SPAN_S)]}), ad / "telemetry" / "os_poll.parquet")
    cov = {"t0": T0, "t1": T0 + SPAN_S, "hostmon": hostmon}
    (ad / "telemetry" / "coverage.json").write_text(json.dumps(cov))
    man = {"type": "sweep", "wall_start_ns": int(T0 * 1e9), "wall_end_ns": int((T0 + SPAN_S + 12.5) * 1e9)}
    return os.fspath(ad), man


def test_g10_fails_a_unit_without_host_monitor_samples(tmp_path):
    ad, man = _unit(tmp_path / "ok", {"samples": {"cli-a": SPAN_S}, "expected_per_host": SPAN_S})
    assert gates.g10(ad, man, {})["status"] == "pass"
    ad, man = _unit(tmp_path / "failed", {"error": "KeyError: 'bucket'"})
    r = gates.g10(ad, man, {})
    assert r["status"] == "fail" and r["detail"] == "no host monitor samples: KeyError: 'bucket'"
    ad, man = _unit(tmp_path / "empty", {"samples": {}, "expected_per_host": SPAN_S})
    assert gates.g10(ad, man, {})["detail"] == "no host monitor samples: none in the window"

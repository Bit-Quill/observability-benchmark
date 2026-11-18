# SPDX-License-Identifier: Apache-2.0
"""Executor registry: plan test `type` -> executor function `run(ctx) -> dict` (imported on first use).

Each executor runs one unit (one test case, one round, one system, or both systems for joint types) through the
contract in obench.backends and returns the unit result written to result.json."""
from __future__ import annotations

import importlib

EXECUTORS = {
    "qualify": "obench.drivers.hooks:run_qualify",
    "compat": "obench.drivers.hooks:run_compat",
    "calibrate": "obench.drivers.calibrate:run",
    "ingest": "obench.drivers.ingest:run_ingest",
    "ingest_ndjson": "obench.drivers.ingest_ndjson:run_ingest_ndjson",
    "storage": "obench.drivers.ingest:run_storage",
    "validate": "obench.drivers.validate:run",
    "serial": "obench.drivers.serial:run_serial",
    "aa": "obench.drivers.serial:run_aa",
    "first_run": "obench.drivers.serial:run_first",
    "cold": "obench.drivers.serial:run_cold",
    "window": "obench.drivers.serial:run_window",
    "limits": "obench.drivers.serial:run_limits",
    "scaling": "obench.drivers.serial:run_scaling",
    "sweep": "obench.drivers.load:run_sweep",
    "under_ingest": "obench.drivers.load:run_under_ingest",
    "freshness": "obench.drivers.load:run_freshness",
    "dashboard": "obench.drivers.load:run_dashboard",
    "alerts": "obench.drivers.load:run_alerts",
    "isolation": "obench.drivers.load:run_isolation",
    "soak": "obench.drivers.load:run_soak",
    "capability": "obench.drivers.validate:run_capability",
    "saturation_probe": "obench.drivers.throughput:run_probe",
    "sweep_ingest": "obench.drivers.throughput:run_sweep_ingest",
    "hold": "obench.drivers.throughput:run_hold",
    "peak": "obench.drivers.throughput:run_peak",
    # D-124: ClickHouse on the ClickStack schema, an unscored addendum on a kept stack (TC-CS-01..04)
    "cs_setup": "obench.clickstack.drivers:run_setup",
    "cs_validate": "obench.clickstack.drivers:run_validate",
    "cs_serial": "obench.clickstack.drivers:run_serial",
    "cs_storage": "obench.clickstack.drivers:run_storage",
}


# D-94: unit types whose open-loop requests move their window per request (alert rules keep a pinned window end)
WINDOW_SHIFT_TYPES = {"sweep", "under_ingest", "dashboard", "isolation", "soak", "saturation_probe", "sweep_ingest",
                      "hold", "peak", "scaling"}


def get(typ: str):
    mod, fn = EXECUTORS[typ].split(":")
    run = getattr(importlib.import_module(mod), fn)
    if typ not in WINDOW_SHIFT_TYPES:
        return run

    def with_shift(ctx):
        r = run(ctx)
        if isinstance(r, dict):
            r.setdefault("window_shift", "per-request")
        return r
    with_shift.__name__ = getattr(run, "__name__", "run")
    with_shift.__wrapped__ = run
    return with_shift

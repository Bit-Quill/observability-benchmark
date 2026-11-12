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
}

# Executor traits: every set of executor types that other modules test against is derived from this one table.
#   open_loop        open-loop requests at a target rate (gates G-06, G-07 and the open-loop gate rules)
#   serial           serial closed-loop passes (gates: serial gate rules)
#   restarts         restarts hosts or nodes by design (G-08; telemetry gaps are expected)
#   window_shift     open-loop requests move their window per request (D-94; alert rules keep a pinned end)
#   shift_note       units the report's window-shift note counts (report.readings, D-94)
#   saturation       sweep-shaped results judged by the D-77 saturation rule (obench.saturation)
#   stepped          rate steps the dashboard shows like a sweep (Mission Control failures)
#   serial_defaults  take the plan's `serial` defaults (Mission Control explain)
#   joint            one unit compares or lists both systems (obench.select)
#   stack            runs on every fresh stack (--round-index; obench.select, campaign quick mode)
TRAITS = {
    "qualify": {"stack"},
    "compat": {"stack"},
    "calibrate": {"stack"},
    "ingest": set(),
    "storage": set(),
    "validate": {"joint"},
    "serial": {"serial"},
    "aa": {"serial", "serial_defaults"},
    "first_run": {"serial", "serial_defaults"},
    "cold": {"serial", "serial_defaults", "restarts"},
    "window": {"serial", "serial_defaults"},
    "limits": {"serial_defaults"},
    "scaling": {"serial", "serial_defaults", "window_shift"},
    "sweep": {"open_loop", "window_shift", "shift_note", "saturation", "stepped"},
    "under_ingest": {"open_loop", "window_shift"},
    "freshness": set(),
    "dashboard": {"open_loop", "window_shift", "shift_note"},
    "alerts": {"open_loop"},
    "isolation": {"open_loop", "window_shift"},
    "soak": {"open_loop", "window_shift"},
    "capability": {"joint"},
    "saturation_probe": {"open_loop", "window_shift", "saturation"},
    "sweep_ingest": {"open_loop", "window_shift", "saturation"},
    "hold": {"open_loop", "window_shift", "shift_note", "saturation", "stepped"},
    "peak": {"open_loop", "window_shift", "shift_note", "saturation", "stepped"},
}


def types_with(trait: str) -> frozenset:
    """The executor types that carry `trait` (TRAITS)."""
    return frozenset(t for t, tr in TRAITS.items() if trait in tr)


# D-94: unit types whose open-loop requests move their window per request (alert rules keep a pinned window end)
WINDOW_SHIFT_TYPES = types_with("window_shift")


def get(typ: str):
    mod, fn = EXECUTORS[typ].split(":")
    run = getattr(importlib.import_module(mod), fn)
    if typ not in WINDOW_SHIFT_TYPES:
        return run

    def with_shift(ctx):
        from .common import WINDOW_SHIFT
        r = run(ctx)
        if isinstance(r, dict):
            r.setdefault("window_shift", WINDOW_SHIFT)
        return r
    with_shift.__name__ = getattr(run, "__name__", "run")
    with_shift.__wrapped__ = run
    return with_shift

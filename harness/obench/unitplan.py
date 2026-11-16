# SPDX-License-Identifier: Apache-2.0
"""The planned length of a unit from its test's parameters, for the progress ETA.

A hold unit runs, for each source test in `of`, up to `step_downs + 1` levels of `warmup_s + hold_s` each (it stops
early at the first sustained level), plus `lead_s` before a level that runs with ingest (`TC-CON-05@50`). Its
`requests_planned` grows as each level starts, so a share of requests or units never converges while it runs; the
worst case of its plan is known when it starts. `planned_s()` returns that worst case in seconds (None for a test type
whose length is not fixed by its parameters)."""
from __future__ import annotations


def _num(v, default):
    try:
        return float(v) if v is not None else float(default)
    except (TypeError, ValueError):
        return float(default)


def planned_s(test_type: str | None, params: dict | None, scale: float = 1.0) -> float | None:
    p = params or {}
    if test_type == "hold":
        specs = list(p.get("of") or ["TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04"])
        levels = int(_num(p.get("step_downs"), 2)) + 1
        level_s = _num(p.get("warmup_s"), 60) + _num(p.get("hold_s"), 1200)
        lead = _num(p.get("lead_s"), 120) * sum(1 for s in specs if "@" in str(s))
        return (len(specs) * levels * level_s + lead) * float(scale)
    return None      # a peak adds steps until the system saturates; a sweep's steps depend on its readings

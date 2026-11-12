# SPDX-License-Identifier: Apache-2.0
"""D-93, the tool-limit rule, applied offline to the saved records of a campaign's open-loop units (no request runs;
nothing in the run folders changes). Two readings change:

- a sweep (TC-CON-01..04 and their secondaries) whose knee at its own target stats.knee_at reads as a tool limit
  (the knee step, or the next step above it, had a full in-flight cap while it met the target, or while the cap
  held fewer requests than a p99 at the target needs): the knee is the highest step that met the target and is a
  lower bound, "at least X (tool limit)";
- a hold, peak or probe whose saturation record says the reading step itself had a full cap (D-76 backpressure),
  while that step met the target: relabelled "cap full while within target: tool limit" (stats.hold_tool_limit).
Unit statuses do not change. The records are added to the combined offline overlay (rederive_d77 + rederive_g06)
under each unit's `d93`, with "D-93" added to its rules."""
from __future__ import annotations

from .. import rederive_d77, stats

RULE = ("D-93: a step whose in-flight cap was full while its p99 and error rate met the target, or while the cap held "
        "fewer requests than rate x target, is not a saturation step; a knee or verdict it would set is a lower "
        "bound (tool limit)")


def judge(test_type: str, res: dict) -> dict | None:
    """The D-93 record of one unit's result, or None when the rule changes nothing."""
    rec = {}
    me = float(res.get("max_error_rate") or 0.001)
    if test_type == "sweep" and res.get("steps"):
        slo = float(res.get("slo_p99_ms") or 0) or None
        if slo:
            k = stats.knee_at(res["steps"], slo, me)
            if k["kind"] == stats.TOOL_LIMIT:
                rec["knee"] = dict(k, engine_knee_rps=(res.get("reading") or {}).get("max_rate_at_slo"),
                                   text=stats.knee_text(k), label=stats.knee_text(k).replace(" (tool limit)", " req/s (tool limit)"))
    parts = {}
    for name, sw in rederive_d77.saturation._parts(res):
        if not name or not isinstance(sw.get("saturation"), dict):
            continue
        slo = float(sw.get("slo_p99_ms") or res.get("slo_p99_ms") or 0)
        new = stats.hold_tool_limit(sw["saturation"], sw.get("steps") or [], slo, me) if slo else None
        if new:
            parts[name] = new
    if test_type in ("hold", "peak", "saturation_probe") and isinstance(res.get("saturation"), dict) and not parts:
        slo = float(res.get("slo_p99_ms") or 0)
        new = stats.hold_tool_limit(res["saturation"], res.get("steps") or [], slo, me) if slo else None
        if new:
            parts[""] = new
    if parts:
        rec["parts"] = parts
    return rec or None


def rederive(run_dirs: list, base: dict | None = None) -> dict:
    """The base overlay with every D-93 record added."""
    out = dict(base or {"units": {}, "changed": []})
    out["units"] = dict(out.get("units") or {})
    out["rule"] = ((out.get("rule") or "") + "; " + RULE).lstrip("; ")
    n = 0
    for d in run_dirs:
        rid = d.rstrip("/").rsplit("/", 1)[-1]
        for u, att, man, res, ad in rederive_d77._units(d):
            j = judge(man.get("type"), res)
            if not j:
                continue
            key = "%s/%s" % (rid, u)
            prev = out["units"].get(key) or {"run": rid, "unit": u, "test": man.get("test") or att.get("test"),
                                              "system": man.get("system") or att.get("system"),
                                              "round": att.get("round"), "type": man.get("type"),
                                              "attempt": att.get("attempt"), "engine_status": att.get("status"),
                                              "status": att.get("status"), "changed": False, "rules": []}
            rec = dict(prev, d93=j)
            rec["rules"] = list(dict.fromkeys(list(prev.get("rules") or []) + ["D-93"]))
            rec["tag"] = "re-derived (%s)" % ", ".join(rec["rules"])
            if "holds" in rec:
                hs = {}
                for spec, h in (rec.get("holds") or {}).items():
                    p = (j.get("parts") or {}).get("hold %s" % spec)
                    hs[spec] = dict(h, saturation=p["label"], engine_saturation=h.get("engine_saturation") or
                                    p.get("engine_label")) if p else h
                rec["holds"] = hs
            out["units"][key] = rec
            n += 1
    out["d93_units"] = n
    return out


def index(ov: dict | None) -> dict:
    """(run, unit) -> D-93 record of every unit the rule changed."""
    return {(r["run"], r["unit"]): r["d93"] for r in ((ov or {}).get("units") or {}).values() if r.get("d93")}

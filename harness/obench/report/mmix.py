# SPDX-License-Identifier: Apache-2.0
"""D-84 in the merged report: TC-CON-03 (M-MIX) at its primary p99 <= 2 s target, with the query that sets the
latency floor when no rate meets it, beside the secondary sweep TC-CON-03S at p99 <= 10 s and the hold and peak that
take its knee (TC-HOLD-01S, TC-PEAK-01S). A secondary run folder is named `<round run>-mm10`."""
from __future__ import annotations

import json
import os
from html import escape

D84_TEXT = ("TC-CON-03 on the M-MIX mix keeps p99 <= 2 s as its primary, scored target. One query of the mix (L4, "
            "severity counts per service per day over the full 7-day window) can take longer than 2 s on its own; "
            "then no rate meets 2 s, and that sweep measures the single-query latency of that query, not "
            "throughput. That outcome is reported as the primary result with the query that sets the floor. "
            "TC-CON-03S searches the same mix's knee at p99 <= 10 s for both systems, above that query's "
            "single-query time with margin, under the same saturation and knee-search rules; TC-HOLD-01S holds at "
            "that knee and judges against 10 s, TC-PEAK-01S starts at its first saturated step. The secondary target "
            "was added after round 2 had been observed; it applies to both systems and every round, runs on the "
            "loaded data after the throughput post-plan, and is not the scored primary.")
SYS = {"os": "OS-OPT", "ch": "CH"}


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _current(path: str, unit: str):
    """(result, attempt status, attempt dir) of a unit's current attempt, or (None, None, None)."""
    man = _rj(os.path.join(path, unit, "manifest.json"))
    if not isinstance(man, dict):
        return None, None, None
    atts = man.get("attempts") or [{}]
    cur = man.get("current") or atts[-1].get("attempt")
    att = next((a for a in atts if a.get("attempt") == cur), atts[-1])
    ad = os.path.join(path, unit, "a%s" % att.get("attempt"))
    return _rj(os.path.join(ad, "result.json")), att.get("status"), ad


def query_floor(attempt_dir: str, result: dict, target_ms: float, top: int = 3) -> dict | None:
    """The queries whose own latency sets a floor under the sweep's p99, from the lowest-rate measured step: per
    query the median and maximum of the OK, measured requests (requests.parquet), slowest first; `over` lists the
    queries whose median alone is above the target. None without request records."""
    steps = [s for s in (result or {}).get("steps") or [] if s.get("offered_rps") and not s.get("repeat")]
    rp = os.path.join(attempt_dir or "", "requests.parquet")
    if not steps or not os.path.exists(rp):
        return None
    low = min(steps, key=lambda s: s["offered_rps"])
    try:
        import pyarrow.parquet as pq
        rows = pq.read_table(rp, columns=["qid", "purpose", "step", "status", "latency_corr_ms"]).to_pylist()
    except Exception:  # noqa: BLE001  no reader or no columns: no floor
        return None
    by: dict = {}
    for r in rows:
        if r["step"] == low["step"] and r["status"] == "ok" and r["purpose"] != "warmup" and r["latency_corr_ms"]:
            by.setdefault(r["qid"], []).append(float(r["latency_corr_ms"]))
    if not by:
        return None
    out = []
    for q, v in by.items():
        v.sort()
        out.append({"qid": q, "n": len(v), "p50_ms": v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] +
                                                                                         v[len(v) // 2]) / 2.0,
                    "max_ms": v[-1]})
    out.sort(key=lambda x: -x["p50_ms"])
    over = [x["qid"] for x in out if x["p50_ms"] > target_ms]
    return {"step": low["step"], "offered_rps": low["offered_rps"], "step_p99_ms": low.get("p99_ms"),
            "target_ms": target_ms, "slowest": out[:top], "over": over}


def primary_label(res: dict | None, floor: dict | None) -> str:
    """The primary 2 s outcome as a result: the knee, or why no rate met the target."""
    if not res:
        return "not run"
    knee = (res.get("reading") or {}).get("max_rate_at_slo")
    slo = res.get("slo_p99_ms")
    if knee:
        return "knee %.1f req/s at p99 <= %s ms" % (knee, "{:,.0f}".format(slo))
    lab = "no rate meets p99 <= %s ms" % "{:,.0f}".format(slo or 0)
    if floor and floor.get("over"):
        q = floor["slowest"][0]
        lab += "; floor set by %s (p50 {:,.0f} ms, max {:,.0f} ms alone at %.1f req/s)".format(q["p50_ms"], q["max_ms"]) % (
            ", ".join(floor["over"]), floor["offered_rps"])
    elif floor:
        lab += "; lowest step %s p99 %.0f ms" % (floor["step"], floor.get("step_p99_ms") or 0)
    return lab


def rows(run_paths: list, sec_paths: list) -> list:
    """One row per (round run, system): primary TC-CON-03, secondary TC-CON-03S, TC-HOLD-01S, TC-PEAK-01S."""
    sec_by = {}
    for p in sec_paths or []:
        name = os.path.basename(p.rstrip("/"))
        info = _rj(os.path.join(p, "run.json")) or {}
        main = info.get("results_from") or (name[:-len("-mm10")] if name.endswith("-mm10") else None)
        if main:
            sec_by[os.path.basename(str(main).rstrip("/"))] = p
    out = []
    for path in run_paths:
        rid = os.path.basename(path.rstrip("/"))
        units = sorted(d for d in os.listdir(path) if "-TC-CON-03-" in d) if os.path.isdir(path) else []
        sp = sec_by.get(rid)
        for u in units:
            rnd, s = u.split("-")[0], u.rsplit("-", 1)[1]
            res, st, ad = _current(path, u)
            fl = query_floor(ad, res, float((res or {}).get("slo_p99_ms") or 2000)) if res else None
            row = {"run": rid, "round": rnd, "system": SYS.get(s, s), "primary_status": st,
                   "primary_target_ms": (res or {}).get("slo_p99_ms"),
                   "primary_knee_rps": ((res or {}).get("reading") or {}).get("max_rate_at_slo"),
                   "primary": primary_label(res, fl), "floor": fl, "secondary_run": None}
            if sp:
                sw, sst, _ = _current(sp, "%s-TC-CON-03S-%s" % (rnd, s))
                ho, hst, _ = _current(sp, "%s-TC-HOLD-01S-%s" % (rnd, s))
                pk, pst, _ = _current(sp, "%s-TC-PEAK-01S-%s" % (rnd, s))
                kt = (sw or {}).get("knee_target") or {}
                h = ((ho or {}).get("holds") or {}).get("TC-CON-03S") or {}
                pp = ((pk or {}).get("peaks") or {}).get("TC-CON-03S") or {}
                row.update(secondary_run=os.path.basename(sp.rstrip("/")), secondary_status=sst,
                           secondary_target_ms=kt.get("knee_p99_ms"),
                           secondary_knee_rps=((sw or {}).get("reading") or {}).get("max_rate_at_slo"),
                           secondary_first_saturated=((sw or {}).get("search") or {}).get("first_saturated_step"),
                           secondary_saturation=((sw or {}).get("saturation") or {}).get("label"),
                           secondary_fail=(sw or {}).get("fail"),
                           reading_2s=((sw or {}).get("secondary") or {}).get("label"),
                           hold_status=hst, hold=h.get("label") or h.get("skipped"),
                           hold_sustained_rps=h.get("sustained_rps"), peak_status=pst,
                           peak_rps=(pp.get("peak") or {}).get("achieved_rps"), peak_stop=pp.get("stop"))
            out.append(row)
    return out


def _f(x, nd=1):
    return "-" if x is None else ("%.*f" % (nd, x) if isinstance(x, (int, float)) else str(x))


def section(rs: list, table) -> tuple | None:
    """("mmix", title, html) for build_campaign, or None when no round ran TC-CON-03."""
    if not rs:
        return None
    head = ["run", "round", "system", "primary p99 <= 2 s (scored)", "primary unit", "secondary run",
            "secondary knee p99 <= 10 s req/s", "first saturated", "saturation", "reading at 2 s", "hold (10 s)",
            "peak req/s (OK)"]
    body = []
    for r in rs:
        body.append([escape(r["run"]), r["round"], r["system"], escape(r["primary"]),
                     escape(str(r["primary_status"])), escape(str(r.get("secondary_run") or "not run")),
                     _f(r.get("secondary_knee_rps")) + (" (%s)" % escape(str(r.get("secondary_status")))
                                                        if r.get("secondary_run") else ""),
                     escape(str(r.get("secondary_first_saturated") or "-")),
                     escape(str(r.get("secondary_fail") or r.get("secondary_saturation") or "-")),
                     escape(str(r.get("reading_2s") or "-")),
                     escape("%s: %s" % (r.get("hold_status"), r.get("hold"))) if r.get("secondary_run") else "-",
                     _f(r.get("peak_rps"))])
    fl = [r for r in rs if r.get("floor") and r["floor"].get("slowest")]
    ftab = ""
    if fl:
        ftab = "<h3>Slowest queries at the lowest step of the primary sweep</h3>" + table(
            ["run", "round", "system", "step", "offered req/s", "step p99 ms", "query: p50 / max ms (n)"],
            [[escape(r["run"]), r["round"], r["system"], escape(r["floor"]["step"]), _f(r["floor"]["offered_rps"]),
              _f(r["floor"].get("step_p99_ms"), 0),
              escape("; ".join("%s: %.0f / %.0f (%d)" % (q["qid"], q["p50_ms"], q["max_ms"], q["n"])
                               for q in r["floor"]["slowest"]))] for r in fl])
    html = ('<p class="note"><b>Secondary target, added after round 2 was observed (D-84).</b> %s</p>'
            % escape(D84_TEXT)) + table(head, body) + ftab
    return ("mmix", "Throughput: M-MIX at its 2 s primary target and the 10 s secondary knee (D-84)", html)

# SPDX-License-Identifier: Apache-2.0
"""Re-derive the D-77 saturation verdict of throughput units offline from their saved step records (H-30); no
request runs and nothing in the run folders changes.

    python -m obench.rederive_d77 --out OVERLAY.json RUN_DIR [RUN_DIR ...]

Runs that ran a verdict which judged the step above the knee from its first sample alone (H-30) are judged again
with the current rule (obench.saturation.verdict: every sample of the step, the sweep reading's median rule). The
steps already carry their telemetry (obench.saturation.annotate wrote it at run time), so the verdict is a pure
function of result.json. Every sweep, probe, sweep-with-ingest, hold and peak unit of the given runs (current
attempt) is judged; a hold inherits the re-derived verdict of its source sweep (same round and system, from any of
the given runs, given in run order: main plan first, post-plans after). The overlay records, per unit, the engine's
verdict and status beside the re-derived ones; a reader shows the re-derived status labelled "re-derived (H-30)"
and keeps the engine's beside it. D-108: the step above the knee is checked for a driver stall per process when the
attempt's request records name their process (archives without them are judged as before, and a unit that is not
saturated says so), and a step the sweep ran again is judged from its rerun. Prints a summary as JSON."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time

from . import saturation

LABEL = "re-derived (H-30)"
RULE = "D-77 verdict from every sample of the step above the knee (median, the sweep reading's rule), H-30"
BAD_RESULT = ("error", "fail", "blocked")


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


PAUSE_LABEL = "not measured: the ramp stopped on a driver pause (D-91)"
NO_PROCS = "no per-process driver records (written before D-108)"


def _stall_check(ad, sw, step, cache) -> str | None:
    """D-108 for the step above of one sweep part: the records of that step that carry no stall check get one from
    the attempt's request records when those name their driver process. -> what was checked: "per process" (the
    step records now carry the result), NO_PROCS (judged as before), or None (nothing to check: the step records
    already carry it, several samples, or no request records)."""
    recs = [x for x in sw.get("steps") or [] if x.get("step") == step and not x.get("superseded")]
    if not recs or all(x.get("stall_check") for x in recs):
        return None
    rp = os.path.join(ad or "", "requests.parquet")
    if not os.path.exists(rp):
        return None
    from . import driver_pause
    if "procs" not in cache:
        cache["procs"] = driver_pause.has_procs(rp)
    if not cache["procs"]:
        return NO_PROCS
    if len(recs) != 1:
        return None
    rows = driver_pause.read_rows(rp, {step})
    chk, stall = driver_pause.step_stall(rows, recs[0])
    recs[0]["stall_check"] = chk
    if stall:
        recs[0]["driver_stall"] = stall
    return "per process"



def _units(run_dir):
    for u in sorted(os.listdir(run_dir)) if os.path.isdir(run_dir) else []:
        top = _rj(os.path.join(run_dir, u, "manifest.json"))
        if not isinstance(top, dict) or not u.startswith("r"):
            continue
        atts = top.get("attempts") or []
        cur = top.get("current") or (atts[-1].get("attempt") if atts else None)
        att = next((a for a in atts if a.get("attempt") == cur), atts[-1] if atts else None)
        if not att:
            continue
        ad = os.path.join(run_dir, u, "a%s" % cur)
        man = _rj(os.path.join(ad, "manifest.json")) or {}
        res = _rj(os.path.join(ad, "result.json"))
        if man.get("type") not in saturation.SAT_TYPES or not isinstance(res, dict):
            continue
        yield u, att, man, res, ad


def _judge(test_type, res, system, sources, ad=None):
    """(new result copy, notes): every sweep-shaped part judged again; a hold's inherited verdict replaced by its
    source's re-derived one when that source is known; a peak whose ramp stopped as a client limit judged by D-91
    from the stopping step's request records (ad: the attempt folder)."""
    r = copy.deepcopy(res)
    notes = []
    cache = {}
    lim = float(r.get("lateness_limit_ms", 5.0))
    for name, sw in list(saturation._parts(r)):
        if test_type == "hold" and name.startswith("hold ") and not sw.get("skipped"):
            src = sources.get(name[5:])
            if src is not None:
                sw["saturation_inherit"] = src
                notes.append("%s: inherits the re-derived verdict of %s" % (name, name[5:]))
        if not isinstance(sw.get("steps"), list) or not sw.get("steps"):
            continue
        slo = float(sw.get("slo_p99_ms") or r.get("slo_p99_ms") or 1000)
        me = float(sw.get("max_error_rate") or r.get("max_error_rate") or 0.001)
        rs = sw.get("saturation_reading_step") or ((sw.get("reading") or {}).get("best") or {}).get("step")
        sat = saturation.verdict(sw["steps"], rs, slo, me, lim)
        chk = _stall_check(ad, sw, sat.get("step_above"), cache) if ad and sat.get("step_above") else None
        if chk == "per process":
            sat = saturation.verdict(sw["steps"], rs, slo, me, lim)
        if chk:
            sw["stall_check"] = chk
        for x in sw["steps"]:
            if x.get("rerun_of") and not x.get("repeat"):
                notes.append("%s: step %s was run again as %s (D-108: %s); judged from the rerun" % (
                    name or "sweep", x["rerun_of"], x["step"], x.get("rerun_reason")))
        inh = sw.get("saturation_inherit")
        if not sat["saturated"] and sat.get("step_above") is None and isinstance(inh, dict) and inh.get("saturated") \
                and saturation.held_at_knee(sw, rs):
            sat = dict(inh, label=inh.get("label", "") + " (from the source sweep)", inherited=True)
        if not sat["saturated"] and sat.get("step_above") is None and isinstance(sw.get("peak"), dict):
            sat = saturation.peak_verdict(sw, rs, lim) or sat
        sat = saturation.hold_window_verdict(sw, sat, lim)
        if chk == NO_PROCS and not sat.get("saturated"):
            notes.append("%s: %s; the step above %s is judged as before, without the per-process stall check" % (
                name or "sweep", NO_PROCS, sat.get("step_above")))
        if str(sat.get("label") or "").startswith("not measured: driver stall"):
            notes.append("%s: %s" % (name or "sweep", sat["label"]))
        if ad:
            from . import overload_first
            sat = overload_first.apply(ad, sw, sat, slo, me, lim, saturation.CLIENT_CPU_LIMIT)
            if sat.get("rule") == overload_first.RULE:
                sw["overload_first"] = sat["overload_first"]
                notes.append("%s: %s" % (name or "sweep", sat["label"]))
        if test_type == "peak" and str((sw.get("ramp") or {}).get("stop") or "").startswith("client limit"):
            from . import driver_pause
            last = sw["steps"][-1]
            dp = driver_pause.judge(ad, last, lim, saturation.CLIENT_CPU_LIMIT) if ad else None
            if dp:
                sw["driver_pause"] = dp
                sat = {"saturated": False, "label": PAUSE_LABEL, "stop_reason": "driver pause",
                       "reading_step": rs, "step_above": None, "rule": "D-91", "driver_pause": dp}
                notes.append("%s: %s at %s: %d pause(s) of %s s, %d of %d measured requests due in them; lag p99 "
                             "outside them %.2f ms" % (name, PAUSE_LABEL, dp["step"], len(dp["windows"]), ", ".join(
                                 "%.1f" % x for x in dp["pause_s"]), dp["late_in_pauses"], dp["measured"],
                                 dp["lag_p99_outside_ms"]))
        sw["saturation"] = sat
        sw.setdefault("reading", {})["scored"] = bool(sat["saturated"])
    return r, notes


def _holds(old: dict, new: dict) -> tuple:
    """(per-hold summary, rules) of a hold unit: what each hold shows now and which rule changed it (D-90: a hold
    with no knee in its source sweep is not applicable, a hold held below its knee is judged by the windows of the
    step above; H-30: the source sweep's verdict was re-derived)."""
    out, rules = {}, []
    for spec, h in (new.get("holds") or {}).items():
        o = (old.get("holds") or {}).get(spec) or {}
        if saturation.hold_na(h):
            out[spec] = {"verdict": saturation.HOLD_NA, "engine": "no knee to hold (%s)" % h.get("skipped")}
            rules.append("D-90")
            continue
        sat, osat = h.get("saturation") or {}, o.get("saturation") or {}
        if sat.get("rule") == "hold window (D-90)":
            rules.append("D-90")
        if bool((h.get("saturation_inherit") or {}).get("saturated")) != bool(
                (o.get("saturation_inherit") or {}).get("saturated")):
            rules.append("H-30")
        out[spec] = {"verdict": h.get("label") or h.get("skipped"), "saturation": sat.get("label"),
                     "engine_saturation": osat.get("label"), "scored": (h.get("reading") or {}).get("scored"),
                     "source_saturated": (h.get("saturation_inherit") or {}).get("saturated")}
    return out, list(dict.fromkeys(rules))


def rederive(run_dirs: list) -> dict:
    """{"rule", "label", "built", "units": {"<run>/<unit>": {...}}, "changed": [...]} for the given run folders."""
    out = {"rule": RULE, "label": LABEL, "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "units": {},
           "changed": [], "runs": [os.path.basename(d.rstrip("/")) for d in run_dirs]}
    sources = {}                                # (round, system) -> {test: re-derived sweep verdict}
    for d in run_dirs:
        rid = os.path.basename(d.rstrip("/"))
        units = list(_units(d))
        # sweeps and probes first, so the holds of the same run find their source
        units.sort(key=lambda x: 1 if x[2].get("type") == "hold" else 0)
        for u, att, man, res, ad in units:
            system = man.get("system") or att.get("system") or u.rsplit("-", 1)[-1]
            if system not in ("os", "ch", "cs"):
                continue
            rnd = att.get("round") or man.get("round")
            test = man.get("test") or att.get("test")
            new, notes = _judge(man["type"], res, system, sources.get((rnd, system), {}), ad)
            if man["type"] in ("sweep", "saturation_probe") and isinstance(new.get("saturation"), dict):
                sources.setdefault((rnd, system), {})[test] = new["saturation"]
            old_fail = saturation.d77_failures(man["type"], res)
            new_fail = saturation.d77_failures(man["type"], new)
            status = att.get("status")
            gates = att.get("gates_failed") or []
            base = "invalid" if gates or str(att.get("result_status") or res.get("status")) in BAD_RESULT else "done"
            if status in ("done", "invalid", "failed") and (status != "failed" or (res.get("d77") or {}).get("failed")):
                new_status = "failed" if new_fail else base
            else:
                new_status = status                 # skipped, stopped, a failure that is not D-77: unchanged
            sat_old = res.get("saturation") or {}
            sat_new = new.get("saturation") or {}
            rec = {"run": rid, "unit": u, "test": test, "system": system, "round": rnd, "type": man["type"],
                   "attempt": att.get("attempt"), "engine_status": status, "engine_d77": old_fail,
                   "engine_label": sat_old.get("label"), "status": new_status, "d77": new_fail,
                   "label": sat_new.get("label"), "step_above": sat_new.get("step_above"),
                   "step_above_p99_ms": sat_new.get("step_above_p99_ms"),
                   "step_above_sample_p99_ms": sat_new.get("step_above_sample_p99_ms"),
                   "reading_step": sat_new.get("reading_step"),
                   "knee_rps": (new.get("reading") or {}).get("max_rate_at_slo"),
                   "slo_p99_ms": new.get("slo_p99_ms"), "notes": notes,
                   "stall_check": sorted({p["stall_check"] for _, p in saturation._parts(new)
                                          if isinstance(p, dict) and p.get("stall_check")}),
                   "changed": new_status != status or old_fail != new_fail}
            if man["type"] == "hold":
                rec["holds"], hr = _holds(res, new)
                rec["notes"] = notes + ["hold %s: %s" % (k, v["verdict"]) for k, v in rec["holds"].items()
                                        if v["verdict"] == saturation.HOLD_NA]
                rec["rules"] = hr or ["H-30"]
            elif any(isinstance(p, dict) and p.get("driver_pause") for p in (new.get("peaks") or {}).values()):
                rec["rules"] = ["D-91"]
                rec["driver_pause"] = {k: p["driver_pause"] for k, p in (new.get("peaks") or {}).items()
                                       if isinstance(p, dict) and p.get("driver_pause")}
            elif any(isinstance(p, dict) and p.get("overload_first") for _, p in saturation._parts(new)):
                rec["rules"] = ["D-107"]
            elif any(isinstance(p, dict) and ((p.get("saturation") or {}).get("rule") == "D-108" or any(
                    x.get("rerun_of") for x in p.get("steps") or [])) for _, p in saturation._parts(new)):
                rec["rules"] = ["D-108"]
            else:
                rec["rules"] = ["H-30"]
            rec["tag"] = "re-derived (%s)" % ", ".join(rec["rules"])
            out["units"]["%s/%s" % (rid, u)] = rec
            if rec["changed"]:
                out["changed"].append("%s/%s" % (rid, u))
    return out


def overlay_index(ov: dict | None) -> dict:
    """(run, unit) -> record of the units whose verdict changed (what a reader overlays)."""
    return {(r["run"], r["unit"]): r for k, r in ((ov or {}).get("units") or {}).items() if r.get("changed")}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m obench.rederive_d77", description=__doc__.split("\n\n")[0])
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--out", required=True, help="overlay file to write (never inside a run folder)")
    a = ap.parse_args(argv)
    out = os.path.abspath(a.out)
    for d in a.runs:
        if out.startswith(os.path.abspath(d).rstrip("/") + "/"):
            sys.exit("refusing to write the overlay inside a run folder: %s" % out)
    ov = rederive(a.runs)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, out)
    print(json.dumps({"out": out, "units": len(ov["units"]), "changed": [
        {k: ov["units"][c][k] for k in ("run", "unit", "engine_status", "status", "engine_label", "label",
                                        "step_above_p99_ms")} for c in ov["changed"]]}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

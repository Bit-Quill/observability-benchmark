# SPDX-License-Identifier: Apache-2.0
"""Views of one unit attempt for the dashboard: its result headline, serial percentiles, the running sweep step, the
gates that did not pass, the sweep reached and a one-line cause, and unit states from an archived conductor folder."""
from __future__ import annotations

import json
import os
import re

from .common import failure_text
from .redact import redact_text


def unit_parts(key):
    """'.../r1-TC-SER-01-os/a1/result.json' -> ('r1', 'TC-SER-01', 'os', 'a1'); test ids with a letter suffix
    (TC-CON-03S) and without a number (SAT-PROBE, COMPAT) too."""
    m = re.search(r"/(r\d+)-([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)-(os|ch|both)/(a\d+)/result\.json$", key)
    return m.groups() if m else None


def _f(v, d=1):
    return ("%%.%df" % d) % v if isinstance(v, (int, float)) and v == v else "n/a"


def unit_headline(test, res) -> str | None:
    """One line of a done unit's result for the test panel: the knee of a sweep, the held rate, the peak."""
    if not isinstance(res, dict):
        return None
    if isinstance(res.get("holds"), dict):
        return "; ".join("%s: %s" % (k, v.get("label") or "sustained %s req/s" % _f(v.get("sustained_rps")))
                         for k, v in res["holds"].items() if isinstance(v, dict)) or None
    if isinstance(res.get("peaks"), dict):
        out = []
        for k, v in res["peaks"].items():
            pk = (v or {}).get("peak") or {}
            out.append("%s: peak %s req/s OK at step %s, p99 %s ms, errors %s%%; stop: %s" % (
                k, _f(pk.get("achieved_rps")), pk.get("step"), _f(pk.get("p99_ms"), 0),
                _f(100 * (pk.get("error_rate") or 0), 2), v.get("stop_reason") or v.get("stop") or "-"))
        return "; ".join(out) or None
    rd = res.get("reading") if isinstance(res.get("reading"), dict) else None
    if rd and "max_rate_at_slo" in rd:
        sat = res.get("saturation") if isinstance(res.get("saturation"), dict) else {}
        return "knee %s req/s at p99 <= %s ms (step %s)%s" % (
            _f(rd.get("max_rate_at_slo")), _f(res.get("slo_p99_ms"), 0), (rd.get("best") or {}).get("step"),
            "; %s" % sat["label"] if sat.get("label") else "")
    return None


def serial_summary(res: dict) -> dict:
    """Per-query p50/p95/p99 (ms) from a serial-test result.json, when present."""
    out = {}
    qs = res.get("queries") if isinstance(res, dict) else None
    for q, v in (qs.items() if isinstance(qs, dict) else []):
        if not isinstance(v, dict):
            continue
        s = v.get("summary") or {}
        if "p50" in s or "median" in s:
            # only the percentiles the result has (a serial result has p50/p90/p99, no p95); n = measured samples
            r = {"p50": s.get("p50", s.get("median")), "n": s.get("n"), "errors": v.get("errors", 0)}
            for k in ("p90", "p95", "p99", "max"):
                if s.get(k) is not None:
                    r[k] = s[k]
            out[q] = r
    return out


def sweep_detail(pg) -> str | None:
    """D-79: the running open-loop step of a round from its conductor's progress.json, for the running line:
    `<unit>: step <label> at <rate> req/s offered, <ok> OK, <errors> errors, p99 <ms> ms (interim, last 60 s)`,
    then the step that ended last. None without a step."""
    if not isinstance(pg, dict):
        return None
    c = pg.get("counters") or {}
    ls = c.get("last_step") or {}
    parts = []
    if c.get("step"):
        p99 = c.get("p99_ms_60s")
        tgt = (" (knee target p99 %.0f ms)" % c["target_p99_ms"]) if c.get("target_p99_ms") else ""
        parts.append("step %s at %.1f req/s offered%s, %s OK, %s errors, %s" % (
            c["step"], float(c.get("offered_rps") or 0), tgt, c.get("step_ok", 0), c.get("step_errors", 0),
            "p99 %.0f ms (interim, last 60 s)" % p99 if p99 is not None else "no answer in the last 60 s yet"))
    if ls.get("step"):
        parts.append("last step %s: %.1f of %.1f req/s OK, p99 %s, errors %.1f%%" % (
            ls["step"], float(ls.get("achieved_rps") or 0), float(ls.get("offered_rps") or 0),
            "%.0f ms" % ls["p99_ms"] if isinstance(ls.get("p99_ms"), (int, float)) and ls["p99_ms"] == ls["p99_ms"]
            else "n/a", 100.0 * float(ls.get("error_rate") or 0)))
    if not parts:
        return None
    return "%s: %s" % (pg.get("unit") or pg.get("step") or "-", "; ".join(parts))


def decision_of(plan) -> str | None:
    """plans/m-core-q-d80.yaml -> 'D-80'."""
    m = re.search(r"[-_]d(\d{2,3})(?=$|[-_.])", os.path.basename(str(plan or "")), re.I)
    return "D-%s" % m.group(1) if m else None


LOG_LINES = 40               # filtered log lines per record
LOG_KEEP = re.compile(r"WARNING|ERROR|CRITICAL|FATAL|Traceback|Exception|\w+Error\b|^\s+File \"|timed out")
GATE_BAD = ("fail", "failed", "warn", "invalid", "error")


def error_class(err) -> str | None:
    """'TimeoutExpired: ...' -> 'TimeoutExpired'; 'D-77 not saturated: ...' -> 'D-77'."""
    if not failure_text(err):
        return None
    m = re.match(r"^\s*(D-\d+)\b", str(err)) or re.match(r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Expired|Timeout|Exit))\b",
                                                        str(err))
    return m.group(1) if m else "error"


def log_tail(text, limit=LOG_LINES) -> list:
    """The last `limit` lines of a log that are at WARNING/ERROR or part of a traceback."""
    out = [ln.rstrip()[:400] for ln in str(text or "").splitlines() if LOG_KEEP.search(ln)]
    return [redact_text(x) for x in out[-limit:]]


def bad_gates(gates, manifest=None, result=None) -> list:
    """Every gate of a unit's gates.json that did not pass: id, name, status, measured value, limit, unit, message."""
    out = []
    params = (manifest or {}).get("params") or {}
    res = result if isinstance(result, dict) else {}
    for g in gates if isinstance(gates, list) else []:
        if not isinstance(g, dict) or str(g.get("status") or "").lower() not in GATE_BAD:
            continue
        vals = g.get("values") if isinstance(g.get("values"), dict) else {}
        rec = {"id": g.get("gate") or g.get("id"), "name": g.get("title") or g.get("name"), "status": g.get("status"),
               "message": redact_text(g.get("detail") or g.get("message") or "")[:600],
               "measured": g.get("measured", g.get("value")), "limit": g.get("limit", g.get("threshold")),
               "unit": g.get("unit"), "blocking": g.get("blocking")}
        if rec["id"] == "G-06" and isinstance(vals.get("lag_p99_ms"), dict) and vals["lag_p99_ms"]:
            lag = {k: v for k, v in vals["lag_p99_ms"].items() if isinstance(v, (int, float))}
            if lag:
                worst = max(lag, key=lag.get)
                rec.update(measured=round(lag[worst], 1), unit="ms", measured_at=worst,
                           limit=rec["limit"] if rec["limit"] is not None else
                           res.get("lateness_limit_ms", params.get("lateness_ms")),
                           per_step={k: round(v, 1) for k, v in lag.items()})
        elif rec["id"] == "G-07" and rec["limit"] is None:
            rec.update(measured=vals.get("rejected", vals.get("error_rate")),
                       limit=res.get("max_error_rate", params.get("max_error_rate")))
        if rec["measured"] is None and vals:
            rec["values"] = json.loads(json.dumps(vals, default=str)[:1000]) if len(json.dumps(vals, default=str)) <= 1000 \
                else {"truncated": True}
        out.append({k: v for k, v in rec.items() if v not in (None, "", {})})
    return out


def sweep_view(result, gates=None, manifest=None, unit_error=None) -> dict | None:
    """For a sweep, hold or peak unit: the last step reached (label, offered and achieved req/s, p99, error rate,
    in-flight cap full) and the saturation verdict with its reason; with no step in the result (the unit errored),
    the last step that completed per gate G-06 and the step that was running then."""
    res = result if isinstance(result, dict) else {}
    out = {}
    steps = [s for s in res.get("steps") or [] if isinstance(s, dict)]
    if steps:
        s = steps[-1]
        out["last_step"] = {"label": s.get("step"), "offered_rps": s.get("offered_rps"),
                            "achieved_rps": s.get("achieved_rps"), "p99_ms": s.get("p99_ms"),
                            "error_rate": s.get("error_rate"), "inflight_cap_full": s.get("inflight_cap_full"),
                            "search": s.get("search"), "repeat": s.get("repeat")}
        out["steps_run"] = len(steps)
    else:
        g6 = next((g for g in gates or [] if isinstance(g, dict) and g.get("gate") == "G-06"), None)
        lag = ((g6 or {}).get("values") or {}).get("lag_p99_ms")
        planned = ["%s%%" % ("%g" % p) for p in ((manifest or {}).get("params") or {}).get("steps_pct") or []]
        if isinstance(lag, dict) and lag:
            done = list(lag)
            out["last_step"] = {"label": done[-1], "basis": "last step with a G-06 reading (the result has no steps)"}
            out["steps_run"] = len(done)
            if planned and done[-1] in planned and planned.index(done[-1]) + 1 < len(planned):
                out["running_step"] = planned[planned.index(done[-1]) + 1]
    sat = res.get("saturation") if isinstance(res.get("saturation"), dict) else {}
    if sat:
        out["saturation"] = {"label": sat.get("label"), "saturated": sat.get("saturated"),
                             "reason": sat.get("stop_reason") or res.get("stop_reason"),
                             "step_above": sat.get("step_above"), "reading_step": sat.get("reading_step")}
    rd = res.get("reading") if isinstance(res.get("reading"), dict) else {}
    if rd:
        out["reading"] = {"max_rate_at_slo": rd.get("max_rate_at_slo"), "best_step": (rd.get("best") or {}).get("step"),
                          "saturating_step": rd.get("saturating_step"), "scored": rd.get("scored")}
    srch = res.get("search") if isinstance(res.get("search"), dict) else {}
    if srch.get("fail"):
        out["search_fail"] = srch.get("fail")
    v = None
    if failure_text(unit_error) and re.match(r"^\s*D-\d+", str(unit_error)):
        v = str(unit_error)
    elif srch.get("fail"):
        v = "D-79 FAIL: %s" % srch["fail"]
    elif sat.get("label"):
        v = sat["label"]
    if v:
        out["verdict"] = redact_text(v)[:600]
    if res.get("slo_p99_ms") is not None:
        out["slo_p99_ms"] = res.get("slo_p99_ms")
    return out or None


def short_cause(status, error, gates, sweep, d77=None) -> str:
    """One line for the matrix tooltip: 'error: driver worker timed out after 844 s at step 85%'. A D-77 failure is
    caused by its d77 reason (the system was not shown saturated), never by a gate that only warned (H-30); a gate
    that warned is named as a warning."""
    err = failure_text(error)
    if err and not str(err).startswith("D-77 not saturated"):
        m = re.search(r"TimeoutExpired: Command .*?obench\.drivers\.(\w+)', '(\w+)'.*?timed out after ([\d.]+) seconds", err)
        if m:
            at = (sweep or {}).get("running_step")
            sp = re.search(r"spec-(\d+)-\d+\.json", err)
            where = " at step %s" % at if at else (" at worker spec %s" % sp.group(1) if sp else "")
            return "%s: driver %s timed out after %.0f s%s" % (status, m.group(2), float(m.group(3)), where)
        first = err.strip().splitlines()[0] if err.strip() else err
        return "%s: %s" % (status, first[:160])
    if d77:
        return "%s: D-77 not saturated: %s" % (status, "; ".join(str(x) for x in d77)[:200])
    if err:
        return "%s: %s" % (status, err.strip().splitlines()[0][:160])
    gates = sorted(gates or [], key=lambda g: str(g.get("status")).lower() == "warn")   # failed gates first
    if gates and str(gates[0].get("status")).lower() != "warn":
        g = gates[0]
        val = (" (%s%s against %s)" % (g.get("measured"), " " + g["unit"] if g.get("unit") else "", g.get("limit"))
               if g.get("measured") is not None and g.get("limit") is not None else "")
        return "%s: gate %s %s %s%s" % (status, g.get("id"), g.get("name") or "", g.get("status"), val)
    if (sweep or {}).get("verdict"):
        return "%s: %s" % (status, sweep["verdict"][:160])
    if gates:
        g = gates[0]
        return "%s: no failed gate (warning only: gate %s %s)" % (status, g.get("id"), g.get("name") or "")
    return "%s: the conductor recorded no error text and no failed gate" % status


def unit_status_from_archive(state, events) -> dict:
    """unit -> {status, started_at, ended_at, error, gates_failed, saturation_failed, attempt_dir} from an archived
    conductor folder (state.json and events.jsonl) of a run that has ended. A unit that started and never ended is
    `stopped`; a new attempt starts over (the end of the attempt before it, and the step record's result of that
    attempt, no longer describe it)."""
    out, open_ = {}, set()
    for e in events or []:
        u = e.get("unit")
        if not u:
            continue
        r = out.setdefault(u, {})
        if e.get("kind") == "unit_start":
            for k in ("status", "ended_at", "gates_failed"):
                r.pop(k, None)
            r["started_at"] = e.get("ts")
            if e.get("attempt_dir"):
                r["attempt"] = os.path.basename(str(e["attempt_dir"]).rstrip("/"))
            open_.add(u)
        elif e.get("kind") == "unit_end":
            r.update(status=e.get("status"), ended_at=e.get("ts"), gates_failed=e.get("gates_failed") or [])
            open_.discard(u)
    for s in (state or {}).get("steps") or []:
        for x in s.get("units_result") or []:
            if isinstance(x, dict) and x.get("unit") and x["unit"] in open_:
                r = out[x["unit"]]
                r.setdefault("step", s.get("key"))
                r.setdefault("type", s.get("type"))
            elif isinstance(x, dict) and x.get("unit"):
                r = out.setdefault(x["unit"], {})
                r.setdefault("status", x.get("status"))
                for k in ("error", "saturation_failed", "result_status"):
                    if x.get(k) is not None:
                        r[k] = x[k]
                if x.get("gates_failed"):
                    r["gates_failed"] = x["gates_failed"]
                r.setdefault("step", s.get("key"))
                r.setdefault("type", s.get("type"))
        for u in s.get("units") or []:
            if u in out:
                out[u].setdefault("step", s.get("key"))
                out[u].setdefault("type", s.get("type"))
    for u, r in out.items():
        if r.get("started_at") and not r.get("status"):
            r["status"] = "stopped"
    return out

# SPDX-License-Identifier: Apache-2.0
"""campaign-status.json and the live page (one table of jobs and stacks) from the engine state.

ETA per job: a running conductor job extrapolates from the units done so far (elapsed / fraction done), floored at
the job's estimate for its remaining fraction when fewer than 5% of the units are done; a pending or queued job uses
its estimate after the jobs it waits for. Times are shown in UTC and in Vancouver time. Spend is deployed hours x
list price per stack (instances and domain nodes; storage and transfer not included), plus the controller.
"""
from __future__ import annotations

import datetime as dt
import html
import json
from zoneinfo import ZoneInfo

VAN = ZoneInfo("America/Vancouver")


def _ts(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _fmt(t):
    if not t:
        return None, None
    u = dt.datetime.fromtimestamp(t, dt.timezone.utc)
    return u.strftime("%Y-%m-%dT%H:%MZ"), u.astimezone(VAN).strftime("%a %b %-d, %-I:%M %p") + " Vancouver time"


def job_eta(eng, j, js, now, etas):
    if js["phase"] == "done":
        return _ts(js.get("ended")) or now
    if js["phase"] in ("halted", "rejected", "failed_deploy"):
        return None
    c = js.get("conductor") or {}
    deps = j.needs + j.run_needs + list(j.loader_from)
    start_after = max([etas.get(d) or now for d in deps] or [now])
    est = j.estimate_h * 3600
    if j.kind == "adopt" and c.get("rounds"):
        # the rehearsal ends at its round boundary: extrapolate over the units of the rounds it runs
        upto = int(j.params.get("stop_after_round") or 99)
        d = sum(v[0] for k, v in c["rounds"].items() if int(k) <= upto)
        n = sum(v[1] for k, v in c["rounds"].items() if int(k) <= upto)
        t0 = _ts(c.get("first_start"))
        if not n or not t0:
            return None
        if d >= n:
            return now
        # a full-size load is one unit of many hours: until half the units are done, use the job's estimate
        if d / n < 0.5:
            return max(now, t0 + est)
        return now + max(0.0, (now - t0) / (d / n) - (now - t0))
    if js["phase"] == "running" and c.get("units"):
        frac = c["units_done"] / max(1, c["units"])
        t0 = _ts(js.get("run_started")) or now
        el = now - t0
        rem = (el / frac - el) if frac >= 0.05 else est * (1 - frac)
        return now + max(0.0, rem)
    if j.kind == "tune" and js.get("started"):
        return max(now, _ts(js["started"]) + est)      # trials run back to back on one stack: the estimate holds
    if j.kind == "adopt":
        return None
    if js["phase"] in ("waiting_input",):
        return None
    lead = 0.0 if js["phase"] in ("running", "ready") else 1800.0
    return max(start_after, now) + lead + est


def build(eng):
    import time
    now = time.time()
    st = eng.state
    stacks, total = [], 0.0
    for run, s in sorted(st.get("stacks", {}).items()):
        t0 = _ts(s.get("created"))
        t1 = _ts(s.get("down")) or now
        h = (t1 - t0) / 3600 if t0 else 0
        usd = h * (s.get("usd_per_h") or 0)
        total += usd
        stacks.append({"run": run, "account": s.get("account"), "up_h": round(h, 2), "usd_per_h": s.get("usd_per_h"),
                       "spend_usd": round(usd, 2), "down": s.get("down"), "service_software": s.get("service_software")})
    ctl = eng.bind.get("controller") or {}
    if ctl.get("created"):
        usd = (now - _ts(ctl["created"])) / 3600 * float(ctl.get("usd_per_h", 0.1445))
        total += usd
    etas, jobs = {}, []
    for j in eng.spec.jobs:
        js = st["jobs"][j.id]
        e = job_eta(eng, j, js, now, etas)
        etas[j.id] = e
        c = js.get("conductor") or {}
        eu, ev = _fmt(e)
        g = js.get("guards") or {}
        jobs.append({"id": j.id, "kind": j.kind, "scored": j.scored, "stack": js.get("run") or
                     eng.bind["stacks"][j.stack].get("run_id"), "account": js.get("account"),
                     "phase": "held" if js.get("held") else js["phase"], "held": js.get("held"),
                     "underlying_phase": js["phase"],
                     "since": js.get("phase_since"), "note": js.get("note") or
                     (js["history"][-1]["note"] if js.get("history") else ""),
                     "current": c.get("current"), "units_done": c.get("units_done"), "units": c.get("units"),
                     "failed_units": c.get("failed_units") or [], "halted": c.get("halted"),
                     "retries": js.get("retries", 0), "resumes": js.get("resumes", 0),
                     "eta_utc": eu, "eta_vancouver": ev, "guards_ok": g.get("ok"), "guard_problems": g.get("problems"),
                     "service_software": (g.get("service_software") or {}).get("CurrentVersion"),
                     "last_error": js.get("last_error"), "queued_since": js.get("queued_since"),
                     "progress": js.get("progress")})
    alerts = [e for e in st.get("events", []) if e["level"] in ("alert",)][-20:]
    out = {"campaign": st["campaign"], "checked": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), "spec_hash": st.get("spec_hash"), "jobs": jobs, "stacks": stacks,
        "spend_usd": round(total, 2), "frozen": {k: {s: {x: v.get(x) for x in ("conc", "bulk_mb")}
                                                     for s, v in f.items() if isinstance(v, dict)}
                                                 for k, f in st.get("frozen", {}).items()},
        "capacity": st.get("capacity"), "signals": st.get("signals"), "events": st.get("events", [])[-60:],
        "alerts": alerts, "event_seq": st.get("event_seq", 0)}
    (eng.home / "www" / "campaign-status.json").write_text(json.dumps(out, indent=1, default=str))
    (eng.home / "www" / "index.html").write_text(page(out))
    return out


def page(d) -> str:
    e = html.escape
    rows = []
    for j in d["jobs"]:
        prog = ("%s/%s" % (j["units_done"], j["units"])) if j.get("units") else ""
        cls = {"done": "ok", "running": "run", "halted": "bad", "rejected": "bad"}.get(j["phase"], "")
        rows.append("<tr class='%s'><td>%s</td><td>%s%s</td><td>%s</td><td>%s</td><td><b>%s</b><br><small>%s</small>"
                    "</td><td>%s</td><td>%s</td><td>%s</td><td>%s<br><small>%s</small></td><td>%s</td></tr>" % (
                        cls, e(j["id"]), e(j["kind"]), "" if j["scored"] else " (not scored)", e(str(j["stack"])),
                        e(str(j["account"])), e(j["phase"]), e(str(j["note"] or ""))[:200],
                        e(str(j["current"] or "")), prog, e(", ".join(j["failed_units"]) or "-"),
                        e(str(j["eta_utc"] or "-")), e(str(j["eta_vancouver"] or "")),
                        e("; ".join(j["guard_problems"] or []) or ("ok" if j["guards_ok"] else "-"))))
    st_rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>$%s</td><td>%s</td></tr>" % (
        e(s["run"]), e(str(s["account"])), s["up_h"], s["usd_per_h"], s["spend_usd"], e(str(s["down"] or "up")))
        for s in d["stacks"])
    ev = "".join("<li>%s <b>%s</b> %s: %s</li>" % (e(x["t"]), e(x["level"]), e(str(x["job"])), e(x["text"]))
                 for x in reversed(d["events"][-30:]))
    fr = e(json.dumps(d["frozen"]))
    van = dt.datetime.now(VAN).strftime("%a %b %-d, %-I:%M %p")
    return """<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="60">
<title>campaign %s</title><style>body{font:13px system-ui,sans-serif;margin:16px}table{border-collapse:collapse}
td,th{border:1px solid #ccc;padding:3px 6px;vertical-align:top}tr.ok{background:#eef8ee}tr.run{background:#eef3fb}
tr.bad{background:#fbeeee}small{color:#555}</style></head><body>
<h2>Campaign %s</h2><p>checked %s (%s Vancouver time); spend so far $%s at list price; frozen loader setting %s</p>
<table><tr><th>job</th><th>kind</th><th>stack</th><th>acct</th><th>phase</th><th>current unit</th><th>units</th>
<th>failed</th><th>ETA</th><th>guards</th></tr>%s</table>
<h3>Stacks</h3><table><tr><th>stack</th><th>acct</th><th>up h</th><th>$/h</th><th>spend</th><th>down</th></tr>%s</table>
<h3>Events</h3><ul>%s</ul></body></html>""" % (e(d["campaign"]), e(d["campaign"]), e(d["checked"]), van,
                                               d["spend_usd"], fr, "".join(rows), st_rows, ev)

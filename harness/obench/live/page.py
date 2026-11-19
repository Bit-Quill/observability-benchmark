# SPDX-License-Identifier: Apache-2.0
"""Live page: a static HTML file rebuilt from the run directory (open it from file:// or serve the directory with
`python3 -m http.server --bind 127.0.0.1`). It refreshes itself every 30 s. Panels: run state and current step,
step list, units with gate results, per-query progress of the serial test with live medians, the latest open-loop
step (offered vs achieved rate, p99 against the target), and spend against the budget when env.json carries one."""
from __future__ import annotations

import os
import statistics
from html import escape

from ..report.html import CSS, NAME, fmt, status_span, table
from ..report.model import RunModel
from ..rundir import read_requests


def _serial_progress(m: RunModel):
    rows = []
    for u, d in sorted(m.units.items()):
        man = d["manifest"]
        if man.get("type") not in ("serial", "aa", "scaling"):
            continue
        reqs = read_requests(os.path.join(d["dir"], "requests.parquet")) if d["dir"] else []
        done = {}
        for r in reqs:
            if r["purpose"] == "hot" and r["status"] == "ok":
                done.setdefault(r["qid"], []).append(r["latency_ms"])
        rows.append([u, status_span(d["status"]), "%d / %d" % (len(done), len(man.get("queries") or [])),
                     ", ".join("%s %s" % (q, fmt(statistics.median(v))) for q, v in list(done.items())[-8:])])
    return rows


def _open_loop(m: RunModel):
    rows = []
    for u, d in sorted(m.units.items()):
        res = d["result"] or {}
        for s in (res.get("steps") or [])[-3:]:
            rows.append([u, s.get("step"), fmt(s.get("offered_rps")), fmt(s.get("achieved_rps")), fmt(s.get("p99_ms")),
                         fmt(res.get("slo_p99_ms") or res.get("target_p99_ms"))])
    return rows[-12:]


def build(run_path: str) -> str:
    from ..report.model import run_context
    with run_context(run_path):
        return _build(run_path)


def _build(run_path: str) -> str:
    m = RunModel(run_path, load_catalog=False)
    st = m.state
    steps = [[s["key"], s["type"], s["phase"], status_span(s["status"]), ", ".join(s.get("units", []))]
             for s in st.get("steps", [])]
    units = []
    for u, d in sorted(m.units.items()):
        gl = m.gates(u)
        units.append([u, status_span(d["status"]), len(d["attempts"]),
                      " ".join("%s %s" % (x["gate"], status_span(x["status"])) for x in gl if x["status"] != "pass")])
    budget = m.env.get("budget") or {}
    spend = ""
    if budget:
        spend = "<h2>Spend</h2>" + table(["", ""], [["budget $", fmt(budget.get("usd"))],
                                                    ["estimate $", fmt(budget.get("spent_usd"))]])
    done = sum(1 for s in st.get("steps", []) if s["status"] in ("done", "skipped", "invalid"))
    html_ = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="30">'
             '<title>live %s</title><style>%s</style></head><body class="%s"><header class="top"><h1>Run %s</h1>'
             '<div class="sub">state <b>%s</b>, step %s, %d of %d steps finished, updated %s%s</div></header><main>'
             '<h2>Steps</h2>%s<h2>Units and gates</h2>%s<h2>Serial progress (live hot medians, ms)</h2>%s'
             '<h2>Open-loop steps</h2>%s%s</main></body></html>' % (
                 escape(m.id), CSS, "synthetic" if m.synthetic else "", escape(m.id), escape(str(st.get("state"))),
                 escape(str(st.get("current", "-"))), done, len(st.get("steps", [])), escape(str(st.get("updated", ""))),
                 (", halted: " + escape(str((st.get("halted") or {}).get("reason")))) if st.get("halted") else "",
                 table(["step", "type", "phase", "status", "units"], steps),
                 table(["unit", "status", "attempts", "gates not passing"], units),
                 table(["unit", "status", "queries done", "latest medians"], _serial_progress(m)),
                 table(["unit", "step", "offered req/s", "achieved req/s", "p99 ms", "target ms"], _open_loop(m)), spend))
    out = os.path.join(m.path, "live")
    os.makedirs(out, exist_ok=True)
    p = os.path.join(out, "index.html")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(html_)
    os.replace(p + ".tmp", p)
    return p


__all__ = ["build", "NAME"]

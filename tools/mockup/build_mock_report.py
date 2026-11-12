#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the MOCK final report (synthetic numbers only) as one self-contained HTML file.

Usage: python3 tools/mockup/build_mock_report.py [--out mockups/report/index.html] [--seed 20261106]

Reads the query catalog (queries/catalog/*.yaml) for query texts and metadata; every number in the output is drawn
from a seeded pseudo-random model and is NOT a measurement. Look and feel are those planned for the final report
(CSS light/dark, SVG charts, per-query drill-in panels shown with CSS :target, no JavaScript).
Standard library + PyYAML only; runs in about a second.
"""
from __future__ import annotations

import argparse
import glob
import math
import os
import random
import re
import statistics
from html import escape

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SYS = ("os", "ch")
NAME = {"os": "OS-OPT", "ch": "CH"}
ROUNDS, ITERS, BOOT = 3, 20, 300
NUM = re.compile(r"[$]?[\d.,]+( \[[\d., ]+\])?")
PRICE = {"os": 5.94, "ch": 3.29}  # $/h SUT estimates from docs/test-plan.md section 12 (list-price estimates, not results)
SLO = {"M-SRE": 1000, "M-APM": 2000, "M-MIX": 2000, "M-Q": 2000}
# Answer-gate rules and tolerances as specified in docs/workloads.md section 3 (plan values, not results).
TOL = {"exact": "all values equal", "exact_set": "same multiset of rows", "exact_ordered": "same rows, same order (total order via tie key)",
       "exact_set_keys": "same group keys; metrics by their own rule", "float": "relative difference <= 1e-9",
       "percentile": "each engine within 10% of the exact reference (CH quantileExact), groups with n >= 1,000",
       "distinct": "each engine within 2% of the exact reference (CH uniqExact)",
       "topn_by_approx_metric": "item sets equal except items within the metric tolerance of the cut-off",
       "topn_ties": "rows above the cut-off value equal; rows at the cut-off value from the same tied group",
       "sorted_prefix": "sort-key sequence equal; tied rows in any order; every row satisfies the predicate",
       "any_n": "min(n, matches) rows, each satisfying the predicate (checked by row_id)",
       "float_abs": "absolute difference within the stated tolerance"}


def tolerance(eq):
    rules = [eq.get("rule", "")] + [v for v in (eq.get("metrics") or {}).values()]
    seen = []
    for x in rules:
        if x and x not in seen:
            seen.append(x)
    return "; ".join("%s: %s" % (x, TOL.get(x, "")) for x in seen)
BASE = {"point": (15, 60), "very": (15, 60), "low": (40, 250), "low-medium": (60, 300), "medium": (120, 700),
        "high": (300, 3000), "full": (600, 5000), "root": (200, 1500), "term": (60, 400), "ERROR+": (150, 800),
        "server": (300, 2500), "all": (600, 5000), "0.01%-0.1%": (60, 400), "0.01%-1%": (60, 400), "0.1%-5%": (300, 2500)}

CSS = """
:root{--bg:#fff;--panel:#fff;--fg:#0f141a;--muted:#5f6b7a;--grid:#e9ebed;--border:#d1d5db;--os:#0072B2;--ch:#D55E00;
--band:rgba(95,107,122,.16);--warn-bg:#fffce6;--warn-bd:#c9a400;--code:#f4f4f4;--bad:#b0001e}
@media (prefers-color-scheme: dark){:root{--bg:#0f1b2a;--panel:#192534;--fg:#e9ebed;--muted:#9ba7b6;--grid:#2b3a4d;
--border:#414d5c;--os:#56B4E9;--ch:#E69F00;--band:rgba(198,198,205,.16);--warn-bg:#2a2600;--code:#232f3e;--bad:#ff7a7a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,"Segoe UI",
Roboto,Arial,sans-serif}
body::after{content:"MOCKUP - SYNTHETIC DATA";position:fixed;top:45%;left:50%;transform:translate(-50%,-50%) rotate(-28deg);
font-size:72px;font-weight:800;color:var(--bad);opacity:.09;pointer-events:none;z-index:50;white-space:nowrap}
header.top{padding:20px 32px 12px;border-bottom:1px solid var(--border)}header.top h1{font-size:24px;margin:0 0 4px}
.sub,.note{color:var(--muted)}.banner{margin:12px 32px 0;padding:10px 14px;border:2px solid var(--warn-bd);
background:var(--warn-bg);font-weight:600}
.layout{display:flex;align-items:flex-start}nav.toc{position:sticky;top:0;flex:0 0 220px;max-height:100vh;overflow:auto;
padding:16px 12px 16px 32px;font-size:13px}nav.toc a{display:block;color:var(--fg);text-decoration:none;padding:2px 0}
main{flex:1;min-width:0;padding:8px 32px 64px 16px;max-width:1100px}
h2{font-size:20px;margin:32px 0 8px;padding-top:8px;border-top:1px solid var(--border)}h3{font-size:16px;margin:20px 0 6px}
.kpis{display:flex;flex-wrap:wrap;gap:12px}.kpi{flex:1 1 200px;border:1px solid var(--border);border-radius:8px;
padding:10px 12px;background:var(--panel)}.kpi .v{font-size:20px;font-weight:700}.kpi .l{color:var(--muted);font-size:12px}
table{border-collapse:collapse;font-size:12.5px;margin:6px 0;width:100%}th,td{border-bottom:1px solid var(--grid);
padding:4px 8px;text-align:left;vertical-align:top}th{color:var(--muted);border-bottom:2px solid var(--border)}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
code,pre{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;background:var(--code);border-radius:4px}
pre{padding:8px;white-space:pre-wrap;word-break:break-word}
svg{max-width:100%;height:auto}svg text{font-size:11px;fill:var(--muted)}svg .ql{fill:var(--fg);font-size:11.5px}
svg .grid{stroke:var(--grid)}svg .one{stroke:var(--fg);opacity:.6}svg .slo{stroke:var(--bad);stroke-dasharray:6 4}
svg .band{fill:var(--band)}.f-os{fill:var(--os)}.f-ch{fill:var(--ch)}.s-os{stroke:var(--os)}.s-ch{stroke:var(--ch)}
svg a:hover text{fill:var(--os);text-decoration:underline}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px}.sw.os{background:var(--os)}
.sw.ch{background:var(--ch)}.pill{border:1px solid var(--border);border-radius:10px;padding:0 7px;font-size:12px}
.qpanels>.qp{display:none}.qpanels>.qp:target{display:block;position:fixed;top:0;right:0;bottom:0;width:min(760px,94vw);
overflow:auto;z-index:10;background:var(--panel);border-left:2px solid var(--border);padding:14px 20px 40px}
.qp .close{float:right}.qp dl{display:grid;grid-template-columns:140px 1fr;gap:3px 12px}.qp dt{color:var(--muted)}
.qp dd{margin:0}.qp .synth{color:var(--bad);font-weight:600}
"""


def load_catalog():
    qs = []
    for f in ("sre-logs.yaml", "apm-spans.yaml", "analyst.yaml", "logs-q.yaml"):
        d = yaml.safe_load(open(os.path.join(ROOT, "queries", "catalog", f)))
        for q in d["queries"]:
            for k, v in (d.get("macros") or {}).items():  # suite Q: expand shared ClickHouse fragments for display
                q["clickhouse_sql"] = q["clickhouse_sql"].replace("${%s}" % k, v)
            q["persona"] = d["persona"] + (" (suite Q, %s)" % q["group"] if d.get("suite") == "Q" else "")
            qs.append(q)
    mixes = yaml.safe_load(open(os.path.join(ROOT, "queries", "catalog", "mixes.yaml")))["mixes"]
    return qs, mixes


def base_range(sel):
    key = str(sel).split()[0].strip('"(')
    return BASE.get(key, (100, 800))


def synth(qs, rnd):
    """Synthetic per-query samples: data[qid][sys] = list of rounds, each a list of ITERS latencies (ms)."""
    data = {}
    for q in qs:
        lo, hi = base_range(q.get("selectivity", ""))
        ch = math.exp(rnd.uniform(math.log(lo), math.log(hi)))
        os_ = ch * math.exp(rnd.gauss(0.0, 0.7))
        d = {}
        for s, m in (("os", os_), ("ch", ch)):
            rounds = []
            for _ in range(ROUNDS):
                rm = m * math.exp(rnd.gauss(0, 0.015))
                rounds.append([rm * math.exp(rnd.gauss(0, 0.06)) for _ in range(ITERS)])
            d[s] = {"rounds": rounds, "first": [m * rnd.uniform(1.5, 4.0) for _ in range(ROUNDS)]}
        data[q["id"]] = d
    return data


def pct(v, p):
    v = sorted(v)
    k = (len(v) - 1) * p
    f = int(k)
    return v[f] + (v[min(f + 1, len(v) - 1)] - v[f]) * (k - f)


def resample(rounds, rnd):
    pooled = []
    for _ in range(len(rounds)):
        r = rounds[rnd.randrange(len(rounds))]
        pooled.extend(r[rnd.randrange(len(r))] for _ in range(len(r)))
    return statistics.median(pooled)


def stats(qs, data, rnd):
    st = {}
    boots = {q["id"]: [] for q in qs}
    for _ in range(BOOT):
        for q in qs:
            d = data[q["id"]]
            boots[q["id"]].append(resample(d["os"]["rounds"], rnd) / resample(d["ch"]["rounds"], rnd))
    geo = [math.exp(statistics.mean(math.log(boots[q["id"]][b]) for q in qs)) for b in range(BOOT)]
    for q in qs:
        d = data[q["id"]]
        e = {}
        for s in SYS:
            allv = [x for r in d[s]["rounds"] for x in r]
            meds = [statistics.median(r) for r in d[s]["rounds"]]
            e[s] = {"med": statistics.median(allv), "p90": pct(allv, .9), "p99": pct(allv, .99),
                    "first": statistics.median(d[s]["first"]), "spread": max(meds) / min(meds) - 1, "meds": meds}
        ratio = e["os"]["med"] / e["ch"]["med"]
        lo, hi = pct(boots[q["id"]], .025), pct(boots[q["id"]], .975)
        thr = max(0.05, 2 * max(e["os"]["spread"], e["ch"]["spread"]))
        if (lo > 1 or hi < 1) and abs(ratio - 1) > thr:
            verdict = "lower latency: " + (NAME["os"] if ratio < 1 else NAME["ch"])
        else:
            verdict = "no measurable difference"
        e.update(ratio=ratio, lo=lo, hi=hi, verdict=verdict, thr=thr)
        st[q["id"]] = e
    g = math.exp(statistics.mean(math.log(st[q["id"]]["ratio"]) for q in qs))
    return st, (g, pct(geo, .025), pct(geo, .975))


def sweeps(mixes, rnd):
    out = {}
    for m in mixes:
        out[m] = {}
        for s in SYS:
            cap = rnd.uniform(40, 400)
            l0 = rnd.uniform(60, 300) * (SLO[m] / 1000.0)
            est = cap * rnd.uniform(0.8, 1.2)
            pts = []
            for p in (10, 25, 40, 55, 70, 85, 100, 120, 150):
                off = est * p / 100.0
                u = min(off / cap, 0.995)
                p99 = l0 * (1 + 0.2 * u) / max(0.03, 1 - u ** 3)
                pts.append((off, min(off, cap * 1.01), p99))
            ok = [a for (_, a, p) in pts if p <= SLO[m]]
            out[m][s] = {"pts": pts, "max": max(ok) if ok else 0.0}
    return out


# ---------- SVG helpers ----------
def logx(v, lo, hi, x0, w):
    return x0 + w * (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))


def bar_chart(qs, st):
    rowh, x0, w = 26, 70, 760
    h = rowh * len(qs) + 40
    vals = [st[q["id"]][s]["med"] for q in qs for s in SYS]
    lo, hi = 10 ** math.floor(math.log10(min(vals))), 10 ** math.ceil(math.log10(max(vals)))
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="hot median per query">' % (x0 + w + 80, h)]
    t = lo
    while t <= hi:
        x = logx(t, lo, hi, x0, w)
        o.append('<line class="grid" x1="%.1f" y1="10" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">%g ms</text>'
                 % (x, x, h - 25, x, h - 10, t))
        t *= 10
    for i, q in enumerate(qs):
        y = 14 + i * rowh
        o.append('<a href="#q-%s"><text class="ql" x="4" y="%d">%s</text></a>' % (q["id"], y + 12, q["id"]))
        for j, s in enumerate(SYS):
            v = st[q["id"]][s]["med"]
            o.append('<rect class="f-%s" x="%d" y="%d" width="%.1f" height="9"><title>%s %s: %.1f ms (synthetic)</title></rect>'
                     % (s, x0, y + j * 10, logx(v, lo, hi, x0, w) - x0, q["id"], NAME[s], v))
    o.append("</svg>")
    return "".join(o)


def ratio_chart(qs, st):
    rowh, x0, w = 22, 70, 760
    h = rowh * len(qs) + 40
    lo, hi = 0.1, 10.0
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="OS-OPT / CH ratio per query">' % (x0 + w + 20, h)]
    for t in (0.1, 0.2, 0.5, 1, 2, 5, 10):
        x = logx(t, lo, hi, x0, w)
        o.append('<line class="%s" x1="%.1f" y1="8" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">%gx</text>'
                 % ("one" if t == 1 else "grid", x, x, h - 25, x, h - 10, t))
    for i, q in enumerate(qs):
        e = st[q["id"]]
        y = 12 + i * rowh
        cl = lambda v: min(max(v, lo), hi)
        bx0, bx1 = logx(1 / (1 + e["thr"]), lo, hi, x0, w), logx(1 + e["thr"], lo, hi, x0, w)
        o.append('<rect class="band" x="%.1f" y="%d" width="%.1f" height="14"/>' % (bx0, y, bx1 - bx0))
        o.append('<a href="#q-%s"><text class="ql" x="4" y="%d">%s</text></a>' % (q["id"], y + 11, q["id"]))
        o.append('<line class="one" x1="%.1f" y1="%d" x2="%.1f" y2="%d"/>' % (logx(cl(e["lo"]), lo, hi, x0, w), y + 7,
                                                                           logx(cl(e["hi"]), lo, hi, x0, w), y + 7))
        s = "os" if e["ratio"] < 1 else "ch"
        o.append('<circle class="f-%s" cx="%.1f" cy="%d" r="4"><title>%s ratio %.2f [%.2f, %.2f] (synthetic)</title></circle>'
                 % (s, logx(cl(e["ratio"]), lo, hi, x0, w), y + 7, q["id"], e["ratio"], e["lo"], e["hi"]))
    o.append("</svg>")
    return "".join(o)


def sweep_chart(m, sw):
    W, H, x0, y0, w, h = 330, 230, 45, 15, 270, 170
    xlo = min(p[1] for s in SYS for p in sw[s]["pts"]) * 0.8
    xhi = max(p[1] for s in SYS for p in sw[s]["pts"]) * 1.25
    ys = SLO[m] * 3
    X = lambda v: logx(v, xlo, xhi, x0, w)
    Y = lambda v: y0 + h - h * min(v, ys) / ys
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s sweep">' % (W, H, m)]
    for f in (0, .5, 1):
        o.append('<line class="grid" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f" text-anchor="end">%d</text>'
                 % (x0, Y(ys * f), x0 + w, Y(ys * f), x0 - 3, Y(ys * f) + 4, ys * f))
    o.append('<line class="slo" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f">SLO p99 %d ms</text>'
             % (x0, Y(SLO[m]), x0 + w, Y(SLO[m]), x0 + 4, Y(SLO[m]) - 4, SLO[m]))
    for s in SYS:
        pts = " ".join("%.1f,%.1f" % (X(a), Y(p)) for (_, a, p) in sw[s]["pts"])
        o.append('<polyline class="s-%s" fill="none" stroke-width="2" points="%s"/>' % (s, pts))
        for (_, a, p) in sw[s]["pts"]:
            o.append('<circle class="f-%s" cx="%.1f" cy="%.1f" r="2.5"/>' % (s, X(a), Y(p)))
    t = 10 ** math.floor(math.log10(xlo))
    while t <= xhi:
        if t >= xlo:
            o.append('<line class="grid" x1="%.1f" y1="%d" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">%g</text>'
                     % (X(t), y0, X(t), y0 + h, X(t), y0 + h + 12, t))
        t *= 10
    o.append('<text x="%d" y="%d" text-anchor="middle">achieved rate (req/s, log)</text></svg>' % (x0 + w / 2, H - 2))
    return "".join(o)


def hbars(rows, unit):
    W, x0, w = 980, 150, 640
    mx = max(v for _, _, v in rows)
    o = ['<svg viewBox="0 0 %d %d" style="max-width:%dpx">' % (W, 26 * len(rows) + 10, W)]
    for i, (label, s, v) in enumerate(rows):
        y = 6 + i * 26
        o.append('<text class="ql" x="4" y="%d">%s</text><rect class="f-%s" x="%d" y="%d" width="%.1f" height="16"/>'
                 '<text x="%.1f" y="%d">%s %s</text>' % (y + 12, escape(label), s, x0, y, w * v / mx,
                                                         x0 + w * v / mx + 6, y + 12, fmt(v), unit))
    o.append("</svg>")
    return "".join(o)


def fmt(v):
    return "{:,.0f}".format(v) if abs(v) >= 100 else ("%.3g" % v)


def strip(vals, s):
    W, H = 300, 30
    mx = max(vals)
    o = ['<svg viewBox="0 0 %d %d">' % (W, H)]
    for i, v in enumerate(vals):
        o.append('<rect class="f-%s" x="%.1f" y="%.1f" width="4" height="%.1f"/>' % (s, i * 5, H - H * v / mx, H * v / mx))
    return "".join(o) + "</svg>"


def table(head, rows):
    o = ["<table><tr>" + "".join("<th>%s</th>" % h for h in head) + "</tr>"]
    for r in rows:
        o.append("<tr>" + "".join('<td class="n">%s</td>' % c if isinstance(c, (int, float)) or
                                  (isinstance(c, str) and NUM.fullmatch(c)) else "<td>%s</td>" % c for c in r) + "</tr>")
    return "".join(o) + "</table>"


def panel(q, e, d, mixes_of):
    rows = []
    for s in SYS:
        for r in range(ROUNDS):
            v = d[s]["rounds"][r]
            rows.append([NAME[s], "round %d" % (r + 1), "%.1f" % statistics.median(v), "%.1f" % pct(v, .9),
                         "%.1f" % pct(v, .99), "%.1f" % d[s]["first"][r]])
    texts = "<h4>PPL (OS-OPT)</h4><pre>%s</pre>" % escape(q["ppl"].strip())
    if q.get("opensearch_sql"):
        texts += "<h4>OpenSearch SQL (reported, not scored)</h4><pre>%s</pre>" % escape(q["opensearch_sql"].strip())
    texts += "<h4>ClickHouse SQL (CH)</h4><pre>%s</pre>" % escape(q["clickhouse_sql"].strip())
    eq = q.get("equivalence", {})
    return ('<section class="qp" id="q-%s"><a class="close" href="#queries">close &#x2715;</a><h3>%s: %s</h3>'
            '<p class="synth">MOCKUP: every number in this panel is synthetic.</p>'
            '<dl><dt>Persona</dt><dd>%s</dd><dt>Intent</dt><dd>%s</dd><dt>Window</dt><dd>%s, ending at a rotated offset '
            'before 2026-01-08T00:00:00Z</dd><dt>Selectivity</dt><dd>%s</dd><dt>Equivalence</dt><dd><code>%s</code> %s</dd>'
            '<dt>Answer gate</dt><dd>%s</dd><dt>Mixes</dt><dd>%s</dd><dt>Ratio OS-OPT/CH</dt><dd>%.2f, 95%% CI [%.2f, %.2f]</dd><dt>Reading</dt><dd>%s '
            '(tie threshold %.0f%%)</dd></dl><h4>Hot iterations, round 1 (ms)</h4>'
            '<p><span class="sw os"></span>OS-OPT %s</p><p><span class="sw ch"></span>CH %s</p>'
            '<h4>Per round (ms)</h4>%s%s</section>'
            % (q["id"], q["id"], escape(q["title"]), q["persona"], escape(q.get("intent", "")), q.get("window", ""),
               escape(str(q.get("selectivity", ""))), escape(eq.get("rule", "")), escape(eq.get("note", "")),
               escape(tolerance(eq)), ", ".join(mixes_of.get(q["id"], [])) or "serial only", e["ratio"], e["lo"], e["hi"], e["verdict"],
               100 * e["thr"], strip(d["os"]["rounds"][0], "os"), strip(d["ch"]["rounds"][0], "ch"),
               table(["system", "round", "hot median", "p90", "p99", "first-run"], rows), texts))


# ---------- throughput post-plan (D-71): synthetic model ----------
TPUT_TESTS = {
    "TC-CON-05": ("Read sweep under ingest (M-MIX)",
                  "Maximum M-MIX read rate at p99 <= 2 s while a steady, rate-limited ingest writes scratch targets at "
                  "25%, 50% and 75% of the lower of the two systems' TC-ING-01 rates of the round (the same absolute "
                  "rows/s on both). Reads use the TC-CON-03 step rules (>= 7 steps from 10% to 150% of the round's "
                  "TC-CON-03 knee, 60 s warm-up + 180 s per step, knee repeated 3x). A step counts only if achieved "
                  "ingest is within 5% of its target, no write fails and query errors stay under 0.1%. TC-CON-03 is "
                  "the 0% point of the frontier."),
    "TC-HOLD-01": ("Hold at the knee",
                   "The knee rate of TC-CON-01..04 (and of TC-CON-05 at the 50% level) held for 20 min, read in four "
                   "5-min windows. Sustained if every window meets the p99 target with errors under 0.1%; otherwise "
                   "the rate steps down 10% and is held again, at most twice."),
    "TC-PEAK-01": ("SLO-free peak",
                   "The TC-CON-01..04 sweeps continued above 150% of the capacity estimate in +25% steps, same warm-up "
                   "and step length, until the achieved rate is under 90% of the offered rate for 2 steps in a row, "
                   "errors pass 1%, p99 passes 10x the target, or 4 extra steps have run. Informational."),
}
LEVELS = (0, 25, 50, 75)


def tput_model(mixes, sw, ingest, rnd):
    low = min(statistics.mean(ingest[s]) for s in SYS)
    front = {}
    for s in SYS:
        k0 = sw["M-MIX"][s]["max"]
        drop = rnd.uniform(0.25, 0.7)
        front[s] = [(lv, low * lv / 100.0, k0 * max(0.05, 1 - drop * (lv / 75.0) ** 1.3)) for lv in LEVELS]
    hold, peak = {}, {}
    for m in mixes:
        hold[m], peak[m] = {}, {}
        for s in SYS:
            k = sw[m][s]["max"]
            share = rnd.choice((1.0, 1.0, 0.9, 0.81, None))
            wins = [SLO[m] * rnd.uniform(0.55, 0.95) for _ in range(4)]
            hold[m][s] = {"knee": k, "share": share, "rate": k * share if share else None, "windows": wins}
            peak[m][s] = {"rate": k * rnd.uniform(1.1, 1.8), "p99": SLO[m] * rnd.uniform(1.5, 9.5),
                          "err": rnd.uniform(0, 0.9)}
    return {"low": low, "front": front, "hold": hold, "peak": peak}


def frontier_chart(tp):
    W, H, x0, y0, w, h = 520, 250, 60, 15, 430, 190
    xm = tp["low"] * 0.8
    ym = max(r for s in SYS for (_, _, r) in tp["front"][s]) * 1.15
    X = lambda v: x0 + w * v / xm
    Y = lambda v: y0 + h - h * v / ym
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="read rate at SLO vs write rate">' % (W, H)]
    for f in (0, .25, .5, .75, 1):
        o.append('<line class="grid" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f" text-anchor="end">%s</text>'
                 % (x0, Y(ym * f), x0 + w, Y(ym * f), x0 - 4, Y(ym * f) + 4, fmt(ym * f)))
    for lv in LEVELS:
        x = X(tp["low"] * lv / 100.0)
        o.append('<line class="grid" x1="%.1f" y1="%d" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">'
                 '%d%%</text>' % (x, y0, x, y0 + h, x, y0 + h + 13, lv))
    for s in SYS:
        pts = " ".join("%.1f,%.1f" % (X(wr), Y(r)) for (_, wr, r) in tp["front"][s])
        o.append('<polyline class="s-%s" fill="none" stroke-width="2" points="%s"/>' % (s, pts))
        for (lv, wr, r) in tp["front"][s]:
            o.append('<circle class="f-%s" cx="%.1f" cy="%.1f" r="3.5"><title>%s at %d%% writes (%s rows/s): %s req/s '
                     'at p99 &lt;= 2 s (synthetic)</title></circle>' % (s, X(wr), Y(r), NAME[s], lv, fmt(wr), fmt(r)))
    o.append('<text x="%d" y="%d" text-anchor="middle">write level, %% of the lower TC-ING-01 rate (same rows/s on '
             'both)</text><text x="12" y="%d" transform="rotate(-90 12 %d)" text-anchor="middle">M-MIX req/s at p99 '
             '&lt;= 2 s</text></svg>' % (x0 + w / 2, H - 2, y0 + h / 2, y0 + h / 2))
    return "".join(o)


def tput_bars(m, tp):
    W, x0, w = 520, 120, 300
    rows = []
    for s in SYS:
        hd = tp["hold"][m][s]
        rows += [("%s knee" % NAME[s], s, hd["knee"], 1.0), ("%s sustained" % NAME[s], s, hd["rate"] or 0, .65),
                 ("%s peak" % NAME[s], s, tp["peak"][m][s]["rate"], .35)]
    mx = max(v for _, _, v, _ in rows)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s knee, sustained, peak">' % (W, 22 * len(rows) + 6, m)]
    for i, (label, s, v, op) in enumerate(rows):
        y = 4 + i * 22
        bw = w * v / mx if v else 0
        o.append('<text class="ql" x="4" y="%d">%s</text><rect class="f-%s" style="opacity:%.2f" x="%d" y="%d" '
                 'width="%.1f" height="14"/><text x="%.1f" y="%d">%s</text>'
                 % (y + 11, escape(label), s, op, x0, y, bw, x0 + bw + 5, y + 11,
                    (fmt(v) + " req/s") if v else "not sustained at &gt;= 81%"))
    return "".join(o) + "</svg>"


def tput_panel(tid, tp, mixes):
    title, what = TPUT_TESTS[tid]
    if tid == "TC-CON-05":
        rows = [[NAME[s], "%d%%" % lv, fmt(wr), fmt(r)] for s in SYS for (lv, wr, r) in tp["front"][s]]
        data = table(["system", "write level", "write rows/s", "M-MIX req/s at SLO"], rows)
    elif tid == "TC-HOLD-01":
        rows = []
        for m in mixes:
            for s in SYS:
                hd = tp["hold"][m][s]
                rows.append([m, NAME[s], fmt(hd["knee"]), fmt(hd["rate"]) if hd["rate"] else "not sustained at >= 81%",
                             ("%d%%" % round(100 * hd["share"])) if hd["share"] else "-",
                             " / ".join("%.0f" % v for v in hd["windows"])])
        data = table(["mix", "system", "knee req/s", "sustained req/s", "share of knee", "p99 per 5-min window ms"], rows)
    else:
        rows = [[m, NAME[s], fmt(tp["peak"][m][s]["rate"]), "%.0f" % tp["peak"][m][s]["p99"],
                 "%.2f%%" % tp["peak"][m][s]["err"]] for m in mixes for s in SYS]
        data = table(["mix", "system", "peak achieved req/s", "p99 ms", "errors"], rows)
    return ('<section class="qp" id="t-%s"><a class="close" href="#throughput">close &#x2715;</a><h3>%s: %s</h3>'
            '<p class="synth">MOCKUP: every number in this panel is synthetic.</p><dl><dt>What it measures</dt>'
            '<dd>%s</dd><dt>When</dt><dd>after the round\'s own plan, on the same stack and load (second conductor run, '
            'no reload), in every scored round; the same order on both systems (D-71)</dd><dt>How measured</dt><dd>'
            'client round trip from the scheduled send time (open-loop); seeded arrivals and rotated literals identical '
            'on both systems; G-06 client checks on every step</dd></dl><h4>Results (synthetic)</h4>%s</section>'
            % (tid, tid, escape(title), escape(what), data))


def build(seed):
    rnd = random.Random(seed)
    qs, mixes = load_catalog()
    data = synth(qs, rnd)
    st, (g, glo, ghi) = stats(qs, data, rnd)
    sw = sweeps(list(mixes), rnd)
    mixes_of = {}
    for m, v in mixes.items():
        for qid in v["weights"]:
            mixes_of.setdefault(qid, []).append(m)
    ingest = {}
    for s in SYS:
        b = rnd.uniform(1e5, 1.5e6)
        ingest[s] = [b * math.exp(rnd.gauss(0, 0.04)) for _ in range(ROUNDS)]
    bpr = {s: rnd.uniform(20, 120) for s in SYS}
    fresh = {}
    for s in SYS:
        f50 = rnd.uniform(10.5, 15) if s == "os" else rnd.uniform(0.2, 3)  # OS default refresh 10 s
        fresh[s] = (f50, f50 * rnd.uniform(1.2, 2.5))
    cnt = {v: sum(1 for q in qs if st[q["id"]]["verdict"].endswith(v)) for v in (NAME["os"], NAME["ch"], "difference")}

    sec = []
    sec.append(('summary', 'Summary', '<div class="kpis">'
                + "".join('<div class="kpi"><div class="v">%s</div><div class="l">%s</div></div>' % kv for kv in [
                    ("%.2fx [%.2f, %.2f]" % (g, glo, ghi), "geomean hot latency ratio OS-OPT/CH, 36 queries (synthetic)"),
                    ("%d / %d / %d" % (cnt[NAME["os"]], cnt[NAME["ch"]], cnt["difference"]),
                     "queries with lower latency on OS-OPT / on CH / no measurable difference"),
                    ("%s / %s req/s" % (fmt(sw["M-SRE"]["os"]["max"]), fmt(sw["M-SRE"]["ch"]["max"])),
                     "M-SRE max rate at p99 <= 1 s, OS-OPT / CH"),
                    ("$%.2f / $%.2f" % (PRICE["os"], PRICE["ch"]), "SUT $/h, us-west-2 on-demand (estimate)")])
                + '</div><p class="note">Conditions: 3 data nodes each (or2.4xlarge.search vs r8g.4xlarge), tier M '
                  '(1B logs + 1B spans, 7 days), T0 documented baseline, 3 rounds with fresh loads. Results are specific '
                  'to this benchmark and are not generalisations about either product. <b>All numbers on this page are '
                  'synthetic.</b></p>'))
    trs = [[('<a href="#q-%s">%s</a>' % (q["id"], q["id"])), escape(q["title"]), "%.1f" % st[q["id"]]["os"]["med"],
            "%.1f" % st[q["id"]]["ch"]["med"], "%.2f [%.2f, %.2f]" % (st[q["id"]]["ratio"], st[q["id"]]["lo"],
                                                                     st[q["id"]]["hi"]), st[q["id"]]["verdict"]] for q in qs]
    sec.append(("queries", "Serial latency per query (TC-SER-01, hot)",
                '<p class="note">Click a query id for its texts, intent, rule and per-round numbers. '
                '<span class="sw os"></span>OS-OPT <span class="sw ch"></span>CH, hot median, log scale.</p>'
                + bar_chart(qs, st) + "<h3>Ratio OS-OPT / CH with 95% CI</h3><p class=\"note\">Below 1: OS-OPT lower "
                  "latency. Grey band: tie threshold max(5%, 2 x round spread).</p>" + ratio_chart(qs, st)
                + "<h3>Table</h3>" + table(["id", "query", "OS-OPT ms", "CH ms", "ratio [CI]", "reading"], trs)))
    fr = [[q["id"], "%.1f" % st[q["id"]]["os"]["first"], "%.1f" % st[q["id"]]["ch"]["first"]] for q in qs[:12]]
    sec.append(("first", "First-run latency (TC-SER-02)", '<p class="note">First execution of each query with a literal '
                'set never used on that load, after each fresh load; no cache-clear command on either side. One value per '
                'round, median of 3 shown (first 12 queries). Cold latency (TC-SER-03) is not measured: on the tested service '
                'software a rolling reboot of the OpenSearch data nodes stopped after the first node (D-43).'
                '</p>' + table(["id", "OS-OPT ms", "CH ms"], fr)))
    sweep_html = '<div class="kpis">'
    for m in mixes:
        sweep_html += ('<div class="kpi"><b>%s</b> (SLO p99 %d ms)<br/>%s<div class="l">max rate at SLO: OS-OPT %s, '
                       'CH %s req/s</div></div>' % (m, SLO[m], sweep_chart(m, sw[m]), fmt(sw[m]["os"]["max"]),
                                                     fmt(sw[m]["ch"]["max"])))
    sec.append(("sweeps", "Rate sweeps (TC-CON-01..03)", sweep_html + "</div>"))
    tp = tput_model(list(mixes), sw, ingest, random.Random(seed + 71))
    links = " ".join('<a href="#t-%s">%s</a>' % (k, k) for k in TPUT_TESTS)
    tput_html = ('<p class="note">Run after each round\'s other tests, on the same load (D-71). Click a test name for '
                 'what it measures and its numbers: %s. <span class="sw os"></span>OS-OPT <span class="sw ch"></span>CH.'
                 '</p><h3>Read rate at the SLO while writes run (<a href="#t-TC-CON-05">TC-CON-05</a>)</h3>%s'
                 '<p class="note">Write levels 25%%, 50%%, 75%% of the lower of the two TC-ING-01 rates (%s rows/s, '
                 'synthetic); 0%% is TC-CON-03. Only steps with ingest within 5%% of its target count.</p>'
                 '<h3>Short-step knee, max sustained rate and SLO-free peak per mix (<a href="#t-TC-HOLD-01">TC-HOLD-01'
                 '</a>, <a href="#t-TC-PEAK-01">TC-PEAK-01</a>)</h3><div class="kpis">'
                 % (links, frontier_chart(tp), fmt(tp["low"])))
    for m in mixes:
        tput_html += '<div class="kpi"><b>%s</b> (SLO p99 %d ms)<br/>%s</div>' % (m, SLO[m], tput_bars(m, tp))
    sec.append(("throughput", "Throughput: under ingest, sustained, peak (TC-CON-05, TC-HOLD-01, TC-PEAK-01)",
                tput_html + '</div><p class="note">Sustained: the highest rate held for 20 min with every 5-min window '
                            'inside the target (knee, then 90%, then 81%). Peak: the highest achieved rate without a '
                            'latency target; informational, not used for price-performance. All numbers are synthetic.'
                            '</p>'))
    sec.append(("ingest", "Ingest (TC-ING-01) and storage (TC-STO-01)",
                hbars([("%s round %d" % (NAME[s], r + 1), s, ingest[s][r]) for s in SYS for r in range(ROUNDS)], "rows/s")
                + "<h3>Bytes per row on disk (logs + spans)</h3>"
                + hbars([(NAME[s], s, bpr[s]) for s in SYS], "B/row")
                + '<p class="note">OS-OPT: store size from <code>_cat/indices</code> plus managed storage; CH: '
                  '<code>system.parts</code> compressed bytes. Durable copy model differs (S3-backed vs one EBS copy).</p>'))
    sec.append(("fresh", "Freshness and queries under ingest (TC-FRS-01, TC-MIX-01)",
                table(["system", "freshness lag p50 s", "p99 s", "M-SRE p99 under ingest ms"],
                      [[NAME[s], "%.1f" % fresh[s][0], "%.1f" % fresh[s][1], "%.0f" % rnd.uniform(150, 900)] for s in SYS])
                + '<p class="note">OS-OPT runs at the service default refresh interval (10 s); the documented minimum on OR '
                  'instances is 10 s. Reported as is.</p>'))
    cost_rows = []
    for s in SYS:
        cost_rows.append([NAME[s], "$%.2f" % PRICE["os" if s == "os" else "ch"],
                          fmt(sw["M-SRE"][s]["max"] * 3600 / PRICE[s]), fmt(sw["M-MIX"][s]["max"] * 3600 / PRICE[s]),
                          "$%.2f" % (PRICE[s] * 2e9 / statistics.mean(ingest[s]) / 3600 / 2)])
    sec.append(("cost", "Cost and price-performance", table(
        ["system", "SUT $/h", "M-SRE queries per $ at SLO", "M-MIX queries per $ at SLO", "ingest $ per 1B rows"], cost_rows)
        + '<p class="note">Same hardware, different price model: managed-service hourly price (data nodes, dedicated masters, '
          'gp3, managed storage) vs EC2 + gp3. Prices are us-west-2 on-demand estimates from the test plan; clients excluded. '
          'Rates are synthetic.</p>'))
    rules_used = []
    for q in qs:
        for x in [q["equivalence"]["rule"]] + list((q["equivalence"].get("metrics") or {}).values()):
            if x not in rules_used:
                rules_used.append(x)
    sec.append(("answers", "Answer gate (TC-VAL-01, G-02)", '<p class="note">Every query is checked on 3 literal sets per '
                'load before timing. Percentiles and distinct counts use each engine\'s default function (CH quantile/uniq, '
                'OS-OPT percentile/distinct_count) and are compared with an exact reference computed once per load (CH '
                'quantileExact/uniqExact); exact variants are not timed. OS-OPT results are capped at 10,000 rows without a '
                'flag, so every query returns fewer than 1,000 rows and a 10,000-row answer counts as truncated (G-13).</p>'
                + table(["rule", "tolerance", "queries"], [[r_, TOL.get(r_, ""), str(sum(
                    1 for q in qs if r_ == q["equivalence"]["rule"] or r_ in (q["equivalence"].get("metrics") or {}).values()))]
                    for r_ in rules_used])
                + table(["outcome (example)", "OS-OPT", "CH"], [["queries within tolerance", "36 of 36", "36 of 36"],
                         ["worst percentile error vs exact (n >= 1,000)", "3.1% (synthetic)", "0.4% (synthetic)"],
                         ["worst distinct error vs exact", "0.9% (synthetic)", "0.3% (synthetic)"]])))
    gates = [["G-01 versions", "pass", "pass"], ["G-02 answers", "34 of 36 scored (example)", "34 of 36 scored (example)"],
             ["G-03 row identity", "pass", "pass"], ["G-06 client saturation", "pass", "pass"],
             ["G-07 errors", "pass; 0 x 429", "pass"], ["G-11 GA-only settings", "n/a", "pass"],
             ["G-13 result size", "pass (max 960 rows, example)", "pass"],
             ["G-15 AWS template re-test", "result stated in the report (example)", "n/a"],
             ["re-runs", "1 unit re-run after G-04 (example)", "none"]]
    sec.append(("validity", "Validity gates", table(["gate", "OS-OPT", "CH"], gates)))
    env = [["Version", "OpenSearch_3.7, OPTIMIZED / OBSERVABILITY, service software (recorded)",
            "v26.10.2.103-stable, commit c6428eb"],
           ["Data nodes", "3 x or2.4xlarge.search + 3 x m7g.large.search masters", "3 x r8g.4xlarge"],
           ["Storage per node", "gp3 1,000 GB, 6,000 IOPS, 500 MiB/s", "gp3 1,000 GB, 6,000 IOPS, 500 MiB/s"],
           ["Layout", "3 primaries, 0 replicas, AWS OTel template settings with underscore field names",
            "3 shards, Distributed, OTel exporter layout"],
           ["Clients", "c7g.8xlarge, swapped each round", "c7g.8xlarge"], ["Region / AZ", "us-west-2, one AZ", "same AZ"]]
    sec.append(("env", "Environment", table(["", "OS-OPT", "CH"], env)))
    alist = [['<a href="#q-%s">%s</a>' % (q["id"], q["id"]), q["persona"], escape(q["title"]), q.get("window", ""),
              escape(q["equivalence"]["rule"])] for q in qs]
    sec.append(("appendix", "Appendix A: query list", table(["id", "persona", "title", "window", "rule"], alist)))

    toc = "".join('<a href="#%s">%s</a>' % (a, escape(t)) for a, t, _ in sec)
    body = "".join('<h2 id="%s">%s</h2>%s' % (a, escape(t), h) for a, t, h in sec)
    panels = "".join(panel(q, st[q["id"]], data[q["id"]], mixes_of) for q in qs)
    panels += "".join(tput_panel(k, tp, list(mixes)) for k in TPUT_TESTS)
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>MOCKUP - observability benchmark report</title>'
            '<style>%s</style></head><body><header class="top" id="top"><h1>OpenSearch Optimized engine vs open-source '
            'ClickHouse: observability benchmark</h1><div class="sub">Mock final report, generated by '
            'tools/mockup/build_mock_report.py (seed %d)</div></header><div class="banner">MOCKUP - SYNTHETIC DATA. No '
            'number on this page is a measurement. Layout and content preview only.</div><div class="layout"><nav class="toc">'
            '%s</nav><main>%s<div class="qpanels">%s</div></main></div></body></html>' % (CSS, seed, toc, body, panels))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "mockups", "report", "index.html"))
    ap.add_argument("--seed", type=int, default=20261106)
    a = ap.parse_args()
    html = build(a.seed)
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(html)
    print("wrote %s (%d bytes)" % (a.out, len(html)))


if __name__ == "__main__":
    main()

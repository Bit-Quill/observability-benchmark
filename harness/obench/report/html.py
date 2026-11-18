# SPDX-License-Identifier: Apache-2.0
"""HTML building blocks of the final report and the live page: CSS (light/dark), tables and SVG charts. The look
is that of the mock report (tools/mockup/build_mock_report.py): self-contained HTML, CSS :target drill-in panels,
no JavaScript."""
from __future__ import annotations

import math
import re
from html import escape

NAME = {"os": "OS-OPT", "ch": "CH"}
SYS = ("os", "ch")
NUM = re.compile(r"[$]?[-\d.,]+( \[[\d., ]+\])?%?")

CSS = """
:root{--bg:#fff;--panel:#fff;--fg:#0f141a;--muted:#5f6b7a;--grid:#e9ebed;--border:#d1d5db;--os:#0072B2;--ch:#D55E00;
--band:rgba(95,107,122,.16);--warn-bg:#fffce6;--warn-bd:#c9a400;--code:#f4f4f4;--bad:#b0001e;--ok:#037f0c}
@media (prefers-color-scheme: dark){:root{--bg:#0f1b2a;--panel:#192534;--fg:#e9ebed;--muted:#9ba7b6;--grid:#2b3a4d;
--border:#414d5c;--os:#56B4E9;--ch:#E69F00;--band:rgba(198,198,205,.16);--warn-bg:#2a2600;--code:#232f3e;--bad:#ff7a7a;
--ok:#4fd36b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,"Segoe UI",
Roboto,Arial,sans-serif}
body.synthetic::after{content:"SYNTHETIC DATA";position:fixed;top:45%;left:50%;transform:translate(-50%,-50%) rotate(-28deg);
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
.pass{color:var(--ok)}.fail{color:var(--bad);font-weight:600}.warn{color:var(--warn-bd)}
.qpanels>.qp{display:none}.qpanels>.qp:target{display:block;position:fixed;top:0;right:0;bottom:0;width:min(760px,94vw);
overflow:auto;z-index:10;background:var(--panel);border-left:2px solid var(--border);padding:14px 20px 40px}
.qp .close{float:right}.qp dl{display:grid;grid-template-columns:150px 1fr;gap:3px 12px}.qp dt{color:var(--muted)}
.qp dd{margin:0}
.sbs th.ch{border-top:3px solid var(--ch)}.sbs th.os{border-top:3px solid var(--os)}
.sbs td.pair,.sbs th.pair{text-align:center;border-left:1px solid var(--grid);border-right:1px solid var(--grid)}
details{margin:6px 0}details>summary{cursor:pointer}
"""


def fmt(v, nd=1):
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "n/a"
    if isinstance(v, (int, float)):
        if abs(v) >= 100:
            return "{:,.0f}".format(v)
        return ("%." + str(nd) + "f") % v if isinstance(v, float) else str(v)
    return escape(str(v))


def status_span(s):
    cls = {"pass": "pass", "done": "pass", "ok": "pass", "match": "pass", "approx": "pass", "fail": "fail",
           "failed": "fail", "invalid": "fail", "mismatch": "fail", "error": "fail", "warn": "warn",
           "skipped": "warn"}.get(str(s), "")
    return '<span class="%s">%s</span>' % (cls, escape(str(s)))


def table(head, rows):
    o = ["<table><tr>" + "".join("<th>%s</th>" % h for h in head) + "</tr>"]
    for r in rows:
        cells = []
        for c in r:
            if isinstance(c, tuple):                    # (class, html)
                cells.append('<td class="%s">%s</td>' % c)
            elif isinstance(c, (int, float)) and not isinstance(c, bool):
                cells.append('<td class="n">%s</td>' % fmt(c))
            elif isinstance(c, str) and NUM.fullmatch(c):
                cells.append('<td class="n">%s</td>' % c)
            else:
                cells.append("<td>%s</td>" % ("" if c is None else c))
        o.append("<tr>" + "".join(cells) + "</tr>")
    return "".join(o) + "</table>"


def logx(v, lo, hi, x0, w):
    return x0 + w * (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))


def bar_chart(ids, med):
    """Hot median per query and system (log scale); med[qid][sys] in ms; ids link to drill-in panels."""
    ids = [q for q in ids if all((med.get(q) or {}).get(s) for s in SYS)]
    if not ids:
        return '<p class="note">No serial medians.</p>'
    rowh, x0, w = 26, 92, 740
    h = rowh * len(ids) + 40
    vals = [med[q][s] for q in ids for s in SYS]
    lo, hi = 10 ** math.floor(math.log10(min(vals))), 10 ** math.ceil(math.log10(max(vals)))
    if lo == hi:
        hi = lo * 10
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="hot median per query">' % (x0 + w + 80, h)]
    t = lo
    while t <= hi:
        x = logx(t, lo, hi, x0, w)
        o.append('<line class="grid" x1="%.1f" y1="10" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">%g ms</text>'
                 % (x, x, h - 25, x, h - 10, t))
        t *= 10
    for i, q in enumerate(ids):
        y = 14 + i * rowh
        o.append('<a href="#q-%s"><text class="ql" x="4" y="%d">%s</text></a>' % (q, y + 12, escape(q)))
        for j, s in enumerate(SYS):
            v = med[q][s]
            o.append('<rect class="f-%s" x="%d" y="%d" width="%.1f" height="9"><title>%s %s: %.1f ms</title></rect>'
                     % (s, x0, y + j * 10, max(1.0, logx(v, lo, hi, x0, w) - x0), escape(q), NAME[s], v))
    o.append("</svg>")
    return "".join(o)


def ratio_chart(ids, cmp_):
    ids = [q for q in ids if q in cmp_]
    if not ids:
        return ""
    rowh, x0, w = 22, 92, 740
    h = rowh * len(ids) + 40
    lo, hi = 0.1, 10.0
    cl = lambda v: min(max(v, lo), hi)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="OS-OPT / CH ratio per query">' % (x0 + w + 20, h)]
    for t in (0.1, 0.2, 0.5, 1, 2, 5, 10):
        x = logx(t, lo, hi, x0, w)
        o.append('<line class="%s" x1="%.1f" y1="8" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">%gx</text>'
                 % ("one" if t == 1 else "grid", x, x, h - 25, x, h - 10, t))
    for i, q in enumerate(ids):
        e = cmp_[q]
        y = 12 + i * rowh
        bx0, bx1 = logx(cl(1 / (1 + e["threshold"])), lo, hi, x0, w), logx(cl(1 + e["threshold"]), lo, hi, x0, w)
        o.append('<rect class="band" x="%.1f" y="%d" width="%.1f" height="14"/>' % (bx0, y, bx1 - bx0))
        o.append('<a href="#q-%s"><text class="ql" x="4" y="%d">%s</text></a>' % (q, y + 11, escape(q)))
        o.append('<line class="one" x1="%.1f" y1="%d" x2="%.1f" y2="%d"/>' % (
            logx(cl(e["lo"]), lo, hi, x0, w), y + 7, logx(cl(e["hi"]), lo, hi, x0, w), y + 7))
        s = "os" if e["ratio"] < 1 else "ch"
        o.append('<circle class="f-%s" cx="%.1f" cy="%d" r="4"><title>%s ratio %.2f [%.2f, %.2f]</title></circle>'
                 % (s, logx(cl(e["ratio"]), lo, hi, x0, w), y + 7, escape(q), e["ratio"], e["lo"], e["hi"]))
    o.append("</svg>")
    return "".join(o)


def line_chart(series, slo=None, xlabel="", ylabel="ms", logx_=True):
    """series: {sys: [(x, y), ...]}; optional horizontal SLO line."""
    pts = [(x, y) for s in series.values() for x, y in s if x and y and x > 0 and y > 0]
    if not pts:
        return '<p class="note">No data.</p>'
    W, H, x0, y0, w, h = 340, 230, 48, 15, 270, 170
    xs = [p[0] for p in pts]
    xlo, xhi = min(xs) * 0.8, max(xs) * 1.25
    if xlo == xhi:
        xhi = xlo * 2 + 1
    ys = max([p[1] for p in pts] + [slo or 0]) * 1.1
    X = (lambda v: logx(v, xlo, xhi, x0, w)) if logx_ else (lambda v: x0 + w * (v - xlo) / (xhi - xlo))
    Y = lambda v: y0 + h - h * min(v, ys) / ys
    o = ['<svg viewBox="0 0 %d %d" role="img">' % (W, H)]
    for f in (0, .5, 1):
        o.append('<line class="grid" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f" text-anchor="end">%s</text>'
                 % (x0, Y(ys * f), x0 + w, Y(ys * f), x0 - 3, Y(ys * f) + 4, fmt(ys * f, 0)))
    if slo:
        o.append('<line class="slo" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f">target %s %s</text>'
                 % (x0, Y(slo), x0 + w, Y(slo), x0 + 4, Y(slo) - 4, fmt(slo, 0), ylabel))
    for s, ser in series.items():
        ser = sorted((x, y) for x, y in ser if x and y and x > 0 and y > 0)
        if not ser:
            continue
        o.append('<polyline class="s-%s" fill="none" stroke-width="2" points="%s"/>'
                 % (s, " ".join("%.1f,%.1f" % (X(x), Y(y)) for x, y in ser)))
        for x, y in ser:
            o.append('<circle class="f-%s" cx="%.1f" cy="%.1f" r="2.5"><title>%s: %s, %s %s</title></circle>'
                     % (s, X(x), Y(y), NAME.get(s, s), fmt(x), fmt(y), ylabel))
    o.append('<text x="%d" y="%d" text-anchor="middle">%s</text></svg>' % (x0 + w / 2, H - 2, escape(xlabel)))
    return "".join(o)


def strip(vals, s):
    vals = [v for v in vals if v]
    if not vals:
        return ""
    W, H = 300, 30
    mx = max(vals)
    o = ['<svg viewBox="0 0 %d %d">' % (W, H)]
    for i, v in enumerate(vals[:60]):
        o.append('<rect class="f-%s" x="%.1f" y="%.1f" width="4" height="%.1f"/>' % (s, i * 5, H - H * v / mx, H * v / mx))
    return "".join(o) + "</svg>"


def hbars(rows, unit):
    rows = [r for r in rows if r[2]]
    if not rows:
        return '<p class="note">No data.</p>'
    W, x0, w = 980, 190, 600
    mx = max(v for _, _, v in rows)
    o = ['<svg viewBox="0 0 %d %d" style="max-width:%dpx">' % (W, 26 * len(rows) + 10, W)]
    for i, (label, s, v) in enumerate(rows):
        y = 6 + i * 26
        o.append('<text class="ql" x="4" y="%d">%s</text><rect class="f-%s" x="%d" y="%d" width="%.1f" height="16"/>'
                 '<text x="%.1f" y="%d">%s %s</text>' % (y + 12, escape(label), s, x0, y, w * v / mx,
                                                         x0 + w * v / mx + 6, y + 12, fmt(v), unit))
    o.append("</svg>")
    return "".join(o)

# SPDX-License-Identifier: Apache-2.0
"""Charts of the merged campaign report: inline SVG, deterministic, no script and no external fetch.

Every chart draws a list of points that the caller builds from the same numbers as the table next to it; no value
is recomputed, smoothed or interpolated here. Each mark carries `data-c` (chart id), `data-k` (point key) and
`data-v` (the plotted value, rounded to 4 decimals like the report's JSON; `data-x` for the x value), so a test can
compare the drawn points with the table and the source records. Hovering a mark shows its exact value (<title>).
System colours come from the report CSS (--os, --ch: the Okabe-Ito blue and vermilion, colour-blind safe) and each
system also has its own marker shape (OS-OPT circle, CH square), so a chart still reads in grey print.
"""
from __future__ import annotations

import math
from html import escape

NAME = {"os": "OS-OPT", "ch": "CH"}
CSS = """
.chart{margin:8px 0 4px}.chart .cap{color:var(--muted);font-size:12px;margin:2px 0}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--muted);margin:2px 0}
.legend svg{vertical-align:middle;margin-right:3px}
.charts{display:flex;flex-wrap:wrap;gap:8px 18px}.charts>.chart{flex:1 1 440px;min-width:300px;max-width:560px}
svg .ax{stroke:var(--border)}svg .tgt{stroke:var(--bad);stroke-dasharray:6 4;stroke-width:1.4}
svg .tgt2{stroke:var(--muted);stroke-dasharray:3 3;stroke-width:1.2}svg .ref{stroke:var(--muted);stroke-dasharray:2 3}
svg .knee{stroke-width:1.3;stroke-dasharray:4 2}svg .hol{fill:var(--panel)}svg .neu{fill:var(--fg)}
svg .sneu{stroke:var(--fg)}svg .grp{fill:var(--fg);font-weight:600;font-size:12px}svg .bad{fill:var(--bad)}
svg .rng{stroke-width:1.4;opacity:.75}svg .lnk{stroke-width:1.2;opacity:.55}
details.pts>summary{cursor:pointer;color:var(--muted);font-size:12px}
table.mx{width:auto}table.mx td:first-child{white-space:nowrap}table.mx td.c{text-align:center;white-space:nowrap;font-size:12px}
td.st-ok{background:rgba(3,127,12,.14)}td.st-bad{background:rgba(176,0,30,.16);font-weight:600}
td.st-warn{background:rgba(201,164,0,.18)}td.st-none{color:var(--muted)}
td.rd{outline:2px dashed var(--fg);outline-offset:-3px}
@media print{.charts>.chart{max-width:none}details.pts{display:none}}
"""


def num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def dv(v) -> str:
    """The value written into data-v / data-x: rounded to 4 decimals, the precision of campaign-report.json."""
    return repr(round(float(v), 4))


def fv(v, unit="") -> str:
    """A value for a <title>: enough digits to read the exact number, thousands separated."""
    v = float(v)
    a = abs(v)
    if a >= 1 and v.is_integer():                # a whole number (a target, a count): no spurious decimals
        s = "{:,.0f}".format(v)
    else:
        s = ("{:,.1f}".format(v) if a >= 100 else "%.2f" % v if a >= 1 else "%.4g" % v)
    return ("$" + s) if unit == "$" else s + ((" " + unit) if unit else "")


def fms(v) -> str:
    """A latency target or limit as text: whole numbers without decimals, 10 s and more in seconds
    (5,000 ms, 10 s), the rule the explanations use."""
    v = float(v)
    return fv(v / 1000.0) + " s" if abs(v) >= 10000 else fv(v) + " ms"


def _tick(v) -> str:
    return ("{:,.0f}".format(v) if abs(v) >= 1000 else "%g" % v)


class Scale:
    """lo..hi onto a..b, log10 or linear."""

    def __init__(self, vals, a, b, log, zero=False, pad=True, extra=()):
        vs = [v for v in list(vals) + list(extra) if num(v) is not None and (v > 0 or not log)]
        self.log, self.a, self.b = log, a, b
        if log:
            lo, hi = (min(vs), max(vs)) if vs else (1.0, 10.0)
            self.lo = 10 ** math.floor(math.log10(lo)) if pad else lo
            self.hi = 10 ** math.ceil(math.log10(hi)) if pad else hi
            if self.hi <= self.lo:
                self.hi = self.lo * 10
        else:
            lo, hi = (min(vs + [0.0] if zero else vs), max(vs)) if vs else (0.0, 1.0)
            step = _nice((hi - lo) / 4 or abs(hi) or 1.0)
            self.lo = math.floor(lo / step) * step
            self.hi = math.ceil(hi / step) * step
            if self.hi <= self.lo:
                self.hi = self.lo + step
            self.step = step

    def __call__(self, v):
        v = float(v)
        if self.log:
            f = (math.log10(max(v, 1e-12)) - math.log10(self.lo)) / (math.log10(self.hi) - math.log10(self.lo))
        else:
            f = (v - self.lo) / (self.hi - self.lo)
        return self.a + (self.b - self.a) * f

    def ticks(self):
        if not self.log:
            n = int(round((self.hi - self.lo) / self.step))
            return [self.lo + i * self.step for i in range(n + 1)]
        out, d = [], self.lo
        dec = math.log10(self.hi / self.lo)
        mult = (1, 2, 5) if dec <= 3 else (1,)
        while d <= self.hi * 1.0001:
            out += [d * m for m in mult if d * m <= self.hi * 1.0001]
            d *= 10
        return out


def _nice(x):
    e = 10 ** math.floor(math.log10(abs(x)))
    for m in (1, 2, 2.5, 5, 10):
        if abs(x) <= m * e:
            return m * e
    return 10 * e


def _attrs(cid, k, v, x=None):
    return ' data-c="%s" data-k="%s" data-v="%s"%s' % (escape(cid), escape(str(k)), dv(v),
                                                       (' data-x="%s"' % dv(x)) if x is not None else "")


def marker(s, x, y, r=4.0, hollow=False, attrs="", title=""):
    """OS-OPT a circle, CH a square, anything else a diamond (neutral colour); hollow = outline only."""
    cls = ('class="s-%s hol" stroke-width="1.6"' % s) if hollow and s in NAME else (
        'class="sneu hol" stroke-width="1.4"' if hollow else ('class="f-%s"' % s if s in NAME else 'class="neu"'))
    t = "<title>%s</title>" % escape(title) if title else ""
    if s == "os":
        return '<circle %s cx="%.1f" cy="%.1f" r="%.1f"%s>%s</circle>' % (cls, x, y, r, attrs, t)
    if s == "ch":
        return '<rect %s x="%.1f" y="%.1f" width="%.1f" height="%.1f"%s>%s</rect>' % (cls, x - r, y - r, 2 * r, 2 * r,
                                                                                      attrs, t)
    return '<path %s d="M%.1f %.1fL%.1f %.1fL%.1f %.1fL%.1f %.1fZ"%s>%s</path>' % (
        cls, x, y - r - 1, x + r + 1, y, x, y + r + 1, x - r - 1, y, attrs, t)


def legend(items) -> str:
    """items: (system or 'neu', hollow, text)."""
    out = []
    for s, hollow, text in items:
        out.append('<span><svg width="14" height="14" viewBox="0 0 14 14">%s</svg>%s</span>' % (
            marker(s, 7, 7, 4.5, hollow), escape(text)))
    return '<div class="legend">%s</div>' % "".join(out)


def line_legend(items) -> str:
    """items: (css class, text) for target and reference lines."""
    return '<div class="legend">%s</div>' % "".join(
        '<span><svg width="22" height="10" viewBox="0 0 22 10"><line class="%s" x1="1" y1="5" x2="21" y2="5"/></svg>'
        '%s</span>' % (c, escape(t)) for c, t in items)


def wrap(svg, caption="", legend_html="", points_table="") -> str:
    return '<div class="chart">%s%s%s%s</div>' % (svg, legend_html, ('<p class="cap">%s</p>' % caption) if caption
                                                  else "", points_table)


def _svg(w, h, label):
    return '<svg viewBox="0 0 %d %d" width="%d" role="img" aria-label="%s">' % (w, h, w, escape(label))


def _xaxis(o, sc, y, unit, label, top=None):
    for t in sc.ticks():
        x = sc(t)
        o.append('<line class="grid" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' % (x, top if top is not None else 4,
                                                                                   x, y))
        o.append('<text x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % (x, y + 13, escape(_tick(t))))
    o.append('<text x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % ((sc.a + sc.b) / 2, y + 27, escape(
        label + (" (log scale)" if sc.log else ""))))


# ------------------------------------------------------------------------------------------------ rows charts
def latency_rows(cid, rows, label, unit="ms") -> str:
    """One line per row: a marker at p50, a range to p99 with ticks at p90 and p99, on a log axis.
    rows: [{q, s, r, p50, p90, p99, n, k, hollow}] in display order; rows of one q are drawn together."""
    rows = [r for r in rows if num(r.get("p50"))]
    if not rows:
        return ""
    sub, gap, x0, x1 = 9, 7, 70, 640
    qs = list(dict.fromkeys(r["q"] for r in rows))
    h = sum(sub * sum(1 for r in rows if r["q"] == q) + gap for q in qs) + 40
    vals = [r[k] for r in rows for k in ("p50", "p90", "p99") if num(r.get(k))]
    sc = Scale(vals, x0, x1, True)
    o = [_svg(x1 + 20, h, label)]
    _xaxis(o, sc, h - 32, unit, label, top=4)
    y = 8
    for q in qs:
        rr = [r for r in rows if r["q"] == q]
        o.append('<text class="ql" x="4" y="%.1f">%s</text>' % (y + sub * len(rr) / 2 + 4, escape(q)))
        for r in rr:
            yy = y + sub / 2
            s, k = r["s"], r["k"]
            n = r.get("n")
            small = " (n=%d, ~max)" % n if n and n < 100 else (" (n=%d)" % n if n else "")
            if num(r.get("p99")):
                o.append('<line class="s-%s rng" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' % (
                    s, sc(r["p50"]), yy, sc(r["p99"]), yy))
                o.append('<line class="s-%s" stroke-width="1.6" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"%s><title>%s'
                         '</title></line>' % (s, sc(r["p99"]), yy - 4, sc(r["p99"]), yy + 4, _attrs(cid, k + "/p99", r["p99"]),
                                              escape("%s %s round %s: p99 %s%s" % (q, NAME.get(s, s), r["r"],
                                                                                   fv(r["p99"], unit), small))))
            if num(r.get("p90")):
                o.append('<line class="s-%s" stroke-width="1.2" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"%s><title>%s'
                         '</title></line>' % (s, sc(r["p90"]), yy - 2.5, sc(r["p90"]), yy + 2.5,
                                              _attrs(cid, k + "/p90", r["p90"]),
                                              escape("%s %s round %s: p90 %s" % (q, NAME.get(s, s), r["r"],
                                                                                 fv(r["p90"], unit)))))
            o.append(marker(s, sc(r["p50"]), yy, 3.2, r.get("hollow"), _attrs(cid, k + "/p50", r["p50"]),
                            "%s %s round %s: p50 %s, p90 %s, p99 %s%s" % (
                                q, NAME.get(s, s), r["r"], fv(r["p50"], unit),
                                fv(r["p90"], unit) if num(r.get("p90")) else "-",
                                fv(r["p99"], unit) if num(r.get("p99")) else "-", small)))
            y += sub
        o.append('<line class="grid" x1="0" y1="%.1f" x2="%d" y2="%.1f"/>' % (y + gap / 2, x1, y + gap / 2))
        y += gap
    o.append("</svg>")
    return "".join(o)


def ratio_rows(cid, rows, label, ref=1.0, ref_note="") -> str:
    """Per row: each round's value (hollow, with its CI when given) and the merged value (filled diamond), log axis,
    a line at `ref`. rows: [{label, k, per: [{r, v, lo?, hi?}], merged, merged_label}]"""
    rows = [r for r in rows if any(num(p.get("v")) for p in r["per"]) or num(r.get("merged"))]
    if not rows:
        return ""
    rh, x0, x1 = 18, 70, 640
    h = rh * len(rows) + 46
    vals = [p[k] for r in rows for p in r["per"] for k in ("v", "lo", "hi") if num(p.get(k))] + [
        r["merged"] for r in rows if num(r.get("merged"))]
    sc = Scale(vals, x0, x1, True, extra=[ref])
    o = [_svg(x1 + 20, h, label)]
    _xaxis(o, sc, h - 34, "", label)
    o.append('<line class="one" x1="%.1f" y1="4" x2="%.1f" y2="%.1f"/>' % (sc(ref), sc(ref), h - 34))
    if ref_note:
        o.append('<text x="%.1f" y="%.1f" text-anchor="start">%s</text>' % (sc(ref) + 3, h - 38, escape(ref_note)))
    for i, r in enumerate(rows):
        y = 10 + i * rh
        o.append('<text class="ql" x="4" y="%.1f">%s</text>' % (y + 4, escape(r["label"])))
        o.append('<line class="grid" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/>' % (x0, y, x1, y))
        np_ = len(r["per"])
        for j, p in enumerate(r["per"]):
            if not num(p.get("v")):
                continue
            yy = y + (j - (np_ - 1) / 2) * 4
            if num(p.get("lo")) and num(p.get("hi")):
                o.append('<line class="sneu lnk" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' % (sc(p["lo"]), yy, sc(p["hi"]),
                                                                                                yy))
            ci = (" [%s, %s]" % (fv(p["lo"]), fv(p["hi"]))) if num(p.get("lo")) and num(p.get("hi")) else ""
            o.append(marker("neu", sc(p["v"]), yy, 2.6, True, _attrs(cid, "%s/r%s" % (r["k"], p["r"]), p["v"]),
                            "%s round %s: %s%s" % (r["label"], p["r"], fv(p["v"]), ci)))
        if num(r.get("merged")):
            o.append(marker("neu", sc(r["merged"]), y, 3.8, False, _attrs(cid, "%s/merged" % r["k"], r["merged"]),
                            "%s %s: %s" % (r["label"], r.get("merged_label") or "merged", fv(r["merged"]))))
    o.append("</svg>")
    return "".join(o)


def hbars(cid, rows, label, unit="") -> str:
    """Horizontal bars from 0 (linear), one per row: [{label, s, v, k, t?, hollow?}]; the value is written at the end."""
    rows = [r for r in rows if num(r.get("v")) is not None]
    if not rows:
        return ""
    rh, x0, x1 = 16, 150, 560
    h = rh * len(rows) + 44
    sc = Scale([r["v"] for r in rows], x0, x1, False, zero=True)
    o = [_svg(x1 + 110, h, label)]
    _xaxis(o, sc, h - 32, unit, label)
    for i, r in enumerate(rows):
        y = 6 + i * rh
        s = r["s"]
        w = max(0.5, sc(r["v"]) - sc(0))
        o.append('<text class="ql" x="4" y="%.1f">%s</text>' % (y + 10, escape(r["label"])))
        cls = ('class="s-%s hol" stroke-width="1.5"' % s) if r.get("hollow") else ('class="f-%s"' % s if s in NAME
                                                                                   else 'class="neu"')
        o.append('<rect %s x="%.1f" y="%.1f" width="%.1f" height="11"%s><title>%s</title></rect>' % (
            cls, sc(0), y + 1, w, _attrs(cid, r["k"], r["v"]), escape(r.get("t") or "%s: %s" % (r["label"],
                                                                                              fv(r["v"], unit)))))
        o.append('<text x="%.1f" y="%.1f">%s</text>' % (sc(0) + w + 4, y + 10, escape(fv(r["v"], unit))))
    o.append("</svg>")
    return "".join(o)


# ------------------------------------------------------------------------------------------------ x/y charts
def xy(cid, series, label, xlabel, ylabel, logx=False, logy=False, hlines=(), vlines=(), diag=False, xcats=None,
       w=520, h=300, zero_y=True) -> str:
    """Points of each series, joined in x order only when the series asks for it (`line`: a measured sequence such
    as consecutive time windows or user counts). series: [{s, hollow?, line?, pts: [{x, y, k, t}]}].
    hlines: [(y, text, css class)]; vlines: [(x, text, system)]; diag: the line y = x (achieved = offered);
    xcats: tick labels for x = 0, 1, 2, ... (a category axis)."""
    pts = [p for se in series for p in se["pts"] if num(p.get("x")) is not None and num(p.get("y")) is not None]
    if not pts:
        return ""
    x0, y0, x1, y1 = 62, 10, w - 14, h - 42
    xs = [p["x"] for p in pts] + [v for v, _, _ in vlines if num(v)]
    ys = [p["y"] for p in pts] + [v for v, _, _ in hlines if num(v)]
    if diag:
        xs, ys = xs + ys, ys + xs
    if xcats is not None:
        sx = Scale([-0.5, len(xcats) - 0.5], x0, x1, False)
        sx.lo, sx.hi = -0.5, len(xcats) - 0.5
    else:
        sx = Scale(xs, x0, x1, logx, zero=not logx)
    sy = Scale(ys, y1, y0, logy, zero=zero_y and not logy)
    o = [_svg(w, h, label)]
    for t in sy.ticks():
        y = sy(t)
        o.append('<line class="grid" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/><text x="%d" y="%.1f" text-anchor="end">%s'
                 '</text>' % (x0, y, x1, y, x0 - 4, y + 4, escape(_tick(t))))
    if xcats is not None:
        for i, c in enumerate(xcats):
            o.append('<text x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % (sx(i), y1 + 14, escape(str(c))))
        o.append('<text x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % ((x0 + x1) / 2, y1 + 30, escape(xlabel)))
    else:
        for t in sx.ticks():
            x = sx(t)
            lab = _tick(t)
            xt = min(x, x1 + 13 - 3.2 * len(lab))                 # the last tick label stays inside the chart
            o.append('<line class="grid" x1="%.1f" y1="%d" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" '
                     'text-anchor="middle">%s</text>' % (x, y0, x, y1, xt, y1 + 14, escape(lab)))
        o.append('<text x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % ((x0 + x1) / 2, y1 + 30, escape(
            xlabel + (" (log scale)" if sx.log else ""))))
    o.append('<text x="12" y="%.1f" text-anchor="middle" transform="rotate(-90 12 %.1f)">%s</text>' % (
        (y0 + y1) / 2, (y0 + y1) / 2, escape(ylabel + (" (log scale)" if sy.log else ""))))
    o.append('<line class="ax" x1="%d" y1="%d" x2="%d" y2="%d"/><line class="ax" x1="%d" y1="%d" x2="%d" y2="%d"/>' % (
        x0, y1, x1, y1, x0, y0, x0, y1))
    if diag:
        lo, hi = max(sx.lo, sy.lo), min(sx.hi, sy.hi)
        if hi > lo:
            o.append('<line class="ref" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' % (sx(lo), sy(lo), sx(hi), sy(hi)))
    for v, text, cls in hlines:
        if num(v):
            o.append('<line class="%s" x1="%d" y1="%.1f" x2="%d" y2="%.1f"><title>%s</title></line>' % (
                cls, x0, sy(v), x1, sy(v), escape(text)))
            o.append('<text x="%d" y="%.1f" text-anchor="end">%s</text>' % (x1 - 2, sy(v) - 3, escape(text)))
    for v, text, s in vlines:
        if num(v):
            o.append('<line class="s-%s knee" x1="%.1f" y1="%d" x2="%.1f" y2="%d"%s><title>%s</title></line>' % (
                s, sx(v), y0, sx(v), y1, _attrs(cid, "vline/%s/%s" % (s, text.split(":")[0]), v), escape(text)))
    for se in series:
        sp = [p for p in se["pts"] if num(p.get("x")) is not None and num(p.get("y")) is not None]
        if se.get("line") and len(sp) > 1:
            sp2 = sorted(sp, key=lambda p: p["x"])
            o.append('<polyline class="s-%s lnk" fill="none" points="%s"/>' % (
                se["s"], " ".join("%.1f,%.1f" % (sx(p["x"]), sy(p["y"])) for p in sp2)))
        for p in sp:
            o.append(marker(se["s"], sx(p["x"]), sy(p["y"]), p.get("r", 3.6), p.get("hollow", se.get("hollow")),
                            _attrs(cid, p["k"], p["y"], p["x"]), p.get("t") or ""))
    o.append("</svg>")
    return "".join(o)


def points_table(head, rows, summary="Plotted values") -> str:
    """The chart's points as a table, folded: the same list the chart draws."""
    from .html import table
    return '<details class="pts"><summary>%s (%d)</summary>%s</details>' % (escape(summary), len(rows),
                                                                             table(head, rows))


# ------------------------------------------------------------------------------------------------ status matrix
OK = ("done", "pass", "ok")
BAD = ("invalid", "failed", "fail", "error", "halted", "rejected")


def status_class(st) -> str:
    st = str(st)
    return "st-ok" if st in OK else "st-bad" if st in BAD else "st-none" if st in ("-", "None", "") else "st-warn"


def matrix(cid, rows, cols, cells, label) -> str:
    """Tests x (round, system), coloured by verdict and always labelled with it. cells[(row, col)]: {status, k,
    engine?, tag?} where engine/tag mark a verdict re-derived offline (shown with the run-time verdict beside it).
    rows: [(key, label html)]."""
    head = "<tr><th>test</th>%s</tr>" % "".join("<th>%s</th>" % escape(c) for c in cols)
    body = []
    for r, lab in rows:
        tds = []
        for c in cols:
            x = cells.get((r, c))
            if not x:
                tds.append('<td class="c st-none">-</td>')
                continue
            st = str(x["status"])
            rd = x.get("engine") is not None
            txt = escape(st) + ((' <span class="note">(%s; run time: %s)</span>' % (escape(str(x.get("tag") or
                                                                                         "re-derived")),
                                                                                  escape(str(x["engine"]))))
                                if rd else "")
            if x.get("link"):                         # the cell opens its unit's explanation
                txt = "<!--x:%s=%s-->" % (x["link"], txt)
            tds.append('<td class="c %s%s" data-c="%s" data-k="%s" data-v="%s" title="%s">%s</td>' % (
                status_class(st), " rd" if rd else "", escape(cid), escape(x["k"]), escape(st), escape(
                    "%s %s: %s%s" % (r, c, st, (" (%s; run time %s)" % (x.get("tag") or "re-derived", x["engine"]))
                                     if rd else "")), txt))
        body.append("<tr><td>%s</td>%s</tr>" % (lab, "".join(tds)))
    return '<table class="mx" aria-label="%s">%s%s</table>' % (escape(label), head, "".join(body))

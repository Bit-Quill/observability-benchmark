# SPDX-License-Identifier: Apache-2.0
"""D-431 to D-433: the parts of the three-system pages added in round 3, used by threesys_page.

- D-433 `lanes`: the per-query mini chart of the latency table: one lane per system on one shared log axis, the
  p10-p90 range of its timed executions as a bar, the p99 as a tick and the p50 as the system's marker, with a
  tooltip (an SVG title) on every lane giving system, p10, p50, p90, p99 and n.
- D-432 `detail`: a detail view per query, opened by its link (#q-<query>) with no script: a CSS :target overlay
  holding the distribution of every timed execution of each system (a strip of every execution over its p25-p75
  box, p10-p90 whisker and median line, on a log axis), the statistics per system, the failed executions, the three
  pairs, the first run, the time-range points, the exact texts each system was sent and every answer-check literal
  set with its outcome and the differing rows, and links to each job's raw responses.
- D-431 `appendix`: the versions and configuration of each system.

Every number is written with data-k / data-v (Numbers), every tooltip with data-t and its title, so
obench.report.threesyscheck recomputes both. Percentiles are numpy's linear interpolation over the execution list
the merged report keeps (TC-SER-01 round 1, 0.01 ms).
"""
from __future__ import annotations

import json
import math
from html import escape as e

from .combined.fmt import fms, rhu
from .threesys import JOB, LONG, NAME, OUT_TEXT, SHORT
from . import nsys

STATS = ("n", "min", "p50", "p90", "p95", "p99", "max", "mean", "sd", "cv")
LANES = ("ch", "opt", "gen")
LANE_Y = {"ch": 8, "opt": 21, "gen": 34}
DIST = ("ch", "opt", "gen", "ch2")
W_D, X0_D, X1_D = 680, 120, 664              # the detail chart's width and its first and last positions

CSS = """
td.lanes{padding:1px 2px;width:392px;min-width:392px}td.lanes svg{display:block;max-width:none}
td.qn{width:220px;max-width:220px}table.lat{table-layout:fixed;min-width:1150px;width:100%}
table.lat td,table.lat th{padding:4px 5px}table.lat td.n{white-space:normal}
tr.grp td.lanes{padding-top:2px;padding-bottom:0}
svg .rb-ch{stroke:var(--chc)}svg .rb-opt{stroke:var(--opt)}svg .rb-gen{stroke:var(--gen)}
svg .rb{stroke-width:6;stroke-linecap:butt;opacity:.42}svg .tk{stroke-width:1.5}
svg .tk-ch{stroke:var(--chc)}svg .tk-opt{stroke:var(--opt)}svg .tk-gen{stroke:var(--gen)}
svg .trk{fill:var(--grid);opacity:.45}svg .axl{font-size:10px;fill:var(--muted)}
svg .cz{fill:var(--bg);stroke-width:1.6}svg .cz-ch{stroke:var(--chc)}svg .cz-opt{stroke:var(--opt)}
svg .cz-gen{stroke:var(--gen)}svg .ca{fill:none;stroke-width:1.4}svg .ca-ch{stroke:var(--chc)}
svg .ca-opt{stroke:var(--opt)}svg .ca-gen{stroke:var(--gen)}
svg .ec{fill:none;stroke-width:1.8}svg .ec-ch2{stroke-dasharray:2 3}
svg g.ln:hover .rb{opacity:.7}svg .nt{font-size:9.5px;fill:var(--muted)}
.tw{overflow-x:auto}a.q{font-weight:700;color:inherit;text-decoration:underline dotted}
.lg svg{vertical-align:middle}
.qd{display:none}.qd:target{display:block;position:fixed;inset:0;z-index:300;background:rgba(15,20,26,.55);
overflow:auto;padding:2vh 2vw}.qdb{background:var(--bg);color:var(--fg);max-width:1160px;margin:0 auto;
padding:14px 24px 30px;border-radius:10px;border:1px solid var(--border)}
.qdn{display:flex;gap:16px;justify-content:space-between;font-size:13px}.qdn a{font-weight:600}
.qd h2{border-top:0;margin-top:6px}.qd h3{margin-top:18px}
.qd pre{max-height:260px;overflow:auto}
svg .bx-ch{fill:var(--chc)}svg .bx-opt{fill:var(--opt)}svg .bx-gen{fill:var(--gen)}svg .bx{opacity:.16}
svg .pt{opacity:.75}svg .md{stroke-width:2.6}
details.ap{margin:6px 0}details.ap summary{cursor:pointer;font-weight:600}
.apg{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
.apg>div{min-width:0}.apg table{table-layout:fixed;width:100%}.apg th{width:32%}
.apg td,.apg th,.apg code{overflow-wrap:anywhere;word-break:break-word}
"""


def qstats(xs) -> dict | None:
    """The statistics of one execution list, computed exactly on the recorded decimal values (then as floats, so the
    rounding of a value on a half step is defined): linear-interpolation percentiles (numpy's default), sd with
    ddof 0, cv = sd / mean."""
    if not xs:
        return None
    from decimal import Decimal, getcontext
    getcontext().prec = 40
    a = sorted(Decimal(repr(float(x))) for x in xs)
    n = len(a)
    mean = sum(a) / n
    sd = (sum((x - mean) ** 2 for x in a) / n).sqrt()

    def pc(p):
        pos = Decimal(n - 1) * Decimal(p) / 100
        i = int(pos)
        return a[i] if i + 1 >= n else a[i] + (a[i + 1] - a[i]) * (pos - i)
    out = {"n": n, "min": float(a[0]), "max": float(a[-1]), "mean": float(mean), "sd": float(sd)}
    for p in (10, 25, 50, 75, 90, 95, 99):
        out["p%d" % p] = float(pc(p))
    out["cv"] = float(sd / mean) if mean else None
    return out


def tip_lane(s, st) -> str:
    return "%s: p10 %s ms, p50 %s ms, p90 %s ms, p95 %s ms, p99 %s ms, max %s ms, n %d" % (
        NAME[s], fms(st["p10"]), fms(st["p50"]), fms(st["p90"]), fms(st["p95"]), fms(st["p99"]), fms(st["max"]),
        st["n"])


def tip_point(s, k, n, v) -> str:
    return "%s, execution %d of %d: %s ms" % (NAME[s], k + 1, n, fms(v))


def qlink(q, text=None) -> str:
    return '<a class="q" href="#q-%s" title="details of %s">%s</a>' % (e(q), e(q), e(text or q))


def shape(s, xx, y, r=4.6, cls=None, extra=""):
    c = cls or "m-" + CLS[s]
    if s not in ("ch", "ch2", "opt", "gen"):
        return nsys.shape_svg(SHAPE[s], c, xx, y, r, extra)
    if s in ("ch", "ch2"):
        return '<rect class="%s" x="%.1f" y="%.1f" width="%.1f" height="%.1f"%s/>' % (
            c, xx - r * .87, y - r * .87, r * 1.74, r * 1.74, extra)
    if s == "opt":
        return '<circle class="%s" cx="%.1f" cy="%.1f" r="%.1f"%s/>' % (c, xx, y, r, extra)
    return '<path class="%s" d="M%.1f %.1f L%.1f %.1f L%.1f %.1f Z"%s/>' % (
        c, xx, y - r * 1.13, xx + r * 1.09, y + r * .87, xx - r * 1.09, y + r * .87, extra)


def tipped(P, key, text, inner) -> str:
    """An SVG group with a tooltip (its first child is the title) that the check reads back (data-t)."""
    P.tips.append({"k": key, "text": text})
    return '<g class="ln" data-t="%s"><title>%s</title>%s</g>' % (e(key), e(text), inner)


W_L, LX0, LX1 = 392, 14, 376                  # D-435: the row chart's width and its first and last positions
LANE_C = {"ch": 8, "opt": 22, "gen": 36}       # lane centres: 10 px lanes, 4 px apart
H_L = 44
LABEL_W = 6.0                                  # upper bound of one 10 px axis label character's width
DOCSYS = {"ch": "ch", "opt": "os", "gen": "os", "ch2": "ch"}
# D-453: the tables of the model being written (configure, from threesys_page.configure); these are two jobs'
SYS4, OS, CTL, NJ = ("ch", "opt", "gen", "ch2"), ("opt", "gen"), ("ch2",), 2
PKEYS = ("opt_ch", "gen_ch", "gen_opt")
SIDES = {"opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch2"), "gen_opt": ("gen", "opt")}
CLS = {"ch": "ch", "ch2": "ch", "opt": "opt", "gen": "gen"}
SHAPE = {"ch": "square", "ch2": "hsquare", "opt": "circle", "gen": "tri"}
MARK = {"ch": "\u25a0", "opt": "\u25cf", "gen": "\u25b2", "ch2": "\u25a1"}
GROUPS = {}


def configure(T: dict) -> None:
    """D-453: the lanes, names, markers and pairs of the model's systems (nsys.tables)."""
    g = globals()
    for k in ("SYS4", "OS", "CTL", "JOB", "NAME", "SHORT", "LONG", "DOCSYS", "PKEYS", "SIDES", "CLS", "SHAPE",
              "MARK", "GROUPS"):
        g[k] = T[k]
    g["NJ"] = T["N"]
    g["LANES"] = T["SYS"]
    g["DIST"] = T["SYS4"]
    g["LANE_C"] = {s: 8 + 14 * i for i, s in enumerate(T["SYS"])}
    g["LANE_Y"] = {s: 8 + 13 * i for i, s in enumerate(T["SYS"])}
    g["H_L"] = 8 + 14 * (len(T["SYS"]) - 1) + 8


def _os(j):
    return {1: "opt", 2: "gen"}.get(j, "os%d" % j)


def _ch(j):
    return "ch" if j == 1 else "ch%d" % j


def lxp(v, lo, hi):
    return LX0 + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (LX1 - LX0)


def decades(lo, hi):
    return [10.0 ** k for k in range(int(math.ceil(math.log10(lo) - 1e-9)), int(math.floor(math.log10(hi) + 1e-9)) + 1)]


def tlabel(v) -> str:
    return ("%g ms" % v) if v < 1000 else "%g s" % (v / 1000)


def lane_axis(lo, hi) -> str:
    """The row chart's axis (decade labels, kept whole inside the chart): in the header and on every level row."""
    out = []
    for v in decades(lo, hi):
        xx = lxp(v, lo, hi)
        lab = tlabel(v)
        half = len(lab) * LABEL_W / 2
        cx = min(max(xx, half + 1), W_L - half - 1)
        out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="13" y2="20"/><text class="axl" x="%.1f" y="10" '
                   'text-anchor="middle">%s</text>' % (xx, xx, cx, e(lab)))
    return '<svg viewBox="0 0 %d 20" width="%d" height="20" aria-hidden="true">%s</svg>' % (W_L, W_L, "".join(out))


def hot_failures(M, q, s) -> dict | None:
    """D-436: the failed scored executions (TC-SER-01) of query q on system s, from its job's serial failures:
    {failed, total, kinds, reasons, http}; None when none failed."""
    recs = [f for f in ((M.get("serial_failures") or {}).get(JOB[s]) or {}).get(q) or []
            if f.get("system") == DOCSYS[s] and f.get("test") == "TC-SER-01"]
    if not recs:
        return None
    kinds = {}
    for f in recs:
        for k, v in (f.get("kinds") or {}).items():
            kinds[k] = kinds.get(k, 0) + int(v or 0)
    return {"failed": sum(int(f.get("failed") or 0) for f in recs), "total": sum(int(f.get("total") or 0) for f in recs),
            "kinds": kinds, "reasons": [r for f in recs for r in f.get("reasons") or []],
            "http": [h for f in recs for h in f.get("http") or []]}


def tip_fail(s, f) -> str:
    return "%s: %d of %d timed executions failed (%s)%s" % (
        NAME[s], f["failed"], f["total"], ", ".join("%s %d" % kv for kv in sorted(f["kinds"].items())),
        ("; " + "; ".join(f["reasons"])) if f["reasons"] else "")


def fail_label(f, timeout_s) -> str:
    t = f["kinds"].get("timeout", 0)
    parts = []
    if t:
        parts.append("%d timeout%s (%g s)" % (t, "" if t == 1 else "s", timeout_s))
    other = f["failed"] - t
    if other > 0:
        parts.append("%d failed: %s" % (other, ", ".join(k.replace("_", " ") for k in sorted(f["kinds"])
                                                         if k != "timeout")))
    return ", ".join(parts)


def censored(s, xx, y, r=4.4) -> str:
    """A failed or timed-out execution: the system's marker hollow, with an arrow to the right (the time is at least
    this)."""
    c = CLS[s]
    return (shape(s, xx, y, r, "cz cz-%s" % c) + '<path class="ca ca-%s" d="M%.1f %.1f H%.1f M%.1f %.1f L%.1f %.1f '
            'L%.1f %.1f"/>' % (c, xx + r + 1, y, xx + r + 9, xx + r + 6, y - 3, xx + r + 9, y, xx + r + 6, y + 3))


def timeout_ms(M) -> float:
    return float(((M.get("serial_params") or {}).get("timeout_s")) or 60) * 1000


def lanes(P, pfx, q, lo, hi) -> str:
    """D-433, D-435, D-436: the row chart of one query in the all-three latency table: three 10 px lanes, a track
    each, the p10-p90 range as a bar, the p99 as a tick and the p50 as the marker; a failed or timed-out execution as
    a hollow marker with an arrow at the client timeout. A tooltip on every lane."""
    M = P.M
    Q = M["queries"][q]
    to = timeout_ms(M)
    out = ['<rect class="trk" x="0" y="%d" width="%d" height="10"/>' % (LANE_C[s] - 5, W_L) for s in LANES]
    for t in decades(lo, hi):
        xx = lxp(t, lo, hi)
        out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="0" y2="%d"/>' % (xx, xx, H_L))
    for s in LANES:
        y = LANE_C[s]
        st = qstats((Q.get("ms") or {}).get(s))
        fl = hot_failures(M, q, s)
        if st:
            x10, x50, x90, x99 = (lxp(st[k], lo, hi) for k in ("p10", "p50", "p90", "p99"))
            c = CLS[s]
            inner = ('<line class="rb rb-%s" x1="%.1f" x2="%.1f" y1="%d" y2="%d"/>' % (c, x10, max(x90, x10 + 1), y, y)
                     + '<line class="tk tk-%s" x1="%.1f" x2="%.1f" y1="%d" y2="%d"/>' % (c, x99, x99, y - 4, y + 4)
                     + shape(s, x50, y, 4.4))
            out.append(tipped(P, "%s|mk|%s|%s" % (pfx, q, s), tip_lane(s, st), inner))
        if fl:
            lab = fail_label(fl, to / 1000)
            if fl["kinds"].get("timeout") and lo <= to <= hi:
                xx = lxp(to, lo, hi)
                inner = censored(s, xx, y) + '<text class="nt" x="%.1f" y="%d" text-anchor="end">%s</text>' % (
                    xx - 7, y + 3, e(lab))
            else:
                inner = '<text class="nt" x="%d" y="%d" text-anchor="end">%s</text>' % (W_L - 2, y + 3, e(lab))
            out.append(tipped(P, "%s|fl|%s|%s" % (pfx, q, s), tip_fail(s, fl), inner))
        elif not st:
            out.append('<text class="nt" x="%d" y="%d">%s: not timed</text>' % (LX0 + 2, y + 3, e(SHORT[s])))
    return '<svg viewBox="0 0 %d %d" width="%d" height="%d" role="img" aria-label="%s">%s</svg>' % (
        W_L, H_L, W_L, H_L, e("%s: the timed executions of each system" % q), "".join(out))


def lanes_legend() -> str:
    """D-435: a key drawn with the chart's own marks, each part named."""
    y = 26
    s = ('<svg viewBox="0 0 470 36" width="470" height="36" aria-hidden="true">'
         '<rect class="trk" x="0" y="%d" width="300" height="10"/>'
         '<line class="rb rb-opt" x1="40" x2="190" y1="%d" y2="%d"/>'
         '<line class="tk tk-opt" x1="250" x2="250" y1="%d" y2="%d"/>%s'
         '<text class="axl" x="40" y="10" text-anchor="middle">p10</text>'
         '<text class="axl" x="110" y="10" text-anchor="middle">p50</text>'
         '<text class="axl" x="190" y="10" text-anchor="middle">p90</text>'
         '<text class="axl" x="250" y="10" text-anchor="middle">p99</text>'
         '<line class="grid" x1="40" x2="40" y1="13" y2="%d"/><line class="grid" x1="190" x2="190" y1="13" y2="%d"/>'
         '%s<text class="axl" x="345" y="%d">failed or timed out</text></svg>' % (
             y - 5, y, y, y - 4, y + 4, shape("opt", 110, y, 4.4), y - 3, y - 3, censored("gen", 320, y), y + 4))
    return ('<div class="small lg">%s<p>The key: one lane per system (%s, top to bottom) on one shared log axis, '
            'with gridlines at 1 ms, 10 ms, 100 ms, 1 s and 10 s. The marker is the median (p50) of the '
            'timed executions, the pale bar runs from p10 to p90 and the tick is the p99 (from the execution list the '
            'merged report keeps); a hollow marker with an arrow is an execution that failed or timed out, drawn at '
            'the client timeout. Point at a lane for its exact values; click a query for every execution and the '
            'details.</p></div>' % (s, ", ".join(SHORT[x] for x in LANES)))


# ------------------------------------------------------------------ the detail view

def _axis_d(lo, hi):
    def xp(v):
        return X0_D + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (X1_D - X0_D)
    return xp


def _range(vals):
    vs = [v for v in vals if v and v > 0]
    a, b = min(vs), max(vs)
    if b / a < 3:                                 # a narrow spread keeps a readable span around it
        m = math.sqrt(a * b)
        a, b = m / 1.8, m * 1.8
    return a / 1.15, b * 1.15


def _ticks(lo, hi):
    out = []
    k = math.floor(math.log10(lo))
    while 10 ** k <= hi:
        for m in (1, 2, 5):
            v = m * 10 ** k
            if lo <= v <= hi:
                out.append(v)
        k += 1
    return out


def dist_svg(P, pfx, q) -> str:
    M = P.M
    Q = M["queries"][q]
    ms = Q.get("ms") or {}
    to = timeout_ms(M)
    fails = {s: hot_failures(M, q, s) for s in DIST}
    allv = [v for s in DIST for v in ms.get(s) or []]
    if any(f and f["kinds"].get("timeout") for f in fails.values()):
        allv.append(to)
    if not allv:
        return "<p>No timed execution of this query succeeded on any system.</p>"
    lo, hi = _range(allv)
    xp = _axis_d(lo, hi)
    H, top = 44, 26
    out = []
    for v in _ticks(lo, hi):
        lab = ("%g ms" % v) if v < 1000 else "%g s" % (v / 1000)
        out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="18" y2="%d"/><text x="%.1f" y="12" '
                   'text-anchor="middle">%s</text>' % (xp(v), xp(v), top + H * len(DIST), xp(v), e(lab)))
    for i, s in enumerate(DIST):
        y = top + H * i + H / 2
        out.append('<text class="ql" x="4" y="%.1f"><tspan class="m-%s">%s</tspan> %s</text>' % (
            y + 4, CLS[s], MARK[s], e(SHORT[s])))
        xs = ms.get(s) or []
        st = qstats(xs)
        fl = fails[s]
        if fl:                                    # D-436: the failed executions, drawn and labelled
            lab = fail_label(fl, to / 1000)
            if fl["kinds"].get("timeout"):
                xx = xp(to)
                inner = censored(s, xx, y, 4.0) + '<text class="nt" x="%.1f" y="%.1f" text-anchor="end">%s</text>' % (
                    xx - 8, y - 9, e(lab))
            else:
                inner = '<text class="nt" x="%d" y="%.1f" text-anchor="end">%s</text>' % (X1_D, y + 4, e(lab))
            out.append(tipped(P, "%s|fz|%s|%s" % (pfx, q, s), tip_fail(s, fl), inner))
        if not st:
            if not fl:
                why = OUT_TEXT.get((Q.get("out") or {}).get(s, ""), "no timed execution")
                out.append('<text class="nt" x="%d" y="%.1f">%s</text>' % (X0_D, y + 4, e(why)))
            continue
        c = CLS[s]
        out.append('<rect class="bx bx-%s" x="%.1f" y="%.1f" width="%.1f" height="18"/>' % (
            c, xp(st["p25"]), y - 9, max(xp(st["p75"]) - xp(st["p25"]), 1)))
        out.append('<line class="tk tk-%s" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (
            c, xp(st["p10"]), xp(st["p90"]), y, y))
        out.append('<line class="md tk-%s" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (
            c, xp(st["p50"]), xp(st["p50"]), y - 12, y + 12))
        for k, v in enumerate(xs):
            jy = y + ((k * 7) % 11 - 5) * 1.5
            out.append(tipped(P, "%s|dp|%s|%s|%d" % (pfx, q, s, k), tip_point(s, k, len(xs), v),
                              shape(s, xp(v), jy, 3.0, "pt m-" + c)))
    return ('<svg viewBox="0 0 %d %d" width="%d" height="%d" role="img" aria-label="%s">%s</svg>' % (
        W_D, top + H * len(DIST) + 6, W_D, top + H * len(DIST) + 6,
        e("%s: every timed execution of each system" % q), "".join(out)) +
        '<p class="small">Every timed execution (TC-SER-01) as a mark, spread up and down so equal times stay '
        'visible; the shaded box is p25-p75, the line p10-p90 and the tall stroke the median, on a log axis. A '
        'hollow marker with an arrow stands for the executions that failed or timed out, at the client timeout '
        '(%g s): their time is at least that. %s. Point at a mark for its time.</p>'
        % (to / 1000, "ClickHouse of job 2 is the control" if NJ == 2 else
           "ClickHouse of each later job is a control") + ecdf_svg(M, q, ms, fails, xp, lo, hi))


def ecdf_svg(M, q, ms, fails, xp, lo, hi) -> str:
    """D-436: the empirical cumulative distribution of each system's timed executions on the strip's axis: the share
    of executions at or below each time, failed executions counted in the total (so a system with failures stays
    below 100%)."""
    top, Hh = 14, 130
    y0 = top + Hh

    def yp(f):
        return y0 - f * Hh
    out = []
    for f in (0, .25, .5, .75, 1):
        out.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/><text class="axl" x="%d" y="%.1f" '
                   'text-anchor="end">%d%%</text>' % (X0_D, X1_D, yp(f), yp(f), X0_D - 6, yp(f) + 3, f * 100))
    for v in _ticks(lo, hi):
        lab = ("%g ms" % v) if v < 1000 else "%g s" % (v / 1000)
        out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="%d" y2="%d"/><text class="axl" x="%.1f" y="%d" '
                   'text-anchor="middle">%s</text>' % (xp(v), xp(v), top, y0, xp(v), y0 + 14, e(lab)))
    notes = []
    for s in DIST:
        xs = sorted(ms.get(s) or [])
        fl = fails.get(s)
        n = len(xs) + (fl["failed"] if fl else 0)
        if not xs:
            continue
        c = CLS[s]
        d = ["M%.1f %.1f" % (xp(xs[0]), yp(0))]
        for i, v in enumerate(xs):
            d.append("H%.1f V%.1f" % (xp(v), yp((i + 1) / n)))
        d.append("H%d" % X1_D)
        out.append('<path class="ec tk-%s%s" d="%s"/>' % (c, " ec-ch2" if s in CTL else "", " ".join(d)))
        k = (n + 1) // 2 - 1                      # the median crossing, when it is reached
        if k < len(xs):
            out.append(shape(s, xp(xs[k]), yp((k + 1) / n), 3.6))
        if fl:
            notes.append("%s has failed executions" % SHORT[s])
    return ('<svg viewBox="0 0 %d %d" width="%d" height="%d" role="img" aria-label="%s">%s</svg>' % (
        W_D, y0 + 20, W_D, y0 + 20, e("%s: the share of executions at or below each time" % q), "".join(out)) +
        '<p class="small">The same executions as a cumulative distribution: the share at or below each time, one step '
        'line per system (' + ("CH job 2" if NJ == 2 else "each later job's CH") + ' dotted), its marker where '
        'it crosses 50%%. Failed executions count in the total, '
        'so a system with failures stays below 100%%%s.</p>' % (("; " + "; ".join(notes)) if notes else ""))


def _stat_cell(P, key, st, f):
    v = st.get(f)
    if v is None:
        return "&ndash;"
    if f == "n":
        return P.i(key, v)
    if f == "cv":
        return P.pct(key, v)
    return P.ms(key, v)


def detail(P, pfx, q, prev, nxt) -> str:
    M = P.M
    Q = M["queries"][q]
    from .threesys_page import sysname, chip   # noqa: F401  (the page's names and chips)
    k = "%s|d|%s" % (pfx, q)
    out = ['<section class="qd" id="q-%s" role="dialog" aria-labelledby="qh-%s-%s"><div class="qdb">' % (
        e(q), pfx, e(q)),
        '<p class="qdn"><a href="#latency">&times; Close (back to the latency table)</a><span>%s%s</span></p>' % (
            ('<a href="#q-%s">&lsaquo; %s</a> ' % (e(prev), e(prev))) if prev else "",
            ('<a href="#q-%s">%s &rsaquo;</a>' % (e(nxt), e(nxt))) if nxt else ""),
        '<h2 id="qh-%s-%s">%s %s</h2>' % (pfx, e(q), e(q), e(Q.get("title") or ""))]
    notes = []
    if Q.get("unscored"):
        notes.append("an unscored catalog query: shown, never in a score")
    for s in SYS4:
        lo = (M["left"].get(s) or {}).get(q)
        if lo:
            notes.append("not scored on %s (job %d): %s%s" % (SHORT[s], JOB[s], OUT_TEXT[lo[0]],
                                                              (" &ndash; " + e(str(lo[1]))) if lo[0] in (
                                                                  "answers", "other") and lo[1] else ""))
    if notes:
        out.append('<p class="warnbox">%s.</p>' % "; ".join(notes))
    out.append("<h3>Timed executions</h3>" + dist_svg(P, pfx, q))
    rows = []
    first = M.get("first") or {}
    for s in SYS4:
        st = qstats((Q.get("ms") or {}).get(s)) or {}
        rr = (Q.get("rounds") or {}).get(s) or {}
        fr = (first.get(s) or {}).get(q)
        rows.append("<tr><td>%s</td><td>job %d</td>%s<td class=n>%s</td><td class=n>%s</td><td class=n>%s</td>"
                    "</tr>" % (sysname(s), JOB[s], "".join("<td class=n>%s</td>" % _stat_cell(
                        P, "%s|st|%s|%s" % (k, s, f), st, f) for f in STATS),
                        P.i("%s|st|%s|errors" % (k, s), rr.get("errors") or 0) if rr else "&ndash;",
                        P.ms("%s|st|%s|first" % (k, s), fr) if fr is not None else "&ndash;",
                        P.pct("%s|st|%s|aa" % (k, s), M["aa"].get(s)) if M["aa"].get(s) is not None else "&ndash;"))
    out.append('<div class="tw"><table><tr><th>system</th><th>from</th><th>n</th><th>min ms</th><th>p50 ms</th>'
               '<th>p90 ms</th><th>p95 ms</th><th>p99 ms</th><th>max ms</th><th>mean ms</th><th>sd ms</th>'
               '<th>CV</th><th>failed</th><th>first run ms (TC-SER-02)</th><th>A/A drift p90 (job)</th></tr>%s'
               '</table></div><p class="small">Statistics of the execution list the merged report keeps '
               '(TC-SER-01 round 1); the medians the pairs compare are the merged reports\' own. sd is the '
               'population standard deviation, CV = sd / mean; the A/A drift p90 is the job\'s TC-AA-01 figure for '
               'that system.</p>' % "".join(rows))
    fails = []
    for j in range(1, NJ + 1):
        for f in (M["serial_failures"][j].get(q) or []):
            s = {"os": _os(j), "ch": _ch(j)}.get(f.get("system"))
            fails.append("<tr><td>%s</td><td>%s</td><td class=n>%s / %s</td><td>%s</td><td>%s</td><td>%s</td>"
                         "</tr>" % (sysname(s) if s else e(str(f.get("system"))), e(str(f.get("test"))),
                                    e(str(f.get("failed"))), e(str(f.get("total"))),
                                    e(", ".join("%s %s" % kv for kv in (f.get("kinds") or {}).items())),
                                    e(", ".join(str(h) for h in f.get("http") or []) or "none recorded"),
                                    e("; ".join(f.get("reasons") or []))))
    if fails:
        out.append("<h3>Failed executions</h3><table><tr><th>system</th><th>test</th><th>failed / total</th>"
                   "<th>kinds</th><th>HTTP status</th><th>as the client recorded it</th></tr>%s</table>" % "".join(
                       fails))
    pr = []
    for pk, (a, b) in ((k, SIDES[k]) for k in PKEYS):
        c = Q["cmp"].get(pk)
        if not c:
            pr.append("<tr><td>%s / %s</td><td colspan=6 class=small>not paired: the query is not scored on both"
                      "</td></tr>" % (sysname(a), sysname(b)))
            continue
        c5 = c["p95"]
        pr.append("<tr><td>%s / %s</td><td class=n>%s</td><td class=n>%s&ndash;%s</td><td class=n>%s</td>"
                  "<td class=n>%s&ndash;%s</td><td class=n>&plusmn;%s</td><td>%s</td></tr>" % (
                      sysname(a), sysname(b), P.x("%s|cp|%s|r95" % (k, pk), c5["ratio"]),
                      P.x("%s|cp|%s|lo95" % (k, pk), c5["lo"]), P.x("%s|cp|%s|hi95" % (k, pk), c5["hi"]),
                      P.x("%s|cp|%s|ratio" % (k, pk), c["ratio"]),
                      P.x("%s|cp|%s|lo" % (k, pk), c["lo"]), P.x("%s|cp|%s|hi" % (k, pk), c["hi"]),
                      P.pct("%s|cp|%s|thr" % (k, pk), c["thr"]), P.verdict("%s|cp|%s|v" % (k, pk), c["faster"])))
    out.append("<h3>Pairs</h3><table><tr><th>pair</th><th>P95 ratio</th><th>95%% interval</th><th>ratio of medians"
               "</th><th>95%% interval</th><th>noise limit</th><th>verdict (medians)</th></tr>%s</table>" % "".join(pr))
    W = M.get("window") or {}
    if any((W.get(s) or {}).get(q) for s in LANES):
        steps = sorted({p[0] for s in LANES for p in (W.get(s) or {}).get(q) or []})
        wr = "".join("<tr><td>%s</td>%s</tr>" % (e(str(t)), "".join(
            "<td class=n>%s</td>" % (P.ms("%s|w|%s|%s" % (k, s, t), dict(map(tuple, (W.get(s) or {}).get(q) or []))
                                          .get(t)) if t in dict(map(tuple, (W.get(s) or {}).get(q) or [])) else
                                     "&ndash;") for s in LANES)) for t in steps)
        out.append("<h3>Time-range scaling (TC-WIN-01)</h3><table><tr><th>step (0 = the plan's narrowest range)</th>"
                   "%s</tr>%s</table>" % ("".join("<th>%s ms</th>" % sysname(s) for s in LANES), wr))
    else:
        out.append("<h3>Time-range scaling (TC-WIN-01)</h3><p class=small>The query is not in TC-WIN-01, or the "
                   "test did not run at this tier.</p>")
    con = [t for t in ("TC-CON-01", "TC-MIX-01") if t in (M.get("notrun") or {}).get(1, [])]
    out.append("<h3>Concurrency and throughput</h3><p class=small>%s</p>" % (
        ("Not run at this tier (%s are not in either job's plan)." if NJ == 2 else
         "Not run at this tier (%s are not in any job's plan).") % e(", ".join(con)) if con else
        "See each job's two-system report for the concurrency tests."))
    out.append(answers(P, k, q))
    out.append("</div></section>")
    return "".join(out)


def _lits(lit: dict) -> str:
    return ", ".join("%s=%s" % (a, b) for a, b in sorted(lit.items()) if a not in ("clickhouse_database",
                                                                                   "clickstack_database", "load"))


def answers(P, k, q) -> str:
    """The exact texts and every answer-check literal set of both jobs."""
    from .threesys_page import sysname
    M = P.M
    out = ["<h3>Exact texts sent and the answers</h3>"]
    seen_ch = None
    for j, s in enumerate(OS, 1):
        ev = (M["evidence"].get(j) or {}).get(q) or []
        raw = (M["raw_pages"].get(j) or {}).get(q)
        grp = M["groups"][s]
        link = (' <a href="../%s/%s">raw response bodies of job %d</a> (beside report %s)' % (
            e(grp), e(raw), j, e(grp))) if raw else ""
        if not ev:
            out.append("<p>Job %d (%s): no answer-check record of this query in the merged report.%s</p>" % (
                j, sysname(s), link))
            continue
        t0 = ev[0]
        out.append("<p><b>Job %d</b>: the texts of %s literal set %s (%s)%s.</p>" % (
            j, e(str(t0["test"])), e(str(t0["set"])), e(_lits(t0["literals"])), link))
        out.append("<p class=small>%s (PPL)</p><pre>%s</pre>" % (sysname(s), e(t0["texts"].get("os") or
                                                                               "not recorded")))
        if t0["texts"].get("ch") != seen_ch:
            out.append("<p class=small>%s (SQL)%s</p><pre>%s</pre>" % (
                sysname(_ch(j)), " differs from job 1's" if seen_ch else "",
                e(t0["texts"].get("ch") or "not recorded")))
            seen_ch = t0["texts"].get("ch")
        rows = []
        for i, x in enumerate(ev):
            kk = "%s|an|%d|%d" % (k, j, i)
            cell = []
            for side in ("os", "ch"):
                sd = x["side"][side]
                cell.append("<td>%s, HTTP %s</td><td class=n>%s</td><td class=n>%s</td>" % (
                    e(str(sd.get("status"))), e(str(sd.get("http_status"))),
                    P.i(kk + "|%s|rows" % side, sd["n_rows"]) if sd.get("n_rows") is not None else "&ndash;",
                    P.i(kk + "|%s|bytes" % side, sd["n_bytes"]) if sd.get("n_bytes") is not None else "&ndash;"))
            why = "; ".join(w for w in (x["reason"], x["g13"]) if w)
            rows.append("<tr%s><td>%s</td><td class=n>%s</td><td class=small>%s</td><td><b>%s</b>%s</td>%s</tr>" % (
                ' class="grp"' if x["outcome"] not in ("match", "approx") else "", e(str(x["test"])),
                e(str(x["set"])), e(_lits(x["literals"])), e(str(x["outcome"])),
                (" <span class=small>%s</span>" % e(why)) if why else "", "".join(cell)))
            if x["rows"] and x["outcome"] not in ("match", "approx"):
                dr = "".join("<tr><td>%s</td><td><code>%s</code></td><td><code>%s</code></td><td><code>%s</code></td>"
                             "</tr>" % (e(str(r.get("at"))), e(str(r.get("cls"))), e(json.dumps(r.get("os"))[:240]),
                                        e(json.dumps(r.get("ch"))[:240])) for r in x["rows"])
                rows.append("<tr><td colspan=9><details class=ap><summary>The differing rows of set %s (%s of %s "
                            "shown; columns %s)</summary><table><tr><th>row</th><th>per column: = same, ~ within "
                            "tolerance, ! different, . no counterpart</th><th>%s</th><th>ClickHouse</th></tr>%s"
                            "</table></details></td></tr>" % (
                                e(str(x["set"])), P.i(kk + "|shown", len(x["rows"])),
                                P.i(kk + "|differ", x["differing_rows"]) if x.get("differing_rows") is not None
                                else "not recorded", e(", ".join(x["columns"])), e(SHORT[s]), dr))
        out.append('<div class="tw"><table><tr><th>test</th><th>set</th><th>literals</th><th>outcome</th>'
                   '<th>%s</th><th>rows</th><th>bytes</th><th>ClickHouse</th><th>rows</th><th>bytes</th></tr>%s'
                   '</table></div>' % (e(SHORT[s]), "".join(rows)))
    return "".join(out)


# ------------------------------------------------------------------ the appendix

def _dl(rows) -> str:
    return "<table>%s</table>" % "".join("<tr><th>%s</th><td>%s</td></tr>" % (e(a), b) for a, b in rows)


def _j(x) -> str:
    return e(json.dumps(x, indent=1, sort_keys=True, default=str))


def _blk(title, x) -> str:
    return '<details class="ap"><summary>%s</summary><pre>%s</pre></details>' % (e(title), _j(x))


def appendix(P, pfx) -> str:
    """D-431: one column per system: versions, hardware and topology, configuration, schema, loader and client."""
    from .threesys_page import sysname
    M = P.M
    A = M["appendix"]["jobs"]
    J = {j: A.get(j) or A.get(str(j)) or {} for j in range(1, NJ + 1)}
    cols = []
    for s, j in [(s, i) for i, s in enumerate(OS, 1)] + [("ch", 1)]:
        a = J[j]
        v, idn, hw = a.get("versions") or {}, a.get("identity") or {}, a.get("hardware") or {}
        ds = a.get("dataset") or {}
        common = [("job, run", e("job %d, %s" % (j, a.get("run")))), ("obench code tree", "<code>%s</code>" % e(
            str(a.get("code_hash")))), ("campaign spec", "<code>%s</code>" % e(str(a.get("spec_hash")))),
            ("plan", e(json.dumps(a.get("plan")))),
            ("dataset", e("manifest %s, %s %s, seed %s" % (ds.get("manifest_sha256"), ds.get("generator"),
                                                           ds.get("generator_version"), ds.get("seed"))))]
        if s in OS:
            dc = hw.get("os", {}).get("domain_config") or {}
            dom = a.get("domain") or {}
            rows = [("OpenSearch", e("%s (GET /), %s" % (v.get("os_version_number"), v.get("os_engine_version")))),
                    ("engine mode", e(str(dc.get("engine_mode") or (hw.get("os") or {}).get("engine_mode")))),
                    ("service software", e(str(v.get("os_service_software") or a.get("service_software")))),
                    ("build", e("date %s, hash %s" % (v.get("os_build_date"), v.get("os_build_hash")))),
                    ("Lucene", e(str(v.get("os_lucene_version")))),
                    ("domain", e("%s, %s" % (idn.get("domain_name") or dom.get("domain_name"),
                                             idn.get("arn") or dc.get("arn")))),
                    ("endpoint", e(str(idn.get("endpoint") or (hw.get("os") or {}).get("endpoint")))),
                    ("data nodes", e("%s x %s" % ((dc.get("data_nodes") or {}).get("count"),
                                                  (dc.get("data_nodes") or {}).get("instance_type")))),
                    ("cluster managers", e("%s x %s" % ((dc.get("masters") or {}).get("count"),
                                                        (dc.get("masters") or {}).get("instance_type")))),
                    ("storage per data node", e("%s %s GB, %s IOPS, %s MiB/s" % (
                        (dc.get("ebs") or {}).get("type"), (dc.get("ebs") or {}).get("gb"),
                        (dc.get("ebs") or {}).get("iops"), (dc.get("ebs") or {}).get("throughput")))),
                    ("replicas", e(str((hw.get("os") or {}).get("replicas")))),
                    ("region / AZ id", e("%s / %s" % (idn.get("region") or hw.get("region"),
                                                      idn.get("az_id") or hw.get("az_id")))),
                    ("loader", e(json.dumps((a.get("loader") or {}).get("os")))),
                    ("logs layout", e(str((a.get("logs_layout") or {}).get("label"))))]
            body = _dl(common + rows)
            ix = a.get("indices") or {}
            for i, x in sorted(ix.items()):
                st = x.get("settings") or {}
                body += _dl([("index %s" % i, e("%s primaries, %s replicas, codec %s, %s documents" % (
                    x.get("primaries") or st.get("number_of_shards"), x.get("replicas") or st.get(
                        "number_of_replicas"), st.get("codec") or "default", x.get("docs")))),
                    ("sort", e(json.dumps(((a.get("os_setup") or {}).get("sort") or {}).get(i)))),
                    ("Parquet / composite", e("set: %s" % json.dumps({kk: st.get(kk) for kk in (
                        "pluggable", "composite") if st.get(kk)}) if any(st.get(kk) for kk in (
                            "pluggable", "composite", "parquet")) else "not set on this index")),
                    ("caches", e("requests %s, queries %s" % ((st.get("requests") or {}).get("cache"),
                                                              (st.get("queries") or {}).get("cache"))))])
                body += _blk("settings of %s, as the run read them (%s)" % (i, a.get("captured_at")), st)
                body += _blk("mapping of %s, as the run read it" % i, x.get("mapping"))
            body += _blk("domain configuration (describe-domain)", a.get("domain") or dc)
            body += _blk("auto force merge and index sort, as the run read them", a.get("os_setup"))
        else:
            ch = hw.get("ch") or {}
            hs = ch.get("hosts") or []
            dv = ch.get("data") or {}
            rows = [("ClickHouse", e("%s, git %s" % (", ".join(v.get("ch_versions") or []),
                                                     ", ".join(v.get("ch_git_hashes") or [])))),
                    ("nodes", e("%s x %s" % (len(hs) or v.get("ch_nodes"), ", ".join(sorted({
                        str(h.get("instance_type")) for h in hs if isinstance(h, dict)}))))),
                    ("storage per node", e("%s %s GB, %s IOPS, %s MiB/s" % (dv.get("type") or "volume type not recorded,",
                                                                            dv.get("gb"), dv.get("iops"),
                                                                            dv.get("throughput")))),
                    ("cluster", e(json.dumps(a.get("ch_cluster")))),
                    ("region / AZ id", e("%s / %s" % (hw.get("region"), hw.get("az_id")))),
                    ("loader", e(json.dumps((a.get("loader") or {}).get("ch")))),
                    ("query settings (query log)", e("; ".join("%s: %s" % (t, ", ".join(sorted(x or {})))
                                                              for t, x in sorted((a.get("ch_query_settings")
                                                                                  or {}).items()))))]
            body = _dl(common + rows)
            for t, x in sorted((a.get("ch_tables") or {}).items()):
                body += _dl([("table %s" % t, e("%s; ORDER BY %s; PARTITION BY %s; sharding key %s" % (
                    x.get("engine"), x.get("sorting_key") or "-", x.get("partition_key") or "-",
                    x.get("sharding_key") or "-"))), ("codecs", e(", ".join(x.get("codecs") or []))),
                    ("secondary indexes", e(", ".join(x.get("indices") or []) or "none"))])
            body += _blk("SHOW CREATE TABLE sha256 per table and the changed server settings, per node",
                         a.get("ch_nodes"))
            body += _blk("caches and cache settings before the timed tests", a.get("caches"))
        body += _blk("EC2 hosts of the stack: role, type and zone (instance ids are in the job's full report)",
                     a.get("ec2_hosts"))
        body += _dl([("query client", e("serial %s; connection pool %s per host" % (
            json.dumps(a.get("serial_params")), (a.get("connections") or {}).get("pool_per_host"))))])
        cols.append("<div><h3>%s</h3>%s</div>" % (sysname(s, True), body))
    sf = M["appendix"]["schema_files"]
    rows = []
    for i, f in enumerate(sf):
        st = {"match": "the code tree's file has the run's sha256",
              "differs": "the code tree's file differs (sha256 %s); not shown" % f.get("tree_sha256"),
              "missing": "not in the code tree; not shown"}[f["status"]]
        rows.append("<tr><td><code>%s</code></td><td>%s</td><td><code>%s</code></td><td>%s</td></tr>" % (
            e(f["path"]), e(", ".join("job %s" % j for j in f["jobs"])), e(f["sha256"]),
            e(st) + ('<details class="ap"><summary>the file</summary><pre>%s</pre></details>' % e(f["text"])
                     if f["status"] == "match" else "")))
    ok = sum(1 for f in sf if f["status"] == "match")
    return ('<p>Exact versions and configuration of each system as each job\'s merged report recorded them: what the '
            'run read from the systems (versions, describe-domain, index settings and mappings, ClickHouse tables, '
            'settings and query log) and what it ran with. Values under a name that may carry a secret are withheld. '
            'The OpenSearch cluster settings are in <a href="#settings">their own section</a>.</p>'
            '<div class="apg">%s</div><h3>Schema files</h3><p>Every schema file each job recorded with its sha256 '
            '(systems.schemas.run_schema_files). A file is shown only when the code tree this report was built from '
            'holds it with the same sha256: %s of %s files.</p><div class="tw"><table><tr><th>file</th><th>recorded '
            'by</th><th>sha256 at the run</th><th>code tree</th></tr>%s</table></div>' % (
                "".join(cols), P.i(pfx + "|ap|sf|match", ok), P.i(pfx + "|ap|sf|n", len(sf)), "".join(rows)))

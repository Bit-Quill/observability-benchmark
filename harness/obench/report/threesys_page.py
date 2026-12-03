# SPDX-License-Identifier: Apache-2.0
"""D-423: the pages of the three-system round report (threesys.py): concise.html and index.html (the full view).

Static HTML with no script, in the two-system reports' styles (report.html CSS). Every number is written through
combined.fmt.Numbers (data-k names the figure, data-v holds the value it was formatted from), so that
obench.report.threesyscheck can recompute each one from the two merged reports and compare.

Presentation (the reasons are in docs/operations.md, D-423):
- one colour and one marker shape per system everywhere, colour-blind-safe (Okabe-Ito): ClickHouse vermillion
  square, OS-OPT blue circle (the two-system reports' colours), OS-GEN reddish purple triangle; the shape and the
  name always go with the colour;
- a view selector (radio inputs and :checked, no script) at the top of each comparison section: All three, OS-OPT vs
  CH, OS-GEN vs CH, OS-GEN vs OS-OPT; All three is the default;
- the headline is a 3 x 3 pairwise matrix (row system / column system);
- per query, a dot plot on one shared log latency axis inside the table row, so each row carries the three markers,
  the three medians and the three pair verdicts; a pair view shows a diverging ratio bar on a log axis centred on 1.
"""
from __future__ import annotations

import math
from html import escape as e

from .combined.fmt import Numbers, fms, fx2, rhu
from .html import CSS as BASE_CSS
from . import threesys_detail as D
from .threesys import JOB, LONG, NAME, OUT_TEXT, SHORT, SYS, qkey
from . import nsys

CHECK_MARK = "<!--THREESYS-CHECK-->"
P95_NOTE = ("Numbers shown are P95 (the 95th percentile of each query's timed executions); which system is lower and "
            "the no-difference band are decided on medians (D-441).")
N_FULL = 20          # D-441: a P95 over fewer timed executions carries its count ("n=5")
MARK = {"ch": "\u25a0", "opt": "\u25cf", "gen": "\u25b2", "ch2": "\u25a1"}     # square, circle, triangle
VIEWS = (("all", "All three"), ("opt_ch", "OS-OPT vs CH"), ("gen_ch", "OS-GEN vs CH"), ("gen_opt", "OS-GEN vs OS-OPT"))
VIEW_SYS = {"all": ("ch", "opt", "gen"), "opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch2"), "gen_opt": ("gen", "opt")}
PAIR_OF = {"opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch"), "gen_opt": ("gen", "opt")}
CLS = {"ch": "ch", "ch2": "ch", "opt": "opt", "gen": "gen"}
# D-453: the tables of the model being written (configure); the values above are a stack of two jobs'
SYS4, OS, CTL = ("ch", "opt", "gen", "ch2"), ("opt", "gen"), ("ch2",)
PKEYS = ("opt_ch", "gen_ch", "gen_opt")
SIDES = {"opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch2"), "gen_opt": ("gen", "opt")}
SHAPE = {"ch": "square", "ch2": "hsquare", "opt": "circle", "gen": "tri"}
NJ, ALL, GROUPS, EXTRA_CSS = 2, "all three", {}, ""


def configure(M) -> dict:
    """D-453: set the page tables (here and in threesys_detail) from the model's systems."""
    T = nsys.tables(M)
    g = globals()
    for k in ("SYS", "SYS4", "OS", "CTL", "JOB", "NAME", "SHORT", "LONG", "MARK", "CLS", "VIEWS", "VIEW_SYS",
              "PAIR_OF", "PKEYS", "SIDES", "SHAPE", "GROUPS", "ALL"):
        g[k] = T[k]
    g["NJ"] = T["N"]
    g["EXTRA_CSS"] = nsys.css(T)
    D.configure(T)
    return T


def ch_of(j):
    return "ch" if j == 1 else "ch%d" % j


def os_of(j):
    return {1: "opt", 2: "gen"}.get(j, "os%d" % j)


def jobs_word():
    """'both jobs' for a stack of two jobs, else 'every job'."""
    return "both jobs" if NJ == 2 else "every job"

CSS = BASE_CSS + """
:root{--opt:#0072B2;--chc:#D55E00;--gen:#AA3F7F;--nd:#8a94a0;--paper:#fff;--lnk:#3b4fae}
@media (prefers-color-scheme: dark){:root{--opt:#56B4E9;--chc:#E69F00;--gen:#E39BC6;--nd:#7d8895;--paper:#0f1b2a;
--lnk:#a9b8ff}}
a{color:var(--lnk)}
.c-ch{color:var(--chc)}.c-opt{color:var(--opt)}.c-gen{color:var(--gen)}
.chip{display:inline-block;border-radius:4px;padding:0 5px;font-size:11.5px;font-weight:600;white-space:nowrap;
border:1.5px solid currentColor}.chip.nd{color:var(--muted);border-style:dashed}
.sysn{font-weight:600;white-space:nowrap}
.mx{border-collapse:separate;border-spacing:6px;width:auto;margin:8px 0 4px}.mx th{border:0;font-size:13px;color:var(--fg)}
.mx td{border:1px solid var(--border);border-radius:8px;padding:8px 10px;min-width:210px;background:var(--panel)}
.mx td.diag{background:transparent;border-style:dashed;color:var(--muted);text-align:center;min-width:80px}
.mx .big{font-size:19px;font-weight:700}.mx .sm{font-size:12px;color:var(--muted)}
.tabs{margin:10px 0}.tabs>input{position:absolute;opacity:0;width:1px;height:1px}
.tabs>label{display:inline-block;padding:6px 12px;margin:0 4px 6px 0;border:1.5px solid var(--border);
border-radius:999px;cursor:pointer;font-weight:600;font-size:13px}
.tabs>input:checked+label{background:var(--fg);color:var(--bg);border-color:var(--fg)}
.tabs>input:focus-visible+label{outline:2px solid var(--opt);outline-offset:2px}
.tabs>div.panel{display:none;border-top:1px solid var(--border);padding-top:6px}
.tabs>input:nth-of-type(1):checked~div.panel:nth-of-type(1),.tabs>input:nth-of-type(2):checked~div.panel:nth-of-type(2),
.tabs>input:nth-of-type(3):checked~div.panel:nth-of-type(3),.tabs>input:nth-of-type(4):checked~div.panel:nth-of-type(4)
{display:block}
td.dot{padding:0 4px;width:330px;min-width:330px}td.dot svg,th svg{display:block;max-width:none}tr.grp td{background:var(--code);font-weight:600}
tr.out td{color:var(--muted)}.legend span{margin-right:14px}
svg .m-ch{fill:var(--chc)}svg .m-opt{fill:var(--opt)}svg .m-gen{fill:var(--gen)}svg .rng{stroke:var(--muted);stroke-width:1}
svg .b-ch{fill:var(--chc)}svg .b-opt{fill:var(--opt)}svg .b-gen{fill:var(--gen)}svg .b-nd{fill:var(--nd)}
svg .ln-ch{stroke:var(--chc);fill:none;stroke-width:1.8}svg .ln-opt{stroke:var(--opt);fill:none;stroke-width:1.8}
svg .ln-gen{stroke:var(--gen);fill:none;stroke-width:1.8;stroke-dasharray:5 3}svg .ax{stroke:var(--border)}
.wrap{max-width:1240px;margin:0 auto;padding:0 20px 60px}.wrap h2{margin-top:28px}
.small{font-size:12px;color:var(--muted)}.warnbox{border-left:3px solid var(--bad);padding-left:10px}
.sm-grid{display:flex;flex-wrap:wrap;gap:10px}.sm-grid figure{margin:0;flex:0 0 250px}
.sm-grid figcaption{font-size:12px}
"""

CSS += D.CSS

W_DOT, X0, X1 = 330, 22, 308         # the dot plot's width and its first and last positions
CHAR_W = 6.6                          # upper bound of one 11 px label character's width


def tick_label(xx, lab, y=11):
    """An axis label centred on its tick, moved inwards just enough to stay whole inside the plot's width."""
    half = len(lab) * CHAR_W / 2
    cx = min(max(xx, half + 1), W_DOT - half - 1)
    return '<text x="%.1f" y="%d" text-anchor="middle">%s</text>' % (cx, y, e(lab))


def sysname(s, long=False):
    c = CLS[s]
    return '<span class="sysn c-%s">%s&nbsp;%s</span>' % (c, MARK[s], e(LONG[s] if long else SHORT[s]))


def chip(v, label=None):
    if v == "nd":
        return '<span class="chip nd" title="no measurable difference">=&nbsp;no diff.</span>'
    return '<span class="chip c-%s" title="%s faster">%s&nbsp;%s</span>' % (CLS[v], e(NAME[v]), MARK[v],
                                                                       e(label or SHORT[v]))


def phrase(ratio, a, b, called=True):
    """'N.NN× lower on <system>' for a ratio a/b, or 'no measurable difference'."""
    if not called:
        return "no measurable difference"
    return "%s lower on %s" % (fx2(ratio if ratio >= 1 else 1 / ratio), SHORT[b] if ratio >= 1 else SHORT[a])


class Page:
    def __init__(self, M):
        self.M = M
        self.nb = Numbers()
        self.N = self.nb.n
        self.tips = []                 # D-433: every tooltip (data-t, title) the check reads back

    # -- numbers -------------------------------------------------------------
    def ms(self, key, v):
        return self.N(key, v, fms(v)) if v is not None else '<span class="small">&ndash;</span>'

    def p95(self, key, Qq, s):
        """D-441: a system's P95 of one query, with its count when it has fewer than N_FULL timed executions."""
        v, n = (Qq.get("p95") or {}).get(s), (Qq.get("nx") or {}).get(s) or 0
        if v is None:
            return '<span class="small">&ndash;</span>'
        return self.N(key, v, fms(v)) + ((' <span class="small">%s</span>' % self.N(key + "|n", n, "n=%d" % n))
                                         if n < N_FULL else "")

    def x(self, key, v):
        return self.N(key, v, fx2(v)) if v is not None else "&ndash;"

    def i(self, key, v):
        return self.N(key, v, "{:,}".format(int(v)))

    def gb(self, key, b):
        return self.N(key, b, "%s GB" % rhu(b / 1e9, 2)) if b is not None else "&ndash;"

    def f1(self, key, v, unit=""):
        return self.N(key, v, "%s%s" % (rhu(v, 1), unit)) if v is not None else "&ndash;"

    def rate(self, key, v):
        return self.N(key, v, "{:,}".format(int(rhu(v, 0)))) if v is not None else "&ndash;"

    def pct(self, key, v):
        return self.N(key, v, "%s%%" % rhu(v * 100, 1)) if v is not None else "&ndash;"

    def verdict(self, key, v):
        """A verdict chip; data-v is the faster system (or nd)."""
        self.nb.kv.append({"k": key, "v": v, "text": "no diff." if v == "nd" else SHORT[v]})
        return '<span class="n" data-k="%s" data-v="%s">%s</span>' % (e(key), e(v), chip(v))

    # -- pieces --------------------------------------------------------------
    def tabs(self, name, fn, views=None):
        views = VIEWS if views is None else views
        out = ['<div class="tabs" role="group" aria-label="view">']
        for i, (v, lab) in enumerate(views):
            out.append('<input type="radio" name="%s" id="%s-%s"%s><label for="%s-%s">%s</label>' % (
                name, name, v, " checked" if i == 0 else "", name, v, e(lab)))
        for v, lab in views:
            out.append('<div class="panel" data-view="%s">%s</div>' % (v, fn(v)))
        out.append("</div>")
        return "".join(out)

    def legend(self):
        if NJ == 2:
            return ('<p class="legend">%s</p>' % "".join("<span>%s</span>" % sysname(s, True) for s in SYS) +
                    '<p class="small">In the %s vs CH view, ClickHouse is job 2\'s (%s), as in report %s; '
                    'everywhere else it is job 1\'s.</p>' % (e(SHORT["gen"]), sysname("ch2"),
                                                              e(self.M["groups"]["gen"])))
        return ('<p class="legend">%s</p>' % "".join("<span>%s</span>" % sysname(s, True) for s in SYS) +
                '<p class="small">In the view of an OpenSearch system against CH, ClickHouse is that system\'s own '
                'job\'s (%s), as in its job\'s report; everywhere else it is job 1\'s.</p>' % "; ".join(
                    "%s: %s, report %s" % (e(SHORT[os_of(j)]), sysname(ch_of(j)), e(GROUPS[j]))
                    for j in range(2, NJ + 1)))

    def matrix(self, pfx):
        M = self.M
        P = M["pairs"]
        rows = []
        for r in SYS:
            cells = ["<th>%s</th>" % sysname(r)]
            for c in SYS:
                if r == c:
                    cells.append('<td class="diag">&mdash;</td>')
                    continue
                k = "%s_%s" % (r, c) if "%s_%s" % (r, c) in P else "%s_%s" % (c, r)
                p = P[k]
                inv = p["a"] != r
                g = 1 / p["geo"] if inv else p["geo"]              # medians: which side is lower (D-441)
                lo, hi = (1 / p["hi"], 1 / p["lo"]) if inv else (p["lo"], p["hi"])
                called = lo > 1 or hi < 1
                q5 = p["p95"]                                        # P95: the number shown
                g5 = 1 / q5["geo"] if inv else q5["geo"]
                lo5, hi5 = (1 / q5["hi"], 1 / q5["lo"]) if inv else (q5["lo"], q5["hi"])
                kk = "%s|mx|%s|%s" % (pfx, r, c)
                x5 = g5 if g >= 1 else 1 / g5                        # the P95 ratio of the median's lower system
                if called and x5 < 1:
                    # D-459: P95 favours the other system: both named, the P95 ratio the P95-lower system's (>= 1)
                    big = ('<span class="small">on medians lower on %s; at P95 lower on %s:</span> %s' % (
                        self.N(kk + "|side50", c if g >= 1 else r, SHORT[c if g >= 1 else r]),
                        self.N(kk + "|side95", r if g >= 1 else c, SHORT[r if g >= 1 else c]),
                        self.N(kk + "|x", 1 / x5, fx2(1 / x5))))
                elif not called and (lo5 > 1 or hi5 < 1):
                    # D-460: no side on medians, but the whole P95 interval is on one side of 1: said plainly, with
                    # the P95 ratio of the system lower at P95 (>= 1)
                    s95 = c if lo5 > 1 else r
                    y5 = g5 if lo5 > 1 else 1 / g5
                    big = ('<span class="small">no measurable difference on medians, which decide; at P95 lower on '
                           '%s:</span> %s' % (self.N(kk + "|side95", s95, SHORT[s95]), self.N(kk + "|x", y5, fx2(y5))))
                else:
                    big = ('%s <span class="small">%s</span>' % (self.N(kk + "|x", x5, fx2(x5)), "lower on " + sysname(
                        c if g >= 1 else r)) if called else '<span class="small">no measurable difference</span>')
                cnt = " &middot; ".join("%s %s" % (self.i("%s|n|%s" % (kk, v), p["count"][v]),
                                                   ("lower on " + SHORT[v]) if v != "nd" else "no diff.")
                                        for v in (r, c, "nd"))
                cells.append('<td><div class="big">%s</div><div class="sm">P95 ratio %s / %s = %s, geometric mean '
                             'over %s queries, 95%% interval %s&ndash;%s</div><div class="sm">on medians: %s</div>'
                             '</td>' % (
                                 big, e(SHORT[r]), e(SHORT[c]), self.x(kk + "|geo", g5), self.i(kk + "|q", p["n"]),
                                 self.x(kk + "|lo", lo5), self.x(kk + "|hi", hi5), cnt))
            rows.append("<tr>%s</tr>" % "".join(cells))
        head = "<tr><th class='small'>row / column</th>%s</tr>" % "".join("<th>%s</th>" % sysname(c) for c in SYS)
        return '<table class="mx">%s%s</table>' % (head, "".join(rows))

    def headline(self, pfx):
        M = self.M
        P = M["pairs"]
        lines = []
        for s in SYS:
            lines.append("<li>%s: typical hot latency %s ms (P95: geometric mean of each query's P95 over the %s "
                         "queries scored on %s)</li>" % (
                             sysname(s, True), self.f1("%s|gm|%s" % (pfx, s), M["gm95"][s]),
                             self.i("%s|three" % pfx, len(M["three"])), ALL))
        ctl = ""
        for c in CTL:
            j = JOB[c]
            sp = M["spread95"] if c == "ch2" else M["spreads95"][c]
            kp = pfx + "|sp" if c == "ch2" else "%s|sp|%s" % (pfx, c)
            ctl += ("<li>Stability control: ClickHouse timed again in job %d (%s) against job 1's timing of the same "
                    "data, over %s queries: P95 ratio geometric mean %s (job %d / job 1); median change of the P95 per "
                    "query %s, largest %s on %s.</li>" % (
                        j, sysname(c), self.i(kp + "|n", sp["n"]), self.x(kp + "|geo", sp["geo"]), j,
                        self.pct(kp + "|med", sp["med_change"]), self.x(kp + "|max", sp["max"]),
                        e(str(sp["worst"])))) if sp["n"] else (
                "<li>No ClickHouse query was scored in both jobs.</li>" if NJ == 2 else
                "<li>No ClickHouse query was scored in both job 1 and job %d.</li>" % j)
        srcs = "".join("<li>%s vs %s: %s; %s queries, noise limit &plusmn;%s.</li>" % (
            sysname(P[k]["a"]), sysname(SIDES[k][1]), e(P[k]["source"]),
            self.i("%s|pn|%s" % (pfx, k), P[k]["n"]), self.pct("%s|thr|%s" % (pfx, k), P[k]["thr"]))
            for k in PKEYS)
        return ('<p class="p95note"><b>%s</b></p><p><b>Each cell reads its row system against its column system</b>: '
                'the geometric mean over the pair\'s queries of each query\'s P95 ratio (row P95 / column P95), its '
                '95%% interval, and how many queries are lower on each side or show no measurable difference by the '
                'median rule.</p>%s<ul>%s%s</ul><p class="small">Where each pair comes from:</p><ul class="small">'
                '%s</ul>' % (P95_NOTE, self.matrix(pfx), "".join(lines), ctl, srcs))

    # -- latency -------------------------------------------------------------
    def _axis(self, vals):
        """The log axis: from the 1-2-5 step just below the smallest value to the one just above the largest."""
        vs = [v for v in vals if v]
        if not vs:
            return 1, 10
        steps = sorted(m * 10 ** k for k in range(-3, 8) for m in (1, 2, 5))
        lo = max([s for s in steps if s <= min(vs) * 0.95] or [steps[0]])
        hi = min([s for s in steps if s >= max(vs) * 1.05] or [steps[-1]])
        return lo, hi

    def _xp(self, v, lo, hi):
        return X0 + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (X1 - X0)

    def _axis_svg(self, lo, hi):
        t, out = 10 ** math.floor(math.log10(lo) + 1e-9), []
        while t <= hi * 1.0001:
            for m in (1, 2, 5):
                v = t * m
                if lo * 0.9999 <= v <= hi * 1.0001:
                    xx = self._xp(v, lo, hi)
                    lab = ("%g ms" % v) if v < 1000 else "%g s" % (v / 1000)
                    out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="%d" y2="20"/>' % (
                        xx, xx, 13 if m == 1 else 16))
                    if m == 1:              # decades labelled; 2 and 5 are ticks only
                        out.append(tick_label(xx, lab))
            t *= 10
        return '<svg viewBox="0 0 %d 20" width="%d" height="20" aria-hidden="true">%s</svg>' % (W_DOT, W_DOT,
                                                                                               "".join(out))

    def _marker(self, s, xx, y=9):
        if s not in ("ch", "opt", "gen"):
            return "<g>%s<title>%s</title></g>" % (nsys.shape_svg(SHAPE[s], "m-" + CLS[s], xx, y, 4.6), e(NAME[s]))
        if s == "ch":
            return '<rect class="m-ch" x="%.1f" y="%.1f" width="8" height="8"><title>ClickHouse</title></rect>' % (
                xx - 4, y - 4)
        if s == "opt":
            return '<circle class="m-opt" cx="%.1f" cy="%.1f" r="4.6"><title>OS-OPT</title></circle>' % (xx, y)
        # D-466: the general-engine marker is named as its system (OS-GEN on a page of two jobs)
        return '<path class="m-gen" d="M%.1f %.1f L%.1f %.1f L%.1f %.1f Z"><title>%s</title></path>' % (
            xx, y - 5.2, xx + 5, y + 4, xx - 5, y + 4, e(NAME.get("gen", "OS-GEN")))

    def _dots(self, meds, lo, hi):
        xs = {s: self._xp(v, lo, hi) for s, v in meds.items() if v}
        rng = ('<line class="rng" x1="%.1f" x2="%.1f" y1="9" y2="9"/>' % (min(xs.values()), max(xs.values()))
               if len(xs) > 1 else "")
        grid = "".join('<line class="grid" x1="%.1f" x2="%.1f" y1="0" y2="18"/>' % (self._xp(t, lo, hi),
                                                                                  self._xp(t, lo, hi))
                       for t in (10 ** k for k in range(int(round(math.log10(lo))), int(round(math.log10(hi))) + 1)))
        body = grid + rng + "".join(self._marker(s, xs[s]) for s in reversed(SYS) if s in xs)
        return '<svg viewBox="0 0 %d 18" width="%d" height="18" role="img" aria-label="%s">%s</svg>' % (
            W_DOT, W_DOT, e(", ".join("%s %s ms" % (NAME[s], fms(v)) for s, v in meds.items() if v)), body)

    def _bar(self, k, c, lim):
        """Diverging ratio bar on a log axis centred on 1 (a/b); its colour is the faster system's."""
        cx = W_DOT / 2
        ll = math.log10(lim)
        sc = (W_DOT / 2 - 10) / ll

        def px(r):
            return cx + max(-ll, min(ll, math.log10(r))) * sc if r > 0 else cx
        r, lo, hi = c["ratio"], c["lo"], c["hi"]
        x0, x1 = sorted((cx, px(r)))
        cls = "b-" + (CLS[c["faster"]] if c["faster"] != "nd" else "nd")
        return ('<svg viewBox="0 0 %d 18" width="%d" height="18" aria-hidden="true"><line class="ax" x1="%.1f" '
                'x2="%.1f" y1="0" y2="18"/><rect class="%s" x="%.1f" y="4" width="%.1f" height="10"/><line '
                'class="rng" x1="%.1f" x2="%.1f" y1="9" y2="9"/></svg>' % (W_DOT, W_DOT, cx, cx, cls, x0,
                                                                         max(x1 - x0, 1), px(lo), px(hi)))

    def _level(self, q):
        return next((x for x in self.M["queries"][q]["cats"] if x.startswith("lvl")), None)

    def _sorted(self, qs):
        """Queries by level (the catalog's level order), then id."""
        order = {c: i for i, (c, _) in enumerate(self.M["levels"])}
        return sorted(qs, key=lambda q: (order.get(self._level(q), len(order)), qkey(q)))

    def _rax(self, lim):
        """The ticks of the diverging ratio axis (1/lim .. 1 .. lim)."""
        cx, ll = W_DOT / 2, math.log10(lim)
        sc = (W_DOT / 2 - 10) / ll
        out = []
        for t in (1 / 10, 1 / 5, 1 / 2, 1, 2, 5, 10, 20):
            if abs(math.log10(t)) <= ll + 1e-9:
                xx = cx + math.log10(t) * sc
                lab = ("%g" % t) if t >= 1 else "1/%g" % (1 / t)
                out.append('<line class="grid" x1="%.1f" x2="%.1f" y1="14" y2="20"/>%s' % (
                    xx, xx, tick_label(xx, lab + "\u00d7")))
        return '<svg viewBox="0 0 %d 20" width="%d" height="20" aria-hidden="true">%s</svg>' % (W_DOT, W_DOT,
                                                                                               "".join(out))

    def _groups(self, qs):
        lv = dict(self.M["levels"])
        out, cur = [], object()
        for q in self._sorted(qs):
            c = next((x for x in self.M["queries"][q]["cats"] if x.startswith("lvl")), None)
            if c != cur:
                out.append(("grp", c, lv.get(c, c) if c else "Other queries"))
                cur = c
            out.append(("q", q, None))
        return out

    def latency(self, pfx, full=False):
        M = self.M
        Q = M["queries"]
        rows_q = [q for q in M["order"]]

        def view(v):
            if v == "all":
                ext = []
                for q in rows_q:
                    for s in SYS:
                        st = D.qstats((Q[q].get("ms") or {}).get(s))
                        if st:
                            ext += [st["p10"], st["p99"]]
                lo, hi = self._axis(ext or [Q[q]["med"][s] for q in rows_q for s in SYS])
                if any((D.hot_failures(M, q, s) or {}).get("kinds", {}).get("timeout") for q in rows_q for s in SYS):
                    lo, hi = self._axis([lo * 1.06, hi / 1.06, D.timeout_ms(M)])     # D-436: the timeout on the axis
                ax = D.lane_axis(lo, hi)
                pw = {"opt_ch": 92, "gen_ch": 92, "gen_opt": 96}
                cols = ('<colgroup><col style="width:220px"><col style="width:396px">%s%s%s</colgroup>' % (
                    '<col style="width:74px">' * len(SYS), "".join('<col style="width:%dpx">' % pw.get(k, 92)
                                                                   for k in PKEYS),
                    '<col style="width:66px">' * len(CTL)))

                def ph(k):
                    a, b = PAIR_OF[k]
                    sm = "P95, job %d's CH" % JOB[a] if b == "ch" and JOB[a] > 1 else "P95"
                    return "<th>%s / %s<br><span class=small>%s</span></th>" % (SHORT[a], SHORT[b], sm)
                head = ("<thead><tr><th>query</th><th>%s</th>%s%s%s</tr></thead>" % (
                    ax, "".join("<th>%s P95 ms</th>" % sysname(s) for s in SYS), "".join(ph(k) for k in PKEYS),
                    "".join("<th>CH job %d / job 1<br><span class=small>(P95 control)</span></th>" % JOB[c]
                            for c in CTL)))
                body = []
                for kind, q, lab in self._groups(rows_q):
                    if kind == "grp":                 # D-435: the scale again on every level row
                        body.append('<tr class="grp"><td>%s</td><td class="lanes">%s</td><td colspan="%d"></td></tr>'
                                    % (e(lab), ax, len(SYS) + len(PKEYS) + len(CTL)))
                        continue
                    x = Q[q]
                    note = ""
                    if x["unscored"]:
                        note = '<br><span class="small">unscored catalog query</span>'
                    elif x["out"]:
                        note = '<br><span class="small">not scored on %s</span>' % ", ".join(
                            SHORT[s] for s in x["out"] if s not in CTL)
                    meds = {s: x["p95"][s] for s in SYS if x["p95"].get(s) is not None and s not in x["out"]}
                    best = min(meds, key=meds.get) if len(meds) > 1 else None
                    cells = ['<td class="qn">%s %s%s</td>' % (D.qlink(q), e(x["title"] or ""), note),
                             '<td class="lanes">%s</td>' % D.lanes(self, pfx, q, lo, hi)]
                    cells += ['<td class="n">%s%s%s</td>' % ("<b>" if s == best else "", self.p95(
                        "%s|q|%s|p95|%s" % (pfx, q, s), x, s), "</b>" if s == best else "") for s in SYS]
                    for k in PKEYS:
                        c = x["cmp"].get(k)
                        cells.append('<td class="n">%s<br>%s</td>' % (
                            self.x("%s|q|%s|%s|r95" % (pfx, q, k), c["p95"]["ratio"]),
                            self.verdict("%s|q|%s|%s|v" % (pfx, q, k), c["faster"])) if c else
                            '<td class="small">not paired</td>')
                    for c in CTL:
                        f = "spread95" if c == "ch2" else "spread95_" + c
                        kk = "%s|q|%s|sp95" % (pfx, q) if c == "ch2" else "%s|q|%s|sp95|%s" % (pfx, q, c)
                        cells.append('<td class="n">%s</td>' % (self.x(kk, x[f]) if x.get(f) is not None
                                                                else "&ndash;"))
                    body.append('<tr%s>%s</tr>' % (' class="out"' if x["unscored"] or (
                        x["out"] and any(s in x["out"] for s in SYS)) else "", "".join(cells)))
                return ('%s<p class="small">One row per query, grouped by query level; lanes from top: %s. The '
                        'numbers are each system\'s P95 of its timed executions (n=... when fewer than %d), the '
                        'lowest of the scored systems in bold. A ratio is the first system\'s P95 over the second\'s; '
                        'its mark is the verdict, decided on medians (the faster system, or no measurable '
                        'difference).</p><div class="tw"><table class="lat">%s%s<tbody>%s</tbody></table></div>' % (
                            D.lanes_legend(), ", ".join(sysname(s) for s in SYS), N_FULL, cols, head, "".join(body)))
            a, b = PAIR_OF[v]
            bb = SIDES[v][1]
            P = M["pairs"][v]
            qs = [q for q in rows_q if v in Q[q]["cmp"]]
            ext = sorted(max(Q[q]["cmp"][v]["p95"]["ratio"], 1 / Q[q]["cmp"][v]["p95"]["ratio"]) for q in qs)
            # the axis spans the 90th-percentile ratio (at least 2x, at most 30x); larger ratios are clipped and
            # their numbers stay in the row
            lim = max(2.0, min(30.0, ext[int(math.ceil(0.9 * len(ext))) - 1] * 1.1)) if ext else 2.0
            body = []
            for kind, q, lab in self._groups(qs):
                if kind == "grp":
                    body.append('<tr class="grp"><td colspan="7">%s</td></tr>' % e(lab))
                    continue
                c = Q[q]["cmp"][v]
                c5 = c["p95"]
                kk = "%s|p|%s|%s" % (pfx, v, q)
                body.append("<tr><td>%s %s</td><td class='dot'>%s</td><td class=n>%s</td><td class=n>%s</td>"
                            "<td class=n>%s</td><td class=n>%s&ndash;%s</td><td>%s</td></tr>" % (
                                D.qlink(q), e(Q[q]["title"] or ""), self._bar(v, dict(c5, faster=c["faster"]), lim),
                                self.p95(kk + "|a", Q[q], a), self.p95(kk + "|b", Q[q], bb),
                                self.x(kk + "|r95", c5["ratio"]), self.x(kk + "|lo95", c5["lo"]),
                                self.x(kk + "|hi95", c5["hi"]), self.verdict(kk + "|v", c["faster"])))
            left = '%s faster &larr;' % sysname(a)
            right = '&rarr; %s faster' % sysname(bb)
            P5 = P["p95"]
            med_called = P["n"] and (P["lo"] > 1 or P["hi"] < 1)
            # D-459: the side the median rule finds lower, and the P95 side when it is the other one
            s50 = bb if P["n"] and P["geo"] >= 1 else a
            s95 = (a if P5["geo"] < 1 else bb) if P["n"] and P5.get("geo") and P5["geo"] != 1 else s50
            # D-460: no side on medians while the whole P95 interval is on one side of 1
            nd95 = (bb if P5["lo"] > 1 else a) if P["n"] and not med_called and P5.get("lo") and (
                P5["lo"] > 1 or P5["hi"] < 1) else None
            ov = ("Overall: P95 ratio %s / %s = %s (geometric mean, 95%% interval %s&ndash;%s) over %s queries; by "
                  "the median rule %s%s." % (
                      e(SHORT[a]), e(SHORT[bb]), self.x("%s|po|%s|geo" % (pfx, v), P5["geo"]),
                      self.x("%s|po|%s|lo" % (pfx, v), P5["lo"]), self.x("%s|po|%s|hi" % (pfx, v), P5["hi"]),
                      self.i("%s|po|%s|n" % (pfx, v), P["n"]),
                      ("lower on " + e(SHORT[bb] if P["geo"] >= 1 else SHORT[a])) if med_called and s95 == s50 else
                      ("lower on " + self.N("%s|po|%s|side50" % (pfx, v), s50, SHORT[s50])) if med_called else
                      "no measurable difference",
                      ("; at P95 lower on %s" % self.N("%s|po|%s|side95" % (pfx, v), s95, SHORT[s95]))
                      if med_called and s95 != s50 else
                      ("; at P95 lower on %s" % self.N("%s|po|%s|side95" % (pfx, v), nd95, SHORT[nd95]))
                      if nd95 else "")) if P["n"] else "No query is paired."
            return ('<p>%s</p><p class="small">%s. Bars: the P95 ratio %s / %s on a log axis centred on 1 (%s %s), '
                    'clipped at %s&times;; the thin line is its 95%% interval; the bar takes the colour of the system '
                    'the median rule finds faster, grey when there is no measurable difference.</p><table><tr>'
                    '<th>query</th><th>%s</th><th>%s P95 ms</th><th>%s P95 ms</th><th>P95 ratio</th><th>95%% '
                    'interval</th><th>verdict (medians)</th></tr>%s</table>'
                    % (ov, e(P["source"]), e(SHORT[a]), e(SHORT[bb]), left, right, rhu(lim, 1),
                       '<span class="small">%s faster &larr; 1 &rarr; %s faster</span>%s' % (
                           e(SHORT[a]), e(SHORT[bb]), self._rax(lim)),
                       sysname(a), sysname(bb), "".join(body)))
        return self.tabs(pfx + "-lat", view)

    def detail(self, pfx):
        """Full view: every system's TC-SER-01 round figures per query (both jobs)."""
        M = self.M
        Q = M["queries"]
        rows = []
        for q in self._sorted(M["order"]):
            for s in SYS4:
                r = Q[q]["rounds"].get(s)
                if not r:
                    continue
                kk = "%s|d|%s|%s" % (pfx, q, s)
                rows.append("<tr><td>%s</td><td>%s</td><td>job %d</td>%s<td class=n>%s</td></tr>" % (
                    D.qlink(q), sysname(s), JOB[s], "".join(
                        "<td class=n>%s</td>" % (self.ms("%s|%s" % (kk, f), r.get(f)) if r.get(f) is not None
                                                  else "&ndash;") for f in ("p50", "p90", "p99", "max")),
                    self.i(kk + "|n", r.get("n") or 0) + " / " + self.i(kk + "|errors", r.get("errors") or 0)))
        return ("<h3>Every system's round figures per query</h3><p class='small'>TC-SER-01 round 1 of each job as its "
                "merged report holds it: percentiles of the timed executions, their number and the failed ones.</p>"
                "<table><tr><th>query</th><th>system</th><th>job</th><th>p50 ms</th><th>p90 ms</th><th>p99 ms</th>"
                "<th>max ms</th><th>executions / errors</th></tr>%s</table>" % "".join(rows))

    def ingest_detail(self, pfx):
        M = self.M
        rows = []
        for s in SYS4:
            tm = (M["load"].get(s) or {}).get("timings") or {}
            for t, v in sorted(tm.items()):
                kk = "%s|it|%s|%s" % (pfx, s, t)
                rows.append("<tr><td>%s</td><td>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
                    sysname(s), e(t), self.f1(kk + "|q", v.get("time_to_queryable_s"), " s"),
                    self.f1(kk + "|st", v.get("time_to_settled_s"), " s")))
        cal = []
        for s in SYS4:
            c = M["cal"].get(s)
            if c:
                kk = "%s|cal|%s" % (pfx, s)
                cal.append("<tr><td>%s</td>%s<td class=n>%s</td></tr>" % (sysname(s), "".join(
                    "<td class=n>%s</td>" % self.ms("%s|%s" % (kk, f), c.get(f)) for f in ("p50", "p90", "p99")),
                    self.i(kk + "|n", c.get("n") or 0)))
        return ("<h3>Time to queryable and settled after the load</h3><table><tr><th>system</th><th>target</th>"
                "<th>queryable after</th><th>settled after</th></tr>%s</table><h3>Request-path calibration "
                "(TC-CAL-01)</h3><p class='small'>The round trip of a trivial request to each system, before the "
                "timed tests.</p><table><tr><th>system</th><th>p50 ms</th><th>p90 ms</th><th>p99 ms</th>"
                "<th>requests</th></tr>%s</table>" % ("".join(rows), "".join(cal)))

    # -- query sets ----------------------------------------------------------
    def sets(self, pfx):
        M = self.M
        rows = []
        for s in SYS4:
            for q, (code, det) in sorted(M["left"][s].items(), key=lambda kv: qkey(kv[0])):
                if code == "failed":
                    d = "; ".join("%s: %s of %s failed (%s)%s" % (
                        f.get("test") or "test not recorded", f.get("failed"), f.get("total"),
                        ", ".join("%s %s" % (k, v) for k, v in (f.get("kinds") or {}).items()) or "kind not recorded",
                        (" &ndash; " + e("; ".join(f.get("reasons") or []))) if f.get("reasons") else "")
                        for f in det or [])
                else:
                    d = e(str(det)) if det else ""
                rows.append("<tr><td>%s</td><td>%s</td><td>job %d</td><td>%s</td><td>%s</td></tr>" % (
                    sysname(s), D.qlink(q), JOB[s], e(OUT_TEXT[code]), d))
        n = "".join("<li>%s: %s queries scored</li>" % (sysname(s), self.i("%s|sc|%s" % (pfx, s), len(M["scored"][s])))
                    for s in SYS4)
        return ('<p>A system scores a query unless one of the reasons below applies; a pair uses the queries scored '
                'on both of its systems and the ' + ALL.replace(" ", "-") + ' rows the queries scored on ' + ALL + ' (%s). Unscored '
                'catalog queries (%s) are shown but never scored.</p><ul>%s</ul>%s' % (
                    self.i(pfx + "|sc|three", len(M["three"])), e(", ".join(M["unscored"])) or "none", n,
                    "<table><tr><th>system</th><th>query</th><th>from</th><th>reason</th><th>detail</th></tr>%s</table>"
                    % "".join(rows) if rows else "<p>No query is left out on any system.</p>"))

    # -- storage and load ----------------------------------------------------
    def _hbars(self, pfx, vals, fmt_key, unit_fn):
        """Horizontal bars, one per system, values labelled."""
        vs = [v for v in vals.values() if v]
        if not vs:
            return ""
        mx = max(vs)
        out = []
        for i, (s, v) in enumerate(vals.items()):
            w = 0 if not v else v / mx * 300
            out.append('<g transform="translate(0,%d)"><text x="0" y="13" class="ql">%s %s</text>%s</g>' % (
                i * 22, MARK[s], e(SHORT[s]), ('<rect class="b-%s" x="110" y="3" width="%.1f" height="14"/>'
                                               '<text x="%.1f" y="14">%s</text>' % (CLS[s], w, 116 + w,
                                                                                   e(unit_fn(v)))) if v else
                '<text x="110" y="14">not measured</text>'))
        return '<svg viewBox="0 0 560 %d" width="560" height="%d" role="img" aria-label="%s">%s</svg>' % (
            22 * len(vals), 22 * len(vals), e("; ".join("%s %s" % (NAME[s], unit_fn(v) if v else "not measured")
                                                       for s, v in vals.items())), "".join(out))

    def _ratios(self, pfx, tag, vals, word_lo, word_hi):
        """Each pair of systems: the ratio of their values and which side is better by how much."""
        ks = list(vals)
        rows = []
        for i, a in enumerate(ks):
            for b in ks[i + 1:]:
                if vals[a] and vals[b]:
                    r = vals[a] / vals[b]
                    best = (b if r > 1 else a) if word_lo else (a if r > 1 else b)
                    rows.append("<li>%s vs %s: %s / %s = %s, %s %s on %s</li>" % (
                        sysname(a), sysname(b), e(SHORT[a]), e(SHORT[b]),
                        self.x("%s|%s|r|%s|%s" % (pfx, tag, a, b), r),
                        self.x("%s|%s|x|%s|%s" % (pfx, tag, a, b), max(r, 1 / r)), e(word_lo or word_hi),
                        sysname(best)))
        return "<ul class='small'>%s</ul>" % "".join(rows)

    def storage(self, pfx, full=False):
        M = self.M
        S = M["storage"]

        def view(v):
            ss = VIEW_SYS[v]
            vals = {s: S[s]["total_bytes"] for s in ss}
            same = "" if v == "all" or PAIR_OF[v][1] != "ch" or JOB[PAIR_OF[v][0]] == 1 else (
                '<p class="small">Job %d did not load ClickHouse again; its ClickHouse storage reading is of job '
                '1\'s data.</p>' % JOB[PAIR_OF[v][0]])
            tg = sorted({t for s in ss for t in S[s]["targets"]})
            rows = "".join("<tr><td>%s</td>%s</tr>" % (e(t), "".join(
                "<td class=n>%s</td><td class=n>%s</td><td class=n>%s</td>" % (
                    self.N("%s|st|%s|%s|%s|gb" % (pfx, v, s, t), S[s]["targets"][t]["gb"],
                           "%s GB" % rhu(S[s]["targets"][t]["gb"], 3)) if t in S[s]["targets"] else "&ndash;",
                    self.f1("%s|st|%s|%s|%s|bpr" % (pfx, v, s, t), S[s]["targets"][t].get("bytes_per_row"))
                    if t in S[s]["targets"] else "&ndash;",
                    self.x("%s|st|%s|%s|%s|pq" % (pfx, v, s, t), S[s]["targets"][t].get("ratio_vs_parquet"))
                    if t in S[s]["targets"] else "&ndash;") for s in ss)) for t in tg)
            head = "<tr><th>target</th>%s</tr>" % "".join(
                "<th>%s GB</th><th>bytes/row</th><th>vs Parquet</th>" % sysname(s) for s in ss)
            return ("%s%s<p class='small'>Stored data (TC-STO-01: OpenSearch live segments, ClickHouse active "
                    "parts, D-467), lower is smaller. Ratios of the totals:</p>%s"
                    "<table>%s%s</table>" % (
                        same, self._hbars(pfx, vals, None, lambda b: "%s GB" % rhu(b / 1e9, 2)),
                        self._ratios(pfx, "sto|" + v, vals, "smaller", None), head, rows))
        return self.tabs(pfx + "-sto", view)

    def append_only(self):
        """D-446: the systems whose load ran with append-only indices (a rerun's load-setting override). D-458: a
        load whose setting is its job's own (D-455) is named as such."""
        st = lambda s: self.M["storage"].get(s) or {}     # noqa: E731
        if not any(st(s).get("append_only_job") for s in SYS4):
            ao = ["%s, round %s" % (sysname(s), ", ".join(str(r) for r in st(s)["append_only"]))
                  for s in SYS4 if st(s).get("append_only")]
            return ("<p class='small'><b>Append-only indices (D-446):</b> %s ran with index.append_only.enabled true "
                    "(a rerun's load-setting override): such an index takes no update, delete or custom document id, "
                    "and keeps no soft deletes or version tracking, so its stored bytes are not those of an index "
                    "loaded with the job's own settings.</p>" % "; ".join(ao)) if ao else ""
        ao = ["%s, round %s (%s)" % (sysname(s), r, "the job's own load settings, D-455"
                                     if r in (st(s).get("append_only_job") or []) else "a rerun's load-setting override")
              for s in SYS4 for r in st(s).get("append_only") or []]
        return ("<p class='small'><b>Append-only indices (D-446):</b> %s ran with index.append_only.enabled true: such "
                "an index takes no update, delete or custom document id, and keeps no soft deletes or version "
                "tracking, so its stored bytes are not those of an index loaded without that setting.</p>"
                % "; ".join(ao))

    def load(self, pfx):
        M = self.M
        L = M["load"]

        def view(v):
            ss = [s for s in VIEW_SYS[v]]
            vals = {s: (L[s] or {}).get("rows_per_s") for s in ss}
            rows = "".join("<tr><td>%s</td><td>job %d</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td>"
                           "</tr>" % (sysname(s), JOB[s], self.i("%s|ld|%s|%s|rows" % (pfx, v, s), L[s]["rows"]),
                                      self.f1("%s|ld|%s|%s|sec" % (pfx, v, s), L[s]["seconds"], " s"),
                                      self.rate("%s|ld|%s|%s|rate" % (pfx, v, s), L[s]["rows_per_s"]))
                           if L[s] else "<tr><td>%s</td><td>job %d</td><td colspan=3>not loaded in this job "
                           "(it keeps job 1's data)</td></tr>" % (sysname(s), JOB[s]) for s in ss)
            return ("%s<p class='small'>Load rate (TC-ING-01, rows per second; higher is faster). Ratios of the "
                    "rates:</p>%s<table><tr><th>system</th><th>job</th><th>rows</th><th>duration</th>"
                    "<th>rows/s</th></tr>%s</table>" % (
                        self._hbars(pfx, {s: x for s, x in vals.items()}, None,
                                    lambda r: "{:,} rows/s".format(int(rhu(r, 0)))),
                        self._ratios(pfx, "ld|" + v, {s: x for s, x in vals.items()}, None, "faster load"), rows))
        return self.tabs(pfx + "-ld", view) + self.load_errors(pfx)

    def _one_load(self, s, r, v, kk, label):
        """One load's errors (one attempt of one system and round): per target the groups, then the failed requests."""
        out = []
        wr = v.get("with_retries")
        stop = v.get("http_at_stop")
        out.append("<p><b>%s, job %d, round %s%s</b> (load %s)%s%s</p>" % (
            sysname(s), JOB[s], e(str(r)), (", " + e(label)) if label else ", current attempt",
            e(str(v.get("status"))), (", with retries: %s bulks re-sent, %s items re-sent" % (
                self.i(kk + "|wr|b", wr.get("bulks_resent") or 0),
                self.i(kk + "|wr|i", wr.get("items_resent_total") or 0))) if wr else "",
            "; the nodes' HTTP connections at the stop are recorded (the job's two-system full report, %s, "
            "shows them)" % e(str(v.get("evidence") or "")) if stop else ""))
        for t, tv in sorted((v.get("targets") or {}).items()):
            kt = "%s|%s" % (kk, t)
            g = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td class=n>%s</td><td>%s</td><td>%s</td>"
                        "<td class=n>%s</td><td class=n>%s</td><td class=n>%s</td><td class=n>%s</td>"
                        "<td><code>%s</code></td></tr>" % (
                            e(str(x.get("kind"))), e(str(x.get("status"))), e(str(x.get("type"))),
                            self.i("%s|g%d|count" % (kt, i), x.get("count") or 0), e(str(x.get("first"))),
                            e(str(x.get("last"))), self.i("%s|g%d|resent" % (kt, i), x.get("resent") or 0),
                            self.i("%s|g%d|acc" % (kt, i), x.get("accepted_after_resend") or 0)
                            if x.get("accepted_after_resend") is not None else "not recorded",
                            self.i("%s|g%d|unres" % (kt, i), x.get("unresolved") or 0),
                            self.i("%s|g%d|nst" % (kt, i), x.get("not_stored") or 0),
                            e((x.get("example") or "-")[:300])) for i, x in enumerate(tv.get("groups") or []))
            q = "".join("<tr><td>%s</td><td>%s</td><td class=n>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                        "<td>%s</td><td class=n>%s</td><td>%s</td><td><code>%s</code></td></tr>" % (
                            e(str(x.get("client"))), e(str(x.get("started_utc"))),
                            self.f1("%s|r%d|el" % (kt, i), x.get("elapsed_ms"))
                            if x.get("elapsed_ms") is not None else "-", e(str(x.get("http_status"))),
                            e(str(x.get("file"))), e(str(x.get("bulk"))), e(str(x.get("attempt"))),
                            self.i("%s|r%d|cnt" % (kt, i), x.get("count") or 0), e(str(x.get("outcome"))),
                            e((x.get("error") or "-")[:200]))
                        for i, x in enumerate(tv.get("requests") or []))
            more = (tv.get("requests_total") or 0) - len(tv.get("requests") or [])
            out.append("<p class='small'>Target %s</p><table><tr><th>kind</th><th>HTTP / item status</th>"
                       "<th>error type</th><th>count</th><th>first (UTC)</th><th>last (UTC)</th><th>re-sent</th>"
                       "<th>accepted after re-send</th><th>unresolved</th><th>not stored</th><th>example as the client "
                       "recorded it</th></tr>%s</table>%s%s" % (
                           e(t), g, ("<table><tr><th>client</th><th>started (UTC)</th><th>elapsed ms</th><th>HTTP</th>"
                                     "<th>file</th><th>bulk</th><th>attempt</th><th>documents</th><th>outcome</th>"
                                     "<th>error as the client recorded it</th></tr>%s</table>" % q) if q else "",
                           ("<p class='small'>%s more failed requests are in the per-item list %s.</p>" % (
                               self.i(kt + "|more", more), e(str(v.get("evidence") or "")))) if more > 0 else ""))
        return "".join(out)

    def load_errors(self, pfx):
        """Every load error the two documents hold, both jobs, every system, round, attempt and target (D-176,
        D-427): the current attempt's, then each earlier attempt's."""
        M = self.M
        out = []
        for s in SYS4:
            LE = M["load_errors"].get(s) or {}
            rounds = sorted(set(LE.get("current") or {}) | set(LE.get("earlier") or {}), key=lambda x: int(x))
            for r in rounds:
                v = (LE.get("current") or {}).get(r)
                if v:
                    out.append(self._one_load(s, r, v, "%s|le|%s|%s" % (pfx, s, r), None))
                for x in sorted((LE.get("earlier") or {}).get(r) or [], key=lambda y: int(y.get("attempt") or 0)):
                    lab = "earlier attempt a%s, %s, %s to %s, failed gates %s" % (
                        x.get("attempt"), x.get("status"), x.get("started") or "?", x.get("ended") or "?",
                        ", ".join(x.get("gates_failed") or []) or "none")
                    out.append(self._one_load(s, r, x, "%s|lee|%s|%s|%s" % (pfx, s, r, x.get("attempt")), lab))
        from .campaign_tests import override_text
        src = lambda s: (M["load_errors"].get(s) or {}).get("override_source") or {}      # noqa: E731  D-458
        ovs = [(s, r, ov) for s in SYS4
               for r, ov in sorted(((M["load_errors"].get(s) or {}).get("override") or {}).items())]
        rr = ["%s, round %s: %s" % (sysname(s), e(str(r)), e(override_text(ov))) for s, r, ov in ovs
              if src(s).get(r) != "job"]
        jb = ["%s, round %s: %s" % (sysname(s), e(str(r)), e(override_text(ov, "job"))) for s, r, ov in ovs
              if src(s).get(r) == "job"]
        ovp = ('<p><b>Load settings changed for a rerun (D-437):</b> %s. Every other load setting is the job\'s own; '
               'the row check (G-03) still decides whether a re-sent bulk was stored twice.</p>' % "; ".join(rr)
               ) if rr else ""
        if jb:
            ovp += ('<p><b>Load settings set for the job (D-455):</b> %s. Every load of the job ran with them from its '
                    'first attempt; every other load setting is the frozen loader setting; the row check (G-03) still '
                    'decides whether a re-sent bulk was stored twice.</p>' % "; ".join(jb))
        from ..loadapplied import not_applied_text                    # D-448
        nas = [(s, r, dict(st, source="job") if src(s).get(r) == "job" else st)
               for s in SYS4
               for r, st in sorted(((M["load_errors"].get(s) or {}).get("not_applied") or {}).items())]
        for job, head in ((False, "Load settings requested for a rerun but not applied (D-448):"),
                          (True, "Load settings set for the job but not applied (D-448):")):
            part = ["%s, %s" % (sysname(s), e(not_applied_text(st, override_text, "round %s" % r)))
                    for s, r, st in nas if (st.get("source") == "job") == job]
            if part:
                ovp += '<p><b>%s</b> %s</p>' % (head, " ".join(part))
        att = "".join("<li>Job %d (%s): %s</li>" % (j, e(GROUPS[j]), e("; ".join(
            "attempt %s %s to %s, %s%s" % (a.get("attempt"), a.get("start"), a.get("end"), a.get("outcome"),
                                          " (current)" if a.get("current") else "") for a in M["attempts"][j])) or
            "no attempt recorded") for j in range(1, NJ + 1))
        sup = "".join("<li>Job %d: %d superseded run(s) recorded%s</li>" % (j, len(M["superseded"][j]), (
            ": " + e("; ".join(str(x.get("run") or x) for x in M["superseded"][j]))) if M["superseded"][j] else "")
            for j in range(1, NJ + 1))
        rr = M.get("reruns") or {}             # D-462: the earlier attempts of units rerun in place, not scored
        sup += "".join("<li>Job %s (%s), unit reruns: %s</li>" % (j, e(GROUPS[int(j)]), e("; ".join(
            "round %s %s on %s, attempt a%s %s, %s to %s, gates failed %s (%s; a%s is scored)" % (
                x.get("round"), x.get("test") or x.get("unit"), {"os": "OpenSearch", "ch": "CH"}.get(
                    x.get("system"), x.get("system")), x.get("attempt"), x.get("status"),
                x.get("started") or "?", x.get("ended") or "?", ", ".join(x.get("gates_failed") or []) or "none",
                x.get("why"), x.get("current")) for x in rr[j]))) for j in sorted(rr, key=int) if rr[j])
        return ('<h3>Load errors, %s</h3><p class="small">Every item and whole-bulk error of every load the %s '
                'merged reports hold: each load\'s current attempt, then every earlier attempt of the same load unit '
                '(rerun in place; only the current attempt is scored), each grouped by kind, status and type with '
                'what happened to them, then each failed request. The attempts of each job and any superseded '
                'runs:</p><ul class="small">%s%s</ul>%s%s' % (
                    jobs_word(), "two" if NJ == 2 else str(NJ), att, sup, ovp, "".join(out) or (
                        "<p>No load of either job recorded an error.</p>" if NJ == 2 else
                        "<p>No load of any job recorded an error.</p>")))

    # -- first run, window ---------------------------------------------------
    def first_run(self, pfx, full):
        M = self.M
        F = M["first"]

        def view(v):
            ss = VIEW_SYS[v]
            qs = [q for q in M["order"] if all(F[s].get(q) is not None for s in ss)]
            g = {s: math.exp(sum(math.log(F[s][q]) for q in qs) / len(qs)) if qs else None for s in ss}
            line = "; ".join("%s %s ms" % (sysname(s), self.f1("%s|fr|%s|gm|%s" % (pfx, v, s), g[s])) for s in ss)
            body = ""
            if full:
                body = "<table><tr><th>query</th>%s</tr>%s</table>" % (
                    "".join("<th>%s ms</th>" % sysname(s) for s in ss),
                    "".join("<tr><td>%s</td>%s</tr>" % (D.qlink(q), "".join(
                        "<td class=n>%s</td>" % self.ms("%s|fr|%s|%s|%s" % (pfx, v, q, s), F[s][q]) for s in ss))
                        for q in qs))
            return ("<p>First execution of each query on a fresh connection (TC-SER-02), geometric mean over the %s "
                    "queries every shown system ran: %s.</p>%s" % (
                        self.i("%s|fr|%s|n" % (pfx, v), len(qs)), line, body))
        return self.tabs(pfx + "-fr", view)

    def window(self, pfx, full):
        M = self.M
        Wd = M["window"]
        qs = sorted({q for s in SYS for q in Wd[s]}, key=qkey)
        if not qs:
            return "<p>Not run at this tier (TC-WIN-01 is not in either job's plan).</p>"
        figs = []
        for q in qs:
            pts = {s: Wd[s].get(q) for s in SYS if Wd[s].get(q)}
            vs = [p[1] for v in pts.values() for p in v]
            lo, hi = min(vs), max(vs)
            lo, hi = lo / 1.15, hi * 1.15
            n = max(len(v) for v in pts.values())

            def xy(i, val):
                return 30 + i * (200 / max(n - 1, 1)), 110 - (math.log(val) - math.log(lo)) / (
                    math.log(hi) - math.log(lo)) * 100
            paths = []
            for s, v in pts.items():
                d = " ".join("%s%.1f %.1f" % ("M" if j == 0 else "L", *xy(p[0], p[1])) for j, p in enumerate(v))
                paths.append('<path class="ln-%s" d="%s"/>' % (CLS[s], d))
                for p in v:
                    paths.append(self._marker(s, *xy(p[0], p[1])))
            figs.append('<figure><svg viewBox="0 0 240 125" width="240" height="125" role="img" aria-label="%s">'
                        '<line class="ax" x1="30" x2="230" y1="112" y2="112"/><text x="2" y="12">%s ms</text>'
                        '<text x="2" y="110">%s</text>%s</svg><figcaption><b>%s</b> %s</figcaption></figure>' % (
                            e("%s time-range scaling" % q), e(fms(hi / 1.15)), e(fms(lo * 1.15)), "".join(paths),
                            D.qlink(q), e(M["queries"].get(q, {}).get("title") or "")))
        tbl = ""
        if full:
            rows = []
            for q in qs:
                for s in SYS:
                    for p in Wd[s].get(q) or []:
                        rows.append("<tr><td>%s</td><td>%s</td><td class=n>%s</td><td class=n>%s</td></tr>" % (
                            D.qlink(q), sysname(s), e(str(p[0])), self.ms("%s|win|%s|%s|%s" % (pfx, q, s, p[0]), p[1])))
            tbl = "<table><tr><th>query</th><th>system</th><th>step</th><th>median ms</th></tr>%s</table>" % (
                "".join(rows))
        return ('<p class="small">TC-WIN-01: each query\'s median at the plan\'s widening time ranges (steps 0 to the '
                'widest, left to right), one small chart per query on a log latency axis, the %s systems in their '
                'colours and markers (%s dashed).</p><div class="sm-grid">%s</div>%s' % (
                    "three" if NJ == 2 else str(NJ + 1), e(SHORT["gen"]) if NJ == 2 else
                    "every OpenSearch system after job 1's", "".join(figs), tbl))

    # -- answers, settings, systems -----------------------------------------
    def answers(self, pfx):
        M = self.M
        rows = []
        for j, s in enumerate(OS, 1):
            for t in ("TC-VAL-01", "TC-VAL-02"):
                a = M["answers"][j].get(t)
                if not a:
                    rows.append("<tr><td>%s</td><td>%s</td><td colspan=3>not run</td></tr>" % (sysname(s), t))
                    continue
                cnt = ", ".join("%s %s" % (k, self.i("%s|ans|%d|%s|%s" % (pfx, j, t, k), v))
                                for k, v in sorted((a.get("counts") or {}).items()))
                bo = "; ".join("%s: %s" % (k, ", ".join(v)) for k, v in sorted((a.get("by_outcome") or {}).items())
                               if v)
                rows.append("<tr><td>%s against ClickHouse (job %d)</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    sysname(s), j, t, cnt, e(bo)))
        return ("<p class='small'>Each job compared its OpenSearch answers with ClickHouse's on the same data; "
                "ClickHouse's data is the same in " + ("both jobs" if NJ == 2 else "every job") + ".</p><table><tr>"
                "<th>check</th><th>test</th><th>counts</th>"
                "<th>queries by outcome</th></tr>%s</table>" % "".join(rows))

    def settings(self, pfx, full):
        M = self.M
        SS = [M["settings"][j] for j in range(1, NJ + 1)]
        a, b = SS[0], SS[1]
        keys = sorted(set().union(*SS))

        def val(d, k):
            v = d.get(k)
            if v is None:
                return "<span class=small>not recorded</span>"
            return "%s <span class=small>(%s)</span>" % (e(str(v.get("value"))), e(str(v.get("source"))))
        diff = [k for k in keys if any((d.get(k) or {}).get("value") != (a.get(k) or {}).get("value")
                                       for d in SS[1:])]
        show = keys if full else [k for k in keys if k in diff or any(
            (d.get(k) or {}).get("source") not in (None, "default") for d in SS)]
        rows = "".join("<tr%s><td><code>%s</code></td>%s</tr>" % (
            ' class="grp"' if k in diff else "", e(k), "".join("<td>%s</td>" % val(d, k) for d in SS)) for k in show)
        return ("<p>The benchmark sets none of these settings; they are each domain's own, as gate G-14 read them. "
                "%s of %s tracked settings differ between the %s domains%s.</p><table><tr><th>setting</th>"
                "%s</tr>%s</table>" % (
                    self.i(pfx + "|set|diff", len(diff)), self.i(pfx + "|set|n", len(keys)),
                    "two" if NJ == 2 else "%d" % NJ,
                    "" if full else " (shown: the differing ones and those not at their default; the full view "
                    "lists every one)", "".join("<th>%s domain</th>" % sysname(s) for s in OS), rows))

    def systems(self, pfx, full):
        M = self.M
        H = {j: M["hw"][j] for j in range(1, NJ + 1)}

        def osd(h, j):
            o = h.get("os") or {}
            dc = o.get("domain_config") or {}
            dn = dc.get("data_nodes") or {}
            ms = dc.get("masters") or o.get("masters") or {}
            eb = dc.get("ebs") or o.get("ebs") or {}
            return ("%s; engine mode %s; %s &times; %s data nodes, %s &times; %s managers; %s replicas; gp3 %s GB, %s "
                    "IOPS, %s MiB/s per node; service software %s" % (
                        e(str(o.get("domain") or dc.get("domain_name"))), e(str(o.get("engine_mode") or
                                                                            dc.get("engine_mode"))),
                        e(str(dn.get("count"))), e(str(dn.get("instance_type") or o.get("instance_type"))),
                        e(str(ms.get("count"))), e(str(ms.get("instance_type"))), e(str(o.get("replicas"))),
                        e(str(eb.get("gb"))), e(str(eb.get("iops"))), e(str(eb.get("throughput"))),
                        e(str(dc.get("service_software") or (M["versions"][j] or {}).get(
                            "os_service_software")))))

        def chd(h):
            c = h.get("ch") or {}
            hs = c.get("hosts") or []
            it = sorted({x.get("instance_type") for x in hs if isinstance(x, dict)}) or [c.get("instance_type")]
            dv = c.get("data") or {}
            return "%s &times; %s; data volume %s GB, %s IOPS, %s MiB/s" % (
                len(hs) or c.get("count"), e(", ".join(str(x) for x in it)), e(str(dv.get("gb"))),
                e(str(dv.get("iops"))), e(str(dv.get("throughput"))))
        JS = range(1, NJ + 1)
        V = {j: M["versions"][j] for j in JS}
        rows = [("OpenSearch",) + tuple("%s, %s" % (e(str(V[j].get("os_version_number"))), osd(H[j], j)) for j in JS),
                ("ClickHouse",) + tuple(("%s; %s" if j == 1 else "%s; %s (the same cluster and data as job 1)") % (
                    e(", ".join(V[j].get("ch_versions") or [])), chd(H[j])) for j in JS),
                ("run",) + tuple(e(M["runs"][os_of(j)]) for j in JS),
                ("plan",) + tuple(e(str((M["plans"][os_of(j)] or {}).get("name"))) for j in JS),
                ("label",) + tuple(e(str(M["labels"][os_of(j)])) for j in JS),
                ("region / AZ",) + tuple(e("%s / %s" % (H[j].get("region"), H[j].get("az_id"))) for j in JS)]
        if full:
            rows.append(("job duration and list-price cost",) + tuple("%s h, $%s" % (
                self.f1(pfx + "|cost|%d|h" % j, (M["cost"][j] or {}).get("hours")),
                self.f1(pfx + "|cost|%d|usd" % j, (M["cost"][j] or {}).get("usd"))) for j in JS))
            rows.append(("test units by gate status",) + tuple(e(", ".join(
                "%s %s" % kv for kv in sorted((M["gates"][j] or {}).items()))) for j in JS))
            rows.append(("tests of the full plan not run",) + tuple(e(", ".join(M["notrun"][j])) for j in JS))
            rows.append(("index compression (TC-STO-01)",) + tuple(e(_comp(M["compression"].get(os_of(j))))
                                                                   for j in JS))
            rows.append(("TC-AA-01 drift p90 (OpenSearch / ClickHouse)",) + tuple("%s / %s" % (
                self.pct(pfx + "|aa|" + os_of(j), M["aa"][os_of(j)]), self.pct(pfx + "|aa|" + ch_of(j),
                                                                              M["aa"][ch_of(j)])) for j in JS))
        return "<table><tr><th></th>%s</tr>%s</table>" % (
            "".join("<th>job %d: %s + ClickHouse (%s)</th>" % (j, sysname(os_of(j)), e(GROUPS[j])) for j in JS),
            "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in r) for r in rows))

    def failures(self, pfx):
        M = self.M
        rows = []
        for j in range(1, NJ + 1):
            for q, recs in sorted(M["serial_failures"][j].items(), key=lambda kv: qkey(kv[0])):
                for f in recs:
                    rows.append("<tr><td>job %d</td><td>%s</td><td>%s</td><td>%s</td><td class=n>%s / %s</td>"
                                "<td>%s</td><td>%s</td></tr>" % (
                                    j, D.qlink(q), sysname({"os": os_of(j), "ch": ch_of(j)}.get(f.get("system"),
                                                                                              "ch"))
                                    if f.get("system") in ("os", "ch") else e(str(f.get("system"))),
                                    e(str(f.get("test"))), e(str(f.get("failed"))), e(str(f.get("total"))),
                                    e(", ".join("%s %s" % kv for kv in (f.get("kinds") or {}).items())),
                                    e("; ".join(f.get("reasons") or []))))
        return ("<table><tr><th>job</th><th>query</th><th>system</th><th>test</th><th>failed / total</th>"
                "<th>kinds</th><th>reasons</th></tr>%s</table>" % "".join(rows)) if rows else \
            ("<p>No scored execution failed in either job.</p>" if NJ == 2 else
             "<p>No scored execution failed in any job.</p>")


def _comp(c):
    if not c:
        return "not recorded"
    return "; ".join("%s: %s" % (t, ", ".join("%s=%s" % (k, (v or {}).get("value")) for k, v in sorted(d.items())))
                     for t, d in sorted(c.items()) if isinstance(d, dict))


def _head(M, title, other, other_name):
    if NJ == 2:
        what = ('%s from job 1 (group %s, run %s) and %s from job 2 (group %s, run %s), the same stack data (dataset '
                'manifest %s). Built %s from the two merged reports only.' % (
                    sysname("opt") + " and " + sysname("ch"), e(M["groups"]["opt"]), e(M["runs"]["opt"]),
                    sysname("gen"), e(M["groups"]["gen"]), e(M["runs"]["gen"]),
                    e(", ".join("%s %s" % (t, (v or "not recorded")[:12]) for t, v in sorted(M["manifest"].items()))),
                    e(M.get("built", ""))))
    else:
        what = ('%s from job 1 (group %s, run %s), %s, the same stack data (dataset manifest %s). Built %s from the %d '
                'merged reports only.' % (
                    sysname("opt") + " and " + sysname("ch"), e(GROUPS[1]), e(M["runs"]["opt"]),
                    ", ".join("%s from job %d (group %s, run %s)" % (sysname(os_of(j)), j, e(GROUPS[j]),
                                                                    e(M["runs"][os_of(j)])) for j in range(2, NJ + 1)),
                    e(", ".join("%s %s" % (t, (v or "not recorded")[:12]) for t, v in sorted(M["manifest"].items()))),
                    e(M.get("built", "")), NJ))
    return ('<!doctype html>\n<!-- SPDX-License-Identifier: Apache-2.0 -->\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>%s</title><style>%s</style>'
            '</head><body><header class="top"><h1>%s</h1><p class="sub">%s, tier %s, stack %s: %s <a href="%s">%s</a>'
            '</p></header><div class="wrap">' % (
                e(title), CSS + EXTRA_CSS, e(title), e(M["wl"]), e(str(M["tier"])), e(str(M["stack"])), what, other,
                other_name))


def method(M):
    if NJ == 2:
        return ("<ul class='small'><li>Inputs: %s.</li><li>Engines: read from each document's own hardware records "
                "(report.osengine.doc_mode): job 1 %s, job 2 %s. A pair of documents that is not one OPTIMIZED and one "
                "GENERAL run of the same stack, tier, workload, campaign and dataset manifest is refused.</li>"
                "<li>%s vs CH is job 1's own scoring and %s vs CH job 2's own scoring: every figure equals "
                "the two-system reports'. %s vs %s crosses the jobs with the verdict rule of "
                "obench.stats.compare_query: the 95%% percentile bootstrap interval of the ratio of medians must "
                "exclude 1 and the gap exceed max(5%%, each system's TC-AA-01 drift p90); B = 10,000 replicates "
                "(obench.stats.boot_medians), %s first, one generator seeded crc32('gen_opt:&lt;job 2 run&gt;:"
                "&lt;query&gt;'), the conventions of the three-system combined page. Its replicates come from the "
                "execution lists the merged reports keep (0.01 ms resolution, in execution order); its ratio is the "
                "ratio of the two documents' medians; its overall interval is the replicates' geometric mean "
                "(obench.stats.suite_score).</li><li>Ratios are the first system's median over the second's; "
                "&quot;N&times; lower on X&quot; names the faster system, and &quot;no measurable difference&quot; is "
                "written when the rule does not call one. A matrix cell calls an overall difference only when its "
                "interval excludes 1.</li><li>ClickHouse in the all-three view is job 1's (the published method). Job "
                "2 timed ClickHouse again on the same data: that measurement is the stability control that makes the "
                "cross-job OpenSearch pair meaningful.</li><li>Every number on this page carries its exact value "
                "(data-v); the independent check recomputes each one from the two documents.</li></ul>" % (
                    e("; ".join("job %d: %s of group %s, sha256 %s" % (i["job"], i["file"], i["group"], i["sha256"])
                                for i in M["inputs"])), e(M["modes"]["opt"]), e(M["modes"]["gen"]),
                    e(SHORT["opt"]), e(SHORT["gen"]), e(SHORT["gen"]), e(SHORT["opt"]), e(SHORT["gen"])))
    return ("<ul class='small'><li>Inputs: %s.</li><li>Systems: one per job of the stack, in the campaign's job order: "
            "job 1 gives ClickHouse and its OpenSearch system, each later job one more OpenSearch system; each "
            "OpenSearch system is named by the job's os_system. Engines: read from each document's own hardware "
            "records (report.osengine.doc_mode): %s. Documents that are not one OPTIMIZED run (job 1) and GENERAL "
            "runs of the same stack, tier, workload, campaign and dataset manifest are refused.</li>"
            "<li>Each OpenSearch system vs CH is its own job's scoring against that job's ClickHouse: every figure "
            "equals the job's two-system report's. A pair of OpenSearch systems crosses the jobs with the verdict rule "
            "of obench.stats.compare_query: the 95%% percentile bootstrap interval of the ratio of medians must "
            "exclude 1 and the gap exceed max(5%%, each system's TC-AA-01 drift p90); B = 10,000 replicates "
            "(obench.stats.boot_medians), the later job's system first, one generator seeded "
            "crc32('&lt;pair&gt;:&lt;job 2 run&gt;:&lt;query&gt;') (the pair key, e.g. gen_opt, os3_opt), the "
            "conventions of the three-system combined page. The replicates come from the execution lists the merged "
            "reports keep (0.01 ms resolution, in execution order); the ratio is the ratio of the two documents' "
            "medians; the overall interval is the replicates' geometric mean (obench.stats.suite_score).</li>"
            "<li>Ratios are the first system's median over the second's; &quot;N&times; lower on X&quot; names the "
            "faster system, and &quot;no measurable difference&quot; is written when the rule does not call one. A "
            "matrix cell calls an overall difference only when its interval excludes 1.</li><li>ClickHouse in the "
            "%s view is job 1's (the published method). Every later job timed ClickHouse again on the same data: "
            "each is a stability control (job k / job 1) that makes the cross-job OpenSearch pairs meaningful.</li>"
            "<li>Every number on this page carries its exact value (data-v); the independent check recomputes each "
            "one from the %d documents.</li></ul>" % (
                e("; ".join("job %d: %s of group %s, sha256 %s" % (i["job"], i["file"], i["group"], i["sha256"])
                            for i in M["inputs"])),
                e(", ".join("job %d %s" % (j, M["modes"][os_of(j)]) for j in range(1, NJ + 1))), e(ALL), NJ))


def title_of(M) -> str:
    """'<G>-<N>SYS: ClickHouse, A, B and C'."""
    ns = ["ClickHouse"] + [SHORT[s] for s in OS]
    return "%s-%dSYS: %s and %s" % (M["groups"]["opt"], NJ + 1, ", ".join(ns[:-1]), ns[-1])


def render(M) -> tuple:
    """({concise, full} pages, the numbers written) of a multi-system model."""
    configure(M)
    pages = {}
    kv = []
    title = title_of(M)
    for view in ("concise", "full"):
        P = Page(M)
        full = view == "full"
        pfx = "f" if full else "c"
        nav = ["summary", "latency", "sets", "first", "storage", "load", "window", "answers", "settings", "systems"]
        if full:
            nav += ["failures"]
        nav += ["method", "appendix"]
        names = {"summary": "Summary", "latency": "Latency per query", "sets": "Which queries count",
                 "first": "First run", "storage": "Storage", "load": "Load", "window": "Time-range scaling",
                 "answers": "Answer checks", "settings": "Cluster settings", "systems": "Systems and hardware",
                 "failures": "Failed executions", "method": "Method", "appendix": "Appendix: versions and configuration"}
        body = [_head(M, title + (" (full view)" if full else ""), "index.html" if not full else "concise.html",
                      "Full view" if not full else "Concise view"),
                '<nav class="small">%s</nav>' % " &middot; ".join('<a href="#%s">%s</a>' % (n, names[n]) for n in nav),
                P.legend(), CHECK_MARK,
                '<h2 id="summary">Summary</h2>', P.headline(pfx),
                '<h2 id="latency">Latency per query (TC-SER-01)</h2>', P.latency(pfx, full),
                P.detail(pfx) if full else "",
                '<h2 id="sets">Which queries count</h2>', P.sets(pfx),
                '<h2 id="first">First run (TC-SER-02)</h2>', P.first_run(pfx, full),
                '<h2 id="storage">Storage (TC-STO-01)</h2>', P.append_only(), P.storage(pfx, full),
                '<h2 id="load">Load (TC-ING-01)</h2>', P.load(pfx), P.ingest_detail(pfx) if full else "",
                '<h2 id="window">Time-range scaling (TC-WIN-01)</h2>', P.window(pfx, full),
                '<h2 id="answers">Answer checks (TC-VAL-01, TC-VAL-02)</h2>', P.answers(pfx),
                '<h2 id="settings">OpenSearch cluster settings</h2>', P.settings(pfx, full),
                '<h2 id="systems">Systems and hardware</h2>', P.systems(pfx, full)]
        if full:
            body += ['<h2 id="failures">Failed executions, %s</h2>' % jobs_word(), P.failures(pfx)]
        grp = [GROUPS[j] for j in range(1, NJ + 1)]
        body += ['<h2 id="method">Method</h2>', method(M),
                 "<p class='small'>Concurrency and throughput tests: %s. Each job's own two-system report (%s) stays "
                 "the per-job record.</p>" % (
                     e("not run at this tier" if "TC-CON-01" in M["notrun"][1] else "see the two-system reports"),
                     e(", ".join(grp[:-1]) + " and " + grp[-1])),
                 '<h2 id="appendix">Appendix: exact versions and configuration</h2>', D.appendix(P, pfx)]
        qs = [q for q in M["order"]]
        body += [D.detail(P, pfx, q, qs[i - 1] if i else None, qs[i + 1] if i + 1 < len(qs) else None)
                 for i, q in enumerate(qs)]                                # D-432: one detail view per query
        body.append("</div></body></html>\n")
        pages[view] = "".join(body)
        kv += P.nb.kv + [dict(t, tip=True) for t in P.tips]
    return pages, kv


def check_note(res, built, n=2) -> str:
    return ('<p class="small"><b>Independent check.</b> obench.report.threesyscheck, a second implementation that '
            'shares no code with this page\'s generator (only the bootstrap primitive obench.stats.boot_medians), '
            'recomputed every number on this page from the %s campaign-report.json files when the page was built, '
            '%s: %d values checked, %d differences.</p>' % ("two" if n == 2 else str(n),
                                                           e(built.replace("T", " ").replace("Z", " UTC")),
                                                           res["values"], res["differences"]))

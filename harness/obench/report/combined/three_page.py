# SPDX-License-Identifier: Apache-2.0
"""D-418: the three-system combined summary page (ClickHouse, OS-OPT, OS-GEN) from the three-system model
(three.py). Static HTML in the two-system page's styles and font; every number is written by fmt.Numbers (data-k,
data-v) and recomputed by obench.report.combined3check. The model and the systems are embedded as JSON (`model`,
`sets`), as on the two-system page."""
from __future__ import annotations

import base64
import json

from .build import CHECK_MARK, INLINED, asset, files_text
from .fmt import Numbers, e, fgb, fmsU, fpct, frate, frows, frows_short, fx2, lim, words_list
from .model import qkey
from .page import WL_DESC
from .three import LONG, NAME, PAIRS, SYSTEMS, pkey

__all__ = ["CHECK_MARK", "render3"]

P95_NOTE = ("Numbers shown are P95; which system is lower and the no-difference band are decided on medians "
            "(D-441).")
VLABEL = {"ch": "ClickHouse faster", "opt": "OS-OPT faster", "gen": "OS-GEN faster", "nd": "no measurable difference"}
VMARK = {"ch": "CH", "opt": "OPT", "gen": "GEN", "nd": "="}
OUT = {"failed": "failed executions", "no_timing": "no timed result", "answers": "answers differed (TC-VAL-01)",
       "other": "left out by the run's scoring"}
SYS4 = ("ch", "opt", "gen", "ch2")


def chgp(x):
    """An unsigned change, exp-free: x as a percent by the page's rounding rule."""
    return fpct(1 + x).lstrip("+")


def licences3() -> str:
    """The licence text of the font the page inlines (it inlines no script)."""
    name, f = INLINED[1]
    return ('<details id="licences"><summary>Third-party software in this page: the IBM Plex Sans font (SIL Open Font '
            'License 1.1), with its licence text</summary><pre>%s</pre></details>' % e("%s\n\n%s" % (
                name, asset(f).strip())))


class R3:
    def __init__(self, M):
        self.M = M
        self.nb = Numbers()
        self.N = self.nb.n
        self.blocks = M["blocks"]
        self.wls = list(dict.fromkeys(b["wl"] for b in self.blocks))

    def k(self, b, *p):
        return "|".join([b["wl"], b["label"]] + [str(x) for x in p])

    def ms(self, b, q, s):
        v = b["queries"][q]["med"][s]
        return self.N(self.k(b, q, "med", s), v, fmsU(v)) if v is not None else '<span class=ns>\u2013</span>'

    def ms95(self, b, q, s):
        """D-444: a query's P95 on one system, n=N under 20 timed executions, its median below."""
        x = b["queries"][q]
        v = x["p95"][s]
        if v is None:
            return '<span class=ns>\u2013</span>'
        n = x["n"][s]
        return "%s%s<br><span class=iv>median %s</span>" % (
            self.N(self.k(b, q, "p95", s), v, fmsU(v)), (" " + self.N(self.k(b, q, "nx", s), n, "n=%d" % n))
            if n < 20 else "", self.ms(b, q, s))

    def sysname(self, s):
        return '<span class="sys-%s">%s</span>' % (s if s != "ch2" else "ch", NAME[s])


def answer_wl(R, wl):
    bs = [b for b in R.blocks if b["wl"] == wl]
    N, k = R.N, R.k
    rows = ""
    for b in bs:
        cells = "".join("<td class=num>%s</td>" % (N(k(b, "gm95", s), b["gm95"][s], fmsU(b["gm95"][s]))
                                                    if b["gm95"][s] is not None else "\u2013") for s in SYSTEMS)
        pc = ""
        for p in PAIRS:
            P = b["pairs"][pkey(p)]
            P9 = P["p95"]
            pc += "<td class=num>%s<br><span class=iv>%s to %s</span><br><span class=iv>%s queries; median %s</span></td>" % (
                N(k(b, "pair", pkey(p), "p95", "geo"), P9["geo"], fpct(P9["geo"])) if P9["geo"] is not None else "\u2013",
                N(k(b, "pair", pkey(p), "p95", "lo"), P9["lo"], fpct(P9["lo"])) if P9["lo"] is not None else "\u2013",
                N(k(b, "pair", pkey(p), "p95", "hi"), P9["hi"], fpct(P9["hi"])) if P9["hi"] is not None else "\u2013",
                N(k(b, "pair", pkey(p), "n"), P["n"], str(P["n"])),
                N(k(b, "pair", pkey(p), "geo"), P["geo"], fpct(P["geo"])) if P["geo"] is not None else "\u2013")
        rows += "<tr><th scope=row class=nw>%s</th><td class=nw>%s</td><td class=num>%s</td>%s%s</tr>" % (
            e(b["label"]), frows_short(b["rows"]), N(k(b, "n3"), len(b["three"]), str(len(b["three"]))), cells, pc)
    head = ("<tr><th scope=col>Stack</th><th scope=col>Rows</th><th scope=col class=num>Queries on all three</th>%s%s"
            "</tr>") % ("".join("<th scope=col class=num>Typical query, %s</th>" % R.sysname(s) for s in SYSTEMS),
                        "".join("<th scope=col class=num>%s / %s</th>" % (R.sysname(a), R.sysname(b_))
                                for a, b_ in PAIRS))
    t1 = '<div class=tw><table class="t"><thead>%s</thead><tbody>%s</tbody></table></div>' % (head, rows)
    vr = ""
    for b in bs:
        for p in PAIRS:
            P = b["pairs"][pkey(p)]
            a, c = p
            vr += ("<tr><th scope=row class=nw>%s</th><td>%s / %s</td><td class=num>%s</td><td class=num>%s</td>"
                   "<td class=num>%s</td><td class=num>%s</td></tr>") % (
                e(b["label"]), R.sysname(a), R.sysname(c),
                N(k(b, "pair", pkey(p), "count", a), P["count"][a], str(P["count"][a])),
                N(k(b, "pair", pkey(p), "count", "nd"), P["count"]["nd"], str(P["count"]["nd"])),
                N(k(b, "pair", pkey(p), "count", c), P["count"][c], str(P["count"][c])),
                N(k(b, "pair", pkey(p), "thr"), P["thr"], lim(P["thr"])))
    t2 = ('<div class=tw><table class="t vt"><thead><tr><th scope=col>Stack</th><th scope=col>Pair</th>'
          '<th scope=col class=num>First system faster</th><th scope=col class=num>No measurable difference</th>'
          '<th scope=col class=num>Second system faster</th><th scope=col class=num>Noise limit</th></tr></thead>'
          '<tbody>%s</tbody></table></div>') % vr
    return ('<article class=wl id="ans-%s"><h3>%s: %s</h3><p class=cap>%s</p>%s<p class=cap>Typical '
            'query: the geometric mean of the P95s of the queries scored on all three systems. A pair\'s figure: the '
            'geometric mean of the per-query P95 ratios over the queries scored on both of its systems, its 95%% '
            'interval, the query count and the geometric mean of the ratios of the medians (the score); +100%% means '
            'the first system takes twice as long.</p>%s<p class=cap>Scored queries of each pair by verdict (decided on '
            'the medians).</p></article>') % (e(wl), e(wl), e(WL_DESC.get(wl, wl)), e(P95_NOTE), t1, t2)


def queries_block(R, b):
    N, k = R.N, R.k
    rows = ""
    for q in sorted(b["queries"], key=qkey):
        x = b["queries"][q]
        cells = "".join("<td class=num>%s</td>" % R.ms95(b, q, s) for s in SYSTEMS)
        pc = ""
        for p in PAIRS:
            kk = pkey(p)
            c = x["cmp"].get(kk)
            if not c:
                why = [s for s in p if s in x["out"]]
                pc += "<td class=ns>%s</td>" % ("unscored catalog query" if x["unscored"] else
                                               "not scored on %s" % " and ".join(NAME[s] for s in why))
                continue
            c9 = c["p95"]
            pc += ('<td class=num>%s %s<br><span class=iv>%s to %s</span><br><span class=iv>median %s</span></td>') % (
                N(k(b, q, "r95", kk), c9["ratio"], fpct(c9["ratio"])),
                '<span class="vd vd-%s">%s</span>' % (c["faster"], N(k(b, q, "v", kk), c["faster"],
                                                                     VMARK[c["faster"]])),
                N(k(b, q, "lo95", kk), c9["lo"], fpct(c9["lo"])), N(k(b, q, "hi95", kk), c9["hi"], fpct(c9["hi"])),
                N(k(b, q, "r", kk), c["ratio"], fpct(c["ratio"])))
        rows += "<tr><th scope=row class=nw>%s <span class=qt>%s</span></th>%s%s</tr>" % (
            e(q), e(x.get("title") or ""), cells, pc)
    head = "<tr><th scope=col>Query</th>%s%s</tr>" % (
        "".join("<th scope=col class=num>%s</th>" % R.sysname(s) for s in SYSTEMS),
        "".join("<th scope=col class=num>%s / %s</th>" % (R.sysname(a), R.sysname(c)) for a, c in PAIRS))
    return ('<h3>%s %s (%s)</h3><p class=cap>Per query: each system\'s P95 of its timed executions (n=N when fewer '
            'than 20) with its median below; per pair the P95 ratio with its 95%% interval, the verdict (decided on the '
            'medians) and the ratio of the medians.</p><div class=tw><table class="t small"><thead>%s</thead><tbody>%s'
            '</tbody></table></div>') % (e(b["wl"]), e(b["label"]), frows_short(b["rows"]) + " rows", head, rows)


def leftout_block(R, b):
    N, k = R.N, R.k
    items = []
    for s in SYSTEMS:
        L = b["left"][s]
        if not L:
            items.append("<li>%s: every query is scored (%s).</li>" % (
                R.sysname(s), N(k(b, "left", s), 0, "0 left out")))
            continue
        parts = []
        for q in sorted(L, key=qkey):
            code, det = L[q]
            t = N(k(b, q, "out", s), code, OUT[code])
            if code == "failed":
                tests = sorted({f["test"] for f in det})
                t += " (%s in %s)" % (N(k(b, q, "failed", s), len(det), "%d failed" % len(det)), ", ".join(tests))
            elif code == "other" and det:
                t += " (%s)" % e(str(det)[:200])
            parts.append("%s: %s" % (e(q), t))
        items.append("<li>%s, %s: %s.</li>" % (R.sysname(s), N(k(b, "left", s), len(L), "%d left out" % len(L)),
                                               "; ".join(parts)))
    return "<h3>%s %s</h3><ul class=find>%s</ul>" % (e(b["wl"]), e(b["label"]), "".join(items))


def spread_block(R, b):
    N, k = R.N, R.k
    S = b["spread"]
    if not S["n"]:
        return "<h3>%s %s</h3><p>No query has ClickHouse timings in both jobs.</p>" % (e(b["wl"]), e(b["label"]))
    rows = ""
    for q in sorted(b["queries"], key=qkey):
        x = b["queries"][q]
        if x.get("spread") is None:
            continue
        rows += "<tr><th scope=row class=nw>%s</th><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td></tr>" % (
            e(q), R.ms(b, q, "ch"), R.ms(b, q, "ch2"), N(k(b, q, "spread"), x["spread"], fpct(x["spread"])))
    txt = ("Over %s queries, job 2's medians differ from job 1's by %s (geometric mean of the ratios); the typical "
           "query moved by %s, nine in ten by %s or less, and %s the most (%s).") % (
        N(k(b, "spread", "n"), S["n"], str(S["n"])), N(k(b, "spread", "geo"), S["geo"], fpct(S["geo"])),
        N(k(b, "spread", "med_change"), S["med_change"], chgp(S["med_change"])),
        N(k(b, "spread", "p90_change"), S["p90_change"], chgp(S["p90_change"])),
        N(k(b, "spread", "worst"), S["worst"], S["worst"]), N(k(b, "spread", "max"), S["max"], fpct(S["max"])))
    return ('<h3>%s %s</h3><p>%s</p><details><summary>Each query</summary><div class=tw><table class="t small"><thead>'
            '<tr><th scope=col>Query</th><th scope=col class=num>ClickHouse, job 1</th><th scope=col class=num>'
            'ClickHouse, job 2</th><th scope=col class=num>Job 2 / job 1</th></tr></thead><tbody>%s</tbody></table>'
            '</div></details>') % (e(b["wl"]), e(b["label"]), txt, rows)


def load_block(R, b):
    N, k = R.N, R.k
    ts = sorted(set().union(*[set((b["sto"][s] or {}).get("targets") or {}) for s in SYSTEMS]))
    rows = ""
    for s in SYSTEMS:
        sto, ing = b["sto"][s] or {}, b["ing"][s] or {}
        tcells = "".join("<td class=num>%s</td>" % (N(k(b, "sto", s, t), sto["targets"][t], fgb(sto["targets"][t]))
                                                    if (sto.get("targets") or {}).get(t) is not None else "\u2013")
                         for t in ts)
        ratio = ""
        if s != "ch" and sto.get("total") and (b["sto"]["ch"] or {}).get("total"):
            r = sto["total"] / b["sto"]["ch"]["total"]
            ratio = N(k(b, "sto_ratio", s), r, fx2(r))
        rows += ("<tr><th scope=row>%s</th><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td>%s"
                 "<td class=num>%s</td></tr>") % (
            R.sysname(s), N(k(b, "ing", s), ing["rows_per_s"], frate(ing["rows_per_s"])) if ing.get("rows_per_s")
            else "\u2013", N(k(b, "ing_rows", s), ing["rows"], frows(ing["rows"])) if ing.get("rows") else "\u2013",
            N(k(b, "sto", s), sto["total"], fgb(sto["total"])) if sto.get("total") else "\u2013", tcells,
            ratio or "\u2013")
    pq = sum(v or 0 for v in b["parquet"].values())
    ch2 = (b["sto"].get("ch2") or {}).get("total")
    note = ""
    if ch2:
        note = " ClickHouse read again in job 2: %s." % N(k(b, "sto", "ch2"), ch2, fgb(ch2))
    return ('<h3>%s %s</h3><div class=tw><table class="t"><thead><tr><th scope=col>System</th><th scope=col class=num>'
            'Rows/s</th><th scope=col class=num>Rows loaded</th><th scope=col class=num>Disk</th>%s<th scope=col '
            'class=num>Disk / ClickHouse</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>Parquet source: '
            '%s.%s</p>') % (e(b["wl"]), e(b["label"]), "".join("<th scope=col class=num>%s</th>" % e(t) for t in ts),
                            rows, N(k(b, "parquet"), pq, fgb(pq)), note)


def checks_block(R, b):
    N, k = R.N, R.k
    rows = ""
    for s, job in (("opt", "job 1"), ("gen", "job 2")):
        cells = ""
        for t in ("TC-VAL-01", "TC-VAL-02"):
            c = b["val"][s].get(t) or {}
            cells += "<td>%s</td>" % ("; ".join("%s %s" % (e(o), N(k(b, "val", s, t, o), n, str(n)))
                                                for o, n in sorted(c.items())) or "\u2013")
        ex = sorted({q for t in b["val_excl"][s] for q in (b["val_excl"][s][t] or [])
                     if isinstance(q, str)}, key=qkey)
        rows += "<tr><th scope=row>%s (%s) and ClickHouse</th>%s<td>%s</td></tr>" % (
            R.sysname(s), job, cells, e(", ".join(ex)) or "none")
    return ('<h3>%s %s</h3><div class=tw><table class="t"><thead><tr><th scope=col>Checked</th><th scope=col>TC-VAL-01'
            '</th><th scope=col>TC-VAL-02</th><th scope=col>Excluded by the check</th></tr></thead><tbody>%s</tbody>'
            '</table></div>') % (e(b["wl"]), e(b["label"]), rows)


def errors_block(R, b):
    rows = ""
    for s in SYS4:
        for q in sorted(b["left"][s], key=qkey):
            code, det = b["left"][s][q]
            if code != "failed":
                continue
            for i, f in enumerate(det):
                rows += "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s%s</td><td class=num>%s</td><td>%s</td></tr>" % (
                    R.sysname(s), e(q), e(f["test"]), e(f.get("status") or ""),
                    (" HTTP %s" % f["http"]) if f.get("http") else "",
                    R.N(R.k(b, q, "fail_ms", s, i), f["ms"], fmsU(f["ms"])) if f.get("ms") is not None else "\u2013",
                    e((f.get("err") or "")[:240]))
    if not rows:
        return "<h3>%s %s</h3><p>No engine-side failed execution on any of the systems.</p>" % (e(b["wl"]),
                                                                                                 e(b["label"]))
    return ('<h3>%s %s</h3><div class=tw><table class="t small"><thead><tr><th scope=col>System</th><th scope=col>'
            'Query</th><th scope=col>Test</th><th scope=col>Kind</th><th scope=col class=num>Time to failure</th>'
            '<th scope=col>Reason</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>Engine-side failed '
            'scored executions (D-184: no answer within the time limit, refused, or HTTP 5xx), as the client recorded '
            'them. ClickHouse (job 2) failures leave a query out of the run-to-run spread only.</p>') % (
        e(b["wl"]), e(b["label"]), rows)


def domains_block(R, b):
    N, k = R.N, R.k
    D = b["dom"]
    info = "".join("<tr><th scope=row>%s</th><td>%s</td><td>%s</td><td>%s</td></tr>" % (
        R.sysname(s), N(k(b, "dom", s, "mode"), str(D[s]["mode"]), str(D[s]["mode"])),
        N(k(b, "dom", s, "version"), str(D[s]["version"]), str(D[s]["version"])),
        N(k(b, "dom", s, "sw"), str(D[s]["sw"]), str(D[s]["sw"]))) for s in ("opt", "gen"))
    srows = ""
    for key in b["set_keys"]:
        cells = ""
        for s in ("opt", "gen"):
            v = D[s]["settings"].get(key)
            t = "%s (%s)" % (v[0], v[1]) if v else "not recorded"
            cells += "<td>%s</td>" % N(k(b, "set", s, key), t, t)
        srows += "<tr%s><th scope=row><code>%s</code></th>%s</tr>" % (
            " class=alt" if key in b["set_diff"] else "", e(key), cells)
    nd = len(b["set_diff"])
    return ('<h3>%s %s</h3><div class=tw><table class="t"><thead><tr><th scope=col>Domain</th><th scope=col>Engine '
            'mode</th><th scope=col>Version</th><th scope=col>Service software</th></tr></thead><tbody>%s</tbody>'
            '</table></div><div class=tw><table class="t small"><thead><tr><th scope=col>Tracked cluster setting</th>'
            '<th scope=col>%s</th><th scope=col>%s</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>%s '
            'of the tracked settings differ between the two domains%s.</p>') % (
        e(b["wl"]), e(b["label"]), info, R.sysname("opt"), R.sysname("gen"), srows,
        N(k(b, "set_diff"), nd, str(nd)), " (shaded)" if nd else "")


def setup_text(M):
    try:
        hw = M["hw"]
        dc = hw["os"]["domain_config"]
        chh = hw["ch"]["hosts"]
        return ("Each OpenSearch domain: %d \u00d7 %s data nodes and %d \u00d7 %s dedicated masters, %d GB gp3 per data "
                "node. ClickHouse: %d \u00d7 %s, %d GB per node. Load clients: %d \u00d7 %s per stack. %s (%s).") % (
            dc["data_nodes"]["count"], e(dc["data_nodes"]["instance_type"]), dc["masters"]["count"],
            e(dc["masters"]["instance_type"]), dc["ebs"]["gb"], len(chh), e(chh[0]["instance_type"]),
            hw["ch"]["data"]["gb"], len(hw["clients"]), e(hw["clients"][0]["instance_type"]), e(hw["region"]),
            e(hw["az_id"]))
    except (KeyError, TypeError, IndexError):
        return "The hardware is in each run's merged report."


def render3(M, runs_uri="", built="", title=None):
    """(html, numbers manifest, info) of the three-system page; the check note is the CHECK_MARK placeholder."""
    R = R3(M)
    v = M.get("versions") or {}
    os_ver = v.get("os_version_number") or "?"
    ch_ver = (v.get("ch_versions") or ["?"])[0]
    t = title or ("OpenSearch %s on two engines and ClickHouse %s: query latency on %d stacks" % (
        os_ver, ch_ver, len(R.blocks)))
    scope = ("Three systems on the same data: ClickHouse, OpenSearch on the Optimized engine (OS-OPT) and OpenSearch on "
             "the general engine (OS-GEN). Each stack ran two jobs one after the other: job 1 loaded OS-OPT and "
             "ClickHouse and timed both; job 2 loaded a second OpenSearch domain on the general engine and timed it "
             "and ClickHouse again, on ClickHouse's data of job 1. Lower latency is better.")
    dl = []
    for wl in R.wls:
        bs = [b for b in R.blocks if b["wl"] == wl]
        dl.append("    <dt>Workload %s</dt><dd>%s. Stacks: %s.</dd>" % (
            e(wl), e(WL_DESC.get(wl, wl)), words_list(["%s (%s rows; groups %s and %s of %s)" % (
                e(b["label"]), frows_short(b["rows"]), e(b["label"]), e(b["label_gen"]), e(b["campaign"]))
                for b in bs])))
    dl.append("    <dt>Systems</dt><dd>%s</dd>" % "; ".join(e(LONG[s]) for s in SYSTEMS))
    dl.append("    <dt>Set-up</dt><dd>%s</dd>" % setup_text(M))
    answers = "".join(answer_wl(R, wl) for wl in R.wls)
    sp = M.get("serial_params") or {}
    method = [
        ("Systems", "The OpenSearch system of a run is named from the engine mode it recorded: GENERAL is OS-GEN, "
                    "OPTIMIZED (or a mode not recorded) is OS-OPT. In both jobs' records the OpenSearch system key is "
                    "<code>os</code>; job 2 ran on its own domain."),
        ("Hot latency", "TC-SER-01, per system: %s warm-up executions, then timed executions until %s are done or %s s "
                        "have passed, with at least %s, a %s s limit per execution, one query at a time. Latency is "
                        "measured on the client." % tuple(e(str(sp.get(x, "?"))) for x in (
                            "warmup", "max_iter", "max_s", "min_iter", "timeout_s"))),
        ("ClickHouse", "ClickHouse's figures are job 1's, as on the two-system page. Job 2 times ClickHouse again on "
                       "the same data; those executions give the run-to-run spread under "
                       "<a href=\"#spread\">ClickHouse measured twice</a> and are not used in any pair."),
        ("Verdict", "A query counts as faster on one system of a pair only when the 95% bootstrap interval of its ratio "
                    "excludes 1 and the gap is larger than the pair's noise limit: the larger of 5% and the TC-AA-01 "
                    "drift (90th percentile, two passes back to back) of each of its two systems. Otherwise it is "
                    "\"no measurable difference\"."),
        ("P95 (D-441)", "Every latency the page shows for one query or one pair is the P95 of the timed executions "
                        "(linear interpolation between order statistics, k = (n - 1) &times; 0.95), with its median "
                        "beside it; a pair's figure is the geometric mean of the per-query P95 ratios. Their 95% "
                        "intervals: 10,000 bootstrap replicates of each side's P95 (the replicates of the medians' "
                        "draws), the OS-OPT/ClickHouse ones seeded as the two-system report's, the OS-GEN ones as the "
                        "three-system report's. Which system is faster, the counts, the noise limits and ClickHouse's "
                        "run-to-run spread are decided on the medians."),
        ("Intervals", "Percentile intervals of the ratio of medians, 10,000 bootstrap replicates of each median. "
                      "OS-OPT / ClickHouse is job 1's own scoring with its own seeds, so its ratios, intervals and "
                      "verdicts equal the two-system page's and job 1's merged report. The OS-GEN pairs draw the "
                      "numerator's replicates first, then the denominator's, from one generator seeded "
                      "crc32('&lt;pair&gt;:&lt;job 2 run&gt;:&lt;query&gt;')."),
        ("Drift", "; ".join("%s: %s" % ("%s %s" % (e(b["wl"]), e(b["label"])), ", ".join(
            "%s %s" % (NAME[s], R.N(R.k(b, "aa", s), b["aa"][s], lim(b["aa"][s])) if b["aa"][s] is not None
                       else "%s not measured" % NAME[s]) for s in SYSTEMS)) for b in R.blocks) + "."),
        ("Run-to-run spread", "Per query, ClickHouse's job 2 median divided by its job 1 median, for the queries "
                              "ClickHouse scores in job 1 and that have no failed execution in job 2. The typical "
                              "change is the median of |log ratio| as a percent; \"nine in ten\" its 90th percentile."),
    ]
    set_rule = ("A query is compared on a pair of systems only when both of them score it, and the three-system "
                "typical query uses the queries scored on all three. A system does not score a query that is an "
                "unscored catalog query; that had an engine-side failed scored execution on it (D-184: a timeout, a "
                "refusal or HTTP 5xx) in TC-SER-01, TC-SER-02 or TC-SER-04; or that has no timed execution that "
                "succeeded. The answer check (TC-VAL-01) compares a job's OpenSearch answers with ClickHouse's on the "
                "same data, and ClickHouse's data is the same in both jobs, so a query a job leaves out for its "
                "answers, or for another reason of its scoring, is left out on that job's OpenSearch system: job 1 "
                "for OS-OPT, job 2 for OS-GEN. The OS-OPT / ClickHouse queries are exactly job 1's scored queries.")
    font = {w: base64.b64encode(asset("vendor/plex-%d.woff2" % w, "rb")).decode() for w in (400, 600)}
    files = M["raw_files"]
    srcs = "".join("<tr><td>%s</td><td><code>%s</code></td></tr>" % (e(i["file"]), i["sha256"]) for i in M["inputs"])
    rawlist = "".join("<tr><td><code>%s</code></td><td class=num>%s</td><td><code>%s</code></td></tr>" % (
        e(k), "{:,}".format(x["bytes"]), x["sha256"]) for k, x in sorted(files.items()))
    emb = {"blocks": [{kk: vv for kk, vv in b.items() if kk not in ("left",)} for b in M["blocks"]],
           "catalog": M.get("catalog")}
    model = json.dumps(emb, separators=(",", ":"), sort_keys=True).replace("</", "<\\/")
    sets = json.dumps({"systems": {s: {"name": NAME[s], "long": LONG[s]} for s in SYSTEMS},
                       "pairs": [{"key": pkey(p), "a": p[0], "b": p[1]} for p in PAIRS],
                       "blocks": ["%s|%s" % (b["wl"], b["label"]) for b in R.blocks],
                       "modes": {"%s|%s" % (b["wl"], b["label"]): {s: b["dom"][s]["mode"] for s in ("opt", "gen")}
                                 for b in R.blocks}}, separators=(",", ":"), sort_keys=True).replace("</", "<\\/")
    # the blocks come before the method so that every key is written in page order
    queries = "\n".join(queries_block(R, b) for b in R.blocks)
    leftout = "\n".join(leftout_block(R, b) for b in R.blocks)
    spread = "\n".join(spread_block(R, b) for b in R.blocks)
    load = "\n".join(load_block(R, b) for b in R.blocks)
    checks = "\n".join(checks_block(R, b) for b in R.blocks)
    errors = "\n".join(errors_block(R, b) for b in R.blocks)
    domains = "\n".join(domains_block(R, b) for b in R.blocks)
    mtxt = "\n".join("    <dt>%s</dt><dd>%s</dd>" % (a, b) for a, b in method)
    ftxt = files_text(R, files, M.get("earlier_files") or [])
    page = asset("template3.html").format(
        title=e(t), title_h1=e(t), scope=scope, scope_dl="\n".join(dl), font400=font[400], font600=font[600],
        css=asset("page.css"),
        answer_lead=("Per stack: the typical query on each system, and each pair's overall ratio. ClickHouse's figures "
                     "are job 1's; OS-OPT is timed in job 1 and OS-GEN in job 2, on the same data."),
        answers=answers, queries=queries, set_rule=set_rule, leftout=leftout,
        spread_lead=("Job 2 timed ClickHouse again on the same data and hardware, after a different OpenSearch domain "
                     "was loaded beside it. The ratio of the two medians of a query shows how much a second "
                     "measurement of the same system moves, a scale to read the gaps between systems against."),
        spread=spread, load=load, checks=checks, errors=errors, domains=domains, method=mtxt, runs_uri=e(runs_uri),
        files_text=ftxt, crosscheck="No difference was found.", verify=CHECK_MARK, srcs=srcs, rawlist=rawlist,
        licences=licences3(), built=e(built), model=model, sets=sets)
    return page, R.nb.kv, {"title": t}

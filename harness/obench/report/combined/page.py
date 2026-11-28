# SPDX-License-Identifier: Apache-2.0
"""The combined summary page (D-406), part 1: the page context and the answer, verdict and repeat-run sections.
Static text is written here from the model; every number in it carries data-k and data-v (fmt.Numbers). Nothing is
specific to one campaign: every statement is derived from the runs it covers."""
from __future__ import annotations

import math
import statistics as st

from . import settings as S
from .fmt import (MINUS, Numbers, cap1, e, fms, fmsS, fmsU, fpct, fpct1, fx2, frows_short, gap_s, gap_v, geo_, lim,
                  ms1, rhu, words_list, chg, NUMW)

WL_DESC = {"W1": "OpenTelemetry logs and spans", "W2": "one flat container-log table"}
LBL = {"ch": "ClickHouse faster", "os": "OpenSearch faster", "nd": "no measurable difference"}
TNAME = {"logs": "logs", "spans": "spans", "w2": "container logs"}
TIERS = ("XS", "S", "M", "L", "XL")


class Ctx:
    def __init__(self, M, live=None):
        self.M = M
        self.jobs = M["jobs"]
        self.by = {(j["wl"], j["label"]): j for j in self.jobs}
        self.wls = list(dict.fromkeys(j["wl"] for j in self.jobs))
        self.W = {w: [j for j in self.jobs if j["wl"] == w] for w in self.wls}
        self.F = S.analyse(self.jobs)
        self.live = live
        self.nb = Numbers()
        self.N = self.nb.n
        self.pctN = self.nb.pct
        self.pairs_wl = [p.get("wl") for p in M["pairs"]]

    def dflt(self, j):
        return self.F["dflt"][(j["wl"], j["label"])]

    def tier_of(self, wl, label):
        return self.by[(wl, label)]["tier"]

    def split_cells(self, j):
        """The cells of the split settings' columns (the slice count, data-k <wl>|<label>|slice)."""
        out = ""
        r = (j["wl"], j["label"])
        for k in self.F["split"]:
            v = self.F["per"][r]["s"].get(k, ("?", ""))[0]
            key = "%s|%s|%s" % (j["wl"], j["label"], S.name_of(k)[1])
            val = int(v) if v.lstrip("-").isdigit() else v
            out += "<td class=num>%s</td>" % self.N(key, val, str(v))
        return out

    def split_heads(self):
        return "".join("<th scope=col class=num>%s</th>" % S.name_of(k)[2] for k in self.F["split"])

    def shaded_note(self, jobs):
        alt = [j for j in jobs if not self.dflt(j)]
        if not alt:
            return ""
        tags = sorted({self.F["tag"][(j["wl"], j["label"])] for j in alt})
        return " Shaded rows: %s." % "; ".join(tags)


def ql(wl, q):
    return '<a href="#" class="ql" data-open="%s:%s">%s</a>' % (wl, q, q)


def vals(C, wl, j, q, c):
    """One query's result in one run, in both views."""
    return ('<span class=v-rel>%s</span><span class=v-abs>%s</span>' % (
        C.N("%s|%s|%s|ratio" % (wl, j["label"], q), c["ratio"], fpct(c["ratio"])),
        C.N("%s|%s|%s|diff" % (wl, j["label"], q), c["diff"], fmsS(c["diff"]))))


KEY = ('<div class="key v-rel"><span><svg width="26" height="12"><line x1="2" y1="6" x2="24" y2="6" '
       'stroke="var(--ink2)" stroke-opacity=".45" stroke-width="6" stroke-linecap="round"/><circle cx="13" cy="6" r="5" '
       'fill="var(--ch)"/></svg>from each query\'s median, with its 95% interval (orange: ClickHouse faster)</span><span><svg width="12" height="12">'
       '<path d="M6 1l5 5-5 5-5-5z" fill="var(--paper)" stroke="var(--ink)" stroke-width="1.3"/></svg>from each '
       'query\'s first execution</span></div><div class="key v-abs"><span><svg width="12" height="12"><rect x="1" y="1" '
       'width="10" height="10" fill="var(--ch)"/></svg>ClickHouse</span><span><svg width="12" height="12"><circle '
       'cx="6" cy="6" r="5.5" fill="var(--os)"/></svg>OpenSearch</span><span>typical query time, ms</span></div>')


def tratio(j, t):
    return j["sto"]["os"]["targets"][t] / j["sto"]["ch"]["targets"][t]


def trange(C, js, t):
    """'1.64x (XS) to 1.93x (M-B)' over the runs `js` for table `t`, with the same keys as the storage table."""
    a, b = min(js, key=lambda j: tratio(j, t)), max(js, key=lambda j: tratio(j, t))

    def f(j):
        return C.N("%s|%s|sto|ratio|%s" % (j["wl"], j["label"], t), tratio(j, t), fx2(tratio(j, t)))
    return "%s (%s) to %s (%s)" % (f(a), a["label"], f(b), b["label"])


def disk_line(C, wl, jobs):
    def rr(j):
        return j["sto"]["os"]["total"] / j["sto"]["ch"]["total"]
    a, b = min(jobs, key=rr), max(jobs, key=rr)
    ts = list(jobs[0]["sto"]["os"]["targets"])
    split = ("; %s" % ", ".join("the %s table %s" % (TNAME.get(t, t), trange(C, jobs, t)) for t in ts)
             if len(ts) > 1 else "")
    return ('<p class="%s">Disk: for the same rows OpenSearch uses %s (%s) to %s (%s) the space of ClickHouse%s; see '
            '<a href="#storage">Storage</a>.</p>') % (
        "dl", C.N("%s|%s|sto|ratio" % (wl, a["label"]), rr(a), fx2(rr(a))), a["label"],
        C.N("%s|%s|sto|ratio" % (wl, b["label"]), rr(b), fx2(rr(b))), b["label"], split)


def pairs_of(C, wl):
    return [P for P, w in zip(C.M["pairs"], C.pairs_wl) if w == wl]


def same_config(C, wl, P):
    return C.F["tag"][(wl, P["a"])] == C.F["tag"][(wl, P["b"])]


def tiers_word(C, wl, Ps):
    return words_list([C.tier_of(wl, P["a"]) for P in Ps])


def answer_block(C, wl):
    jobs = C.W[wl]
    labels = [j["label"] for j in jobs]
    N, pctN = C.N, C.pctN
    Cq = C.M["consistency"][wl]["queries"]
    dj = [j for j in jobs if C.dflt(j)] or jobs
    aj = [j for j in jobs if not C.dflt(j)]
    lo, hi = min(dj, key=lambda j: j["overall"]["ratio"]), max(dj, key=lambda j: j["overall"]["ratio"])
    flo, fhi = min(dj, key=lambda j: j["first"]["ratio"]), max(dj, key=lambda j: j["first"]["ratio"])
    ns = sorted({j["overall"]["n"] for j in dj})
    nq = ("%d" % ns[0]) if len(ns) == 1 else ("%d to %d" % (ns[0], ns[-1]))
    allch = all(j["overall"]["ratio"] > 1 and j["overall"]["lo"] > 1 for j in jobs)
    allos = all(j["overall"]["ratio"] < 1 and j["overall"]["hi"] < 1 for j in jobs)
    lead = ("ClickHouse has lower latency in all %d runs." % len(jobs) if allch else
            "OpenSearch has lower latency in all %d runs." % len(jobs) if allos else
            "The faster system changes between runs.")
    if aj:
        scope = "In the %d runs at %s, over the %s scored queries," % (len(dj), S.ref_phrase(C.F), nq)
    elif C.F["split"]:
        scope = "All %d runs use %s. Over the %s scored queries," % (len(dj), S.ref_phrase(C.F), nq)
    else:
        scope = "Over the %s scored queries," % nq
    single = lo is hi
    rng_txt = (("%s (%s) to %s (%s)" % (pctN("%s|%s|overall" % (wl, lo["label"]), lo["overall"]["ratio"]),
                                        lo["label"], pctN("%s|%s|overall" % (wl, hi["label"]), hi["overall"]["ratio"]),
                                        hi["label"]))
               if not single else "%s (%s)" % (pctN("%s|%s|overall" % (wl, lo["label"]), lo["overall"]["ratio"]),
                                               lo["label"]))
    frng = (("%s (%s) to %s (%s)" % (pctN("%s|%s|first" % (wl, flo["label"]), flo["first"]["ratio"]), flo["label"],
                                     pctN("%s|%s|first" % (wl, fhi["label"]), fhi["first"]["ratio"]), fhi["label"]))
            if flo is not fhi else "%s (%s)" % (pctN("%s|%s|first" % (wl, flo["label"]), flo["first"]["ratio"]),
                                                flo["label"]))
    longer = "longer" if not allos else "less"
    rel = ('<p class="big v-rel">%s %s OpenSearch takes %s %s than '
           'ClickHouse (the geometric mean of the per-query ratios of the medians). On the first execution of each '
           'query with parameter values never used before, it takes %s %s.</p>') % (lead, scope, rng_txt, longer,
                                                                                    frng, longer)
    groups = {}
    for j in aj:
        groups.setdefault(S.alt_with(C.F, (wl, j["label"])), []).append(j)
    for wth, gj in groups.items():
        rel += ('<p class="v-rel">%s ran with %s on the OpenSearch domain. There OpenSearch takes '
                '%s, and on first executions %s, longer (see <a href="#settings">OpenSearch settings</a>).</p>') % (
            " and ".join(j["label"] for j in gj), wth,
            " and ".join("%s (%s)" % (pctN("%s|%s|overall" % (wl, j["label"]), j["overall"]["ratio"]), j["label"])
                         for j in gj),
            " and ".join("%s (%s)" % (pctN("%s|%s|first" % (wl, j["label"]), j["first"]["ratio"]), j["label"])
                         for j in gj))
    dgap = {j["label"]: j["gm"]["os"] - j["gm"]["ch"] for j in dj}
    glo, ghi = min(dgap, key=dgap.get), max(dgap, key=dgap.get)
    by = {j["label"]: j for j in jobs}
    trs = "".join("<tr%s><th scope=row class=nw>%s</th>%s<td class=num>%s</td><td class=num>%s</td>"
                  "<td class=num>%s</td></tr>" % (
                      "" if C.dflt(j) else " class=alt", j["label"], C.split_cells(j),
                      N("%s|%s|gm|os" % (wl, j["label"]), j["gm"]["os"], ms1(j["gm"]["os"])),
                      N("%s|%s|gm|ch" % (wl, j["label"]), j["gm"]["ch"], ms1(j["gm"]["ch"])),
                      N("%s|%s|gm_gap_shown" % (wl, j["label"]), gap_v(j), gap_s(j, True))) for j in jobs)
    gtxt = ("%s (%s) to %s (%s)" % (N("%s|%s|gm_gap_shown" % (wl, glo), gap_v(by[glo]), gap_s(by[glo], False)), glo,
                                    N("%s|%s|gm_gap_shown" % (wl, ghi), gap_v(by[ghi]), gap_s(by[ghi], False)), ghi)
            if glo != ghi else "%s (%s)" % (N("%s|%s|gm_gap_shown" % (wl, glo), gap_v(by[glo]),
                                              gap_s(by[glo], False)), glo))
    gw = "longer on OpenSearch than on ClickHouse" if dgap[ghi] >= 0 and dgap[glo] >= 0 else \
        "longer or shorter on OpenSearch than on ClickHouse"
    with_alt = "".join(" With %s, it takes %s." % (wth, " and ".join(
        "%s (%s)" % (N("%s|%s|gm_gap_shown" % (wl, j["label"]), gap_v(j), gap_s(j, False)), j["label"])
        for j in gj)) for wth, gj in ((S.alt_at(C.F, (wl, g[0]["label"])), g) for g in groups.values()))
    ab = ('<p class="big v-abs">%s %s a typical query takes %s %s.%s These differences are the typical times in the '
          'table subtracted.</p>'
          '<div class="tw v-abs"><table class="t tq"><thead><tr><th scope=col>Run</th>%s<th scope=col class=num>OpenSearch</th><th scope=col class=num>ClickHouse</th><th scope=col class=num>OpenSearch \u2212 ClickHouse</th></tr>'
          '</thead><tbody>%s</tbody></table></div><p class="cap v-abs">Typical query time: the geometric mean of the '
          'scored queries\' medians on that system. The last column is the first two subtracted as shown, so it can differ '
          'by 0.1 ms from the unrounded difference, as can the same figures in the text above.%s</p>') % (
        lead, scope, gtxt, gw, with_alt, C.split_heads(), trs, C.shaded_note(jobs))
    tlo, thi = min(jobs, key=lambda j: j["thr"]), max(jobs, key=lambda j: j["thr"])
    trng = ("%s (%s) to %s (%s)" % (N("%s|%s|thr" % (wl, tlo["label"]), tlo["thr"], lim(tlo["thr"])), tlo["label"],
                                    N("%s|%s|thr" % (wl, thi["label"]), thi["thr"], lim(thi["thr"])), thi["label"])
            if tlo is not thi else "%s (%s)" % (N("%s|%s|thr" % (wl, tlo["label"]), tlo["thr"], lim(tlo["thr"])),
                                                tlo["label"]))
    sure = ('<p class=sure><b>How sure.</b> A query counts as faster only when its 95%% interval excludes "equal" and '
            'the gap is larger than the run\'s noise limit, the run-to-run drift each system shows against itself: '
            '%s here. ') % trng
    Ps = pairs_of(C, wl)
    if Ps:
        tw = tiers_word(C, wl, Ps)
        diffc = [P for P in Ps if not same_config(C, wl, P)]
        cnt = {len([P2 for P2 in Ps if P2["a"] == P["a"]]) + 1 for P in Ps}
        times = "twice" if cnt == {2} else "more than once"
        if diffc:
            P0 = diffc[0]
            what = ("but with OpenSearch's %s, so A against B does not show how much an identical second stack "
                    "would differ") % S.values_on(C.F, (wl, P0["a"]), (wl, P0["b"])).replace(" is ", " at ")
            what = what.replace(" on A and ", " (A) and ").replace(" on B", " (B)")
        else:
            what = "and the same OpenSearch settings, so A against B shows how much an identical second stack differs"
        sure += ('%s each ran %s, on stacks with the same hardware, software and data, %s. '
                 'Between A and B, %s verdicts were the same. A verdict that holds in every run%s is the firm '
                 'result; see <a href="#certainty">How sure the results are</a>.</p>') % (
            tw, times, what,
            " and ".join("%s of %d (%s)" % (N("%s|%s~%s|agree" % (wl, P["a"], P["b"]), P["agree"], str(P["agree"])),
                                            P["n"], C.tier_of(wl, P["a"])) for P in Ps),
            ", at %s," % ("both " + _plural_name(C) if diffc else "") if diffc else "")
    else:
        sure += '%s ran once at each size, so these runs have no second copy to compare with.</p>' % wl
    # verdict table
    rows = ""
    for j in jobs:
        rows += ("<tr%s><th scope=row class=nw>%s</th><td class=nw>%s</td>%s<td class=num>%s</td><td class=num>%s</td>"
                 "<td class=num>%s</td><td class=num>%s</td><td class='num v-abs'>%s</td><td class='num v-abs'>%s"
                 "</td></tr>") % (
            "" if C.dflt(j) else " class=alt", j["label"], frows_short(j["rows"]), C.split_cells(j),
            N("%s|%s|count|ch" % (wl, j["label"]), j["counts"]["ch"], str(j["counts"]["ch"])),
            N("%s|%s|count|nd" % (wl, j["label"]), j["counts"]["nd"], str(j["counts"]["nd"])),
            N("%s|%s|count|os" % (wl, j["label"]), j["counts"]["os"], str(j["counts"]["os"])),
            N("%s|%s|thr" % (wl, j["label"]), j["thr"], lim(j["thr"])),
            N("%s|%s|sum|os" % (wl, j["label"]), j["sum"]["os"], fmsU(j["sum"]["os"])),
            N("%s|%s|sum|ch" % (wl, j["label"]), j["sum"]["ch"], fmsU(j["sum"]["ch"])))
    table = ('<div class=tw><table class="t vt"><thead><tr><th scope=col>Run</th><th scope=col>Rows</th>%s'
             '<th scope=col class=num>ClickHouse faster</th><th scope=col class=num>No measurable difference</th>'
             '<th scope=col class=num>OpenSearch faster</th><th scope=col class=num>Noise limit</th>'
             '<th scope=col class="num v-abs">One pass, OpenSearch</th><th scope=col class="num v-abs">One pass, '
             'ClickHouse</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>Scored queries by verdict.%s'
             '<span class=v-abs> "One pass" is the sum of the scored queries\' medians: the time to run each of them '
             'once, one after another.</span></p>') % (C.split_heads(), rows, C.shaded_note(jobs))
    # where the result is not "ClickHouse faster"
    exc = [q for q, c in Cq.items() if c["kind"] not in ("all_ch", None)]
    exc.sort(key=lambda q: (0 if "os" in Cq[q]["v"] else 1, int(q[1:].rstrip("R"))))
    er = ""
    for q in exc:
        cells = {"os": [], "nd": [], "ch": []}
        for i, v in enumerate(Cq[q]["v"]):
            if v:
                j = jobs[i]
                cells[v].append("%s %s" % (labels[i], vals(C, wl, j, q, j["queries"][q]["cmp"])))
        t = jobs[[i for i, v in enumerate(Cq[q]["v"]) if v][0]]["queries"][q]["title"]
        er += "<tr><th scope=row>%s <span class=qt>%s</span></th><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            ql(wl, q), e(t or ""), "; ".join(cells["os"]) or "\u2013", "; ".join(cells["nd"]) or "\u2013",
            "; ".join(cells["ch"]) or "\u2013")
    always = [q for q, c in Cq.items() if c["kind"] == "all_ch" and c["n"] == len(jobs)]
    inall = sum(1 for c in Cq.values() if c["n"] == len(jobs))
    exch = ('<h4>Where the result is not "ClickHouse faster"</h4><p>ClickHouse is faster in every run for %s of the %s '
            'queries scored in all %d runs.%s</p>%s') % (
        N("%s|consistency|all_ch_all_runs" % wl, len(always), str(len(always))),
        N("%s|consistency|scored_all_runs" % wl, inall, str(inall)), len(jobs),
        " The others:" if er else "",
        ('<div class=tw><table class="t ex"><thead><tr><th scope=col>Query</th><th scope=col>OpenSearch faster</th>'
         '<th scope=col>No measurable difference</th><th scope=col>ClickHouse faster</th></tr></thead><tbody>%s'
         '</tbody></table></div>' % er) if er else "")
    left = left_out(C, wl, jobs)
    return ('<article class=wl id=ans-%s><h3>%s: %s</h3>%s%s%s%s<div class="chart" id="c-run-%s"></div>'
            '<p class="cap v-rel">Right of "equal", ClickHouse is faster. Log scale, the same for %s. The '
            'overall result from p90, p95 and p99 is under <a href="#tails">Tails and first runs</a>.</p>'
            '<p class="cap v-abs">The right column is the difference of the two typical times on its row. Log scale, '
            'the same for %s.</p>%s%s%s</article>'
            ) % (wl, wl, WL_DESC.get(wl, wl), rel, ab + disk_line(C, wl, jobs), sure, KEY, wl,
                 " and ".join(C.wls), " and ".join(C.wls), table, exch, left)


def _cfg(C, wl, label):
    """'the slice count at 16': a run's split settings."""
    p = C.F["per"][(wl, label)]["s"]
    return " and ".join("the %s at %s" % (S._plain(S.name_of(k)[0]), p.get(k, ("?",))[0]) for k in C.F["split"])


def _plural_name(C):
    nm = [S._plain(S.name_of(k)[0]) for k in C.F["split"]]
    return " and ".join(x + "s" for x in nm)


def left_out(C, wl, jobs):
    """Queries left out of a run's score: answers that differed (TC-VAL-01) or failed timed executions."""
    N = C.N
    lo_ = []
    fq = {}
    for j in jobs:
        for q in j["excluded"]["failed"]:
            fq.setdefault(("failed", q), []).append(j)
        for q in j["excluded"]["answers"]:
            fq.setdefault(("answers", q), []).append(j)
    for (k, q), js in sorted(fq.items(), key=lambda kv: int(kv[0][1][1:].rstrip("R"))):
        runs = ", ".join(j["label"] for j in js)
        if k == "answers":
            parts = []
            for j in js:
                x = j["queries"][q]
                if not x.get("cmp"):
                    parts.append("in %s it has no timing on both systems" % j["label"])
                    continue
                withq = geo_([j["queries"][z]["cmp"]["ratio"] for z in j["scored"]] + [x["cmp"]["ratio"]])
                parts.append("in %s its timings gave %s; with it the overall would be %s instead of %s" % (
                    j["label"], vals(C, wl, j, q, x["cmp"]),
                    N("%s|%s|overall_with_%s" % (wl, j["label"], q), withq, fpct1(withq)),
                    N("%s|%s|overall" % (wl, j["label"]), j["overall"]["ratio"], fpct1(j["overall"]["ratio"]))))
            lo_.append("<li>%s (%s): its answers differed beyond the tolerance in the answer check (TC-VAL-01); %s."
                       "</li>" % (ql(wl, q), runs, "; ".join(parts)))
            continue
        sides = [s for s in ("os", "ch") if any(j["queries"][q][s]["fail"] for j in js)]
        sys_ = " and ".join("OpenSearch" if s == "os" else "ClickHouse" for s in sides) or "OpenSearch"
        s0 = sides[0] if sides else "os"
        if all(not j["queries"][q][s0]["n"] for j in js) and all(j["queries"][q][s]["over"] for j in js
                                                                 for s in ("os", "ch")):
            ov = " and ".join(N("%s|%s|%s|%s|over" % (wl, j["label"], q, s0), j["queries"][q][s0]["over"]["median_ms"],
                                fmsU(j["queries"][q][s0]["over"]["median_ms"])) for j in js)
            o2 = "ch" if s0 == "os" else "os"
            oc = " and ".join(N("%s|%s|%s|%s|over" % (wl, j["label"], q, o2), j["queries"][q][o2]["over"]["median_ms"],
                                fmsU(j["queries"][q][o2]["over"]["median_ms"])) for j in js)
            tt = " and ".join("%s of %s" % (N("%s|%s|%s|%s|failed" % (wl, j["label"], q, s0),
                                                len(j["queries"][q][s0]["fail"]), str(len(j["queries"][q][s0]["fail"]))),
                                              N("%s|%s|%s|%s|timed_total" % (wl, j["label"], q, s0),
                                                len(j["queries"][q][s0]["fail"]),
                                                str(len(j["queries"][q][s0]["fail"]))))
                              for j in js)
            lim_s = js[0]["queries"][q][s0]["over"].get("limit_s") or 300
            lo_.append("<li>%s (%s): every timed %s execution reached the 60 s limit (%s). Timed again with a "
                       "%d s limit (TC-SER-06, median of 3), %s took %s and %s %s.</li>" % (
                           ql(wl, q), runs, sys_, tt, lim_s, "OpenSearch" if s0 == "os" else "ClickHouse", ov,
                           "ClickHouse" if s0 == "os" else "OpenSearch", oc))
            continue
        parts = []
        for j in js:
            x = j["queries"][q]
            tot = len(x[s0]["fail"]) + x[s0]["n"]
            head = "%s: %s of %s failed; the %d that succeeded give %s, and " % (
                j["label"], N("%s|%s|%s|%s|failed" % (wl, j["label"], q, s0), len(x[s0]["fail"]),
                              str(len(x[s0]["fail"]))),
                N("%s|%s|%s|%s|timed_total" % (wl, j["label"], q, s0), tot, str(tot)), x[s0]["n"],
                vals(C, wl, j, q, x["cmp"]) if x.get("cmp") else "no comparison")
            if not x.get("cmp"):
                parts.append(head[:-6])
                continue
            withq = geo_([j["queries"][z]["cmp"]["ratio"] for z in j["scored"]] + [x["cmp"]["ratio"]])
            if fpct1(withq) == fpct1(j["overall"]["ratio"]):
                parts.append(head + "with them the overall would stay at %s" % N(
                    "%s|%s|overall_with_%s" % (wl, j["label"], q), withq, fpct1(withq)))
            else:
                parts.append(head + "with them the overall would be %s instead of %s" % (
                    N("%s|%s|overall_with_%s" % (wl, j["label"], q), withq, fpct1(withq)),
                    N("%s|%s|overall" % (wl, j["label"]), j["overall"]["ratio"], fpct1(j["overall"]["ratio"]))))
        fs = [f for j in js for f in j["queries"][q][s0]["fail"]]
        kinds = sorted({f["status"] + (" HTTP %d" % f["http"] if f["http"] else "") for f in fs})
        lost = all(f.get("new_conn") or "connection" in (f.get("err") or "").lower() or "node" in
                   (f.get("err") or "").lower() for f in fs) and any(f["http"] for f in fs)
        lo_.append("<li>%s (%s): timed %s executions failed (%s%s). %s.</li>" % (
            ql(wl, q), runs, sys_, ", ".join(kinds),
            ", the engine reported a lost connection to a node mid-query" if lost else "", "; ".join(parts)))
    clean = [("OpenSearch", "os"), ("ClickHouse", "ch")]
    nofail = [nm for nm, s in clean if not any(x[s]["fail"] or x[s]["warm_fail"] or
                                              ((x[s]["first"] or {}).get("status") not in (None, "ok"))
                                              for j in jobs for x in j["queries"].values())]
    return ("<h4>Left out of the scores</h4><ul class=find>%s</ul><p class=cap>%sA query with a failed timed execution "
            "is left out of that run's scores.</p>" % (
                "".join(lo_), "".join("%s had no failed execution in any run. " % nm for nm in nofail))) if lo_ else ""

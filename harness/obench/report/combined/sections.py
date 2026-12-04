# SPDX-License-Identifier: Apache-2.0
"""The combined summary page (D-406), part 2: repeat runs, checks, tails, load and errors."""
from __future__ import annotations

import math

from .fmt import e, fgb, fms, fmsS, fmsU, fpct, frate, frows, gap_s, gap_v, rhu, chg, lim, words_list
from .page import LBL, _cfg, pairs_of, ql, same_config


def pairs_block(C):
    """The repeat-run table and its reading (empty when no workload ran twice at one size)."""
    N = C.N
    out = []
    for wl in C.wls:
        Ps = pairs_of(C, wl)
        if not Ps:
            continue
        rows = ""
        for P in Ps:
            A, B = C.by[(wl, P["a"])], C.by[(wl, P["b"])]
            k = "%s|%s~%s" % (wl, P["a"], P["b"])
            cfg = lambda lb: ("%s (%s)" % (lb, C.split_cells(C.by[(wl, lb)])[len("<td class=num>"):-len("</td>")])
                              if C.F["split"] else lb)
            rows += ("<tr><th scope=row class=nw>%s and %s</th><td class=num>%s and %s</td><td class=num>%s</td>"
                     "<td class=num>%s of %s</td><td class=num>%s of %s</td><td class=num>%s</td><td class=num>%s</td>"
                     "<td class=num>%s</td><td class=num>%s</td></tr>") % (
                cfg(P["a"]), cfg(P["b"]), N("%s|%s|overall" % (wl, P["a"]), A["overall"]["ratio"],
                                            fpct(A["overall"]["ratio"])),
                N("%s|%s|overall" % (wl, P["b"]), B["overall"]["ratio"], fpct(B["overall"]["ratio"])),
                N(k + "|overall_ba", P["overall_ba"], fpct(P["overall_ba"])),
                N(k + "|agree", P["agree"], str(P["agree"])), P["n"],
                N(k + "|b_in_a", P["b_in_a"], str(P["b_in_a"])), P["n"],
                N(k + "|med_change", math.exp(P["med_lr"]) - 1, chg(P["med_lr"])),
                N(k + "|p90_change", math.exp(P["p90_lr"]) - 1, chg(P["p90_lr"])),
                N(k + "|os_med_change", math.exp(P["os_med_lr"]) - 1, chg(P["os_med_lr"])),
                N(k + "|ch_med_change", math.exp(P["ch_med_lr"]) - 1, chg(P["ch_med_lr"])))
        dis = ["%s (%s %s, %s %s)" % (ql(wl, r["q"]), P["a"], LBL[r["va"]], P["b"], LBL[r["vb"]])
               for P in Ps for r in P["rows"] if r["va"] != r["vb"]]
        flips = [(P["a"], r["q"]) for P in Ps for r in P["rows"] if {r["va"], r["vb"]} == {"ch", "os"}]
        if flips:
            fl = "In %s the faster system itself changes between the stacks." % ", ".join(
                "%s (%s)" % (q, a) for a, q in flips)
        elif dis:
            fl = ('Each is a change between a verdict and "no measurable difference"; no query is faster on one '
                  'system on one stack and on the other system on the other stack.')
        else:
            fl = ""
        diffc = [P for P in Ps if not same_config(C, wl, P)]
        tl = lambda P: C.tier_of(wl, P["a"])
        if diffc:
            P0 = diffc[0]
            from .settings import values_on
            stacks = ("The A and B stacks have the same hardware, the same OpenSearch and ClickHouse versions and the "
                      "same data, but OpenSearch's %s (see <a href=\"#settings\">OpenSearch settings</a>). Each "
                      "difference in this table is the setting and the stack together. At each data size the two "
                      "stacks have different OpenSearch settings, so this campaign measures neither alone. ") % (
                values_on(C.F, (wl, P0["a"]), (wl, P0["b"])))
        else:
            stacks = ("The A and B stacks have the same hardware, the same OpenSearch and ClickHouse versions, the same "
                      "data and the same OpenSearch settings (see <a href=\"#settings\">OpenSearch settings</a>), so "
                      "each difference in this table is the difference between two identical stacks. ")
        frac = min(P["b_in_a"] / P["n"] for P in Ps)
        inside = " and ".join("%s of %d (%s)" % (N("%s|%s~%s|b_in_a" % (wl, P["a"], P["b"]), P["b_in_a"],
                                                   str(P["b_in_a"])), P["n"], tl(P)) for P in Ps)
        if frac < 0.5:
            ins = ("Only %s of B's ratios fall inside A's 95%% interval, so read a run's interval as the noise inside "
                   "that run only. ") % inside
        elif frac < 0.9:
            ins = ("%s of B's ratios fall inside A's 95%% interval, so a run's interval does not cover all of the "
                   "difference between two stacks. ") % inside
        else:
            ins = "%s of B's ratios fall inside A's 95%% interval. " % inside
        out.append('<div class=tw><table class="t wrap"><thead><tr><th scope=col class=nw>Runs%s</th>'
                   '<th scope=col class=num>Overall</th><th scope=col class=num>B / A, overall</th>'
                   '<th scope=col class=num>Same verdict</th><th scope=col class=num>B inside A\'s 95%% interval</th>'
                   '<th scope=col class=num>Median change of a query\'s ratio</th><th scope=col class=num>90th '
                   'percentile change</th><th scope=col class=num>Median change, OpenSearch time</th><th scope=col '
                   'class=num>Median change, ClickHouse time</th></tr></thead><tbody>%s</tbody></table></div>'
                   '<p>The verdicts that differ between the stacks: %s. %s</p>'
                   '<p class=reading><b>Our reading.</b> %sFrom A to B, OpenSearch\'s time relative to ClickHouse '
                   'changes by %s, and a query\'s ratio moves by a median of %s. %sA verdict that holds on both stacks '
                   'is the stronger evidence; that is why the matrix shows every run and the verdict strip.</p>' % (
                       " (%s)" % ", ".join(S_name(k) for k in C.F["split"]) if C.F["split"] else "", rows,
                       "; ".join(dis) if dis else "none", fl, stacks,
                       " and ".join("%s (%s)" % (N("%s|%s~%s|overall_ba" % (wl, P["a"], P["b"]), P["overall_ba"],
                                                   fpct(P["overall_ba"])), tl(P)) for P in Ps),
                       " and ".join("%s (%s)" % (N("%s|%s~%s|med_change" % (wl, P["a"], P["b"]),
                                                   math.exp(P["med_lr"]) - 1, chg(P["med_lr"])), tl(P)) for P in Ps),
                       ins))
    return "".join(out)


def S_name(k):
    from .settings import _plain, name_of
    return _plain(name_of(k)[0])


def rep_section(C, keys):
    """The heading, chart and caption of the repeat runs, with the table (pairs_block); empty without repeats."""
    body = pairs_block(C)
    if not body:
        return ""
    wl = [w for w in C.wls if pairs_of(C, w)][0]
    Ps = pairs_of(C, wl)
    tiers = words_list([C.tier_of(wl, P["a"]) for P in Ps])
    diffc = [P for P in Ps if not same_config(C, wl, P)]
    if diffc:
        P0 = diffc[0]
        a_t, b_t = C.F["tag"][(wl, P0["a"])] or _cfg(C, wl, P0["a"]), C.F["tag"][(wl, P0["b"])] or \
            _cfg(C, wl, P0["b"]).replace("the ", "", 1).replace(" at ", " ")
        head = "%s on two stacks: %s (A) and %s (B)" % (tiers, a_t, b_t)
        ac, bc = " (%s)" % a_t, " (%s)" % b_t
    else:
        head = "%s on two stacks with the same configuration" % tiers
        ac = bc = ""
    return ('  <h3>%s</h3>\n  %s\n  <div class="chart" id="c-rep"></div>\n  <p class="cap">Each mark is one query: '
            'across, its result on the A stack%s; up, on the B stack%s, with each run\'s 95%% interval as whiskers. On '
            'the dashed diagonal the two stacks give the same result. Filled marks have the same verdict on both '
            '(orange ClickHouse faster, green OpenSearch faster, grey no measurable difference); hollow marks have '
            'different verdicts. Log scale.</p>\n%s') % (head, keys["key_rep"], ac, bc, body)


def checks_block(C):
    N, pctN = C.N, C.pctN
    cj = [j for j in C.jobs if j["nocache"]["n"]]
    t1 = ""
    if cj:
        lo = min(cj, key=lambda j: j["nocache"]["ch_cost"])
        hi = max(cj, key=lambda j: j["nocache"]["ch_cost"])
        per = []
        for wl in C.wls:
            js = [j for j in cj if j["wl"] == wl]
            if not js:
                continue
            a = min(js, key=lambda j: j["nocache"]["ratio"])
            b = max(js, key=lambda j: j["nocache"]["ratio"])
            c = min(js, key=lambda j: j["overall"]["ratio"])
            d = max(js, key=lambda j: j["overall"]["ratio"])
            per.append("%s %s to %s (with the cache, %s to %s)" % (
                wl, pctN("%s|%s|nocache_ratio" % (wl, a["label"]), a["nocache"]["ratio"]),
                pctN("%s|%s|nocache_ratio" % (wl, b["label"]), b["nocache"]["ratio"]),
                pctN("%s|%s|overall" % (wl, c["label"]), c["overall"]["ratio"]),
                pctN("%s|%s|overall" % (wl, d["label"]), d["overall"]["ratio"])))
        t1 = ('<p>ClickHouse remembers which parts of a table a filter has already excluded (its query condition '
              'cache). TC-SER-04 times every query on ClickHouse again with that cache off. Per run, ClickHouse\'s '
              'medians change by %s (%s %s) to %s (%s %s) as a geometric mean, so the comparison does not depend on '
              'that cache. With the cache off, the overall result would be %s.</p>') % (
            pctN("%s|%s|nocache_ch_cost" % (lo["wl"], lo["label"]), lo["nocache"]["ch_cost"]), lo["wl"], lo["label"],
            pctN("%s|%s|nocache_ch_cost" % (hi["wl"], hi["label"]), hi["nocache"]["ch_cost"]), hi["wl"], hi["label"],
            "; ".join(per))
    fl = [j for j in C.jobs if (j["cal"].get("os") or {}).get("floor") and (j["cal"].get("ch") or {}).get("floor")]
    if not fl:
        return t1, "<p>No run includes this test.</p>"
    kinds = [k for k in ("frontend", "engine", "pull_unique") if all(k in j["cal"]["os"]["floor"] and
                                                                      k in j["cal"]["ch"]["floor"] for j in fl)]
    rows = ""
    for j in fl:
        cells = ""
        for kind in kinds:
            for s in ("os", "ch"):
                v = j["cal"][s]["floor"][kind]["p50"]
                cells += "<td class=num>%s</td>" % N("%s|%s|floor|%s|%s" % (j["wl"], j["label"], kind, s), v, fms(v))
        gap = j["cal"]["os"]["floor"]["engine"]["p50"] - j["cal"]["ch"]["floor"]["engine"]["p50"]
        cells += "<td class=num>%s</td>" % N("%s|%s|floor|engine_gap" % (j["wl"], j["label"]), gap, fmsS(gap))
        rows += "<tr><th scope=row class=nw>%s %s</th>%s</tr>" % (j["wl"], j["label"], cells)
    req = {k: (fl[0]["cal"]["os"]["floor"][k].get("request"), fl[0]["cal"]["ch"]["floor"][k].get("request"))
           for k in kinds}
    gaps = [j["cal"]["os"]["floor"]["engine"]["p50"] - j["cal"]["ch"]["floor"]["engine"]["p50"] for j in fl]
    same = all(j["cal"]["ch"]["floor"]["frontend"].get("request") == j["cal"]["ch"]["floor"]["engine"].get("request")
               for j in fl)
    ns = sorted({j["cal"][s]["floor"][k].get("n") for j in fl for s in ("os", "ch") for k in kinds})
    nw = "{:,}".format(ns[0]) if len(ns) == 1 else "%s to %s" % ("{:,}".format(ns[0]), "{:,}".format(ns[-1]))
    without = [wl for wl in C.wls if not any(j["wl"] == wl for j in fl)]
    some = [j for j in C.jobs if j not in fl and j["wl"] not in without]
    miss = ("The %s runs do not include this test." % " and ".join(without) if without else "") + \
        (" %s do not include it." % ", ".join("%s %s" % (j["wl"], j["label"]) for j in some) if some else "")
    t2 = ('<p>TC-CAL-02 times three requests of growing work, %s of each, one at a time: a request that does no '
          'work (OpenSearch <code>%s</code>, ClickHouse <code>%s</code>), one that enters the query engine and does no '
          'work (<code>%s</code>, <code>%s</code>), and Q0, which reads 100 timestamps of a 10-hour window.%s %s</p>'
          '<div class=tw><table class=t><thead><tr><th scope=col rowspan=2>Run</th>'
          '<th scope=colgroup colspan=2>No work (ms)</th><th scope=colgroup colspan=2>Engine, no work (ms)</th>'
          '<th scope=colgroup colspan=2>Q0, 100 rows (ms)</th><th scope=col rowspan=2 class=num>Engine gap</th></tr>'
          '<tr><th class=num>OS</th><th class=num>CH</th><th class=num>OS</th><th class=num>CH</th><th class=num>OS'
          '</th><th class=num>CH</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>Medians. OS: '
          'OpenSearch, CH: ClickHouse. Engine gap: OpenSearch minus ClickHouse for the engine request.</p>'
          '<p class=reading><b>Our reading.</b> Entering the OpenSearch query engine costs %s to %s more per request '
          'than entering ClickHouse\'s, before any data is read. For the fastest queries, a difference of about that '
          'size in the absolute view is this fixed cost, not the work of the query.</p>') % (
        nw, e(req["frontend"][0] or ""), e(req["frontend"][1] or ""), e(req["engine"][0] or ""),
        e(req["engine"][1] or ""),
        " On ClickHouse the first two kinds send the same request, timed separately." if same else "", miss,
        rows, N("floor|engine_gap|min", min(gaps), fmsU(min(gaps))), N("floor|engine_gap|max", max(gaps),
                                                                       fmsU(max(gaps))))
    return t1, t2


def load_reading(C):
    N = C.N
    ing = [(j, j["ing"]["ch"]["rows_per_s"] / j["ing"]["os"]["rows_per_s"]) for j in C.jobs]
    sto = [(j, j["sto"]["os"]["total"] / j["sto"]["ch"]["total"]) for j in C.jobs]
    a, b = min(ing, key=lambda x: x[1]), max(ing, key=lambda x: x[1])
    c, d = min(sto, key=lambda x: x[1]), max(sto, key=lambda x: x[1])
    return ('<p class=reading><b>Our reading.</b> ClickHouse loads %s (%s %s) to %s (%s %s) as many rows per second as '
            'OpenSearch. OpenSearch stores %s (%s %s) to %s (%s %s) the bytes of ClickHouse (live segments against '
            'active parts, D-467).</p>') % (
        N("%s|%s|ing|ratio" % (a[0]["wl"], a[0]["label"]), a[1], "%s\u00d7" % rhu(a[1], 1)), a[0]["wl"], a[0]["label"],
        N("%s|%s|ing|ratio" % (b[0]["wl"], b[0]["label"]), b[1], "%s\u00d7" % rhu(b[1], 1)), b[0]["wl"], b[0]["label"],
        N("%s|%s|sto|ratio" % (c[0]["wl"], c[0]["label"]), c[1], "%s\u00d7" % rhu(c[1], 2)), c[0]["wl"], c[0]["label"],
        N("%s|%s|sto|ratio" % (d[0]["wl"], d[0]["label"]), d[1], "%s\u00d7" % rhu(d[1], 2)), d[0]["wl"], d[0]["label"])


def tails_reading(C):
    pctN = C.pctN
    J = C.jobs
    a, b = min(J, key=lambda j: j["pct"]["p99"]), max(J, key=lambda j: j["pct"]["p99"])
    c, d = min(J, key=lambda j: j["overall"]["ratio"]), max(J, key=lambda j: j["overall"]["ratio"])
    # where first executions widen the gap most: the workload and size of the run with the largest first / median
    top = max(J, key=lambda j: math.log(j["first"]["ratio"]) - math.log(j["overall"]["ratio"]))
    grp = [j for j in J if j["wl"] == top["wl"] and j["tier"] == top["tier"]]
    lab = lambda j: j["label"]
    return ('<p class=reading><b>Our reading.</b> A query\'s slow executions keep about the same gap as its median: the '
            'overall result from p99 is %s (%s %s) to %s (%s %s), against %s (%s %s) to %s (%s %s) from the medians. '
            'First executions widen the gap most, in %s at %s: %s, against %s from the medians.</p>') % (
        pctN("%s|%s|pct|p99" % (a["wl"], a["label"]), a["pct"]["p99"]), a["wl"], a["label"],
        pctN("%s|%s|pct|p99" % (b["wl"], b["label"]), b["pct"]["p99"]), b["wl"], b["label"],
        pctN("%s|%s|overall" % (c["wl"], c["label"]), c["overall"]["ratio"]), c["wl"], c["label"],
        pctN("%s|%s|overall" % (d["wl"], d["label"]), d["overall"]["ratio"]), d["wl"], d["label"],
        top["wl"], top["tier"],
        " and ".join("%s (%s)" % (pctN("%s|%s|first" % (j["wl"], j["label"]), j["first"]["ratio"]), lab(j))
                     for j in grp),
        " and ".join(pctN("%s|%s|overall" % (j["wl"], j["label"]), j["overall"]["ratio"]) for j in grp))


def valtxt(j):
    out = []
    for t in ("TC-VAL-01", "TC-VAL-02"):
        c = j["val"][t]["counts"] or {}
        bo = j["val"][t]["by_outcome"] or {}
        s = "%s: %s same" % (t[3:], c.get("match", 0))
        if c.get("approx"):
            s += ", %s within tolerance" % c["approx"]
        if c.get("mismatch"):
            s += ", %s differ (%s)" % (c["mismatch"], ", ".join(ql(j["wl"], q) for q in bo.get("mismatch") or []))
        out.append(s)
    return "; ".join(out)


def load_block(C):
    N = C.N
    rows = ""
    for j in C.jobs:
        r = j["sto"]["os"]["total"] / j["sto"]["ch"]["total"]
        rows += ("<tr><th scope=row class=nw>%s %s</th><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td>"
                 "<td class=num>%s</td><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td>"
                 "<td class=wr>%s</td></tr>") % (
            j["wl"], j["label"], frows(j["rows"]),
            N("%s|%s|ing|os" % (j["wl"], j["label"]), j["ing"]["os"]["rows_per_s"], frate(j["ing"]["os"]["rows_per_s"])),
            N("%s|%s|ing|ch" % (j["wl"], j["label"]), j["ing"]["ch"]["rows_per_s"], frate(j["ing"]["ch"]["rows_per_s"])),
            N("%s|%s|sto|os" % (j["wl"], j["label"]), j["sto"]["os"]["total"], fgb(j["sto"]["os"]["total"])),
            N("%s|%s|sto|ch" % (j["wl"], j["label"]), j["sto"]["ch"]["total"], fgb(j["sto"]["ch"]["total"])),
            N("%s|%s|sto|ratio" % (j["wl"], j["label"]), r, "%s\u00d7" % rhu(r, 2)),
            N("%s|%s|parquet" % (j["wl"], j["label"]), j["parquet_bytes"], fgb(j["parquet_bytes"])),
            valtxt(j))
    return rows


GATE = {"G-03": "row check after the load", "G-04": "cluster health; ClickHouse merges still running",
        "G-19": "ClickHouse text-index plan check", "G-22": "OpenSearch mapping check against the schema file"}


def errors_block(C):
    rows = ""
    for j in C.jobs:
        for q, x in sorted(j["queries"].items(), key=lambda kv: (len(kv[0]), kv[0])):
            for s in ("os", "ch"):
                fails = x[s]["fail"]
                fr = x[s]["first"] or {}
                sysn = "OpenSearch" if s == "os" else "ClickHouse"
                if fails:
                    kinds = {}
                    for f in fails:
                        kinds.setdefault((f["status"], f["http"]), []).append(f)
                    for (stt, http), fs in kinds.items():
                        reason = sorted({f["err"] for f in fs})
                        rows += ("<tr><td>%s %s</td><td>%s</td><td>%s</td><td>TC-SER-01</td><td class=num>%s of %s</td>"
                                 "<td>%s</td><td>%s</td><td>%s</td></tr>") % (
                            j["wl"], j["label"], ql(j["wl"], q), sysn, len(fs), len(fails) + x[s]["n"],
                            e(stt) + (" HTTP %d" % http if http else ""),
                            "%s to %s" % (fmsU(min(f["ms"] for f in fs)), fmsU(max(f["ms"] for f in fs))),
                            "<br>".join(e(r) for r in reason))
                if x[s]["warm_fail"]:
                    rows += ("<tr><td>%s %s</td><td>%s</td><td>%s</td><td>TC-SER-01 warm-up</td><td class=num>%s of %s"
                             "</td><td>%s</td><td></td><td>warm-up executions, not timed</td></tr>") % (
                        j["wl"], j["label"], ql(j["wl"], q), sysn, len(x[s]["warm_fail"]), x[s]["warm"],
                        e(x[s]["warm_fail"][0]["status"]))
                if fr and fr.get("status") not in (None, "ok"):
                    rows += ("<tr><td>%s %s</td><td>%s</td><td>%s</td><td>TC-SER-02</td><td class=num>1 of 1</td>"
                             "<td>%s</td><td>%s</td><td>%s</td></tr>") % (
                        j["wl"], j["label"], ql(j["wl"], q), sysn, e(fr["status"]),
                        fmsU(fr["ms"]) if fr.get("ms") else "", e(fr.get("err") or ""))
    if not rows:
        rows = "<tr><td colspan=8>No failed execution in any run.</td></tr>"
    rr = ""
    for j in C.jobs:
        for u, A in sorted(j["unit_attempts"].items()):
            if len(A) <= 1:
                continue
            desc = []
            for a in A:
                d = "attempt %d %s" % (a["attempt"], a["status"])
                if a.get("gates_failed"):
                    d += " (%s)" % ", ".join("%s, %s" % (g, GATE.get(g, "check")) for g in a["gates_failed"])
                desc.append(d)
            extra = ""
            if u == "r1-TC-STO-01-os":
                at = j["sto"]["os"]["attempts"]
                sup = " ".join(str((x.get("superseded") or {}).get("reason") or "")
                               for x in (j.get("sto_ident") or {}).get("os", {}).get("superseded") or [])
                extra = "OpenSearch storage: first measurement %s, second %s%s" % (
                    fgb([a for a in at if not a["current"]][0]["total"]), fgb([a for a in at if a["current"]][0]["total"]),
                    ", taken after OpenSearch's segment merges had finished" if "merge" in sup else "")
            if u in ("r1-TC-STO-01-cs", "r1-TC-STO-01-ch"):
                at = j["sto"]["ch"]["attempts"]
                extra = "ClickHouse storage %s, then %s" % (fgb(at[0]["total"]), fgb(at[-1]["total"]))
            rr += "<tr><td>%s %s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                j["wl"], j["label"], e(u[3:]), "; ".join(desc), extra)
    if not rr:
        rr = "<tr><td colspan=4>Every unit ran once.</td></tr>"
    return rows, rr


def ncount(C):
    N = C.N
    ns = [j["queries"][q][s_]["n"] for j in C.jobs for q in j["scored"] for s_ in ("os", "ch")]
    n20 = sum(1 for n in ns if n == max(ns))
    return ("%s of the %s scored query-and-system results have %d timed executions; the fewest is %d" % (
        N("all|n_at_max", n20, "{:,}".format(n20)), N("all|n_results", len(ns), "{:,}".format(len(ns))), max(ns),
        min(ns)))


def aa_n(C):
    out = []
    for wl in C.wls:
        ns = {len(((j["aa_per"] or {}).get(s_) or {})) for j in C.W[wl] for s_ in ("os", "ch")}
        out.append("%s queries in %s" % ("/".join(str(n) for n in sorted(ns)), wl))
    return " and ".join(out)


def val2note(C):
    xs = []
    for j in C.jobs:
        v1 = set((j["val"]["TC-VAL-01"]["by_outcome"] or {}).get("mismatch") or [])
        for q in (j["val"]["TC-VAL-02"]["by_outcome"] or {}).get("mismatch") or []:
            if q not in v1 and q in j["scored"]:
                xs.append("%s in %s %s" % (q, j["wl"], j["label"]))
    return ("A difference found only in TC-VAL-02, the answer check over more parameter values, is reported in the "
            "load table but does not remove the query from the score: %s." % ", ".join(xs)) if xs else ""


def quad_choice(C):
    """(the run with the smallest typical gap, the run with the largest), both at the reference configuration."""
    d = [j for j in C.jobs if C.dflt(j)] or C.jobs
    return min(d, key=gap_v), max(d, key=gap_v)


def quadp(C):
    N = C.N
    x, j = quad_choice(C)
    sc, Q = j["scored"], j["queries"]
    lab = "%s %s" % (j["wl"], j["label"])
    sm = [q for q in sc if abs(Q[q]["cmp"]["diff"]) < 100]
    bg = [q for q in sc if Q[q]["cmp"]["ratio"] < j["overall"]["ratio"]]
    out = ("In %s %s, OpenSearch takes %s longer overall, yet a typical query takes only %s longer." % (
        x["wl"], x["label"], N("%s|%s|overall" % (x["wl"], x["label"]), x["overall"]["ratio"],
                               fpct(x["overall"]["ratio"])),
        N("%s|%s|gm_gap_shown" % (x["wl"], x["label"]), gap_v(x), gap_s(x, False))))
    if sm and bg:
        a = max(sm, key=lambda q: Q[q]["cmp"]["ratio"])
        b = max(bg, key=lambda q: Q[q]["cmp"]["diff"])
        out += (" In %s, %s takes %s longer on OpenSearch, a difference of %s, while %s takes only %s longer but %s." % (
            lab, ql(j["wl"], a), N("%s|%s|%s|ratio" % (j["wl"], j["label"], a), Q[a]["cmp"]["ratio"],
                                   fpct(Q[a]["cmp"]["ratio"])),
            N("%s|%s|%s|diff" % (j["wl"], j["label"], a), Q[a]["cmp"]["diff"], fmsS(Q[a]["cmp"]["diff"])),
            ql(j["wl"], b), N("%s|%s|%s|ratio" % (j["wl"], j["label"], b), Q[b]["cmp"]["ratio"],
                              fpct(Q[b]["cmp"]["ratio"])),
            N("%s|%s|%s|diff" % (j["wl"], j["label"], b), Q[b]["cmp"]["diff"], fmsS(Q[b]["cmp"]["diff"]))))
    return out + (" A percentage says how many times longer one system takes; milliseconds say whether a user would "
                  "notice. The two views can rank the same queries differently.")


def mx_example(C):
    """'which is why, for example, +17% can be a tie in one run and +23% a ClickHouse win in another', from the runs:
    the largest tie in the run with the widest noise limit, and the smallest ClickHouse win at least as large in a
    run with a narrower limit. Empty when the runs hold no such pair."""
    N = C.N
    wide = max(C.jobs, key=lambda j: j["thr"])
    ties = [q for q in wide["scored"] if wide["queries"][q]["cmp"]["verdict"] == "nd" and
            wide["queries"][q]["cmp"]["ratio"] > 1]
    if not ties:
        return ""
    q1 = max(ties, key=lambda q: wide["queries"][q]["cmp"]["ratio"])
    r1 = wide["queries"][q1]["cmp"]["ratio"]
    wins = [(j, q) for j in C.jobs if j["thr"] < r1 - 1 for q in j["scored"]
            if j["queries"][q]["cmp"]["verdict"] == "ch" and j["queries"][q]["cmp"]["ratio"] >= r1]
    if not wins:
        return ""
    j2, q2 = min(wins, key=lambda x: x[0]["queries"][x[1]]["cmp"]["ratio"])
    return ("which is why, for example, %s can be a tie in one run (%s %s %s) and %s a ClickHouse win in another "
            "(%s %s %s).") % (
        N("%s|%s|%s|ratio" % (wide["wl"], wide["label"], q1), r1, fpct(r1)), wide["wl"], wide["label"], q1,
        N("%s|%s|%s|ratio" % (j2["wl"], j2["label"], q2), j2["queries"][q2]["cmp"]["ratio"],
          fpct(j2["queries"][q2]["cmp"]["ratio"])), j2["wl"], j2["label"], q2)

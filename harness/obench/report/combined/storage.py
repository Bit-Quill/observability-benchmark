# SPDX-License-Identifier: Apache-2.0
"""The combined summary page (D-406), part 3: storage, the re-read on the clusters, OpenSearch settings."""
from __future__ import annotations

from . import collect
from . import extra as X
from . import settings as S
from .fmt import e, fbytes_chg, fgb, frows, frows_short, fpct, ms1, rhu, words_list
from .page import TNAME, pairs_of, same_config, trange


def _rr(j):
    return j["sto"]["os"]["total"] / j["sto"]["ch"]["total"]


def _rng(C, js):
    a, b = min(js, key=_rr), max(js, key=_rr)
    if a is b:
        return C.N("%s|%s|sto|ratio" % (a["wl"], a["label"]), _rr(a), "%s\u00d7" % rhu(_rr(a), 2)) + \
            " (%s)" % a["label"]
    return "%s (%s) to %s (%s)" % (C.N("%s|%s|sto|ratio" % (a["wl"], a["label"]), _rr(a), "%s\u00d7" % rhu(_rr(a), 2)),
                                   a["label"], C.N("%s|%s|sto|ratio" % (b["wl"], b["label"]), _rr(b),
                                                   "%s\u00d7" % rhu(_rr(b), 2)), b["label"])


def copies_text(C):
    """'each OpenSearch index has 6 primary shards and no replicas, and the ClickHouse cluster has 3 shards with 1
    replica each', from the counted storage records, when every run agrees."""
    osr = {(v.get("pri"), v.get("rep")) for j in C.jobs for v in
           ((j.get("sto_ident") or {}).get("os") or {}).get("targets", {}).values()}
    chc = {((((j.get("sto_ident") or {}).get("ch") or {}).get("cluster") or {}).get("shards"),
            (((j.get("sto_ident") or {}).get("ch") or {}).get("cluster") or {}).get("replicas_per_shard"))
           for j in C.jobs}
    if len(osr) != 1 or len(chc) != 1 or None in list(osr)[0] or None in list(chc)[0]:
        return ""
    (pri, rep), (sh, rp) = list(osr)[0], list(chc)[0]
    one = rep == 0 and rp == 1
    return (" %s: each OpenSearch index has %d primary shards and %s, and the ClickHouse cluster has %d shards with "
            "%d replica%s each." % ("Both systems hold one copy of the data" if one else "Copies of the data", pri,
                                    "no replicas" if rep == 0 else "%d replica%s" % (rep, "" if rep == 1 else "s"),
                                    sh, rp, "" if rp == 1 else "s"))


def ch_hosts(C):
    """'3 nodes' when every run's ClickHouse cluster has the same host count, else 'nodes'."""
    n = {((((j.get("sto_ident") or {}).get("ch") or {}).get("cluster") or {}).get("hosts")) for j in C.jobs}
    return "%d nodes" % list(n)[0] if len(n) == 1 and None not in n else "nodes"


def stack_spread(C):
    """The table whose size differs most between the two stacks of one size (more than 2% on OpenSearch), with the
    segment counts: one sentence, or empty."""
    best = None
    for wl in C.wls:
        for P in pairs_of(C, wl):
            A, B = C.by[(wl, P["a"])], C.by[(wl, P["b"])]
            for t in A["sto"]["os"]["targets"]:
                if t not in B["sto"]["os"]["targets"]:
                    continue
                d = abs(A["sto"]["os"]["targets"][t] / B["sto"]["os"]["targets"][t] - 1)
                if best is None or d > best[0]:
                    best = (d, wl, P["a"], P["b"], t)
    if not best or best[0] <= 0.02:
        return ""
    _, wl, a, b, t = best
    seg = lambda lb: ((C.by[(wl, lb)].get("sto_ident") or {}).get("os") or {}).get("targets", {}).get(t, {}).get(
        "stats.segments_count")
    gbk = lambda lb, s: C.N("%s|%s|sto|%s|%s" % (wl, lb, s, t), C.by[(wl, lb)]["sto"][s]["targets"][t],
                            fgb(C.by[(wl, lb)]["sto"][s]["targets"][t]))
    segs = ""
    if seg(a) is not None and seg(b) is not None:
        segs = " (%s and %s segments)" % (C.N("%s|%s|os_segments|%s" % (wl, a, t), seg(a), str(seg(a))),
                                          C.N("%s|%s|os_segments|%s" % (wl, b, t), seg(b), str(seg(b))))
    return (" The same rows can take different space on the two stacks of one size: the %s %s %s table takes %s on %s "
            "and %s on %s in OpenSearch%s, and %s and %s in ClickHouse." % (
                wl, C.tier_of(wl, a), TNAME.get(t, t), gbk(a, "os"), a, gbk(b, "os"), b, segs, gbk(a, "ch"),
                gbk(b, "ch")))


DAG = '<sup class=xmark title="its store on disk is larger: files no live segment uses (see below)">\u2020</sup>'


def extra_block(C) -> str:
    """D-408, D-467: the OpenSearch indexes whose store on disk exceeds their live segments by more than X.EXTRA_MIN.
    Every size and ratio of the page counts live segments (D-467); this block gives those indexes' store on disk and
    the OpenSearch / ClickHouse ratio of the store beside them; with --live, what the re-read shows about those
    shards. Empty when no index exceeds it."""
    N = C.N
    aff = X.affected(C.jobs)
    if not aff:
        return ""
    others = [x for j in C.jobs for tt, (_, _, x) in X.per_index(j).items()
              if not any(a[0] is j and a[1] == tt for a in aff)]
    rows, runs = "", []
    for j in C.jobs:
        mine = [a for a in aff if a[0] is j]
        if not mine:
            continue
        w, lb = j["wl"], j["label"]
        runs.append("%s %s" % (w, lb))
        P = X.per_index(j)
        items = [(a[1], a[2], a[3], a[4]) for a in mine]
        if len(j["sto"]["os"]["targets"]) > 1:
            items.append(("both", sum(st for st, _, _ in P.values()), sum(g for _, g, _ in P.values()),
                          sum(x for _, _, x in P.values())))
        for i, (tt, s, g, x) in enumerate(items):
            ch = j["sto"]["ch"]["total"] if tt == "both" else j["sto"]["ch"]["targets"][tt]
            k = "%s|%s|sto|%%s|%s" % (w, lb, tt)
            on = s                              # the store on disk; the page's other cells count live segments
            rows += ("<tr%s>%s<td>%s</td><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td>"
                     "<td class=num>%s</td><td class=num>%s</td></tr>") % (
                " class=tot" if tt == "both" else "",
                ("<th scope=row class=nw rowspan=%d>%s %s</th>" % (len(items), w, lb)) if i == 0 else "",
                "both tables" if tt == "both" else TNAME.get(tt, tt),
                N(k % "os_store", on, fgb(on)), N(k % "os_live", g, fgb(g)), N(k % "os_extra", x, fgb(x)),
                N(k % "ratio_store", on / ch, "%s\u00d7" % rhu(on / ch, 2)),
                N(k % "ratio_live", g / ch, "%s\u00d7" % rhu(g / ch, 2)))
    mx = max(others) if others else 0
    tabs = words_list(["the %s %s %s index" % (a[0]["wl"], a[0]["label"], TNAME.get(a[1], a[1])) for a in aff])
    out = ('<h3>OpenSearch space that no live segment uses</h3><p>Each run\'s storage test records, for every '
           'OpenSearch index, its primaries\' store size (<code>_cat/indices</code>) and the bytes of its live primary '
           'segments (<code>_cat/segments</code>). Every OpenSearch size and ratio on this page counts the live '
           'segments, as ClickHouse is counted by its active parts (D-467). For %s, the store on disk is larger than '
           'the live segments by more than %s%s: it still holds the files of segments a merge replaced. The numbers '
           'marked %s above are live segments; the table below gives each of these indexes on disk as well.</p>') % (
        tabs, N("sto|os_extra_min", X.EXTRA_MIN, "{:,} B".format(X.EXTRA_MIN)),
        ("; for every other index it is at most %s larger" % N("sto|os_extra_other_max", mx, "{:,} B".format(mx)))
        if others else "", DAG)
    out += ('<div class=tw><table class="t sto"><thead><tr><th scope=col>Run</th><th scope=col>Table</th>'
            '<th scope=col class=num>OpenSearch store on disk</th><th scope=col class=num>Live segments</th>'
            '<th scope=col class=num>Not used by a live segment</th><th scope=col class=num>OS store / CH</th>'
            '<th scope=col class=num>OS live / CH (counted)</th></tr></thead><tbody>%s</tbody></table></div>'
            '<p class=cap>ClickHouse is the same in both ratios: <code>bytes_on_disk</code> of its active parts. "Both '
            'tables" sums every table of the run.</p>') % rows
    if C.live and any((C.live.get("%s|%s" % (a[0]["wl"], a[0]["label"])) or {}).get("os_shards") for a in aff):
        lines = []
        for j, tt, s, g, x in aff:
            L = C.live.get("%s|%s" % (j["wl"], j["label"])) or {}
            r = X.live_shards(L, tt)
            if not r:
                lines.append("%s %s %s: not read" % (j["wl"], j["label"], TNAME.get(tt, tt)))
                continue
            k = "live|%s|%s|%%s|%s" % (j["wl"], j["label"], tt)
            es, au = X.shard_list(r["extra_shards"]), X.shard_list(r["all_uncommitted"])
            same = sorted(r["extra_shards"]) == sorted(r["all_uncommitted"])
            still = r["extra"] > X.EXTRA_MIN
            lines.append(("%s %s %s: %s not used by a live segment%s; the primary shards holding more than %s of it "
                          "are %s, and the primary shards whose segments are all uncommitted are %s%s") % (
                j["wl"], j["label"], TNAME.get(tt, tt), N(k % "os_extra", r["extra"], fgb(r["extra"])),
                " now, so the space is still there" if still else " now, so the space is gone",
                N("sto|shard_extra_min", X.SHARD_MIN, "{:,} B".format(X.SHARD_MIN)),
                N(k % "extra_shards", es, es), N(k % "uncommitted_shards", au, au),
                " (the same shards)" if same else " (not the same shards)"))
        others_now = []
        for j in C.jobs:
            L = C.live.get("%s|%s" % (j["wl"], j["label"])) or {}
            for tt in ((L.get("os_shards") or {})):
                if any(a[0] is j and a[1] == tt for a in aff):
                    continue
                r = X.live_shards(L, tt)
                if r:
                    others_now.append(r["extra"])
        lw = live_when(C.live)
        out += ('<p>Read again on %s UTC (<code>_cat/shards</code> and <code>_cat/segments</code> with its '
                '<code>committed</code> column, read-only): %s.%s</p>') % (
            N("live|read_at", lw, lw), "; ".join(lines),
            (" Every other index has at most %s outside its live segments." % N(
                "live|os_extra_other_max", max(others_now), "{:,} B".format(max(others_now)))) if others_now else "")
    return out


def storage_block(C, keys):
    N = C.N
    marked = {(a[0]["wl"], a[0]["label"], a[1]) for a in X.affected(C.jobs)}
    marked |= {(w, lb, "both") for (w, lb, _) in set(marked)}
    rows = ""
    for j in C.jobs:
        w, lb = j["wl"], j["label"]
        ts = list(j["sto"]["os"]["targets"])
        pqt = j.get("parquet_t") or {}
        items = [(t, j["sto"]["os"]["targets"][t], j["sto"]["ch"]["targets"][t], (pqt.get(t) or {}).get("rows"))
                 for t in ts]
        if len(ts) > 1:
            items.append(("both", j["sto"]["os"]["total"], j["sto"]["ch"]["total"], j["rows"]))
        for i, (t, o, c, n) in enumerate(items):
            k = "%s|%s|sto|%%s|%s" % (w, lb, t)
            rows += ("<tr%s>%s<td>%s</td><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td>"
                     "<td class=num>%s</td><td class=num>%s</td><td class=num>%s</td></tr>") % (
                " class=tot" if t == "both" else "",
                ("<th scope=row class=nw rowspan=%d>%s %s</th>" % (len(items), w, lb)) if i == 0 else "",
                "both tables" if t == "both" else TNAME.get(t, t),
                N("%s|%s|rows|%s" % (w, lb, t), n, frows(n)),
                N(k % "os", o, fgb(o)) + (DAG if (w, lb, t) in marked else ""), N(k % "ch", c, fgb(c)),
                N(k % "ratio", o / c, "%s\u00d7" % rhu(o / c, 2)) + (DAG if (w, lb, t) in marked else ""),
                N(k % "os_per_row", o / n, "%s B" % int(rhu(o / n, 0))),
                N(k % "ch_per_row", c / n, "%s B" % int(rhu(c / n, 0))))
    src = ""
    for j in C.jobs:
        w, lb = j["wl"], j["label"]
        P = j.get("parquet_t") or {}
        its = [(t, j["sto"]["os"]["targets"][t], j["sto"]["ch"]["targets"][t], P[t]["bytes"]) for t in P]
        if len(its) > 1:
            its.append(("both", j["sto"]["os"]["total"], j["sto"]["ch"]["total"], j["parquet_bytes"]))
        for i, (t, o, c, p) in enumerate(its):
            sfx = "" if t == "both" or len(its) == 1 else "|" + t
            src += ("<tr%s>%s<td>%s</td><td class=num>%s</td><td class=num>%s</td><td class=num>%s</td></tr>") % (
                " class=tot" if t == "both" else "",
                ("<th scope=row class=nw rowspan=%d>%s %s</th>" % (len(its), w, lb)) if i == 0 else "",
                "both tables" if t == "both" else TNAME.get(t, t),
                N("%s|%s|parquet%s" % (w, lb, sfx), p, fgb(p)),
                N("%s|%s|sto|os_src%s" % (w, lb, sfx), o / p, "%s\u00d7" % rhu(o / p, 2)),
                N("%s|%s|sto|ch_src%s" % (w, lb, sfx), c / p, "%s\u00d7" % rhu(c / p, 2)))
    wides, splits = "", []
    for wl in C.wls:
        js = C.W[wl]
        ts = list(js[0]["sto"]["os"]["targets"])
        if len(ts) < 2:
            continue
        splits.append("In %s the %s tables differ: %s." % (wl, NUMW(len(ts)), ", ".join(
            ("the %s table takes %s" if i == 0 else "the %s table %s") % (TNAME.get(t, t), trange(C, js, t))
            for i, t in enumerate(ts))))
        wide = ""
        for j in js:
            cells = ""
            for t in ts + ["both"]:
                o = j["sto"]["os"]["total"] if t == "both" else j["sto"]["os"]["targets"][t]
                c = j["sto"]["ch"]["total"] if t == "both" else j["sto"]["ch"]["targets"][t]
                k = "%s|%s|sto|%%s|%s" % (wl, j["label"], t)
                cells += "<td class='num g0'>%s</td><td class=num>%s</td><td class='num rt'>%s</td>" % (
                    N(k % "os", o, fgb(o)) + (DAG if (wl, j["label"], t) in marked else ""), N(k % "ch", c, fgb(c)),
                    N(k % "ratio", o / c, "%s\u00d7" % rhu(o / c, 2)) + (DAG if (wl, j["label"], t) in marked else ""))
            wide += "<tr%s><th scope=row class=nw>%s</th>%s</tr>" % ("" if C.dflt(j) else " class=alt", j["label"],
                                                                      cells)
        wides += ('<h3>%s by table</h3><div class=tw><table class="t wide"><thead><tr><th scope=col rowspan=2>Run</th>'
                  '%s<th scope=colgroup colspan=3 class=gh>Both tables</th></tr><tr>%s</tr></thead><tbody>%s</tbody>'
                  '</table></div><p class=cap>Stored data after the load, in GB (10<sup>9</sup> bytes): '
                  'OpenSearch\'s live segments and ClickHouse\'s active parts (D-467), and OpenSearch / ClickHouse '
                  'for the same rows.%s Rows and bytes per row are in the table below.</p>') % (
            wl, "".join("<th scope=colgroup colspan=3 class=gh>%s</th>" % TNAME.get(t, t).capitalize() for t in ts),
            "<th scope=col class='num g0'>OpenSearch</th><th scope=col class=num>ClickHouse</th><th scope=col "
            "class=num>OS / CH</th>" * (len(ts) + 1), wide, C.shaded_note(js))
    parts = [(_rng(C, C.W[wl]), wl) for wl in C.wls]
    lead = "For the same rows, OpenSearch stores %s the bytes of ClickHouse in %s%s." % (
        parts[0][0], parts[0][1], "".join((", and " if i == len(parts) - 2 else ", ") + "%s in %s" % x
                                          for i, x in enumerate(parts[1:])))
    one = [wl for wl in C.wls if len(C.W[wl][0]["sto"]["os"]["targets"]) == 1]
    head = ('<p class=lead>%s %s%s</p>%s'
            '<h3>Every run and table</h3><div class=tw><table class="t sto"><thead><tr><th scope=col>Run</th><th scope=col>Table</th>'
            '<th scope=col class=num>Rows</th><th scope=col class=num>OpenSearch</th><th scope=col class=num>'
            'ClickHouse</th><th scope=col class=num>OpenSearch / ClickHouse</th><th scope=col class=num>Bytes per row, '
            'OpenSearch</th><th scope=col class=num>Bytes per row, ClickHouse</th></tr></thead><tbody>%s</tbody>'
            '</table></div><p class=cap>Read by each run\'s storage test (TC-STO-01) after its load: OpenSearch, the '
            'store size of each benchmark index (<code>_cat/indices</code>, exact bytes); ClickHouse, '
            '<code>bytes_on_disk</code> of the active parts of each table on all %s (<code>system.parts</code>), '
            'which includes its skip indexes. 1 GB = 10<sup>9</sup> bytes. Each table holds the same number of rows '
            'on both systems.%s</p>%s'
            '<h3>OpenSearch / ClickHouse by table</h3>%s<div class="chart" id="c-stot"></div><p class=cap>Each mark '
            'is one table in one run, and each black tick all tables of a run together: OpenSearch\'s size divided by '
            'ClickHouse\'s, for the same rows.%s</p>') % (
        lead, " ".join(splits), copies_text(C), wides, rows, ch_hosts(C), stack_spread(C), extra_block(C),
        keys["key_stot"],
        (" %s has one table." % " and ".join(one)) if one else "")
    tail = ('<h3>Against the source files</h3><div class=tw><table class="t sto"><thead><tr><th scope=col>Run</th>'
            '<th scope=col>Table</th><th scope=col class=num>Parquet source</th><th scope=col class=num>OpenSearch / source</th><th scope=col '
            'class=num>ClickHouse / source</th></tr></thead><tbody>%s</tbody></table></div><p class=cap>The Parquet '
            'files the loader reads hold the same rows, compressed.</p>') % src + live_sizes(C)
    return head, tail


def live_when(live) -> str:
    """The time of the stacks' re-read as the page states it: each distinct minute of the readers' own read times
    (UTC), two at most named, more as a range."""
    rr = sorted({str(x)[:16].replace("T", " ") for L in (live or {}).values() if not L.get("busy") and not
                 L.get("error") for x in (L.get("live_read_at") or []) if x})
    return " and ".join(rr) if len(rr) <= 2 else "%s to %s" % (rr[0], rr[-1][11:])


def live_sizes(C):
    """'Checked again on the clusters' (--live): each table now against the run's own reading."""
    if not C.live:
        return ""
    N = C.N
    chk, worst, wchg, notes, reread, skipped = "", 0.0, 0.0, [], [], []
    ident_ok = True
    for j in C.jobs:
        w, lb = j["wl"], j["label"]
        L = C.live.get("%s|%s" % (w, lb)) or {}
        rec = j.get("sto_ident") or {}
        if L.get("busy") or L.get("error") or not L.get("os") or not L.get("ch"):
            skipped.append("%s %s (%s)" % (w, lb, "a job was running on the stack" if L.get("busy") else
                                           e(str(L.get("error") or L.get("os_error") or L.get("ch_error") or
                                                 "not read"))))
            continue
        reread += [x for x in (L.get("live_read_at") or []) if x]
        for t, v in L["os"].items():
            r = (rec.get("os") or {}).get("targets", {}).get(t) or {}
            if any(r.get(k) != v.get(k) for k in ("creation_date", "docs_count", "pri", "rep")) or \
                    v.get("docs_count") != r.get("rows"):
                ident_ok = False
                notes.append("%s %s %s: the index read now is not the one the run measured" % (w, lb, t))
        for t, v in L["ch"].items():
            r = (rec.get("ch") or {}).get("targets", {}).get(t) or {}
            if v.get("rows") != r.get("rows"):
                ident_ok = False
                notes.append("%s %s %s: ClickHouse holds %s rows now, the run read %s" % (
                    w, lb, t, v.get("rows"), r.get("rows")))
        if L.get("same_stack_env") is False:
            ident_ok = False
            notes.append("%s %s: the stack's environment is not the one the run used" % (w, lb))
        lo = sum(collect.sto_target("os", v)["bytes"] or 0 for v in L["os"].values())     # D-467: live segments
        lc = sum(v.get("bytes") or v.get("bytes_on_disk") or 0 for v in L["ch"].values())
        o, c = j["sto"]["os"]["total"], j["sto"]["ch"]["total"]
        worst = max(worst, abs((lo / lc) / (o / c) - 1))
        wchg = max(wchg, abs(lo - o) / o, abs(lc - c) / c)
        parts = "; ".join("%s %d to %d parts" % (TNAME.get(t, t), ((rec.get("ch") or {}).get("targets", {}).get(t) or
                                                                  {}).get("parts") or 0, v.get("parts") or 0)
                          for t, v in L["ch"].items()
                          if ((rec.get("ch") or {}).get("targets", {}).get(t) or {}).get("parts") != v.get("parts"))
        osseg = all(((rec.get("os") or {}).get("targets", {}).get(t) or {}).get("stats.segments_count") ==
                    v.get("stats.segments_count") for t, v in L["os"].items())
        why = "; ".join(x for x in (
            ("ClickHouse merged parts in the background: " + parts) if parts else "",
            ("OpenSearch: not recorded (same segment count)" if osseg else "OpenSearch: segment count changed")
            if lo != o else "") if x)
        ra = sorted({x[:16].replace("T", " ") for x in (rec.get("os") or {}, rec.get("ch") or {})
                     for x in [x.get("read_at") or ""] if x})
        chk += ("<tr><th scope=row class=nw>%s %s</th><td>%s</td><td class=num>%s</td><td class=num>%s</td>"
                "<td class=num>%s</td><td>%s</td></tr>") % (
            w, lb, " and ".join(ra),
            N("live|%s|%s|os|chg" % (w, lb), lo - o, fbytes_chg(lo - o, o)),
            N("live|%s|%s|ch|chg" % (w, lb), lc - c, fbytes_chg(lc - c, c)),
            N("live|%s|%s|ratio" % (w, lb), lo / lc, "%s\u00d7" % rhu(lo / lc, 2)), why)
    if not chk:
        return "<h3>Checked again on the clusters</h3><p>Not read: %s.</p>" % "; ".join(skipped)
    lw = live_when(C.live)
    when = N("live|read_at", lw, lw)
    stand = ("Every index is the one the run measured (same creation time, shards and document count), and every "
             "table holds the same rows. " if ident_ok else "Differences: %s. " % "; ".join(notes))
    return ('<h3>Checked again on the clusters</h3><p>On %s UTC every OpenSearch domain and ClickHouse cluster was '
            'read again, read-only, with the same reader the runs use. %sNo size moved by more than %s, and '
            'OpenSearch / ClickHouse by at most %s%s.%s</p>'
            '<div class=tw><table class="t wrap"><thead><tr><th scope=col>Run</th><th scope=col>Read by the run '
            '(UTC)</th><th scope=col class=num>OpenSearch, now against the run</th><th scope=col class=num>ClickHouse, '
            'now against the run</th><th scope=col class=num>OpenSearch / ClickHouse now</th><th scope=col>Why it '
            'moved</th></tr></thead><tbody>%s</tbody></table></div>') % (
        when, stand, N("live|chg_worst", wchg, "%s%%" % rhu(wchg * 100, 3)),
        N("live|ratio_worst", worst, "%s%%" % rhu(worst * 100, 1)),
        ", so the run's readings above stand" if ident_ok else "",
        (" Not read: %s." % "; ".join(skipped)) if skipped else "", chk)


SLICE_DOC = ('The slice count limits how many slices OpenSearch splits a shard\'s segments into for one search; each '
             'slice runs on its own thread (<a href="https://opensearch.org/blog/boost-vector-search-with-css/">'
             'OpenSearch blog</a>). AWS documents 2 as the service default: "By default, OpenSearch Service uses a '
             'count of 2 slices with the max slice count mechanism" (Amazon OpenSearch Service Developer Guide, '
             '"Concurrent segment search in Amazon OpenSearch Service").')


def settings_block(C):
    F, N = C.F, C.N
    runs = [(j["wl"], j["label"]) for j in C.jobs]
    nr = len(runs)

    def val(r, k):
        v, src = F["per"][r]["s"].get(k, ("not tracked", "default"))
        return "%s <span class=src>(%s)</span>" % (e(v), "default" if src == "default" else e(src))
    tr = F["tracked"]
    trk = N("settings|tracked", tr[0], str(tr[0])) if len(tr) == 1 else "%d to %d" % (tr[0], tr[-1])
    moved = ["%s %s: %s" % (r[0], r[1], ", ".join(F["per"][r]["moved"])) for r in runs if F["per"][r]["moved"]]
    changed = ["%s %s" % r for r in runs if F["per"][r]["changed"]]
    intro = ('<p>Each run reads the OpenSearch domain\'s cluster settings before and after its timed tests: %s tracked '
             'settings, stored in the run\'s raw files <code>compat/g14-tracked-r1.json</code> and '
             '<code>&lt;unit&gt;/a&lt;n&gt;/compat/g14.json</code> (<code>g14-os.json</code> in the answer-check '
             'units). ') % trk
    intro += ("In every run each setting had the same value before and after, " if not moved else
              "Settings that moved during a run: %s. " % "; ".join(moved))
    intro += ("and the benchmark changed none (each run records no change). " if not changed else
              "A change is recorded in %s. " % ", ".join(changed))
    nd = len(F["diff"])
    if nd:
        intro += "%s differ between runs; the other %s are the same in all %d.</p>" % (
            "One setting" if nd == 1 else "%s settings" % {2: "Two", 3: "Three"}.get(nd, str(nd)),
            N("settings|same", tr[0] - nd, str(tr[0] - nd)) if len(tr) == 1 else "settings", nr)
    else:
        intro += "Every tracked setting has the same value and source in all %d runs.</p>" % nr
    cols = "".join("<th scope=col>%s<code>%s</code></th>" % (
        (S.name_of(k)[0].capitalize() + " ") if k in S.NAMES else "", e(k)) for k in F["diff"])
    rows = ""
    for j in C.jobs:
        r = (j["wl"], j["label"])
        up = F["per"][r]["upd"]
        upt = "; ".join("%s to %s, %s UTC" % (e(u.get("from") or ""), e(u.get("to") or ""),
                                              e((u.get("started_at") or "")[:10])) for u in up) or "none"
        cells = ""
        for k in F["diff"]:
            c = val(r, k)
            if k in F["split"]:
                v = F["per"][r]["s"].get(k, ("?",))[0]
                c = c.replace(e(v), N("%s|%s|%s" % (r[0], r[1], S.name_of(k)[1]), int(v) if v.isdigit() else v, v), 1)
            cells += "<td>%s</td>" % c
        rows += "<tr%s><th scope=row class=nw>%s %s</th><td class=num>%s</td>%s<td>%s</td><td>%s</td></tr>" % (
            "" if C.dflt(j) else " class=alt", r[0], r[1], frows_short(j["rows"]), cells, e(F["per"][r]["sw"] or ""),
            upt)
    table = ('<div class=tw><table class="t wrap"><thead><tr><th scope=col>Run</th><th scope=col class=num>Rows</th>'
             '%s<th scope=col>Service software</th><th scope=col>Software update on record</th></tr></thead><tbody>%s'
             '</tbody></table></div><p class=cap>Persistent: stored on the domain as a persistent cluster setting. '
             'Default: not set, so the engine\'s default applies.%s</p>') % (cols, rows, C.shaded_note(C.jobs))
    expl = ""
    if F["explicit"]:
        r0 = runs[0]
        expl = ('<p>Set on every domain rather than left at the engine\'s default, with the same value in every run:'
                '</p><div class=tw><table class=t><thead><tr><th scope=col>Setting</th><th scope=col>Value</th>'
                '<th scope=col>Source</th></tr></thead><tbody>%s</tbody></table></div>') % "".join(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td></tr>" % (e(k), e(F["per"][r0]["s"][k][0]),
                                                                       e(F["per"][r0]["s"][k][1]))
            for k in F["explicit"])
    notes = []
    known = set(F["diff"]) | set(F["explicit"])
    if "search.concurrent.max_slice_count" in known:
        notes.append(SLICE_DOC)
    altr = [r for r in runs if not F["dflt"][r]]
    groups = {}
    for r in altr:
        groups.setdefault(tuple(F["per"][r]["s"].get(k) for k in F["split"]), []).append(r)
    for combo, rs in groups.items():
        for k, x in zip(F["split"], combo):
            notes.append("On the %s domain%s the %s is %s, stored as a %s cluster setting; the records do not show who "
                         "set it." % (words_list(["%s %s" % r for r in rs]), "s" if len(rs) > 1 else "",
                                      S._plain(S.name_of(k)[0]), e(x[0]), e(x[1])))
    upd = [r for r in runs if F["per"][r]["upd"]]
    if upd:
        before = all((u.get("completed_at") or "~") <= (C.by[r]["started"] or "") for r in upd
                     for u in F["per"][r]["upd"])
        same = sorted(upd) == sorted(altr)
        if same and altr:
            notes.append("These are also the only %s domain%s with a service software update on record%s." % (
                NUMW(len(upd)), "s" if len(upd) > 1 else "", ", each before its run" if before else ""))
        else:
            notes.append("Only %s domain%s %s a service software update on record%s: %s." % (
                NUMW(len(upd)), "s" if len(upd) > 1 else "", "have" if len(upd) > 1 else "has",
                ", each before its run" if before else "", words_list(["%s %s" % r for r in upd])))
    for k in F["diff"]:
        if k in F["split"]:
            continue
        cnt = {}
        for r in runs:
            cnt.setdefault(F["per"][r]["s"].get(k), []).append(r)
        mino = min(cnt.items(), key=lambda kv: len(kv[1]))
        (v, src), rs = mino
        t = ("<code>%s</code> is %s (%s) only on %s's domain%s; this page does not measure whether it changes query "
             "times.") % (e(k), e(str(v)), "the default" if src == "default" else e(src),
                          words_list(["%s %s" % r for r in rs]), "s" if len(rs) > 1 else "")
        lc = S.live_compare(F, C.jobs, C.live) if C.live else None
        for r in rs:
            nw = ((lc or {}).get("now", {}).get("%s|%s" % r) or {}).get(k)
            if nw:
                t += " It is %s there now (%s), so it changed on that domain after the %s %s run." % (
                    e(nw["now"][0]), e(nw["now"][1]), r[0], r[1])
        notes.append(t)
    body = intro + table + expl + ("<p>%s</p>" % " ".join(notes) if notes else "") + live_settings(C)
    if altr:
        body += what_changes(C, altr)
    else:
        body += ('<p class=reading><b>What this changes.</b> Every run has the same tracked OpenSearch settings, so the '
                 'headline in <a href="#answer">The answer</a> covers all %d runs, and the two stacks of one size have '
                 'the same configuration.</p>') % nr
    return body


def NUMW(n):
    return {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}.get(n, str(n))


def live_settings(C):
    """The full read of every domain's persistent and transient settings (--live)."""
    if not C.live:
        return ""
    lc = S.live_compare(C.F, C.jobs, C.live)
    if not lc["domains"]:
        return "<h3>All cluster settings, read again</h3><p>No domain's settings could be read.</p>"
    head = ('<h3>All cluster settings, read again</h3><p>The tracked list does not cover every cluster setting. Each '
            'domain\'s persistent and transient cluster settings were read in full (<code>GET _cluster/settings</code>, '
            'read-only, also with <code>include_defaults</code>) for %d of %d runs%s. ') % (
        len(lc["read"]) if len(set(lc["read"])) == len(lc["read"]) else lc["domains"], len(C.jobs),
        (" (not read: %s)" % ", ".join(lc["unread"])) if lc["unread"] else "")
    rows = [r for r in lc["rows"] if not r["key"].endswith((".exclude._ip", ".exclude._name", ".exclude.di_number",
                                                            ".exclude._host"))
            or any(v for v in r["values"])]
    empty = [r for r in lc["rows"] if r not in rows]
    if not lc["rows"]:
        return head + "Every domain has the same persistent and transient settings.</p>"
    same = [r for r in rows if r["same_effective"]]
    diff = [r for r in rows if not r["same_effective"]]
    run_of = {}
    for key, x in (C.live or {}).items():
        run_of[x.get("domain") or key] = key.replace("|", " ")
    t = head + ("Some settings are set explicitly on some domains and not on others; their effective value on every "
                "domain (set, or the default) is:</p>")
    t += ('<div class=tw><table class=t><thead><tr><th scope=col>Setting</th><th scope=col>Set on</th>'
          '<th scope=col>Effective value</th></tr></thead><tbody>%s</tbody></table></div>') % "".join(
        "<tr><td><code>%s</code></td><td>%s (%s)</td><td>%s</td></tr>" % (
            e(r["key"]), e(words_list([run_of.get(d, d) for d in r["set_on"]])), e(" and ".join(r["kinds"])),
            e(", ".join(sorted({str(v) for v in r["effective"].values()}))) + ("" if r["same_effective"] else
                                                                               " (differs)"))
        for r in rows)
    if empty:
        t += "<p>%s: set to an empty value on %s, which excludes nothing.</p>" % (
            ", ".join("<code>%s</code>" % e(r["key"]) for r in empty),
            e(words_list(sorted({run_of.get(d, d) for r in empty for d in r["set_on"]}))))
    if same and not diff:
        t += "<p>Each of these has the same effective value on every domain.</p>"
    elif diff:
        t += "<p>The effective value differs between domains for %s.</p>" % ", ".join(
            "<code>%s</code>" % e(r["key"]) for r in diff)
    for wl in C.wls:
        for P in pairs_of(C, wl):
            ka, kb = "%s|%s" % (wl, P["a"]), "%s|%s" % (wl, P["b"])
            da, db = (C.live.get(ka) or {}).get("domain"), (C.live.get(kb) or {}).get("domain")
            dd = [r["key"] for r in diff if str(r["effective"].get(da)) != str(r["effective"].get(db))]
            keys = sorted(set(dd) | {k for k in C.F["split"] if not same_config(C, wl, P)})
            t += "<p>Between %s and %s, %s.</p>" % (
                P["a"], P["b"], ("the only OpenSearch setting%s whose value differs: %s" % (
                    "s" if len(keys) > 1 else "", ", ".join("<code>%s</code>" % e(k) for k in keys))) if keys else
                "no OpenSearch cluster setting has a different value")
    return t


def what_changes(C, altr):
    N = C.N
    dl = [(j["wl"], j["label"]) for j in C.jobs if C.dflt(j)]
    alts = " and ".join("%s %s" % r for r in altr)
    by_wl = {}
    for r in dl:
        by_wl.setdefault(r[0], []).append(r[1])
    usel = words_list(["%s %s" % (wl, words_list(ls)) if len(ls) < len(C.W[wl]) else "all of %s" % wl
                       for wl, ls in by_wl.items()])
    t = ('<p class=reading><b>What this changes.</b> The headline ranges in <a href="#answer">The answer</a> use only '
         'the runs at %s: %s. %s are shown everywhere with their settings.') % (S.ref_plain(C.F, of=True), usel, alts)
    gm = lambda w, lb, s: N("%s|%s|gm|%s" % (w, lb, s), C.by[(w, lb)]["gm"][s], ms1(C.by[(w, lb)]["gm"][s]))
    for wl in C.wls:
        Ps = [P for P in pairs_of(C, wl) if not same_config(C, wl, P)]
        if not Ps:
            continue
        t += " A and B also differ as stacks, so their difference is not the effect of the setting alone."
        big = max(Ps, key=lambda P: abs(C.by[(wl, P["b"])]["gm"]["os"] / C.by[(wl, P["a"])]["gm"]["os"] - 1))
        rest = [P for P in Ps if P is not big]
        tb = C.tier_of(wl, big["a"])
        t += (" The difference is larger at %s: OpenSearch's typical query time is %s on %s against %s on %s%s, while "
              "ClickHouse's is %s against %s at %s%s.") % (
            tb, gm(wl, big["b"], "os"), big["b"], gm(wl, big["a"], "os"), big["a"],
            "".join(", and %s against %s at %s (%s, %s)" % (gm(wl, P["b"], "os"), gm(wl, P["a"], "os"),
                                                           C.tier_of(wl, P["a"]), P["b"], P["a"]) for P in rest),
            gm(wl, big["b"], "ch"), gm(wl, big["a"], "ch"), tb,
            "".join(" and %s against %s at %s" % (gm(wl, P["b"], "ch"), gm(wl, P["a"], "ch"), C.tier_of(wl, P["a"]))
                    for P in rest))
        t += " Relative to ClickHouse, OpenSearch's time changes by %s from A to B." % " and ".join(
            "%s (%s)" % (N("%s|%s~%s|overall_ba" % (wl, P["a"], P["b"]), P["overall_ba"], fpct(P["overall_ba"])),
                         C.tier_of(wl, P["a"])) for P in sorted(Ps, key=lambda P: P["a"]))
    return t + "</p>"

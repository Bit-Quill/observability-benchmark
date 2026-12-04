# SPDX-License-Identifier: Apache-2.0
"""The charts of each test in the merged campaign report (obench.report.campaign_tests, obench.report.campaign).

Each function takes the dict that the test's table and campaign-report.json are written from (or, for the tests
whose table shows only scalars, the list of points it also writes into the JSON and into a folded table under the
chart), so a chart never shows a number computed another way. Point keys (data-k) are '<test>/<system>/<round>/...'.
"""
from __future__ import annotations

from html import escape

from . import categories as CATS
from . import charts as C

NAME = C.NAME
SYS = ("os", "ch")
def _by_level(qids):
    """[(level key, title, [ids])] in level order (D-104); ids the catalog does not categorise go under 'other'."""
    out = [(k, CATS.label(k), [q for q in qids if CATS.level_of(q) == k]) for k in CATS.levels()]
    rest = [q for q in qids if CATS.level_of(q) is None]
    return [x for x in out if x[2]] + ([("other", "other queries", rest)] if rest else [])


def _r(x):
    return C.num(x)


def _sorted_rounds(d):
    return sorted(d, key=lambda r: int(r) if str(r).isdigit() else 999)


def _sys_legend(rounds=None):
    it = [("os", False, "OS-OPT"), ("ch", False, "CH")]
    if rounds and len(rounds) > 1:
        it += [("neu", False, "round %s: filled" % rounds[0])] + [("neu", True, "round %s: outline" % r)
                                                                for r in rounds[1:]]
    return C.legend(it)


# ------------------------------------------------------------------------------------------------ serial
def serial(js: dict, rounds: list, qkey) -> str:
    """TC-SER-01: per query p50 (marker) with p90 and p99 ticks, OS-OPT and CH, every round, by level (log axis)."""
    out = []
    for su, title, members in _by_level(list(js)):
        qs = sorted(members, key=qkey)
        rows = []
        for q in qs:
            for s in SYS:
                d = ((js[q].get(s) or {}).get("rounds") or {})
                for i, r in enumerate(_sorted_rounds(d)):
                    v = d[r]
                    rows.append({"q": q, "s": s, "r": r, "p50": v.get("p50"), "p90": v.get("p90"), "p99": v.get("p99"),
                                 "n": v.get("n"), "k": "TC-SER-01/%s/%s/%s" % (s, r, q), "hollow": i > 0})
        svg = C.latency_rows("TC-SER-01-%s" % su, rows, "hot latency ms, %s" % title)
        if svg:
            out.append(C.wrap(svg, "%s: marker p50, short tick p90, tall tick p99 (ms, log scale), each round. A p99 "
                                   "of fewer than 100 samples is close to the largest sample (n in the hover)." % (
                                       escape(title)), _sys_legend(rounds)))
    return "".join(out)


def first_run(js: dict, rounds: list, qkey) -> str:
    """TC-SER-02: the single first execution per query and system, each round (log axis)."""
    out = []
    for su, title, members in _by_level(list(js)):
        rows = []
        for q in sorted(members, key=qkey):
            for s in SYS:
                d = ((js[q].get(s) or {}).get("rounds") or {})
                for i, r in enumerate(_sorted_rounds(d)):
                    rows.append({"q": q, "s": s, "r": r, "p50": d[r], "k": "TC-SER-02/%s/%s/%s" % (s, r, q),
                                 "hollow": i > 0, "n": 1})
        svg = C.latency_rows("TC-SER-02-%s" % su, rows, "first execution ms, %s" % title)
        if svg:
            out.append(C.wrap(svg, "%s: one execution per query (ms, log scale), each round." % escape(title),
                              _sys_legend(rounds)))
    return "".join(out)


def ratios(mq: dict, qkey) -> str:
    """Per query OS-OPT/CH: each round's ratio and the geometric mean over rounds, a line at 1, by level."""
    out = []
    for su, title, members in _by_level(list(mq)):
        rows = []
        for q in sorted(members, key=qkey):
            v = mq[q]
            rows.append({"label": q, "k": "ratio/%s" % q, "per": [{"r": i + 1, "v": x} for i, x in
                                                                   enumerate(v.get("per_stack") or [])],
                         "merged": v.get("geomean"), "merged_label": "geomean over rounds, spread %s" % (
                             C.fv(v["spread"]) if _r(v.get("spread")) else "-")})
        svg = C.ratio_rows("ratio-%s" % su, rows, "OS-OPT / CH latency ratio, %s" % title, ref_note="1 = equal")
        if svg:
            out.append(C.wrap(svg, "%s: OS-OPT / CH ratio of the hot median per query (log scale). Below 1: OS-OPT "
                                   "lower latency; above 1: CH lower latency." % escape(title), C.legend(
                                       [("neu", True, "one round"), ("neu", False, "geomean over rounds")])))
    return "".join(out)


def categories(runs: list, mg: dict) -> str:
    """Category (D-104) and overall geomean ratios: each round's value with its 95% CI, and the geomean over rounds.
    Levels first, then use cases."""
    rows = []
    for su in list(mg["categories"]) + ["all"]:
        per = []
        for i, r in enumerate(runs):
            v = (r["overall"] or {}) if su == "all" else ((r.get("categories") or {}).get(su) or {})
            per.append({"r": i + 1, "v": v.get("geomean"), "lo": v.get("lo"), "hi": v.get("hi")})
        m = mg["overall"] if su == "all" else mg["categories"][su]
        rows.append({"label": "overall" if su == "all" else CATS.short(su), "k": "cat/%s" % su, "per": per,
                     "merged": m.get("geomean"), "merged_label": "geomean over rounds"})
    svg = C.ratio_rows("categories", rows, "category geomean OS-OPT / CH", ref_note="1 = equal")
    return C.wrap(svg, "Geometric-mean OS-OPT / CH ratio per level and per use case: each round with its 95% "
                       "confidence interval (whisker), and the geometric mean over rounds (log scale). "
                       + CATS.NOTE,
                  C.legend([("neu", True, "one round (whisker: 95% CI)"), ("neu", False, "geomean over rounds")])) \
        if svg else ""


# ------------------------------------------------------------------------------------------------ ingest, storage
def ingest(js: dict) -> str:
    rows = []
    for s in SYS:
        d = (js.get(s) or {}).get("rounds") or {}
        for r in _sorted_rounds(d):
            v = d[r]
            rows.append({"label": "%s round %s" % (NAME[s], r), "s": s, "v": v.get("rows_per_s"),
                         "k": "TC-ING-01/%s/%s/rows_per_s" % (s, r),
                         "t": "%s round %s: %s rows/s (%s rows in %s s)" % (
                             NAME[s], r, C.fv(v["rows_per_s"]) if _r(v.get("rows_per_s")) else "-",
                             C.fv(v["rows"]) if _r(v.get("rows")) else "-",
                             C.fv(v["seconds"]) if _r(v.get("seconds")) else "-")})
    svg = C.hbars("TC-ING-01", rows, "ingest rows/s", "rows/s")
    return C.wrap(svg, "Bulk load rate per system and round, both targets (rows/s, linear). The load records its "
                       "totals only, so there is no rate-over-time curve.", _sys_legend()) if svg else ""


def storage(js: dict) -> str:
    gb, bpr = [], []
    for key in sorted(k for k in js if "/" in k):        # "summary" is the per-round storage table (report.storage)
        s, t = key.split("/", 1)
        d = js[key].get("rounds") or {}
        for r in _sorted_rounds(d):
            v = d[r]
            lab = "%s %s round %s" % (NAME.get(s, s), t, r)
            gb.append({"label": lab, "s": s, "v": v.get("gb"), "k": "TC-STO-01/%s/%s/%s/gb" % (s, r, t)})
            bpr.append({"label": lab, "s": s, "v": v.get("bytes_per_row"),
                        "k": "TC-STO-01/%s/%s/%s/bytes_per_row" % (s, r, t)})
    a = C.hbars("TC-STO-01-gb", gb, "stored GB", "GB")
    b = C.hbars("TC-STO-01-bpr", bpr, "bytes per row", "B/row")
    if not (a or b):
        return ""
    cap = "Stored bytes per system, target and round (GB): OS-OPT live segments, ClickHouse active parts (D-467)."
    return '<div class="charts">%s%s</div>' % (C.wrap(a, cap,
                                                      _sys_legend()) if a else "",
                                               C.wrap(b, "Stored bytes per row (B/row).") if b else "")


# ------------------------------------------------------------------------------------------------ sweeps
def step_kind(x: dict) -> str | None:
    """The small label of one step in the sweep tables: its search role, and D-108's rerun and stall marks."""
    k = x.get("search") or ("repeat" if x.get("repeat") else None)
    tags = []
    if x.get("superseded"):
        tags.append("attempt 1, replaced by its rerun %s" % x.get("rerun_by"))
    if x.get("rerun_of"):
        tags.append("rerun of %s (attempt 2)" % x["rerun_of"])
    if x.get("driver_stall"):
        tags.append("not measured: driver stall")
    return "; ".join(([k] if k else []) + tags) or None


def sweep_points(res: dict) -> list:
    """Every measured step of a sweep result (repeats as their own points), in the order run."""
    return [{"step": x.get("step"), "offered_rps": x.get("offered_rps"), "achieved_rps": x.get("achieved_rps"),
             "p99_ms": x.get("p99_ms"), "error_rate": x.get("error_rate"), "search": step_kind(x)}
            for x in (res or {}).get("steps") or [] if C.num(x.get("offered_rps")) is not None]


def sweep(tid: str, js: dict, rounds: list) -> str:
    """p99 against offered rate per round, both systems: every step sample, the target(s), the knee per system and
    the first saturated step (larger marker). js: data['sweeps'][tid] (with 'steps' per system and round)."""
    out, prow = [], []
    for r in rounds:
        r = str(r)
        series, vl, hl, notes = [], [], {}, []
        for s in SYS:
            v = (js.get(s) or {}).get(r)
            if not v:
                continue
            tgt = _r(v.get("slo_p99_ms"))
            if tgt:
                hl[tgt] = ("target p99 %s" % C.fms(tgt), "tgt")
            if _r(v.get("mix_p99_ms")) and v["mix_p99_ms"] != tgt:
                hl.setdefault(v["mix_p99_ms"], ("mix target %s (secondary, not scored)" % C.fms(v["mix_p99_ms"]),
                                                "tgt2"))
            pts = []
            for i, x in enumerate(v.get("steps") or []):
                if _r(x.get("p99_ms")) is None:
                    continue
                first = x.get("step") == v.get("first_saturated")
                over = tgt is not None and x["p99_ms"] > tgt
                pts.append({"x": x["offered_rps"], "y": x["p99_ms"], "k": "%s/%s/%s/%d" % (tid, s, r, i),
                            "hollow": over, "r": 5.2 if first else 3.6,
                            "t": "%s round %s step %s%s: offered %s req/s, p99 %s ms, errors %s%%%s%s" % (
                                NAME[s], r, x.get("step"), (" (%s)" % x["search"]) if x.get("search") else "",
                                C.fv(x["offered_rps"]), C.fv(x["p99_ms"]),
                                C.fv(100 * (x.get("error_rate") or 0)), "; over the target" if over else "",
                                "; first saturated step" if first else "")})
                prow.append([r, NAME[s], escape(str(x.get("step"))), escape(str(x.get("search") or "-")),
                             C.fv(x["offered_rps"]), C.fv(x["achieved_rps"]) if _r(x.get("achieved_rps")) else "-",
                             C.fv(x["p99_ms"]), C.fv(100 * (x.get("error_rate") or 0))])
            series.append({"s": s, "pts": pts})
            if _r(v.get("knee_rps")):
                vl.append((v["knee_rps"], "knee: %s %s req/s at p99 <= %s" % (NAME[s], C.fv(v["knee_rps"]),
                                                                                C.fms(tgt) if tgt else "?"), s))
            st = v.get("status")
            if "knee_rps" in v and not _r(v.get("knee_rps")):
                st = "%s, no knee" % st
            notes.append("%s %s%s" % (NAME[s], escape(str(st)), (" (%s; run time: %s)" % (
                escape(str(v.get("tag") or "re-derived")), escape(str(v.get("engine_status")))))
                if v.get("engine_status") and v.get("engine_status") != st else ""))
        svg = C.xy("%s-r%s" % (tid, r), series, "%s round %s p99 against offered rate" % (tid, r),
                   "offered req/s", "p99 ms", logx=True, logy=True,
                   hlines=[(k, t, c) for k, (t, c) in sorted(hl.items())], vlines=vl)
        if svg:
            out.append(C.wrap(svg, "Round %s: %s. Hollow: p99 over the target; larger marker: first saturated step; "
                                   "dashed vertical: the knee (reading rate)." % (r, "; ".join(notes)),
                              _sys_legend() + C.line_legend([("tgt", "knee target"), ("tgt2", "mix target "
                                                                                                "(secondary)")]
                                                            if any(c == "tgt2" for _, c in hl.values()) else
                                                            [("tgt", "knee target")])))
    if not out:
        return ""
    return '<div class="charts">%s</div>%s' % ("".join(out), C.points_table(
        ["round", "system", "step", "search", "offered req/s", "achieved req/s", "p99 ms", "errors %"], prow))


# ------------------------------------------------------------------------------------------------ step tests
def steps_xy(tid, pts_by, xlabel, ylabel, target=None, logx=False, logy=True, xcats=None, caption="",
             line=True, hollow_over=True) -> str:
    """Generic per-step chart: pts_by[(system, round)] = [{x, y, label}] (already in the test's JSON)."""
    series, prow = [], []
    rs = sorted({r for _, r in pts_by}, key=lambda r: int(r) if str(r).isdigit() else 999)
    # later rounds (outline) first, the first round (smaller, filled) on top, so both stay visible
    for (s, r), pts in sorted(pts_by.items(), key=lambda kv: (-rs.index(kv[0][1]), kv[0][0] != "os")):
        hollow = rs.index(r) > 0
        series.append({"s": s, "hollow": hollow, "line": line, "pts": [
            {"x": p["x"], "y": p["y"], "k": "%s/%s/%s/%s" % (tid, s, r, p.get("id", i)),
             "r": 3.6 if hollow or len(rs) == 1 else 2.6,
             "t": "%s round %s %s: %s %s" % (NAME.get(s, s), r, p.get("label", ""), C.fv(p["y"]), ylabel)}
            for i, p in enumerate(pts)]})
        for p in pts:
            prow.append([r, NAME.get(s, s), escape(str(p.get("label", ""))), C.fv(p["y"])])
    hl = [(target, "target p99 %s" % C.fms(target), "tgt")] if _r(target) else []
    svg = C.xy(tid, series, "%s %s against %s" % (tid, ylabel, xlabel), xlabel, ylabel, logx=logx, logy=logy,
               hlines=hl, xcats=xcats)
    if not svg:
        return ""
    return C.wrap(svg, caption, _sys_legend(rs) + (C.line_legend([("tgt", "target")]) if hl else ""),
                  C.points_table(["round", "system", "point", ylabel], prow))


def rows_from(us, fn) -> dict:
    out = {}
    for u in us:
        pts = fn(u["result"] or {})
        if pts:
            out[(u["system"], str(u["round"]))] = pts
    return out


def pts_dsh(res):
    return [{"x": x["users"], "y": x["p99_ms"], "label": "%s users" % x["users"], "id": x.get("step")}
            for x in res.get("steps") or [] if _r(x.get("users")) and _r(x.get("p99_ms"))]


def pts_alr(res):
    return [{"x": x["rules"], "y": x["p99_ms"], "label": "%s rules" % x["rules"], "id": x.get("step")}
            for x in res.get("steps") or [] if _r(x.get("rules")) and _r(x.get("p99_ms"))]


def pts_iso(res):
    return [{"x": x["streams"], "y": x["p99_ms"], "label": "%s heavy streams" % x["streams"], "id": x.get("step")}
            for x in res.get("cases") or [] if _r(x.get("streams")) is not None and _r(x.get("p99_ms"))]


def pts_scl(res):
    q = res.get("queries") or {}
    return [{"x": i, "y": (q[k].get("summary") or {}).get("p50"), "label": k, "id": k}
            for i, k in enumerate(sorted(q)) if _r((q[k].get("summary") or {}).get("p50"))]


WINDOWS = ("15m", "1h", "6h", "24h", "7d")


def win_points(us) -> dict:
    """TC-WIN-01: {query: {(system, round): [{x (window index), y (p50 ms), label}]}}."""
    out = {}
    for u in us:
        for q, d in ((u["result"] or {}).get("queries") or {}).items():
            pts = []
            for i, w in enumerate(WINDOWS):
                v = ((d or {}).get(w) or {}).get("summary") or {}
                if _r(v.get("p50")):
                    pts.append({"x": i, "y": v["p50"], "label": w, "id": w})
            if pts:
                out.setdefault(q, {})[(u["system"], str(u["round"]))] = pts
    return out


def window(pts_q: dict) -> str:
    out = []
    for q in sorted(pts_q):
        out.append(steps_xy("TC-WIN-01-%s" % q, pts_q[q], "time window", "p50 ms", xcats=list(WINDOWS),
                            caption="%s: hot p50 per query window (ms, log scale)." % escape(q)))
    return '<div class="charts">%s</div>' % "".join(out) if out else ""


def freshness(us) -> tuple:
    """TC-FRS-01: marker lag per system and round: p50 marker, p90 and p99 ticks (seconds)."""
    rows, js = [], {}
    for u in sorted(us, key=lambda x: (x["system"] != "os", x["round"])):
        lag = (u["result"] or {}).get("lag_s") or {}
        if not _r(lag.get("p50")):
            continue
        r = str(u["round"])
        js.setdefault(u["system"], {})[r] = {k: lag.get(k) for k in ("p50", "p90", "p99", "max", "n")} | {
            "lost": (u["result"] or {}).get("lost"), "markers": (u["result"] or {}).get("markers")}
        rows.append({"q": "%s r%s" % (NAME.get(u["system"], u["system"]), r), "s": u["system"], "r": r,
                     "p50": lag["p50"], "p90": lag.get("p90"), "p99": lag.get("p99"), "n": lag.get("n"),
                     "k": "TC-FRS-01/%s/%s" % (u["system"], r)})
    svg = C.latency_rows("TC-FRS-01", rows, "freshness lag s", "s")
    return (C.wrap(svg, "Time from sending a marker row to its first visibility: p50 marker, p90 and p99 ticks "
                        "(seconds, log scale); n = markers seen.", _sys_legend()) if svg else ""), js


def con05(us) -> tuple:
    """TC-CON-05: the knee (max rate at the target) per ingest level, per system and round."""
    pts_by, js = {}, {}
    for u in us:
        res = u["result"] or {}
        lv = res.get("levels") or {}
        pts = []
        for k in sorted(lv, key=lambda x: float(x)):
            v = lv[k] or {}
            rate = (v.get("reading") or {}).get("max_rate_at_slo")
            if _r(rate) is not None:
                pts.append({"x": float(k), "y": rate, "label": "ingest %s%% (%s rows/s)" % (
                    k, C.fv(v["ingest_rows_s"]) if _r(v.get("ingest_rows_s")) else "-"), "id": "L%s" % k})
        if pts:
            pts_by[(u["system"], str(u["round"]))] = pts
            js.setdefault(u["system"], {})[str(u["round"])] = {p["id"]: p["y"] for p in pts}
    if not pts_by:
        return "", js
    return steps_xy("TC-CON-05", pts_by, "ingest level, % of the lower bulk rate of the two systems", "req/s at the target",
                    logy=False, caption="Query knee (highest rate meeting the mix's p99 target) at each concurrent "
                                        "ingest level; 0 = no rate met the target at that level.") , js


def hold(us) -> tuple:
    """TC-HOLD-01(S): p99 per window over the hold at the knee, per system and round, each hold attempt."""
    out, js = [], {}
    for u in sorted(us, key=lambda x: (x["round"], x["system"] != "os")):
        for spec, h in sorted(((u["result"] or {}).get("holds") or {}).items()):
            if not isinstance(h, dict) or not h.get("steps"):
                continue
            series, prow = [], []
            for i, st in enumerate(h["steps"]):
                pts = [{"x": w["window"], "y": w["p99_ms"], "k": "%s/%s/%s/%s/%s/%s" % (
                    u["test"], u["system"], u["round"], spec, i, w["window"]),
                    "t": "%s round %s %s at %s req/s, window %s: p99 %s ms, %s requests, errors %s%%" % (
                        NAME.get(u["system"]), u["round"], st.get("step"), C.fv(st.get("offered_rps") or 0),
                        w["window"], C.fv(w["p99_ms"]), w.get("requests"), C.fv(100 * (w.get("error_rate") or 0)))}
                    for w in st.get("windows") or [] if _r(w.get("p99_ms"))]
                series.append({"s": u["system"], "hollow": i > 0, "line": True, "pts": pts})
                for w in st.get("windows") or []:
                    prow.append([escape(str(st.get("step"))), C.fv(st.get("offered_rps") or 0), w["window"],
                                 C.fv(w["p99_ms"]) if _r(w.get("p99_ms")) else "-", w.get("requests"),
                                 C.fv(100 * (w.get("error_rate") or 0))])
                js.setdefault(u["system"], {}).setdefault(str(u["round"]), {})["%s/%s" % (spec, i)] = [
                    w.get("p99_ms") for w in st.get("windows") or []]
            svg = C.xy("%s-%s-r%s-%s" % (u["test"], u["system"], u["round"], spec), series,
                       "%s %s round %s p99 per window" % (u["test"], NAME.get(u["system"]), u["round"]),
                       "window (index)", "p99 ms", logy=True,
                       hlines=[(h.get("slo_p99_ms"), "target p99 %s" % C.fms(h["slo_p99_ms"]), "tgt")]
                       if _r(h.get("slo_p99_ms")) else [])
            if svg:
                out.append(C.wrap(svg, "%s round %s, hold of %s at its knee %s req/s: p99 per window (ms, log scale); "
                                       "outline: a later attempt at a lower rate. %s." % (
                                           NAME.get(u["system"]), u["round"], escape(spec),
                                           C.fv(h["knee_rps"]) if _r(h.get("knee_rps")) else "-",
                                           escape(str(h.get("label") or "-"))),
                                  _sys_legend(), C.points_table(["attempt", "req/s", "window", "p99 ms", "requests",
                                                                 "errors %"], prow)))
    return ('<div class="charts">%s</div>' % "".join(out) if out else ""), js


def peak(us) -> tuple:
    """TC-PEAK-01(S): achieved against offered rate per step of the burst (OK answers only), with y = x."""
    out, js = [], {}
    for u in sorted(us, key=lambda x: (x["round"], x["system"] != "os")):
        for spec, p in sorted(((u["result"] or {}).get("peaks") or {}).items()):
            if not isinstance(p, dict) or not p.get("steps"):
                continue
            pts, prow = [], []
            for i, st in enumerate(p["steps"]):
                if _r(st.get("offered_rps")) is None or _r(st.get("achieved_rps")) is None:
                    continue
                pts.append({"x": st["offered_rps"], "y": st["achieved_rps"], "k": "%s/%s/%s/%s/%d" % (
                    u["test"], u["system"], u["round"], spec, i), "hollow": (st.get("p99_ms") or 0) > (
                    p.get("slo_p99_ms") or 1e18), "t": "%s round %s step %s: offered %s, achieved (OK) %s req/s, p99 "
                                                      "%s ms, errors %s%%" % (
                    NAME.get(u["system"]), u["round"], st.get("step"), C.fv(st["offered_rps"]),
                    C.fv(st["achieved_rps"]), C.fv(st.get("p99_ms") or 0), C.fv(100 * (st.get("error_rate") or 0)))})
                prow.append([escape(str(st.get("step"))), C.fv(st["offered_rps"]), C.fv(st["achieved_rps"]),
                             C.fv(st.get("p99_ms") or 0), C.fv(100 * (st.get("error_rate") or 0))])
            js.setdefault(u["system"], {}).setdefault(str(u["round"]), {})[spec] = [
                [x["x"], x["y"]] for x in pts]
            svg = C.xy("%s-%s-r%s-%s" % (u["test"], u["system"], u["round"], spec),
                       [{"s": u["system"], "line": True, "pts": pts}],
                       "%s %s round %s achieved against offered" % (u["test"], NAME.get(u["system"]), u["round"]),
                       "offered req/s", "achieved req/s (OK)", diag=True)
            if svg:
                pk = p.get("peak") or {}
                out.append(C.wrap(svg, "%s round %s, burst from %s: achieved (OK answers) against offered rate per "
                                       "step; dotted: achieved = offered; outline: p99 over %s. Peak %s req/s; "
                                       "stop: %s. Recovery after the burst is not recorded." % (
                                           NAME.get(u["system"]), u["round"], escape(str(p.get("start_from") or "-")),
                                           C.fms(p["slo_p99_ms"]) if _r(p.get("slo_p99_ms")) else "-",
                                           C.fv(pk["achieved_rps"]) if _r(pk.get("achieved_rps")) else "-",
                                           escape(str(p.get("stop") or "-"))), _sys_legend(),
                                  C.points_table(["step", "offered req/s", "achieved req/s", "p99 ms", "errors %"], prow)))
    return ('<div class="charts">%s</div>' % "".join(out) if out else ""), js


def mix(us) -> tuple:
    """TC-MIX-01: p99 of the query step under ingest beside the same-rate reference step without ingest."""
    rows, js = [], {}
    for u in sorted(us, key=lambda x: (x["system"] != "os", x["round"])):
        res = u["result"] or {}
        a, b = (res.get("step") or {}).get("p99_ms"), (res.get("reference_step") or {}).get("p99_ms")
        if _r(a) is None:
            continue
        r = str(u["round"])
        js.setdefault(u["system"], {})[r] = {"p99_under_ingest_ms": a, "p99_reference_ms": b}
        rows.append({"label": "%s r%s under ingest" % (NAME.get(u["system"]), r), "s": u["system"], "v": a,
                     "k": "TC-MIX-01/%s/%s/under" % (u["system"], r)})
        if _r(b) is not None:
            rows.append({"label": "%s r%s reference" % (NAME.get(u["system"]), r), "s": u["system"], "v": b,
                         "hollow": True, "k": "TC-MIX-01/%s/%s/reference" % (u["system"], r)})
    svg = C.hbars("TC-MIX-01", rows, "p99 ms", "ms")
    return (C.wrap(svg, "Query p99 with the concurrent ingest stream (filled) and in the reference step without "
                        "ingest (outline; the sweep step the rate came from, so its rate can differ).",
                   _sys_legend()) if svg else ""), js


# ------------------------------------------------------------------------------------------------ campaign-wide
def cost(cost_js: dict) -> str:
    usd, qpd = [], []
    for r in _sorted_rounds(cost_js):
        c = cost_js[r]
        own, own_h = (c.get("own_usd"), c.get("own_usd_per_h")) if "own_usd" in c else (c.get("usd"), c.get("usd_per_h"))
        usd.append({"label": "round %s" % r, "s": "neu", "v": own, "k": "cost/%s/usd" % r,     # D-200: our own cost
                    "t": "round %s: $%s (%s h at $%s/h, list-price estimate)%s" % (
                        r, C.fv(own) if _r(own) else "-", C.fv(c["hours"]) if _r(c.get("hours")) else "-",
                        C.fv(own_h) if _r(own_h) else "-",
                        "; external OpenSearch $%s at list price, not ours" % C.fv(c["external_os_usd"])
                        if _r(c.get("external_os_usd")) else "")})
        for s in SYS:
            v = (c.get("queries_per_usd_at_knee") or {}).get(s)
            qpd.append({"label": "%s round %s" % (NAME[s], r), "s": s, "v": v, "k": "cost/%s/qpd/%s" % (r, s)})
    a = C.hbars("cost-usd", usd, "$ per round", "$")
    b = C.hbars("cost-qpd", qpd, "queries per $ at the TC-CON-04 knee")
    out = []
    if a:
        out.append(C.wrap(a, "Cost per round, list-price estimate: hours x $/h of both systems and the clients (an "
                             "external OpenSearch domain left out: not ours, D-200)."))
    if b:
        out.append(C.wrap(b, "Price-performance: TC-CON-04 knee (req/s) x 3,600 / system $/h.", _sys_legend()))
    return '<div class="charts">%s</div>' % "".join(out) if out else ""


def validity(units: list, test_order: list, link) -> str:
    """Tests x (round, system) coloured by the current attempt's verdict; a verdict re-derived offline is outlined
    and labelled with its rule and the run-time verdict."""
    rounds = sorted({u["round"] for u in units})
    syss = [s for s in ("os", "ch", "both") if any(u["system"] == s for u in units)]
    cols = ["r%s %s" % (r, {"os": "OS-OPT", "ch": "CH", "both": "both"}[s]) for r in rounds for s in syss]
    cells = {}
    for u in units:
        c = "r%s %s" % (u["round"], {"os": "OS-OPT", "ch": "CH", "both": "both"}.get(u["system"], u["system"]))
        x = {"status": u["status"], "k": "valid/%s/%s/%s" % (u["test"], u["system"], u["round"])}
        if u.get("rederived"):
            x.update(engine=u.get("engine_status"), tag="re-derived (%s)" % ", ".join(
                (u["rederived"].get("rules") or ["H-30"]) if isinstance(u["rederived"], dict) else [u["rederived"]]))
        x["link"] = "unit:%s:%s:%s" % (u["round"], u["test"], u["system"])
        cells[(u["test"], c)] = x
    tests = [t for t in test_order if any(u["test"] == t for u in units)]
    return C.matrix("validity", [(t, link(t)) for t in tests], cols, cells, "verdict per test, round and system")

# SPDX-License-Identifier: Apache-2.0
"""Campaign report: one page over the scored run folders of a campaign (one T0 round per stack).

    obench report --campaign RUN_DIR [RUN_DIR ...] [--post RUN_DIR ...] [--rehearsal RUN_DIR] --out DIR

--post: the rounds' throughput post-plan runs (D-80 reruns), shown in their own section.
--secondary: the rounds' secondary M-MIX runs (D-84, <round run>-mm10), shown beside TC-CON-03's primary result.

Per stack: category (level and use case, D-104) and overall geomean ratios OS-OPT/CH (with each run's 95% CI),
ingest rows/s per system and the sweep knees. Across stacks: the geometric mean of the per-stack ratios and the
between-stack spread (max/min of the per-stack ratios), per category and per query. The rehearsal (a full-size round that is not scored) is shown in its own,
labelled section and never enters the across-stack numbers. Each run's own report is built first when missing.
Extra round (test-plan section 10): the round-to-round CV of each query's hot median per system; reported only.
Every test that ran (obench.report.campaign_tests): per round and merged, each name opening its explanation; each
round's own report copied next to this one and linked; the superseded throughput attempts; validity gates per unit;
cost per round; every rerun; the tests of the full plan that did not run at this tier, with the reason.
"""
from __future__ import annotations

import json
import math
import os
from html import escape

from .. import stats
from . import categories as CATS
from . import chlayout, charts, panel, viz
from .campaign_tests import QLAYOUT_NOTE, _qkey
from .html import CSS, table


def _geo(v):
    v = [x for x in v if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _spread(v):
    v = [x for x in v if x and x > 0]
    return (max(v) / min(v)) if len(v) > 1 else None


def built_report_dir(path: str, build_dir: str | None) -> str:
    """The report directory of a run folder: its own report/ when it has one, else <build_dir>/<run id>/ (a report
    built for the campaign report; the run folder itself is read-only)."""
    own = os.path.join(path, "report")
    if os.path.exists(os.path.join(own, "report.json")) or not build_dir:
        return own
    return os.path.join(build_dir, os.path.basename(path.rstrip("/")))


def run_summary(path: str, build_dir: str | None = None) -> dict:
    """One run's summary. A run folder without a built report gets one in <build_dir>/<run id>/ (a temporary
    directory when build_dir is None), never inside the run folder."""
    import tempfile
    from .build import build
    from .model import RunModel
    rj = os.path.join(built_report_dir(path, build_dir), "report.json")
    if not os.path.exists(rj):
        if build_dir:
            build(path, os.path.dirname(rj))
        else:
            with tempfile.TemporaryDirectory() as td:
                build(path, td)
                with open(os.path.join(td, "report.json")) as f:
                    rep = json.load(f)
    if os.path.exists(rj):
        with open(rj) as f:
            rep = json.load(f)
    m = RunModel(path)
    ing = {}
    for s in ("os", "ch"):
        for r in m.rounds("TC-ING-01"):
            res = m.scored_result("TC-ING-01", s, r) or {}
            if res.get("rows_per_s"):
                ing[s] = {"rows_per_s": res["rows_per_s"], "all_targets_rows_per_s": res.get("all_targets_rows_per_s"),
                          "loader": res.get("loader_setting"), "round": r}
    rec = {}
    for name in sorted(os.listdir(path)):          # the last record*.json by name
        if name.startswith("record") and name.endswith(".json"):
            with open(os.path.join(path, name)) as f:
                rec = json.load(f)
    env = m.env or {}
    camp = env.get("campaign") or {}
    cats = rep.get("categories")
    if cats is None:   # a report.json written before D-104: categories from its per-query results
        pq = rep.get("per_query") or {}   # report.json keeps no bootstrap replicates: geomeans without a CI
        cats = CATS.scores(lambda ids: {"geomean": _geo([(pq[q] or {}).get("ratio") for q in ids]), "n": len(ids)},
                           [q for q in pq if (pq[q] or {}).get("ratio")])
    return {"path": path, "run_id": m.id, "rounds": m.rounds("TC-SER-01"), "categories": cats or {},
            "overall": rep.get("overall"), "per_query": rep.get("per_query") or {}, "sweeps": rep.get("sweeps"),
            "invalid_units": rep.get("invalid_units"), "ingest": ing, "record": rec or camp,
            "stack": env.get("deploy_run_id") or env.get("run_id"), "ch_layout_previous": chlayout.previous(m.lock),
            "service_software": ((env.get("os") or {}).get("service_software") or {}).get("CurrentVersion")}


def merge(runs: list) -> dict:
    out = {"categories": {}, "overall": None, "queries": {}, "ingest": {}}
    for k in CATS.ordered({k for r in runs for k in (r.get("categories") or {})}):
        v = [(r.get("categories") or {}).get(k, {}).get("geomean") for r in runs]
        out["categories"][k] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v}
    ov = [(r["overall"] or {}).get("geomean") for r in runs]
    out["overall"] = {"geomean": _geo(ov), "spread": _spread(ov), "per_stack": ov}
    qids = sorted({q for r in runs for q in r["per_query"]})
    for q in qids:
        v = [(r["per_query"].get(q) or {}).get("ratio") for r in runs]
        out["queries"][q] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v,
                             "n": sum(1 for x in v if x)}
    for s in ("os", "ch"):
        v = [(r["ingest"].get(s) or {}).get("rows_per_s") for r in runs]
        out["ingest"][s] = {"mean": (sum(x for x in v if x) / len([x for x in v if x])) if any(v) else None,
                            "spread": _spread(v), "per_stack": v}
    if out["ingest"]["os"]["mean"] and out["ingest"]["ch"]["mean"]:
        out["ingest"]["ratio_os_over_ch"] = out["ingest"]["os"]["mean"] / out["ingest"]["ch"]["mean"]
    return out


def extra_round(runs: list) -> dict:
    """Test-plan section 10 extra round, per system: the round-to-round CV of each compared query's hot median
    (stats.needs_extra_round); `ask` when either system meets the rule and fewer than 4 rounds ran. Every compared
    query counts, since the rule, unlike the category scores, names no answer-gate filter."""
    qids = sorted({q for r in runs for q in r["per_query"]})
    out = {s: stats.needs_extra_round({q: [(r["per_query"].get(q) or {}).get(s + "_median") for r in runs]
                                       for q in qids}) for s in ("os", "ch")}
    out["extra_round"] = out["os"]["extra_round"] or out["ch"]["extra_round"]
    out["ask"] = out["extra_round"] and len(runs) < 4
    return out


def extra_round_html(er: dict) -> str:
    """The extra_round CV table, with a flag when the rule asks for a fourth round."""
    qs = sorted(set(er["os"]["cv"]) | set(er["ch"]["cv"]), key=_qkey)
    if not qs:
        return '<p class="note">Extra round: fewer than 2 rounds with hot medians; the rule does not apply.</p>'
    n = {s: (len(er[s]["over"]), len(er[s]["cv"])) for s in ("os", "ch")}
    head = ('<p class="note">Extra round (test plan section 10): a fourth round is added, time permitting, when the '
            'round-to-round CV of per-query hot medians exceeds 10%% for more than 20%% of queries; judged per system. '
            'CV over 10%%: OS-OPT %d of %d, CH %d of %d.</p>' % (n["os"] + n["ch"]))
    if er["ask"]:
        head += '<p class="note"><b>The test plan asks for a fourth round.</b></p>'
    elif er["extra_round"]:
        head += '<p class="note">The rule is met; the campaign already has 4 or more rounds.</p>'

    def cell(s, q):
        c = er[s]["cv"].get(q)
        return "n/a" if c is None else "%.1f%%%s" % (100 * c, " (over)" if q in er[s]["over"] else "")
    return head + table(["query", "OS-OPT CV", "CH CV"], [[q, cell("os", q), cell("ch", q)] for q in qs])


def _f(x, nd=2):
    return "n/a" if x is None else ("%.*f" % (nd, x))


def _n0(x):
    return "n/a" if x is None else "{:,.0f}".format(x)


def _kv(d) -> str:
    """A setting dict as "key value" pairs (nested keys joined with a dot), for a table cell."""
    if not isinstance(d, dict):
        return json.dumps(d)
    out = []
    for k in sorted(d):
        v = d[k]
        if isinstance(v, dict):
            out += ["%s.%s" % (k, x) for x in _kv(v).split("; ") if x]
        else:
            out.append("%s %s" % (k, json.dumps(v) if isinstance(v, (bool, type(None))) else v))
    return "; ".join(out)


def _ratio_cell(x):
    """An OS-OPT/CH latency ratio cell, its edge coloured by the system with the lower latency."""
    if x is None:
        return "n/a"
    return ("n rt-ch" if x > 1.005 else "n rt-os" if x < 0.995 else "n", _f(x))


TOC = (("Summary", ("glance", "stacks")), ("Latency", ("across", "readings", "queries")), ("Tests", ("round-reports", "tests")),
       ("Throughput", ("knees", "mmix", "throughput")), ("Validity", ("validity", "gates")), ("Cost", ("cost",)),
       ("Records", ("attempts", "not-run", "notes", "rehearsal", "explanations")))


def toc_groups(secs, ct):
    """The table of contents in page order, one heading per group of sections; the test groups under "tests"."""
    from .explain import GROUPS
    title = {a: t for a, t, _ in secs}
    grp_titles = dict((g[0], g[1]) for g in GROUPS)
    out, seen = [], set()
    for label, anchors in TOC:
        items = []
        for a in anchors:
            if a in title:
                items.append((a, title[a], False))
                seen.add(a)
                if a == "tests":
                    items += [("grp-" + g, grp_titles.get(g, "Other tests"), True) for g in ct.get("groups") or []]
                if a == "gates":
                    items.append(("validity-matrix", "Verdict matrix", True))
        out.append((label, items))
    rest = [(a, t, False) for a, t, _ in secs if a not in seen]
    if rest:
        out.append(("Other", rest))
    return out


def _stack_rows(runs):
    rows = []
    for r in runs:
        ov = r["overall"] or {}
        rows.append([escape(str(r["stack"])), escape(r["run_id"]), ",".join(str(x) for x in r["rounds"]),
                     "%s [%s, %s]" % (_f(ov.get("geomean")), _f(ov.get("lo")), _f(ov.get("hi"))),
                     _n0((r["ingest"].get("os") or {}).get("rows_per_s")),
                     _n0((r["ingest"].get("ch") or {}).get("rows_per_s")),
                     escape(_kv((r["record"] or {}).get("loader_setting") or (r["ingest"].get("os") or {}).get(
                         "loader"))),
                     escape(str(r["service_software"])), len(r.get("invalid_units") or []),
                     escape(str((r["record"] or {}).get("code_tree_hash") or "-")[:12])])
    return rows


NOTES = (
    ("D-77", "Every throughput test ramps until each system saturates; a test that does not saturate the system "
             "fails and is not scored."),
    ("D-79", "Every sweep searches its knee from both sides: it climbs the planned steps, steps down by halving the "
             "rate when the lowest step is already saturated, and bisects between the last good and the first "
             "saturated step to within 10%; the hold runs at that knee, the peak starts at the first saturated step "
             "and counts OK answers only. OpenSearch requests are signed just before they are sent."),
    ("D-80", "TC-CON-04 on the M-Q mix searches its knee at p99 <= 5 s for both systems; the hold judges against the "
             "same target. The single-query latency of the slowest M-Q queries approaches the mix's 2 s target, so a "
             "2 s p99 cannot be met at any rate on that mix; 2 s stays as a secondary reading (the highest step that "
             "met it), which is not scored. This target was decided after round 1 had been observed; every round "
             "and both systems then ran on the same code with the 5 s target, and the earlier 2 s attempts are kept, "
             "labelled superseded."),
    ("D-81", "Answer checks compare what a query defines. QB14 returns, per pod, its total and one sample row, which "
             "may be any row of that pod in the window, so its answers are compared on (pod, pod_total) and every "
             "sample row must lie inside the query window; an archived validation unit can be compared again offline "
             "from its answers as a new attempt, the earlier one labelled superseded. TC-VAL-02 compares every query "
             "over the 12 literal sets that the serial passes and the mixes rotate through (TC-VAL-01 uses 3), "
             "read-only, on the loaded data after the throughput tests; it is not scored for latency."),
    ("D-82", "The client's scheduling lag of an open-loop step is that of its measured requests: warm-up requests "
             "are excluded from every reading, from G-06 and from the D-77 client-limit check, and their lag is "
             "recorded apart. TC-PEAK-01 is rerun from the D-80 knee on the same loaded data; the earlier attempt "
             "is kept, labelled superseded."),
    ("D-84", "TC-CON-03 on the M-MIX mix keeps p99 <= 2 s as its primary, scored target; when one query of the mix "
             "takes longer than 2 s on its own, no rate meets it and the result names that query as the floor. A "
             "secondary sweep TC-CON-03S searches the same mix's knee at p99 <= 10 s for both systems on the loaded "
             "data of every round, with TC-HOLD-01S and TC-PEAK-01S taking that knee. The secondary target was added "
             "after round 2 had been observed; it applies to both systems and every round and is not scored."),
    ("D-85", "One rule judges a step that ran several times (median over its samples, for the knee reading and the "
             "saturation verdict). The halt rule counts faults of the run only: a D-77 failure and a D-79 knee search "
             "with no rate meeting the target are results. Every obench process raises its open-file limit to 65,536; "
             "G-06 judges the CPU of the unit's own clients; a request that waited in the driver's thread pool behind "
             "a full in-flight cap counts as backpressure, not driver lag. Rounds that started after the change ran "
             "the later code tree (see each round's code tree above); rounds already running kept theirs and reran "
             "the affected units on the same load, the earlier attempts labelled superseded."),
    ("D-87", "G-06 on a dashboard step judges each refresh burst (the panels one stream schedules at the same time) by "
             "its first send; the spread of the later sends is recorded. Units judged at run time by every panel are "
             "re-derived offline from their saved request records and shown with the run-time verdict beside them."),
    ("D-89", "G-06 on a unit with a concurrent ingest stream (TC-CON-05, TC-MIX-01) judges the query driver's CPU: the "
             "client host's CPU minus the ingest senders' measured CPU on the same client, plus the scheduling lag; a "
             "client host at 95% CPU or more still fails. Units judged at run time on the whole host's CPU are "
             "re-derived offline from the saved host samples and the senders' measured CPU seconds per level."),
    ("D-90", "TC-HOLD-01: a hold whose source sweep has no knee is not applicable (no knee in the source sweep) and "
             "does not fail the unit; a hold inherits its source sweep's verdict as re-derived (H-30); a hold held "
             "below its knee takes as evidence a 5-min window of the step above it that broke the target. Results "
             "recorded before D-90 are re-derived offline, with the run-time verdict beside them."),
    ("D-91", "A TC-PEAK-01 ramp that stopped as a client limit only because the driver paused (a gap of at least 1 s "
             "with no request sent and no answer received while requests fell due, the scheduling lag under 5 ms "
             "outside the pauses, the in-flight cap not full) is not measured: that peak is not scored and does not "
             "fail the unit, which is judged by its other peaks. Units recorded before D-91 are re-derived offline "
             "from their request records, with the run-time verdict beside them."))


def _unit_result(path: str, unit: str):
    """The current attempt's result of a unit in a run folder (None when the unit did not run there)."""
    mp = os.path.join(path, unit, "manifest.json")
    if not os.path.exists(mp):
        return None, None
    with open(mp) as f:
        man = json.load(f)
    att = (man.get("attempts") or [{}])[-1]
    rp = os.path.join(path, unit, "a%s" % att.get("attempt"), "result.json")
    if not os.path.exists(rp):
        return None, att.get("status")
    with open(rp) as f:
        return json.load(f), att.get("status")


def throughput_rows(post_paths: list, rederived: dict | None = None) -> list:
    """One row per (round, system): the TC-CON-04 knee at its target, the first saturated step and reason, the
    secondary reading, the TC-HOLD-01 sustained rate and the TC-PEAK-01 peak (D-80 reruns). Every post path of a
    round is read in the order given; a unit in a later path (a rerun) replaces the earlier one."""
    found = {}
    for path in post_paths:
        rid = os.path.basename(path.rstrip("/"))
        units = sorted(d for d in os.listdir(path) if os.path.isfile(os.path.join(path, d, "manifest.json")))
        for u in units:
            parts = u.split("-")
            if len(parts) < 4 or not u.startswith("r") or "-".join(parts[1:-1]) not in (
                    "TC-CON-04", "TC-HOLD-01", "TC-PEAK-01"):
                continue
            res, st = _unit_result(path, u)
            if res is not None:
                rd = (rederived or {}).get((rid, u))      # H-30: a D-77 verdict re-derived offline
                found.setdefault((parts[0], parts[-1]), {})["-".join(parts[1:-1])] = (
                    res, (rd["status"] if rd else st), rid)
                if rd:
                    found[(parts[0], parts[-1])].setdefault("_rd", {})["-".join(parts[1:-1])] = (st, rd)
    rows = []
    for (rnd, s), t in sorted(found.items()):
        if "TC-CON-04" not in t:
            continue
        sw, sst, rid = t["TC-CON-04"]
        ho, hst, hrid = t.get("TC-HOLD-01") or (None, None, None)
        pk, pst, prid = t.get("TC-PEAK-01") or (None, None, None)
        kt = sw.get("knee_target") or {}
        sr = sw.get("search") or {}
        sat = sw.get("saturation") or {}
        h = ((ho or {}).get("holds") or {}).get("TC-CON-04") or {}
        p = ((pk or {}).get("peaks") or {}).get("TC-CON-04") or {}
        rows.append({"run": rid, "round": rnd, "system": {"os": "OS-OPT", "ch": "CH"}.get(s, s), "status": sst,
                     "target_p99_ms": kt.get("knee_p99_ms") or sw.get("slo_p99_ms"),
                     "knee_rps": (sw.get("reading") or {}).get("max_rate_at_slo"),
                     "knee_step": ((sw.get("reading") or {}).get("best") or {}).get("step"),
                     "first_saturated": sr.get("first_saturated_step"),
                     "first_saturated_rps": sr.get("first_saturated_rps"),
                     "saturation": sat.get("label"), "secondary": (sw.get("secondary") or {}).get("label"),
                     "hold_status": hst, "hold": h.get("label") or h.get("skipped"), "hold_run": hrid,
                     "peak_status": pst, "peak_rps": (p.get("peak") or {}).get("achieved_rps"),
                     "peak_stop": p.get("stop"), "peak_run": prid})
        for tid, (eng, rd) in (t.get("_rd") or {}).items():
            rows[-1].setdefault("rederived_h30", {})[tid] = {"engine_status": eng, "status": rd["status"],
                                                             "engine_label": rd.get("engine_label"),
                                                             "label": rd.get("label")}
    return rows


def answer_rows(paths: list) -> list:
    """Per run folder and validation unit (TC-VAL-01, TC-VAL-02; the current attempt): per query the literal sets
    matched, approx (with the worst relative error) and mismatched or failed (with the reason)."""
    rows = []
    for path in paths:
        rid = os.path.basename(path.rstrip("/"))
        for u in sorted(d for d in os.listdir(path) if "-TC-VAL-0" in d and d.endswith("-both")):
            mp = os.path.join(path, u, "manifest.json")
            if not os.path.exists(mp):
                continue
            with open(mp) as f:
                man = json.load(f)
            att = (man.get("attempts") or [{}])[-1]
            vp = os.path.join(path, u, "a%s" % att.get("attempt"), "validation.json")
            if not os.path.exists(vp):
                continue
            with open(vp) as f:
                val = json.load(f)
            per = {}
            for e in val.get("entries") or []:
                p = per.setdefault(e["qid"], {"match": 0, "approx": 0, "bad": [], "worst": 0.0, "sets": 0})
                p["sets"] += 1
                o = e.get("outcome")
                if o in ("match", "approx"):
                    p[o] += 1
                else:
                    p["bad"].append("set %s %s: %s" % (e.get("literal_set"), o, (e.get("reason") or "")[:120]))
                d = e.get("details") or {}
                w = max([(d.get("worst_rel_err") or {}).get(k, 0.0) for k in ("os", "ch")] +
                        [(d.get("topn_error") or {}).get("max_rel_err", 0.0)])
                p["worst"] = max(p["worst"], w or 0.0)
            summ = val.get("summary") or {}
            for q, p in sorted(per.items()):
                rows.append({"run": rid, "unit": u, "attempt": att.get("attempt"),
                             "rederived": bool(att.get("derived_from")), "qid": q, "sets": p["sets"],
                             "match": p["match"], "approx": p["approx"], "worst_rel_err": p["worst"],
                             "bad": p["bad"], "outcome": (summ.get(q) or {}).get("outcome"),
                             "scored": (summ.get(q) or {}).get("scored")})
    return rows


ANS_HEAD = ["run", "unit", "query", "outcome", "scored", "sets", "match", "approx", "worst rel. error",
            "mismatch / error"]


def _ans_row(r):
    return [escape(r["run"]), ("nowrap", escape(r["unit"]) + (" (re-derived)" if r["rederived"] else "")), r["qid"],
            escape(str(r["outcome"])), str(r["scored"]), r["sets"], r["match"], r["approx"],
            _f(r["worst_rel_err"], 4), escape("; ".join(r["bad"]) or "-")]


def answers_html(ans: list) -> str:
    """The answer checks: a count per outcome; the checks that did not pass (mismatch, error) or are not scored in
    full; the approx checks (within their stated tolerance) summarised; then every row folded."""
    exact = [r for r in ans if r["outcome"] == "match" and r["match"] == r["sets"] and not r["bad"] and r["scored"]]
    approx = [r for r in ans if r["outcome"] == "approx" and r["scored"] and not r["bad"]]
    other = [r for r in ans if r not in exact and r not in approx]
    cnt = {}
    for r in ans:
        k = str(r["outcome"]) + ("" if r["scored"] else " (not scored)")
        cnt[k] = cnt.get(k, 0) + 1
    out = '<p class="note">%d checks (run, unit, query): %s. %d match exactly on every literal set.</p>' % (
        len(ans), escape(", ".join("%s %d" % kv for kv in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0])))),
        len(exact))
    if approx:
        out += ('<p class="note">Within tolerance (approx, scored): %d checks of %d queries, worst relative error %s '
                '(%s).</p>' % (len(approx), len({r["qid"] for r in approx}), _f(max(r["worst_rel_err"] for r in approx),
                                                                               4),
                               ", ".join(sorted({r["qid"] for r in approx}, key=lambda q: (q[0], len(q), q)))))
    if other:
        out += "<h3>Checks that did not pass or are not scored (%d)</h3>" % len(other) + table(ANS_HEAD, [
            _ans_row(r) for r in other])
    out += ('<details class="pts" id="answers-all"><summary>Every answer check (%d rows)</summary>%s</details>'
            % (len(ans), table(ANS_HEAD, [_ans_row(r) for r in ans])))
    return out


def build_campaign(run_paths: list, out_dir: str, rehearsal: str | None = None, name: str = "campaign",
                   post_paths: list | None = None, val_paths: list | None = None,
                   secondary_paths: list | None = None, deviation: str | None = None,
                   rerender_rounds: bool = False, repeat_cache: dict | None = None) -> str:
    rounds_dir = os.path.join(out_dir, "rounds")      # reports built for run folders that have none (read-only)
    runs = [run_summary(p, rounds_dir) for p in run_paths]
    ans = answer_rows(list(run_paths) + list(val_paths or [])) if (post_paths or val_paths) else []
    reh = run_summary(rehearsal, rounds_dir) if rehearsal else None
    mg = merge(runs)
    from . import campaign_tests
    from .. import rederive_d77
    from .build import METHOD
    # H-30: the D-77 verdicts judged again offline from the saved steps (main runs, then post-plans, in order)
    allr = list(run_paths) + list(post_paths or []) + list(secondary_paths or [])
    ov = rederive_d77.rederive(allr)
    # D-85, D-87, D-89: the G-06 verdicts judged again offline from the saved records, over the H-30 verdicts
    from .. import rederive_g06
    ov = rederive_g06.rederive(allr, base=ov)
    # D-93: the tool-limit rule over the same records (a knee or label a full in-flight cap set becomes a lower bound)
    from . import toollimit
    ov = toollimit.rederive(allr, base=ov)
    # D-84: the secondary M-MIX runs are post-plans of their rounds with their own test ids (no unit is superseded)
    ct = campaign_tests.build(run_paths, list(post_paths or []) + list(secondary_paths or []), val_paths or [],
                              out_dir, method=METHOD, overlay=ov, rerender=rerender_rounds, built_dir=rounds_dir)
    tput = throughput_rows(post_paths or [], rederive_d77.overlay_index(ov))
    rd = readings_doc(run_paths, list(val_paths or []), ct["context"]["current"], repeat_cache, built_dir=rounds_dir)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "rederive-h30.json"), "w") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    with open(os.path.join(out_dir, "rederive-offline.json"), "w") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    head = ["stack", "run", "round", "overall OS-OPT/CH [CI]", "OS-OPT ingest rows/s", "CH ingest rows/s",
            "loader setting", "OS service software", "invalid units (round report)", "code tree"]
    secs = [("glance", "At a glance", "<!--glance-->")]
    secs.append(("stacks", "Scored rounds, one stack each", '<p class="note">Ratio above 1: CH lower latency. '
                 'Each row is one T0 round on its own fresh stack; "code tree" is the client code each round ran '
                 '(rounds that started after a change run the later tree, D-85).</p>' + table(head, _stack_rows(runs))))
    def crows(ks):
        return [["<!--x:cat:%s=%s-->" % (k, CATS.label(k)), _f(v["geomean"]), _f(v["spread"]),
                 ", ".join(_f(x) for x in v["per_stack"])] for k, v in mg["categories"].items() if k in ks]
    o = mg["overall"]
    lrows = crows(CATS.levels()) + [["all", _f(o["geomean"]), _f(o["spread"]), ", ".join(_f(x) for x in o["per_stack"])]]
    urows = crows(CATS.use_cases())
    chead = ["OS-OPT/CH geomean", "between-round spread", "per round"]
    secs.append(("across", "Latency across rounds", '<p class="note">OS-OPT/CH hot latency ratio per category: the '
                 'geometric mean of the per-round (one stack each) category ratios; above 1: CH lower latency. Spread = '
                 'largest / smallest per-round ratio (1.00 = identical rounds). %s</p>' % CATS.NOTE + QLAYOUT_NOTE
                 + viz.categories(runs, mg) + "<h3>By level</h3>" + table(["level"] + chead, lrows)
                 + "<h3>By use case</h3>" + table(["use case"] + chead, urows)
                 + "<h3>Ingest</h3>" + ('<p class="note">CH: %s.</p>' % escape(chlayout.load_label()) if any(
                     r.get("ch_layout_previous") for r in runs) else "") + table(["system", "mean rows/s", "spread", "per round"], [
                     [s, _f(v["mean"], 0), _f(v["spread"]), ", ".join(_f(x, 0) for x in v["per_stack"])]
                     for s, v in mg["ingest"].items() if isinstance(v, dict)])))
    prev = any(r.get("ch_layout_previous") for r in runs)
    er = extra_round(runs)
    from . import readings_html
    qrows = [['<span id="qrow-%s">%s</span>' % (q, q) + ((' <span class="note">(CH: %s)</span>' % escape(
        chlayout.label(q))) if prev and chlayout.label(q) else "") + readings_html.empty_mark({"readings": rd}, q), _ratio_cell(v["geomean"]), _f(v["spread"]), v["n"],
              ", ".join(_f(x) for x in v["per_stack"])] for q, v in mg["queries"].items()]
    secs.append(("queries", "Latency per query", '<p class="note">Levels: %s. OS-OPT/CH ratio of the hot medians per '
                 'query, by level; above 1: CH lower latency (the coloured edge of a ratio cell marks the system with the lower '
                 'latency). Each query id opens its texts on both systems, its latency per round and its answer '
                 'check. Click a column heading to sort.</p>' % ", ".join(
                     "<!--x:cat:%s=%s-->" % (k, CATS.short(k)) for k in mg["categories"] if k.startswith("lvl"))
                 + viz.ratios(mg["queries"], campaign_tests._qkey)
                 + '<div class="sortable">' + table(["query", "OS-OPT/CH geomean", "between-round spread", "rounds",
                                                     "per round"], qrows) + "</div>" + extra_round_html(er)))
    secs += ct["head"]
    if tput:
        secs.append(("throughput", "Throughput: TC-CON-04 knee, hold and peak (D-80 reruns)",
                     ('<p class="note">Rerun on each round\'s loaded data with the knee target below; the round\'s '
                      'earlier attempts are kept, labelled superseded.</p>') + QLAYOUT_NOTE.replace(
                         "The qlogs queries", "The qlogs queries of the M-Q mix") + "<!--wshift-->" + table(
                         ["run", "round", "system", "unit status", "knee target p99 ms", "knee req/s", "knee step",
                          "first saturated", "saturation", "2 s secondary (not scored)", "hold", "peak req/s (OK)",
                          "peak stop"],
                         [[escape(r["run"]), r["round"], r["system"], escape(str(r["status"])) + (
                             " (re-derived (H-30); engine %s)" % escape(str(r["rederived_h30"]["TC-CON-04"]
                                                                            ["engine_status"]))
                             if "TC-CON-04" in (r.get("rederived_h30") or {}) else ""),
                           _f(r["target_p99_ms"], 0), _f(r["knee_rps"]), escape(str(r["knee_step"] or "-")),
                           escape("%s (%s req/s)" % (r["first_saturated"], _f(r["first_saturated_rps"])))
                           if r["first_saturated"] else "-", escape(str(((r.get("rederived_h30") or {}).get("TC-CON-04") or {}).get("label") or r["saturation"] or "-")) + (
                               " (re-derived (H-30); engine: %s)" % escape(str(r["saturation"]))
                               if "TC-CON-04" in (r.get("rederived_h30") or {}) else ""),
                           escape(str(r["secondary"] or "-")), escape("%s: %s" % (r["hold_status"], r["hold"])),
                           _f(r["peak_rps"]), escape(str(r["peak_stop"] or "-"))] for r in tput])
                     + ct["superseded_html"]))
    from . import mmix
    mm = mmix.section(mmix.rows(run_paths, secondary_paths or []), table) if secondary_paths else None
    if mm:
        secs.append(mm)
    if ans:
        secs.append(("validity", "Validity: answer checks (TC-VAL-01, TC-VAL-02)", (
            '<p class="note">TC-VAL-01 compares 3 literal sets per query; TC-VAL-02 compares all 12 sets that the serial '
            'passes and the mixes rotate through, on the same loaded data after the throughput tests. A TC-VAL-01 '
            'attempt marked re-derived was compared again offline from its archived answers (the QB14 rule now '
            'compares (pod, pod_total) and checks that each sample row lies in the window); the original attempt is '
            'kept, labelled superseded.</p>') + answers_html(ans)))
    secs += ct["tail"]
    notes = NOTES + (((chlayout.DECISION, chlayout.NOTE),) if prev else ())
    secs.append(("notes", "Method notes", "".join('<p class="note" id="note-%s"><b>%s</b> %s</p>' % (k, k, escape(v))
                                                  for k, v in notes)))
    if reh:
        secs.append(("rehearsal", "Rehearsal (not scored)", '<p class="note">Full-size rehearsal round on the first '
                     'stack, before the loader setting was frozen. Shown for reference only; not part of any number '
                     'above.</p>' + table(head, _stack_rows([reh]))))
    doc = {"runs": [{k: v for k, v in r.items() if k != "per_query"} for r in runs], "merged": mg,
           "throughput": tput, "answers": ans, "notes": dict(notes), "tests": ct["data"],
           "ch_layout": {"previous": prev, "labels": {q: chlayout.label(q) for q in mg["queries"] if chlayout.label(q)}
                         if prev else {}},
           "rehearsal": {k: v for k, v in reh.items() if k != "per_query"} if reh else None, "readings": rd,
           "extra_round": er}
    txt = json.dumps(doc, indent=1, default=str)
    # every test, query, gate, decision and mix id opens its explanation; numbers from the JSON written below
    from . import explain
    from ..catalog import REPO_ROOT
    ex = explain.Explainer(REPO_ROOT, json.loads(txt), ct["context"])
    group_of_sec = {"validity": "validity", "gates": "validity", "cost": "cost", "mmix": "throughput",
                    "throughput": "throughput", "across": "serial", "queries": "serial", "readings": "serial",
                    "knees": "throughput"}
    glance = ex.glance(deviation)
    add_readings(secs, ex)
    body = "".join('<h2 id="%s">%s</h2>%s%s' % (a, escape(t), (
        '<p class="note grpref">Test group: <!--x:grp:%s=%s--></p>' % (group_of_sec[a], escape(dict(
            (g[0], g[1]) for g in explain.GROUPS)[group_of_sec[a]])) if a in group_of_sec else ""),
        glance if h == "<!--glance-->" else h) for a, t, h in secs)
    body = ex.linkify(finish_readings(body, ex))
    title_html = ex.linkify(escape(name))
    secs.append(("explanations", "Explanations", ex.appendix()))
    body += '<h2 id="explanations">Explanations</h2>%s' % secs[-1][2]
    html = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head><body>%s'
            '<header class="top" id="top"><h1>Campaign report: %s</h1><div class="sub">%d scored rounds, one stack '
            'each; OS-OPT (Amazon OpenSearch Service, Optimized engine) vs CH (open-source ClickHouse)</div></header>'
            '<div class="layout"><nav class="toc" aria-label="Contents">%s</nav><main>%s</main></div>%s%s</body>'
            '</html>' % (escape(name), CSS + charts.CSS + explain.CSS + panel.CSS, panel.top_bar(name), title_html,
                         len(runs), panel.toc(toc_groups(secs, ct)), body, panel.PANEL, panel.script()))
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, "index.html")
    with open(p, "w") as f:
        f.write(html)
    with open(os.path.join(out_dir, "campaign-report.json"), "w") as f:
        f.write(txt)
    return p


def readings_doc(run_paths: list, val_paths: list, current: list, repeat_cache: dict | None = None,
                 built_dir: str | None = None) -> dict:
    """The D-93 readings of the campaign (obench.report.readings), rounded for the report JSON; `window_shift` says
    whether the open-loop units moved each request's window (D-94). built_dir: where the campaign report built the
    round reports of run folders without one (<dir>/<run id>/), read by the published readings."""
    from . import readings
    from .campaign_tests import rounded
    rd = {"headline": readings.headline(run_paths, val_paths, built_dir),
          "empty": readings.empty_answers(run_paths, built_dir),
          "knees": readings.knees(current), "timeouts": readings.timeouts(current),
          "qscope": readings.qlogs_scope(list(run_paths) + list(val_paths), current),
          "comparable": readings.comparable(current), "future": readings.future(current),
          "window_shift": readings.window_shift(current, repeat_cache)}
    q = rd.get("qscope") or {}
    if q.get("share") is not None:
        q["share_pct"] = 100.0 * q["share"]
    return rounded(rd)


def add_readings(secs: list, ex) -> None:
    """The sections of the D-93 readings: the two latency readings and the empty answers after "Latency across
    rounds"; the knee table at 1, 2, 5 and 10 s and the OS-OPT timeout note in the throughput group; the TC-SER-05
    addendum, the drain wait and G-20 when the runs have them."""
    from . import readings_html as RH
    anchors = [a for a, _, _ in secs]
    body = RH.headline_section(ex) + RH.empty_section(ex)
    if body:
        i = anchors.index("across") + 1 if "across" in anchors else len(secs)
        secs.insert(i, ("readings", "Latency: published and second reading, empty answers", body))
        anchors = [a for a, _, _ in secs]
    kb = RH.knee_section(ex) + RH.window_note(ex) + RH.timeout_note(ex) + RH.future_section(ex)
    if kb:
        i = next((anchors.index(a) for a in ("mmix", "throughput", "validity") if a in anchors), len(secs))
        secs.insert(i, ("knees", "Throughput: knee per mix at 1, 2, 5 and 10 s (D-93)", kb))


def finish_readings(body: str, ex) -> str:
    """qlogs scope beside every qlogs layout note; the open-loop window note beside the TC-CON-04 knees; the "not
    comparable" callout at the ingest and storage results when the two systems' scored targets differ."""
    from . import readings_html as RH
    body = body.replace("<!--qscope-->", RH.qscope_note(ex))
    body = body.replace("<!--wshift-->", RH.window_note(ex, anchor=False))
    wn = RH.window_note(ex, anchor=False)
    if wn:
        head = '<h4 class="tst" id="test-TC-CON-04">'
        i = body.find(head)
        if i >= 0:
            j = body.find("</h4>", i) + len("</h4>")
            body = body[:j] + wn + body[j:]
    for tid in ("TC-ING-01", "TC-STO-01"):
        nc = RH.not_comparable(ex, tid)
        if nc:
            head = '<h4 class="tst" id="test-%s">' % tid
            i = body.find(head)
            if i >= 0:
                j = body.find("</h4>", i) + len("</h4>")
                body = body[:j] + nc + body[j:]
            if tid == "TC-ING-01":
                body = body.replace("<h3>Ingest</h3>", "<h3>Ingest</h3>" + nc, 1)
    return body

# SPDX-License-Identifier: Apache-2.0
"""Campaign report: one page over the scored run folders of a campaign (one T0 round per stack).

    obench report --campaign RUN_DIR [RUN_DIR ...] [--post RUN_DIR ...] [--rehearsal RUN_DIR]
        [--repro RUN_DIR] [--repro-post RUN_DIR] --out DIR

--post: the rounds' throughput post-plan runs (D-80 reruns), shown in their own section.
--secondary: the rounds' secondary M-MIX runs (D-84, <round run>-mm10), shown beside TC-CON-03's primary result.

Per stack: category (level and use case, D-104) and overall geomean ratios OS-OPT/CH (with each run's 95% CI),
ingest rows/s per system and the sweep knees. Across stacks: the geometric mean of the per-stack ratios and the
between-stack spread (max/min of the per-stack ratios), per category and per query; the overall, category and
per-stack figures are over the queries every scored round kept (D-114), each round's own-set figure beside them,
with a table of which query each run excluded and why. --repro / --repro-post: the reproduction round (P4), shown
apart against the rounds' CIs and not scored. The rehearsal (a full-size round that is not scored) is shown in its own,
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

from .. import mergefail, stats
from . import categories as CATS
from . import chlayout, charts, concise, panel, viz
from .campaign_tests import QLAYOUT_NOTE, _qkey
from .html import CSS, table
from .model import ch_system, val_view
from ..systems import LONG_NAME as SYS_LONG


def _geo(v):
    v = [x for x in v if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _spread(v):
    v = [x for x in v if x and x > 0]
    return (max(v) / min(v)) if len(v) > 1 else None


def built_report_dir(path: str, build_dir: str | None) -> str:
    """The report directory of a run folder for the current comparison (model.report_dir): its own report/ (or
    report-clickstack/) when it has one, else <build_dir>/<run id>/ (or <run id>-clickstack/), a report built for the
    campaign report; the run folder itself is read-only."""
    from .model import report_dir
    own = report_dir(os.path.join(path, "report"))
    if os.path.exists(os.path.join(own, "report.json")) or not build_dir:
        return own
    return report_dir(os.path.join(build_dir, os.path.basename(path.rstrip("/"))))


def run_summary(path: str, build_dir: str | None = None) -> dict:
    """One run's summary. A run folder without a built report gets one in <build_dir>/<run id>/ (a temporary
    directory when build_dir is None), never inside the run folder. Outside a comparison context, the run's primary
    comparison (model.run_context)."""
    from .model import run_context
    with run_context(path):
        return _run_summary(path, build_dir)


def load_override_state(path: str, s: str, r, res: dict | None) -> dict | None:
    """D-448: what a rerun of round r's load unit of system s asked for, checked against the current attempt's own
    load records (obench.loadapplied); None without a request. D-458: an OpenSearch load unit only, with `source`
    "job" for a job's own override (D-455), as campaign_tests.override_state."""
    from .. import loadapplied
    ad, att = loadapplied.current_attempt(os.path.join(path, "r%s-TC-ING-01-%s" % (r, s)))
    req = loadapplied.requested_for(s, res, att)
    if not req:
        return None
    st = loadapplied.status(ad or "", req)
    if loadapplied.source(path, att) == "job":
        st["source"] = "job"
    return st


def _run_summary(path: str, build_dir: str | None = None) -> dict:
    import tempfile
    from .build import build
    from .model import RunModel, report_dir
    rj = os.path.join(built_report_dir(path, build_dir), "report.json")
    if not os.path.exists(rj):
        # a run that halted has no report of its own: build one from the gate verdicts its attempts recorded, as
        # below, since gates judged again on a copy synced without telemetry fail G-10 (both comparisons are built)
        if build_dir:
            build(path, os.path.join(build_dir, os.path.basename(path.rstrip("/"))), recorded_gates=True)
        else:
            with tempfile.TemporaryDirectory() as td:
                build(path, os.path.join(td, "r"), recorded_gates=True)
                with open(os.path.join(report_dir(os.path.join(td, "r")), "report.json")) as f:
                    rep = json.load(f)
    if os.path.exists(rj):
        with open(rj) as f:
            rep = json.load(f)
    # the run's own gate verdicts (the gates.json each attempt recorded), as the round pages use them: a gate judged
    # again here would read a run folder synced without its telemetry (D-113) and fail G-10, dropping the unit's
    # samples from the scores and the confidence intervals
    m = RunModel(path, recorded_gates=True)
    ing, lovs, lovs_na, lsrc = {}, {}, {}, {}
    for s in ("os", "ch"):
        for r in m.rounds("TC-ING-01"):
            res = m.scored_result("TC-ING-01", s, r) or {}
            # D-437, D-446: a rerun's load ran with an override of its settings; D-448: only what the load's own
            # records show applied counts as applied
            st = load_override_state(path, s, r, res)
            if st and st["applied"]:
                lovs["%s|%s" % (s, r)] = st["applied"]
            if st and st["not_applied"]:
                lovs_na["%s|%s" % (s, r)] = st["not_applied"]
            if st and st.get("source") == "job":             # D-458: a job's own override (D-455)
                lsrc["%s|%s" % (s, r)] = "job"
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
    gate = gate_view(m, rep.get("excluded"))
    from .. import serialfail
    wf = serialfail.warmup_failures(m)
    from . import reused as reused_mod
    rr = reused_mod.of_run(path, env)                 # D-294: a round that loaded nothing
    return {"path": path, "run_id": m.id, "rounds": m.rounds("TC-SER-01"), "categories": cats or {},
            "scored_ids": gate["scored_ids"], "excluded": gate["excluded"], "exclusion_reasons": gate["reasons"],
            "_boots": gate["boots"],
            "overall": rep.get("overall"), "per_query": rep.get("per_query") or {}, "sweeps": rep.get("sweeps"),
            "invalid_units": rep.get("invalid_units"), "ingest": ing, "record": rec or camp,
            "stack": env.get("deploy_run_id") or env.get("run_id"), "ch_layout_previous": chlayout.previous(m.lock),
            "service_software": ((env.get("os") or {}).get("service_software") or {}).get("CurrentVersion"),
            # D-189: the plan the round ran (name and file hash, from its versions.lock.json), for the comparison
            "plan": {k: (m.lock.get("plan") or {}).get(k) for k in ("name", "hash")} if m.lock.get("plan") else None,
            # D-233: the failed warm-up executions (recorded, not scored), only for a run that has any
            **({"warmup_failures": wf} if wf else {}),
            # D-294: only for a round without a load unit, so other summaries are unchanged
            **({"reused_data": rr} if rr else {}),
            # D-446: only for a run with a rerun's load-setting override, so other summaries are unchanged
            **({"load_overrides": lovs} if lovs else {}),
            # D-448: only for a run whose rerun asked for settings its load did not run with
            **({"load_overrides_not_applied": lovs_na} if lovs_na else {}),
            # D-458: only for a run whose override is its job's own (D-455), so other summaries are unchanged
            **({"load_overrides_source": lsrc} if lsrc else {}),
            # D-184: only for a run with a query left out for failed executions, so other summaries are unchanged
            **({"serial_failures": rep["serial_failures"], "sensitivity": gate.get("sensitivity") or rep.get("sensitivity")}
               if rep.get("serial_failures") else {})}


def gate_view(m, recorded: dict | None = None) -> dict:
    """A run's answer gate as its round report applies it (obench.report.build): the queries scored (None when the
    gate did not run); the queries it left out, {"answers": [...], "empty": [...], "changed": [...]} (TC-VAL-01 not
    passed in every round; G-20 in TC-VAL-02; D-147: the catalog text changed since the round ran, always judged
    here against the current catalog, listed only when not empty), the same lists as the run summary, taken from the
    validation summaries; why each was left out; and each compared query's bootstrap replicates of its OS-OPT/CH
    ratio (for the CI of a geomean over another query set). recorded: the `excluded` of the run's report.json, which the run summary printed; used
    instead of the lists computed here when the report has it."""
    from .build import Report
    from ..rundir import read_json
    rep = Report(m)
    rep.serial()
    d = rep.data
    cmp_, sc = d.get("cmp") or {}, d.get("scored")
    boots = {q: e["_boot"] for q, e in cmp_.items() if e.get("_boot") is not None}
    ex = recorded if recorded is not None and sc is not None else (d.get("excluded") or {})
    # D-147: the queries whose text changed since the round ran, judged against the current catalog (a report.json
    # built earlier has no such list, and its other lists may name them)
    chg = list((d.get("excluded") or {}).get("changed") or [])
    # D-184: the queries left out for failed executions in a serial latency unit, judged here as the round report does
    fl = [q for q in (d.get("excluded") or {}).get("failed") or [] if q not in chg]
    ex = {"answers": [q for q in ex.get("answers") or [] if q not in chg and q not in fl],
          "empty": [q for q in ex.get("empty") or [] if q not in chg and q not in fl], **({"changed": chg} if chg else {}),
          **({"failed": fl} if fl else {})}
    rounds = m.rounds("TC-SER-01") or [1]
    why = {}

    def val_why(q, strict):
        """TC-VAL-01's reason per round; strict: only the rounds where the gate left the query out (D-208)."""
        w = []
        for r in rounds:
            vd = m.validation(r) or {}
            p = (vd.get("summary") or {}).get(q)
            if p is None:
                if not strict:
                    w.append("TC-VAL-01: not checked")
            elif not p.get("scored"):
                bad = sum(1 for o in p.get("outcomes") or [] if o not in ("match", "approx"))
                if not bad and p.get("g13") == "fail":     # the answers agree; the result size gate left it out
                    w.append("TC-VAL-01 G-13 failed: result size or join limit (D-33, D-35)")
                    continue
                t = val_text(p, [e for e in vd.get("entries") or [] if isinstance(e, dict) and e.get("qid") == q])
                if t:                                       # D-229: each kind of set with its count and HTTP status
                    w.append(t)
                    continue
                kinds = {}
                for o in p.get("outcomes") or []:
                    if o not in ("match", "approx"):
                        kinds[o] = kinds.get(o, 0) + 1
                mix = (" (%s)" % ", ".join("%d %s" % (v, k) for k, v in sorted(kinds.items()))) if len(kinds) > 1 \
                    else ""                                 # D-208: a mismatch with errors says both
                oth = passed_sets(p)                        # D-232: the sets that passed, by outcome
                w.append("TC-VAL-01 %s in %d of %d literal sets%s%s%s%s" % (
                    p.get("outcome"), bad, p.get("sets") or 0, mix, oth, ": " if p.get("reasons") else "",
                    "; ".join((p.get("reasons") or [])[:2])))
        return w
    for q in ex["answers"]:
        why[q] = "; ".join(val_why(q, False)) or "answer gate"
    for q in ex["empty"]:
        g = []
        for r in rounds:
            u = m.units.get("r%d-TC-VAL-02-both" % r) or {}
            v2 = (val_view(read_json(os.path.join(u["dir"], "validation.json"))) or {}) if u.get("dir") else {}
            g += [x for x in ((v2.get("summary") or {}).get(q) or {}).get("reasons") or [] if x.startswith("G-20")]
        why[q] = "TC-VAL-02 " + (g[-1] if g else "G-20: answers empty on both systems")
    for q in ex.get("changed") or []:
        why[q] = (d.get("changed_reasons") or {}).get(q) or "query text changed since the round ran"
    for q in fl:
        from .html import NAME as _NM
        from ..serialfail import describe
        why[q] = "failed executions in a serial latency unit (D-184): " + "; ".join(
            "%s %s" % (_NM["os" if e["system"] == "os" else "ch"], describe(e))
            for e in (d.get("serial_failures") or {}).get(q) or [])
        vw = val_why(q, True)           # D-208: the answer check left it out too: both reasons, the check's first
        if vw:
            why[q] = "answer gate: " + "; ".join(vw) + ALSO + why[q]
    return {"scored_ids": sorted(sc) if sc is not None else None, "excluded": ex, "reasons": why, "boots": boots,
            # D-184/D-185: the sensitivity reading judged here, with the probe of the run's post-plan (`<run>-tp`),
            # which ran after the run's own report.json was written
            "sensitivity": d.get("sensitivity")}


ALSO = "; also "         # D-208: joins an answer-gate reason and a D-184 reason of one query
SYS_NAME = {"os": "OpenSearch", "ch": "ClickHouse", "cs": "ClickHouse"}


def _err_reason(text) -> str | None:
    """The engine's own reason from a recorded execution error ("HTTP 400: {json}"), without the engine prefix."""
    import re
    m = re.match(r"HTTP \d+: (.*)$", str(text or ""), re.S)
    try:
        j = json.loads(m.group(1)) if m else None
    except ValueError:
        j = None
    r = ((j or {}).get("error") or {}).get("reason") if isinstance(j, dict) and isinstance(j.get("error"), dict) else None
    if not r:
        return None
    return re.sub(r"^Error occurred in OpenSearch engine: ", "", str(r)).strip()[:200]


def passed_sets(p: dict) -> str:
    """D-232: ' (the other 1 approx)': the literal sets of a TC-VAL-01 summary entry that passed, by outcome (match,
    approx), or '' when none did."""
    n = [(k, sum(1 for o in p.get("outcomes") or [] if o == k)) for k in ("match", "approx")]
    return (" (the other %s)" % ", ".join("%d %s" % (v, k) for k, v in n if v)) if any(v for _, v in n) else ""


def val_text(p: dict, entries: list) -> str | None:
    """D-229: a TC-VAL-01 exclusion from its literal sets' own entries: the sets that answered differently and the
    sets that failed, each with its count, and for a failure the system, the HTTP status it answered and the engine's
    reason. "TC-VAL-01 not passed in 3 of 3 literal sets: answers differ in 1 (row 0 differs); OpenSearch HTTP 429 in
    2 of 3 (<reason>)", "TC-VAL-01 error in 3 of 3 literal sets: OpenSearch HTTP 400 in 3 of 3 (<reason>)". None
    without entries that say so (the caller words it as before)."""
    n = p.get("sets") or len(entries)
    mis = [e for e in entries if e.get("outcome") == "mismatch"]
    errs = {}
    for e in entries:
        if e.get("outcome") != "error":
            continue
        for s in ("os", "ch"):
            x = e.get(s)
            if isinstance(x, dict) and (x.get("error") or x.get("status") not in (None, "ok")):
                k = (s, x.get("http_status"))
                errs.setdefault(k, {"n": 0, "reason": _err_reason(x.get("error"))})
                errs[k]["n"] += 1
    if not errs:
        return None
    parts = ["%s HTTP %s in %d of %d%s" % (SYS_NAME.get(s, s), h if h is not None else "n/a", v["n"], n,
                                          (" (%s)" % v["reason"]) if v["reason"] else "")
             for (s, h), v in sorted(errs.items(), key=lambda kv: (-kv[1]["n"], kv[0][0]))]
    bad = len(mis) + sum(1 for e in entries if e.get("outcome") == "error")
    if mis:
        return "TC-VAL-01 not passed in %d of %d literal sets: answers differ in %d (%s); %s" % (
            bad, n, len(mis), mis[0].get("reason") or "rows differ", "; ".join(parts))
    return "TC-VAL-01 error in %d of %d literal sets: %s" % (bad, n, "; ".join(parts))


def kept(run: dict) -> set:
    """The queries a run scored: its compared queries (a ratio on both systems) that its answer gate kept, without
    the catalog's unscored queries (D-180)."""
    have = {q for q, e in (run.get("per_query") or {}).items() if (e or {}).get("ratio") and not CATS.unscored(q)}
    sc = run.get("scored_ids")
    return have if sc is None else have & set(sc)


def unscored(runs: list) -> list:
    """The runs that scored no query (a round that halted before or during its serial tests): they have no figure
    over any query set, so they do not bound the common set (D-114)."""
    return [r.get("run_id") for r in runs if not kept(r)]


def common_ids(runs: list) -> list:
    """D-114: the queries every given run that scored any query scored, in query order."""
    from .campaign_tests import _qkey
    s = None
    for r in runs:
        k = kept(r)
        if k:
            s = k if s is None else s & k
    return sorted(s or (), key=_qkey)


def set_score(run: dict, ids) -> dict | None:
    """A run's geomean OS-OPT/CH ratio over the given queries, with a 95% CI from the per-query bootstrap
    replicates (same replicate index, as obench.stats.suite_score) when the run has them for every query."""
    pq = run.get("per_query") or {}
    ids = [q for q in ids if (pq.get(q) or {}).get("ratio") and not CATS.unscored(q)]
    if not ids:
        return None
    out = {"geomean": _geo([pq[q]["ratio"] for q in ids]), "lo": None, "hi": None, "n": len(ids)}
    b = run.get("_boots") or {}
    if all(q in b for q in ids):
        import numpy as np
        gb = np.exp(np.vstack([np.log(np.asarray(b[q], dtype=float)) for q in ids]).mean(axis=0))
        out["lo"], out["hi"] = float(np.percentile(gb, 2.5)), float(np.percentile(gb, 97.5))
    return out


def log_sd(boots) -> float | None:
    """D-189: the standard deviation of the log of a query's bootstrap ratio replicates (obench.stats.compare_query),
    rounded to 6 significant digits; None without replicates."""
    if boots is None:
        return None
    import numpy as np
    b = np.asarray(boots, dtype=float)
    b = b[np.isfinite(b) & (b > 0)]
    return float("%.6g" % float(np.log(b).std())) if b.size > 1 else None


def ch_text_forms(run_paths: list) -> dict:
    """D-293, D-346: {qid: sorted forms} of the ClickHouse texts of the queries a timed revision changed
    (textcheck.CH_TEXT_DECISION: Q30 and Q32 by D-293; Q2, Q4, Q6, Q27, Q28 by D-346) that the runs' TC-VAL-01
    entries recorded: the decision for the earlier form, "current" for the current one, the earlier first. The
    comparison (obench.report.compare) reads it to keep two campaigns that sent different texts from being compared
    like for like; `ch_text_decisions` (CH_TEXT_DECISIONS) names the revisions a report's forms cover, so a merged
    report built before a revision is read as runs that sent its earlier form."""
    from . import textcheck
    out = {}
    for rf in (textcheck.run_forms(p) for p in run_paths):
        for q, fs in (rf or {}).items():
            out.setdefault(q, set()).update(f[3:] for f in fs if str(f).startswith("ch:"))
    return {q: sorted(fs, key=lambda f: f == "current") for q, fs in sorted(out.items()) if fs}


# the timed ClickHouse text revisions whose forms ch_text_forms covers (campaign-report.json `ch_text_decisions`)
CH_TEXT_DECISIONS = ("D-293", "D-346")


def _unpool_mixed(runs: list, run_paths: list) -> None:
    """D-250 (obench.report.textcheck): a query whose rounds ran different forms of its text (PPL dc or
    distinct_count before D-250, distinct_count_approx after) is left out of every round's scores, with the reason, so
    the merge pools no two texts. A campaign whose rounds ran one form is unchanged."""
    from . import textcheck
    mix = textcheck.mixed([textcheck.run_forms(p) for p in run_paths])
    for r in runs if mix else []:
        for q, why in mix.items():
            if r.get("scored_ids") is not None and q in r["scored_ids"]:
                r["scored_ids"] = [x for x in r["scored_ids"] if x != q]
            ex = r.setdefault("excluded", {})
            if q not in (ex.get("changed") or []):
                ex["changed"] = list(ex.get("changed") or []) + [q]
            r.setdefault("exclusion_reasons", {})[q] = why


W2_NOTE = ("Workload W2: generated container log lines in one table, 19 queries W01-W19 over the whole data range "
           "(D-305..D-310). Its headline is its own: it is never pooled with a W1 geomean.")


def workload_of_runs(run_paths) -> str:
    from ..rundir import read_json
    """D-308: the workload of the merged rounds (versions.lock.json `workload`; W1 when absent). Rounds of two
    workloads are never merged into one report: that raises."""
    got = set()
    for p in run_paths or []:
        lock = read_json(os.path.join(p, "versions.lock.json"), {}) or {}
        got.add(str(lock.get("workload") or "w1"))
    if len(got) > 1:
        raise ValueError("rounds of workloads %s cannot be merged into one report (D-308)" % sorted(got))
    return got.pop() if got else "w1"


def catalog_doc(qids, workload: str = "w1") -> dict:
    """D-189: the catalog's categories (D-104) and title of each compared query, and every category's label, so a
    comparison of campaigns (obench.report.compare, the Mission Control Compare view) needs no catalog of its own.
    D-308: the catalog of the rounds' workload."""
    from .. import catalog
    try:
        cat = catalog.default() if workload == "w1" else catalog.load_for(workload)
    except Exception:  # noqa: BLE001  an archived tree without the catalog: no categories, as in the report
        return {"categories": {}, "titles": {}, "labels": {}, "order": []}
    return {"categories": {q: cat.categories_of(q) for q in qids},
            "titles": {q: cat.queries[q].title for q in qids if q in cat.queries},
            # D-218: why a query is not scored by design (catalog `scored: false`, D-180)
            **({"unscored": u} if (u := {q: cat.unscored(q) for q in qids if cat.unscored(q)}) else {}),
            "labels": {k: cat.category_label(k) for k in cat.category_keys()}, "order": cat.category_keys()}


def common_scores(run: dict, ids) -> dict:
    """A run's overall and category (D-104) scores over the given query set."""
    return {"overall": set_score(run, ids), "categories": CATS.scores(lambda q: set_score(run, q), list(ids))}


def one_system(per_test: dict, runs: list, queries: dict) -> dict:
    """D-211: the queries the merge has no entry for because one system had no successful timed execution in any
    round (an OpenSearch timeout on every execution), with each system's hot median per round from TC-SER-01 (None
    where it had none): {query: {os_ms, ch_ms, per_stack_os_ms, per_stack_ch_ms}} (geometric means over the rounds).
    The query stays out of every score; the reports and the comparison show the medians that were measured."""
    s1 = per_test.get("TC-SER-01") or {}
    rr = [(r.get("rounds") or [None])[0] for r in runs]
    out = {}
    for q, v in s1.items():
        if q in queries or not isinstance(v, dict):
            continue
        ms = {s: [((((v.get(s) or {}).get("rounds") or {}).get(str(k)) or {}).get("p50")) for k in rr]
              for s in ("os", "ch")}
        if any(x for x in ms["os"] + ms["ch"]):
            out[q] = {"os_ms": _geo(ms["os"]), "ch_ms": _geo(ms["ch"]), "per_stack_os_ms": ms["os"],
                      "per_stack_ch_ms": ms["ch"]}
    return out


def merge(runs: list, also: list = ()) -> dict:
    """The across-round figures (D-114): the overall, category and per-stack ratios and their spread over the
    queries every scored round kept (`also`: further runs, the reproduction round, whose kept queries bound the
    same set), each round's own-set figure beside them; per query, every round that compared it."""
    common = common_ids(list(runs) + list(also))
    if not any(r.get("per_query") for r in runs):      # summaries without per-query ratios: their own-set figures
        per = [{"overall": r.get("overall"), "categories": r.get("categories") or {}} for r in runs]
    else:
        per = [common_scores(r, common) for r in runs]
    out = {"categories": {}, "overall": None, "queries": {}, "ingest": {},
           "common": {"ids": common, "n": len(common), "unscored": unscored(list(runs) + list(also))},
           "per_run": per}
    for k in CATS.ordered({k for p in per for k in p["categories"]}):
        v = [(p["categories"].get(k) or {}).get("geomean") for p in per]
        out["categories"][k] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v,
                                "per_stack_ci": [[(p["categories"].get(k) or {}).get(x) for x in ("lo", "hi")]
                                                 for p in per],
                                "per_stack_own": [((r.get("categories") or {}).get(k) or {}).get("geomean")
                                                  for r in runs],
                                "n": max([(p["categories"].get(k) or {}).get("n") or 0 for p in per] or [0])}
    ov = [(p["overall"] or {}).get("geomean") for p in per]
    out["overall"] = {"geomean": _geo(ov), "spread": _spread(ov), "per_stack": ov, "n": len(common),
                      "per_stack_ci": [[(p["overall"] or {}).get(x) for x in ("lo", "hi")] for p in per],
                      "per_stack_own": [(r.get("overall") or {}).get("geomean") for r in runs],
                      "n_own": [(r.get("overall") or {}).get("n") for r in runs]}
    qids = sorted({q for r in runs for q in r["per_query"]})
    for q in qids:
        v = [(r["per_query"].get(q) or {}).get("ratio") for r in runs]
        # D-122: each system's pooled hot median per round (ms) and the round's tie-rule reading, for the concise view
        ms = {s: [(r["per_query"].get(q) or {}).get(s + "_median") for r in runs] for s in ("os", "ch")}
        out["queries"][q] = {"geomean": _geo(v), "spread": _spread(v), "per_stack": v,
                             "n": sum(1 for x in v if x), "common": q in common,
                             "os_ms": _geo(ms["os"]), "ch_ms": _geo(ms["ch"]), "per_stack_os_ms": ms["os"],
                             "per_stack_ch_ms": ms["ch"],
                             "readings": [(r["per_query"].get(q) or {}).get("reading") for r in runs],
                             # D-189: each round's standard deviation of the log of the query's bootstrap ratios,
                             # so a comparison of campaigns can give a CI over any query set
                             "per_stack_log_sd": [log_sd((r.get("_boots") or {}).get(q)) for r in runs]}
    for s in ("os", "ch"):
        v = [(r["ingest"].get(s) or {}).get("rows_per_s") for r in runs]
        out["ingest"][s] = {"mean": (sum(x for x in v if x) / len([x for x in v if x])) if any(v) else None,
                            "spread": _spread(v), "per_stack": v}
    if out["ingest"]["os"]["mean"] and out["ingest"]["ch"]["mean"]:
        out["ingest"]["ratio_os_over_ch"] = out["ingest"]["os"]["mean"] / out["ingest"]["ch"]["mean"]
    return out


def sensitivity(runs: list, mg: dict) -> dict | None:
    """D-184 across rounds: the merged headline (D-114, the queries every round kept) with every query some round left
    out for failed executions added back: per round its sensitivity ratio for such a query (the failed executions
    counted at the limit or the probe median, obench.report.build), else its own ratio; a query a round compared on
    neither way is left out and named, and a query the round's own reading did not add back because another gate
    (the answer check) left it out too is not added here either (D-241). The geomean over the rounds of each round's
    geomean over that set. None when no round left a query out for failed executions."""
    from .campaign_tests import _qkey
    fl = sorted({q for r in runs for q in (r.get("excluded") or {}).get("failed") or []}, key=_qkey)
    if not fl:
        return None
    failed = lambda r, q: q in ((r.get("excluded") or {}).get("failed") or [])
    own = lambda r: r.get("sensitivity") if isinstance(r.get("sensitivity"), dict) else None

    def ratio(r, q):
        sv = ((own(r) or {}).get("per_query") or {}).get(q)
        if sv or (failed(r, q) and own(r) is not None and "per_query" in own(r)):
            # D-241: a round that left q out for failed executions and has its own reading counts q at that
            # reading's value only; its plain ratio leaves the failed executions out
            return sv
        return ((r.get("per_query") or {}).get(q) or {}).get("ratio")
    live = [r for r in runs if kept(r) or (r.get("excluded") or {}).get("failed")]
    # added back only where every round kept the query or left it out for failed executions: a query another gate
    # excluded in some round (the answer gate, G-20) stays out, as in the headline. D-241: the round's own reading
    # says which (its `other_gate`): a query the answer check left out as well is not added back, as per round
    ok = lambda r, q: q in kept(r) or (failed(r, q) and q not in ((own(r) or {}).get("other_gate") or []))
    other = [q for q in fl if not all(ok(r, q) for r in live)]
    add = [q for q in fl if q not in other and not CATS.unscored(q) and all(ratio(r, q) for r in live)]
    ids = list((mg.get("common") or {}).get("ids") or []) + add
    per = [_geo([ratio(r, q) for q in ids]) for r in live]
    vals = {}
    for r in runs:
        for q, v in ((r.get("sensitivity") or {}).get("values") or {}).items():
            vals.setdefault(q, []).extend("%s: %s" % (r.get("run_id"), x) for x in v)
    vals = {q: v for q, v in vals.items() if q in add}
    return {"geomean": _geo(per), "per_stack": per, "n": len(ids), "added": add,
            "not_compared": [q for q in fl if q not in add and q not in other], "other_gate": other,
            "headline": (mg.get("overall") or {}).get("geomean"),
            "values": vals}


def sensitivity_html(sv: dict | None, anchor: bool = True) -> str:
    if not sv:
        return ""
    vals = "; ".join("%s %s" % (q, " | ".join(v)) for q, v in sorted(sv["values"].items())) or "-"
    left = (" Not compared on both systems either way, so not added: %s." % ", ".join(sv["not_compared"])) \
        if sv["not_compared"] else ""
    if sv.get("other_gate"):
        left += " Left out by another gate in some round as well, so not added: %s." % ", ".join(sv["other_gate"])
    return ('<p class="note"%s><b>Sensitivity reading (D-184, not the headline)</b>: %s over %d queries (per round '
            '%s), against the headline %s: the queries the headline uses plus every query a round left out for failed '
            'executions (%s), each failed TC-SER-01 execution counted at the time limit, or at the over-limit '
            'probe\'s median where it measured the query (TC-SER-06, D-185). Values used: %s.%s</p>' % (
                ' id="sensitivity"' if anchor else "", _f(sv["geomean"]), sv["n"],
                ", ".join(_f(x) for x in sv["per_stack"]), _f(sv["headline"]), ", ".join(sv["added"]) or "none",
                escape(vals), escape(left)))


def serfail_rows(runs: list, probe_paths: list) -> list:
    """D-184 / D-185: per run, query, system and unit, the failed executions of a serial latency unit and the
    over-limit probe's reading of that round and system (from the run's own TC-SER-06 unit, or a post-plan's)."""
    from .campaign_tests import _qkey
    from .model import RunModel, run_context
    from ..serialfail import probe_results
    probes = {}
    for p in probe_paths:
        try:
            with run_context(p):
                pr = probe_results(RunModel(p, load_catalog=False, recorded_gates=True))
        except Exception:  # noqa: BLE001  a run folder that cannot be read has no probe
            continue
        base = os.path.basename(p.rstrip("/")).split("-tp")[0]
        for k, v in pr.items():
            probes.setdefault(base, {})[k] = v
    out = []
    for r in runs:
        rid = r.get("run_id") or ""
        pr = probes.get(rid) or probes.get(rid.split("-tp")[0]) or {}
        for q in sorted(r.get("serial_failures") or {}, key=_qkey):
            for e in r["serial_failures"][q]:
                p_ = pr.get((e["round"], e["system"]))
                pv = "probe not run" if p_ is None else "none timed out" if p_ == "none" else \
                    ((p_.get(q) or {}).get("label") or "not probed")
                out.append({"run": rid, "round": e["round"], "query": q, "system": e["system"], "test": e["test"],
                            "failed": e["failed"], "total": e["total"], "kinds": e["kinds"], "http": e["http"],
                            "reasons": e["reasons"], "probe": pv})
    return out


SERFAIL_HEAD = ["run", "round", "query", "system", "unit", "failed / total", "kind", "HTTP",
                "engine's reason as the client recorded it", "over-limit probe (TC-SER-06)"]


def serfail_table(rows: list, table_fn) -> str:
    from .build import kinds_text
    from .html import NAME as _NM
    return table_fn(SERFAIL_HEAD, [[escape(x["run"]), x["round"], x["query"], _NM["os" if x["system"] == "os" else "ch"],
                                    escape(x["test"]), "%d / %d" % (x["failed"], x["total"]),
                                    escape(kinds_text(x["kinds"])), escape(", ".join(str(h) for h in x["http"]) or "none"),
                                    "<code>%s</code>" % escape(" | ".join(x["reasons"])), escape(x["probe"])]
                                   for x in rows])


def exclusion_rows(runs: list, common: list) -> list:
    """Per query outside the common set (D-114), per run: None when the run scored it, else why not. The queries the
    answer gate and G-20 left out are the run summary's lists (`excluded`), each with the gate's reason; a query
    neither list names was not compared (no hot latency on both systems) or not checked by the gate. An unscored
    catalog query (D-180) is not an exclusion and has no row."""
    from .campaign_tests import _qkey
    cs = set(common)
    qs = set()
    for r in runs:
        ex = r.get("excluded") or {}
        qs |= set(r.get("per_query") or {}) | set(ex.get("answers") or []) | set(ex.get("empty") or []) | \
            set(ex.get("changed") or []) | set(ex.get("failed") or [])
    rows = []
    for q in sorted(qs - cs, key=_qkey):
        if CATS.unscored(q):
            continue           # D-180: not scored by design; listed as unscored with the per-query figures
        per = []
        for r in runs:
            ex = r.get("excluded") or {}
            why = (r.get("exclusion_reasons") or {}).get(q)
            if q in kept(r):
                per.append(None)
            elif q in (ex.get("answers") or []):
                per.append("answer gate: " + (why or "not passed"))
            elif q in (ex.get("empty") or []):
                per.append(why or "TC-VAL-02 G-20: answers empty on both systems")
            elif q in (ex.get("changed") or []):
                per.append(why or "query text changed since the round ran")
            elif q in (ex.get("failed") or []):
                per.append(why or "failed executions in a serial latency unit (D-184)")
            elif not ((r.get("per_query") or {}).get(q) or {}).get("ratio"):
                per.append("no hot latency on both systems")
            else:
                per.append("not checked by the answer gate")
        rows.append({"qid": q, "per_run": per})
    return rows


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


TOC = (("Summary", ("glance", "stacks")), ("Latency", ("across", "exclusions", "readings", "queries")), ("Tests", ("round-reports", "tests")),
       ("Throughput", ("knees", "mmix", "throughput")), ("Validity", ("validity", "gates")), ("Cost", ("cost",)),
       ("Records", ("attempts", "not-run", "notes", "repro", "rehearsal", "explanations")))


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


def _ci(v) -> str:
    v = v or {}
    return "%s [%s, %s]" % (_f(v.get("geomean")), _f(v.get("lo")), _f(v.get("hi"))) if v.get("lo") is not None \
        else _f(v.get("geomean"))


def add_attempts(runs: list, attempts_path: str | None) -> None:
    """D-202: each run summary gets `attempts`, its job's attempt history from the engine's campaign state
    ({conductor run: [{attempt, of, conductor_run, start, end, outcome, ended_by, auto, current}]}, written by
    campreport) when the file names its run; a run it does not name is left as before."""
    if not attempts_path:
        return
    try:
        with open(attempts_path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return
    for r in runs:
        a = (doc or {}).get(r["run_id"]) if isinstance(doc, dict) else None
        if isinstance(a, list) and a:
            r["attempts"] = a
            fe = first_event(r.get("path"))         # D-217: the scored attempt's start from its own run
            if fe:
                for x in a:
                    if isinstance(x, dict) and x.get("current"):
                        x["first_event"] = fe


def first_event(path) -> str | None:
    """D-217: the time of a run folder's first event (events.jsonl), or None."""
    p = os.path.join(str(path or ""), "events.jsonl")
    try:
        with open(p, encoding="utf-8") as f:
            for ln in f:
                if ln.strip().startswith("{"):
                    return json.loads(ln).get("ts")
    except (OSError, ValueError):
        return None
    return None


def attempt_text(r) -> str | None:
    """'attempt 2 of 2; attempt 1 (<start> to <end>): <cause>; ended by <restart>; attempt 2 started <start>', or
    None for a run of one attempt or one with no attempt history (D-202). The cause is the attempt's own records
    (D-212: the failed units, their errors and gates, then the halt) when the build had them, else the engine's
    halt reason."""
    att = [a for a in (r or {}).get("attempts") or [] if isinstance(a, dict)]
    if len(att) < 2:
        return None
    cur = next((a for a in att if a.get("current")), att[-1])
    prev = ["attempt %s (%s to %s%s): %s; ended by %s" % (
        a.get("attempt"), a.get("start") or "?", a.get("end") or "?",
        ", " + a["end_record"] if a.get("end_record") else "",              # D-246
        ((a.get("cause") or {}).get("text") if isinstance(a.get("cause"), dict) else None) or a.get("outcome") or "n/a",
        a.get("ended_by") or "n/a") for a in att if a is not cur]
    st = ("%s (its run's first event)" % cur["first_event"]) if cur.get("first_event") else \
        ("%s (the engine's record)" % cur["start"]) if cur.get("start") else "?"
    return "attempt %s of %s; %s; attempt %s started %s" % (cur.get("attempt"), len(att), "; ".join(prev),
                                                           cur.get("attempt"), st)


def _t(s):
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def earlier_attempt_cost(runs: list, cost: dict) -> None:
    """D-213: a round's cost covers its scored attempt only; for a round job with earlier attempts each cost
    entry gets `scored_attempt_only` and `earlier_attempts`: per earlier attempt the stack hours while it ran (its
    start to its end) and while it stood halted (its end to the next attempt's start, the restart included), with
    their list-price estimates at the round's own $/h (the stack's; an external domain is not ours, D-200). D-234:
    where the engine recorded the restart (attempts[].restart), the part of the halted hours from the restart's start
    to the next attempt's start apart as `restart_*` (inside the halted hours, which keep their total)."""
    for r in runs:
        att = [a for a in r.get("attempts") or [] if isinstance(a, dict)]
        c = cost.get(str((r.get("rounds") or [None])[0]))
        if len(att) < 2 or not isinstance(c, dict):
            continue
        rate = c.get("own_usd_per_h") if c.get("own_usd_per_h") is not None else c.get("usd_per_h")
        out = []
        for a, nxt in zip(att, att[1:]):
            s, e, n = _t(a.get("start")), _t(a.get("end")), _t(nxt.get("start"))
            run_h = (e - s) / 3600 if s is not None and e is not None else None
            halt_h = (n - e) / 3600 if n is not None and e is not None else None
            hh = a.get("halted_hosts") if isinstance(a.get("halted_hosts"), dict) else None
            rs = a.get("restart") if isinstance(a.get("restart"), dict) else {}
            r0 = _t(rs.get("start"))
            rst_h = (n - r0) / 3600 if r0 is not None and n is not None and e is not None and e <= r0 <= n else None
            out.append({"attempt": a.get("attempt"), "start": a.get("start"), "end": a.get("end"),
                        **({"end_record": a["end_record"]} if a.get("end_record") else {}),      # D-246
                        # D-231: the stack's host telemetry while halted (hostmon), else the hours are an assumption
                        "halted_up": ("the stack's %d hosts wrote host telemetry every 10 s throughout (hostmon, "
                                      "largest gap %d s)" % (hh["hosts"], hh["max_gap_s"])) if hh else None,
                        "next_start": nxt.get("start"), "running_h": round(run_h, 4) if run_h is not None else None,
                        "halted_h": round(halt_h, 4) if halt_h is not None else None, "usd_per_h": rate,
                        "running_usd": round(run_h * rate, 4) if run_h is not None and rate is not None else None,
                        "halted_usd": round(halt_h * rate, 4) if halt_h is not None and rate is not None else None,
                        **({"restart_start": rs.get("start"), "restart_states": list(rs.get("states") or []),
                            "restart_h": round(rst_h, 4),
                            "restart_usd": round(rst_h * rate, 4) if rate is not None else None}
                           if rst_h is not None else {})})
        c["scored_attempt_only"] = True
        c["earlier_attempts"] = out


def earlier_cost_html(cost: dict) -> str:
    """D-213: the note under the cost table for rounds with earlier attempts."""
    rows = []
    for k, c in sorted(cost.items()):
        for a in (c or {}).get("earlier_attempts") or []:
            rst = (" (of which %s h, $%s, restarting: %s from %s, the engine's record)" % (
                _f(a["restart_h"]), _f(a.get("restart_usd"), 0), escape(", ".join(a.get("restart_states") or [])),
                escape(str(a.get("restart_start")))) if isinstance(a.get("restart_h"), (int, float)) else "")
            rows.append("round %s: its cost covers the scored attempt only; attempt %s ran %s h (%s to %s%s), $%s, and "
                        "stood halted %s h until the next attempt started (%s), $%s%s, at $%s/h (list-price "
                        "estimates, not in the round cost)" % (escape(str(k)), escape(str(a["attempt"])),
                                                               _f(a["running_h"]), escape(str(a["start"])),
                                                               escape(str(a["end"])),
                                                               ", " + escape(a["end_record"]) if a.get("end_record") else "",
                                                               _f(a["running_usd"], 0),
                                                               _f(a["halted_h"]), escape(str(a["next_start"])),
                                                               _f(a["halted_usd"], 0), rst, _f(a["usd_per_h"])) + (
                "; while halted %s" % escape(a["halted_up"]) if a.get("halted_up") else
                "; that the stack was up while halted is assumed (no host telemetry in the window)"))
    return ('<p class="note">Earlier attempts (D-213): %s.</p>' % "; ".join(rows)) if rows else ""


def _overrides_text(ovs, applied=True, src=None) -> str:
    """D-446: the settings a rerun's load ran with in place of the loader setting, per system and round; D-448
    (`applied` False): the settings a rerun asked for that its load's own records do not show applied. D-458: `src`,
    the run summary's load_overrides_source: the keys whose override is the job's own (D-455), named apart."""
    if not ovs:
        return ""
    from .campaign_tests import NAME, override_text
    src = src or {}
    one = lambda k, v, so: "%s round %s: %s" % (NAME.get(k.split("|")[0], k.split("|")[0]), k.split("|")[1],  # noqa
                                                override_text(v, so))
    rr = {k: v for k, v in ovs.items() if src.get(k) != "job"}
    jb = {k: v for k, v in ovs.items() if src.get(k) == "job"}
    out = ""
    if rr:
        out += ("; applied to a rerun's load (D-437, D-446): " if applied else
                "; requested for a rerun's load, not applied, the load ran with the setting above (D-448): ") + \
            "; ".join(one(k, v, None) for k, v in sorted(rr.items()))
    if jb:
        out += ("; set for the job's loads (D-455): " if applied else
                "; set for the job's loads, not applied, the load ran with the setting above (D-448): ") + \
            "; ".join(one(k, v, "job") for k, v in sorted(jb.items()))
    return out


def _stack_rows(runs, common=None):
    """One row per run; `common`: each run's scores over the common query set (D-114), shown before its own set."""
    rows = []
    for i, r in enumerate(runs):
        ov = r["overall"] or {}
        cv = ((common or [])[i] if common and i < len(common) else {}).get("overall") if common else None
        note = (r["record"] or {}).get("attempt_note")       # D-196: an attempt after an automatic restart
        note = attempt_text(r) or note                       # D-202: the attempt history, when the engine gave it
        rows.append([escape(str(r["stack"])), escape(r["run_id"] + (" (%s)" % note if note else "")),
                     ",".join(str(x) for x in r["rounds"]),
                     _ci(cv) + (" (%s)" % cv["n"] if cv and cv.get("n") else ""),
                     "%s [%s, %s] (%s)" % (_f(ov.get("geomean")), _f(ov.get("lo")), _f(ov.get("hi")), ov.get("n", "-")),
                     _n0((r["ingest"].get("os") or {}).get("rows_per_s")),
                     _n0((r["ingest"].get("ch") or {}).get("rows_per_s")),
                     escape(_kv((r["record"] or {}).get("loader_setting") or (r["ingest"].get("os") or {}).get(
                         "loader")) + _overrides_text(r.get("load_overrides"), src=r.get("load_overrides_source"))
                            + _overrides_text(r.get("load_overrides_not_applied"), applied=False,
                                              src=r.get("load_overrides_source"))),
                     # D-260: a run whose env holds no service software (an external domain) says so, not "None"
                     escape(str(r["service_software"])) if r.get("service_software") is not None else "not recorded",
                     len(r.get("invalid_units") or []),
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


def ingest_same_rows(paths: list) -> list:
    """TC-ING-02 (D-119): one row per run and round with the three same-round ingest rates (OS-OPT NDJSON, CH NDJSON,
    CH Parquet), their cost per billion rows and the two ratios. A unit in a later path (a rerun) replaces the
    earlier one of the same round."""
    found = {}
    for path in paths:
        if not path or not os.path.isdir(path):
            continue
        rid = os.path.basename(path.rstrip("/"))
        for u in sorted(d for d in os.listdir(path) if os.path.isfile(os.path.join(path, d, "manifest.json"))):
            if not (u.startswith("r") and u.endswith("-TC-ING-02-ch")):
                continue
            res, st = _unit_result(path, u)
            if res is not None:
                found[u.split("-")[0]] = (rid, st, res)
    out = []
    for rnd, (rid, st, res) in sorted(found.items()):
        cmp_ = res.get("comparison") or {}
        by = {r["row"]: r for r in cmp_.get("rows") or []}
        out.append({"run": rid, "round": rnd[1:], "status": st, "conc": res.get("conc"),
                    "bulk_mb": res.get("bulk_mb"), "body_source": res.get("body_source"),
                    "identity": all((res.get("identity") or {}).values()) and bool(res.get("identity")),
                    "client_cpu": ((res.get("window") or {}).get("client_cpu_max_avg_pct")),
                    "rows": by, "ch_ndjson_over_ch_parquet": cmp_.get("ch_ndjson_over_ch_parquet"),
                    "os_over_ch_ndjson": cmp_.get("os_over_ch_ndjson"), "steps": res.get("steps") or []})
    return out


def ingest_same_html(rows: list) -> str:
    head = ["run", "round", "OS-OPT NDJSON rows/s", "CH NDJSON rows/s", "CH Parquet rows/s",
            "CH NDJSON / CH Parquet", "OS-OPT / CH NDJSON", "$ per 1B rows (OS-OPT, CH NDJSON, CH Parquet)",
            "CH NDJSON setting", "client CPU max avg %", "G-03"]
    body = []
    for r in rows:
        b = r["rows"]
        body.append([escape(r["run"]), r["round"], _n0((b.get("os_ndjson") or {}).get("rows_per_s")),
                     _n0((b.get("ch_ndjson") or {}).get("rows_per_s")), _n0((b.get("ch_parquet") or {}).get("rows_per_s")),
                     _f(r["ch_ndjson_over_ch_parquet"]), _f(r["os_over_ch_ndjson"]),
                     ", ".join(_f((b.get(k) or {}).get("usd_per_1b_rows")) for k in ("os_ndjson", "ch_ndjson", "ch_parquet")),
                     escape("%s in flight, %s MB bodies, %s" % (r["conc"], r["bulk_mb"], r["body_source"])),
                     _f(r["client_cpu"], 1), "pass" if r["identity"] else "fail"])
    note = ('<p class="note">P2, optional, not scored (D-119). TC-ING-01 loads each system on its own bulk path '
            '(OS-OPT NDJSON <code>_bulk</code>, CH Parquet). TC-ING-02 loads CH from the same NDJSON documents OS-OPT '
            'receives, one <code>FORMAT JSONEachRow</code> insert per <code>_bulk</code> body, at OS-OPT\'s loader '
            'setting, into a scratch database checked against the manifest and dropped. CH NDJSON / CH Parquet is '
            'the effect of the input format on CH; OS-OPT / CH NDJSON compares the engines at the same format '
            '(below 1: CH loads faster). The OS-OPT and CH Parquet rates are the same round\'s TC-ING-01.</p>')
    steps = [[escape(r["run"]), r["round"], s["conc"], _n0(s.get("rows_per_s")), _f(s.get("mb_per_s"), 1),
              _f(s.get("client_cpu_max_avg_pct"), 1), s.get("errors")] for r in rows for s in r["steps"]]
    return note + table(head, body) + (("<h3>CH NDJSON at other inserts in flight (steady window)</h3>" + table(
        ["run", "round", "inserts in flight", "rows/s", "MB/s", "client CPU max avg %", "errors"], steps))
        if steps else "")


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
                val = val_view(json.load(f)) or {}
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


def exclusions_html(runs: list, mg: dict, rows: list, with_repro: bool) -> str:
    """The common query set (D-114) and, per query that some run did not score, why each run left it out."""
    ids = mg["common"]["ids"]
    note = ('<p class="note">The merged overall, category and per-round figures use the %d queries every scored '
            'round%s kept: %s. A query the answer gate excluded in one round would otherwise enter the other rounds\' '
            'geomeans and not that one, so the rounds would be compared over different query sets. Each round\'s '
            'own-set figure is shown beside the merged ones.</p>' % (
                len(ids), " and the reproduction round" if with_repro else "", escape(", ".join(ids)) or "none"))
    if mg["common"].get("unscored"):
        note += ('<p class="note">Scored no query, so left out of the common set and the merged figures: %s (a run '
                 'that halted before or during its serial tests).</p>' % escape(", ".join(
                     str(x) for x in mg["common"]["unscored"])))
    if not rows:
        return note + '<p class="note">Every run scored the same queries.</p>'
    return note + table(["query"] + [escape(r["run_id"]) for r in runs], [
        [x["qid"]] + [("kept" if w is None else escape(w)) for w in x["per_run"]] for x in rows])


P4_RULE = ("P4 (docs/execution-plan.md): a fresh-deploy reproduction of one round from the reproducibility package; "
           "its results lie inside the CIs of the scored rounds, or the difference is reported.")


def p4_verdict(v, per: list, cis: list | None) -> str:
    """The P4 reading of one figure: inside every scored round's 95% CI, or the difference from the rounds'
    geomean and how many rounds' CIs hold it; a figure without CIs (a knee) against the rounds' range."""
    per = [x for x in per if x]
    if v is None or not per:
        return "n/a"
    gm = _geo(per)
    diff = "%+.1f%% from the rounds' geomean %s" % (100.0 * (v / gm - 1.0), _f(gm))
    cis = [c for c in (cis or []) if c and c[0] is not None and c[1] is not None]
    if cis:
        inside = sum(1 for lo, hi in cis if lo <= v <= hi)
        if inside == len(cis):
            return "inside every round's CI"
        return "difference reported: %s; inside %d of %d rounds' CIs" % (diff, inside, len(cis))
    lo, hi = min(per), max(per)
    if lo <= v <= hi:
        return "inside the rounds' range %s to %s (no CI)" % (_f(lo), _f(hi))
    return "difference reported: %s; outside the rounds' range %s to %s (no CI)" % (diff, _f(lo), _f(hi))


def repro_doc(runs: list, rpr: dict, mg: dict, post_paths: list, repro_post: str | None) -> dict:
    """P4 rows: the reproduction round's overall and category ratios over the common query set (D-114) and its
    knees, each against the scored rounds' values and CIs with its verdict."""
    ids = mg["common"]["ids"]
    rc = common_scores(rpr, ids)
    rows = []

    def add(fig, per, cis, v):
        rows.append({"figure": fig, "rounds": per, "rounds_ci": cis, "repro": (v or {}).get("geomean"),
                     "repro_ci": [(v or {}).get("lo"), (v or {}).get("hi")],
                     "verdict": p4_verdict((v or {}).get("geomean"), per, cis)})
    o = mg["overall"]
    add("overall (%d queries)" % len(ids), o["per_stack"], o["per_stack_ci"], rc["overall"])
    for k, v in mg["categories"].items():
        add("<!--x:cat:%s=%s-->" % (k, CATS.short(k)), v["per_stack"], v["per_stack_ci"], rc["categories"].get(k))
    for tid in sorted({t for r in runs + [rpr] for t in (r.get("sweeps") or {})}):
        for s in ("os", "ch"):
            per = [((r.get("sweeps") or {}).get(tid) or {}).get(s) for r in runs]
            v = ((rpr.get("sweeps") or {}).get(tid) or {}).get(s)
            if any(per) or v:
                add("%s knee req/s, %s" % (tid, {"os": "OS-OPT", "ch": "CH"}[s]), per, None,
                    {"geomean": v} if v else None)
    if repro_post:
        tr, tp = throughput_rows(post_paths), throughput_rows([repro_post])
        for s in ("OS-OPT", "CH"):
            per = [r["knee_rps"] for r in tr if r["system"] == s]
            v = next((r["knee_rps"] for r in tp if r["system"] == s), None)
            if per or v:
                add("TC-CON-04 knee req/s (post-plan rerun, D-80), %s" % s, per, None, {"geomean": v} if v else None)
    return {"rule": P4_RULE, "common_ids": ids, "rows": rows, "own": rpr.get("overall")}


def repro_html(rp: dict, head: list, rpr: dict, table_fn) -> str:
    def ci(v, c):
        return _ci({"geomean": v, "lo": (c or [None, None])[0], "hi": (c or [None, None])[1]})
    return ('<p class="note">The reproduction round ran one round again on a fresh deployment. It is not a scored '
            'round and enters none of the numbers above. Its ratios are taken over the same common query set as the '
            'merged figures (D-114); its own-set overall is %s. %s</p>' % (_ci(rp.get("own")), escape(rp["rule"]))
            + table_fn(head, _stack_rows([rpr], [common_scores(rpr, rp["common_ids"])]))
            + table_fn(["figure", "per scored round [CI]", "reproduction [CI]", "P4 verdict"], [
                [r["figure"], ", ".join(ci(v, c) for v, c in zip(r["rounds"], r["rounds_ci"] or [None] * len(
                    r["rounds"]))), ci(r["repro"], r["repro_ci"]), escape(r["verdict"])] for r in rp["rows"]]))


def build_campaign(run_paths: list, out_dir: str, rehearsal: str | None = None, name: str = "campaign",
                   post_paths: list | None = None, val_paths: list | None = None,
                   secondary_paths: list | None = None, deviation: str | None = None,
                   rerender_rounds: bool = False, repeat_cache: dict | None = None,
                   repro_path: str | None = None, repro_post_path: str | None = None,
                   attempts_path: str | None = None) -> str:
    """The merged report of each comparison: rounds of OS-OPT and ClickHouse (ClickStack) have one, in out_dir;
    rounds recorded with both ClickHouse schemas keep two, OS-OPT / exporter in out_dir and OS-OPT / ClickStack in
    <out_dir>-clickstack beside it, built the same way from the same rounds and never combined into one figure.
    Returns the primary report's path. repro_path, repro_post_path: the reproduction round's main and post-plan runs (P4), shown apart
    and not scored; its kept queries bound the common query set (D-114)."""
    from .model import ch_schema, comparisons, report_dir
    has = {s: any(os.path.isdir(p) and any(u.endswith("-" + s) for u in os.listdir(p)) for p in run_paths)
           for s in ("ch", "cs")}
    out = None
    from ..systems import os_engine
    from .osengine import runs_mode
    with os_engine(runs_mode(run_paths)):            # D-417: the rounds' engine mode names their OpenSearch system
        for s, both in comparisons(has["ch"], has["cs"]):
            with ch_schema(s, both):
                p = _build_campaign_one(run_paths, report_dir(out_dir), rehearsal, name, post_paths, val_paths,
                                        secondary_paths, deviation, rerender_rounds, repeat_cache, repro_path,
                                        repro_post_path, attempts_path)
                out = out or p
    return out


def _build_campaign_one(run_paths: list, out_dir: str, rehearsal: str | None = None, name: str = "campaign",
                        post_paths: list | None = None, val_paths: list | None = None,
                        secondary_paths: list | None = None, deviation: str | None = None,
                        rerender_rounds: bool = False, repeat_cache: dict | None = None,
                        repro_path: str | None = None, repro_post_path: str | None = None,
                        attempts_path: str | None = None) -> str:
    """One comparison's merged report (inside model.ch_schema)."""
    rounds_dir = os.path.join(out_dir, "rounds")      # reports built for run folders that have none (read-only)
    runs = [run_summary(p, rounds_dir) for p in run_paths]
    _unpool_mixed(runs, run_paths)                     # D-250: rounds that ran different forms of a query
    add_attempts(runs, attempts_path)                  # D-202: each round job's attempts, from the engine's state
    ans = answer_rows(list(run_paths) + list(val_paths or [])) if (post_paths or val_paths) else []
    reh = run_summary(rehearsal, rounds_dir) if rehearsal else None
    rpr = run_summary(repro_path, rounds_dir) if repro_path else None
    mg = merge(runs, also=[rpr] if rpr else [])
    sv = sensitivity(runs, mg)
    if sv:                      # D-184: only when a round left a query out for failed executions
        mg["sensitivity"] = sv
    from . import campaign_tests
    from .. import rederive_d77
    from .build import METHOD
    # H-30: the D-77 verdicts judged again offline from the saved steps (main runs, then post-plans, in order)
    allr = list(run_paths) + list(post_paths or []) + list(secondary_paths or []) + [
        x for x in (repro_path, repro_post_path) if x]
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
    earlier_attempt_cost(runs, ct["data"].get("cost") or {})          # D-213
    eh = earlier_cost_html(ct["data"].get("cost") or {})
    if eh:
        ct["tail"] = [(a_, t_, h_ + eh if a_ == "cost" else h_) for a_, t_, h_ in ct["tail"]]
    one_sys = one_system(ct["data"].get("per_test") or {}, runs, mg["queries"])      # D-211
    if one_sys:
        mg["one_system"] = one_sys
    # D-121: the answer evidence of every validation unit (texts, both answers, why each gate passed)
    from . import evidence
    from .. import catalog as catalog_mod
    ev_wl = workload_of_runs(run_paths)
    ev_cat = catalog_mod.load() if ev_wl == "w1" else catalog_mod.load_for(ev_wl)     # D-363: the rounds' workload
    evr = []
    for p_ in list(run_paths) + list(val_paths or []):
        evr += evidence.load_run(p_, ev_cat)
    ev_agree = evidence.agreement(evr)
    ev_notes = evidence.explanations(evr, ev_cat)   # the catalog's explanation of each outcome other than match
    ev_where = evidence.raw_plan(evr)      # D-130: the raw page that holds each set, over every round
    ct["context"]["evidence"], _lvl = evidence.query_htmls(sorted({s_["qid"] for rr in evr for s_ in rr["sets"]}),
                                                           ev_cat, evr, ev_agree, full_rounds=1)
    rd = readings_doc(run_paths, list(val_paths or []), ct["context"]["current"], repeat_cache, built_dir=rounds_dir)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "rederive-h30.json"), "w") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    with open(os.path.join(out_dir, "rederive-offline.json"), "w") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    head = ["stack", "run", "round", "overall OS-OPT/CH, common set [CI] (queries)",
            "overall, own set [CI] (queries)", "OS-OPT ingest rows/s", "CH ingest rows/s",
            "loader setting", "OS service software", "invalid units (round report)", "code tree"]
    secs = [("glance", "At a glance", "<!--glance-->")]
    secs.append(("stacks", "Scored rounds, one stack each", '<p class="note">Ratio above 1: CH lower latency. '
                 'Each row is one T0 round on its own fresh stack; "code tree" is the client code each round ran '
                 '(rounds that started after a change run the later tree, D-85). The common set is the queries every '
                 'round kept (D-114); the own set is the queries that round\'s answer gate kept.</p>'
                 + table(head, _stack_rows(runs, mg["per_run"]))))
    from . import p95two
    P95 = p95two.block({"runs": runs, "merged": mg, "tests": ct["data"]})      # D-442: the P95 figures shown
    pv, pms, px = concise._pv, concise._ms, concise._x

    def p95cat(k):
        g = P95["cats"].get(k)
        return pv("t|cat|%s|r95" % k, g, px(g)) if g else "n/a"

    def p95ov():
        o9 = P95["overall"]
        return ("%s [%s, %s]" % (pv("t|ov|r95", o9["geo"], px(o9["geo"])), pv("t|ov|r95|lo", o9["lo"], px(o9["lo"])),
                                 pv("t|ov|r95|hi", o9["hi"], px(o9["hi"])))) if o9["geo"] else "n/a"

    def crows(ks):
        return [["<!--x:cat:%s=%s-->" % (k, CATS.label(k)), p95cat(k), _f(v["geomean"]), _f(v["spread"]),
                 ", ".join(_f(x) for x in v["per_stack"]), ", ".join(_f(x) for x in v["per_stack_own"])]
                for k, v in mg["categories"].items() if k in ks]
    o = mg["overall"]
    lrows = crows(CATS.levels()) + [["all (%d queries)" % o["n"], p95ov(), _f(o["geomean"]), _f(o["spread"]),
                                     ", ".join(_f(x) for x in o["per_stack"]),
                                     ", ".join("%s (%s)" % (_f(x), n if n is not None else "-")
                                               for x, n in zip(o["per_stack_own"], o["n_own"]))]]
    urows = crows(CATS.use_cases())
    chead = ["OS-OPT/CH P95 ratio, geomean (shown)", "OS-OPT/CH median geomean (the score)", "between-round spread",
             "per round", "per round, own set (not merged)"]
    cview = [dict(p, run_id=r["run_id"]) for p, r in zip(mg["per_run"], runs)]
    from . import envinfo
    from ..catalog import REPO_ROOT as _ROOT
    sys_html, sys_doc = envinfo.campaign_section(run_paths, _ROOT)
    secs.append(("systems", "Systems, hardware and data", sys_html))
    from . import schemas as _schemas
    sch_html, sys_doc["schemas"] = _schemas.campaign_section(run_paths, _ROOT)    # D-125
    secs.append(("schemas", "Schemas", sch_html))
    from . import setup as _setup
    setup_html, setup_doc = _setup.campaign_section(run_paths, _ROOT)                # D-267
    secs.append(("setup", "Setup for comparison", setup_html))
    mfl = campaign_tests.mf_lead(mergefail.marked_rounds(ct["data"].get("merge_failures")))     # D-179, "" without failed merges
    secs.append(("across", "Latency across rounds", mfl + sensitivity_html(mg.get("sensitivity")) + '<p class="note">OS-OPT/CH hot latency ratio per category: the '
                 'geometric mean of the per-round (one stack each) category ratios; above 1: CH lower latency. Spread = '
                 'largest / smallest per-round ratio (1.00 = identical rounds). Every figure here is over the '
                 'same %d queries, the ones every round kept (D-114, listed in the next section with the exclusions); '
                 'each round\'s own-set figure, over the queries its answer gate kept, is shown beside it and does not '
                 'enter the merged figures. %s The first column is the geometric mean of the per-query P95 ratios '
                 '(D-442); every other column is on medians. %s</p>' % (mg["common"]["n"], CATS.NOTE, concise.P95_NOTE)
                 + QLAYOUT_NOTE
                 + viz.categories(cview, mg) + "<h3>By level</h3>" + table(["level"] + chead, lrows)
                 + "<h3>By use case</h3>" + table(["use case"] + chead, urows)
                 + "<h3>Ingest</h3>" + ('<p class="note">CH: %s.</p>' % escape(chlayout.load_label()) if any(
                     r.get("ch_layout_previous") for r in runs) else "") + table(["system", "mean rows/s", "spread", "per round"], [
                     [s, _f(v["mean"], 0), _f(v["spread"]), ", ".join(_f(x, 0) for x in v["per_stack"])]
                     for s, v in mg["ingest"].items() if isinstance(v, dict)])))
    exr = exclusion_rows(runs + ([rpr] if rpr else []), mg["common"]["ids"])
    sfr = serfail_rows(runs, list(run_paths) + list(post_paths or [])) if any(
        r.get("serial_failures") for r in runs) else []
    secs.append(("exclusions", "Query set across rounds: common queries and exclusions", exclusions_html(
        runs + ([rpr] if rpr else []), mg, exr, bool(rpr)) + (
        '<h3 id="serial-failures">Queries left out for failed executions (D-184) and the over-limit probe (D-185)</h3>'
        '<p class="note">An execution that failed on the engine\'s side in a serial latency unit (no answer within '
        'the time limit, a refusal, an engine error) is a result: the query is left out of every score of that round '
        '(so of the common set) and listed here with what the client recorded; the over-limit probe (TC-SER-06, '
        'unscored) times each query that timed out again with a 300 s limit.</p>' + serfail_table(sfr, table)
        + sensitivity_html(mg.get("sensitivity"), anchor=False) if sfr else "")))
    rp = repro_doc(runs, rpr, mg, post_paths or [], repro_post_path) if rpr else None
    prev = any(r.get("ch_layout_previous") for r in runs)
    er = extra_round(runs)
    from . import readings_html
    def p95q(q, s):
        x = P95["q"].get(q) or {}
        if x.get(s) is None:
            return "n/a"
        k = "t|q|%s|p95|%s" % (q, s)
        n = x.get("n_" + s)
        return ("n", pv(k, x[s], pms(x[s])) + ((" " + pv(k + "|n", n, "n=%d" % n)) if n and n < 20 else ""))

    def r95q(q):
        x = P95["q"].get(q) or {}
        if x.get("ratio") is None:
            return "n/a"
        k = "t|q|%s|r95" % q
        c = _ratio_cell((mg["queries"].get(q) or {}).get("geomean"))
        return (c[0] if isinstance(c, tuple) else "n", "%s [%s, %s]" % (
            pv(k, x["ratio"], px(x["ratio"])), pv(k + "|lo", x["lo"], px(x["lo"])), pv(k + "|hi", x["hi"], px(x["hi"]))))
    qrows = [['<span id="qrow-%s">%s</span>' % (q, q) + ((' <span class="note">(CH: %s)</span>' % escape(
        chlayout.label(q))) if prev and chlayout.label(q) else "") + readings_html.empty_mark({"readings": rd}, q),
              p95q(q, "os"), p95q(q, "ch"), r95q(q), _f(v["geomean"]), _f(v["spread"]), v["n"],
              ", ".join(_f(x) for x in v["per_stack"])] for q, v in mg["queries"].items()]
    secs.append(("queries", "Latency per query", mfl + ('<p class="note">Levels: %s. Per query, each system\'s P95 '
                 'of its timed executions (n=&hellip; where a round had fewer than 20; the geometric mean over the '
                 'rounds) and the OS-OPT/CH P95 ratio with its 95%% interval (D-442); the median ratio per query, the '
                 'chart, the spread and the per-round ratios are the scored medians. Above 1: CH lower latency (the '
                 'coloured edge of a ratio cell marks the system with the lower latency, decided on medians). ' +
                 concise.P95_NOTE + ' Each query id opens its texts on both systems, its latency per round and its answer '
                 'check. Click a column heading to sort.</p>') % ", ".join(
                     "<!--x:cat:%s=%s-->" % (k, CATS.short(k)) for k in mg["categories"] if k.startswith("lvl"))
                 + viz.ratios(mg["queries"], campaign_tests._qkey)
                 + '<div class="sortable">' + table(["query", "OS-OPT P95 ms", "CH P95 ms", "OS-OPT/CH P95 ratio [95% CI]",
                                                     "median ratio (the score)", "between-round spread", "rounds",
                                                     "per round (median)"], qrows) + "</div>" + extra_round_html(er)))
    secs += ct["head"]
    ing2 = ingest_same_rows(list(run_paths) + list(post_paths or []))
    if ing2:
        secs.append(("ingest-same", "Same-format bulk ingest (TC-ING-02, not scored)", ingest_same_html(ing2)))
    if tput:
        secs.append(("throughput", "Throughput: TC-CON-04 knee, hold and peak (D-80 reruns)",
                     mfl + ('<p class="note">Rerun on each round\'s loaded data with the knee target below; the round\'s '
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
    if ans or evr:
        secs.append(("validity", "Validity: answer checks (TC-VAL-01, TC-VAL-02)", (
            "<h3>Answer validation per query (D-121)</h3>" + evidence.table_html(
                evidence.per_query(evr), ev_agree, escape, ev_notes) + '<p class="note">Every literal set with its texts, '
            'gate values and the first rows of both answers, as data: <a href="evidence.json">evidence.json</a>.</p>'
            if evr else "") + (
            '<p class="note">TC-VAL-01 compares 3 literal sets per query; TC-VAL-02 compares all 12 sets that the serial '
            'passes and the mixes rotate through, on the same loaded data after the throughput tests. A TC-VAL-01 '
            'attempt marked re-derived was compared again offline from its archived answers (the QB14 rule now '
            'compares (pod, pod_total) and checks that each sample row lies in the window); the original attempt is '
            'kept, labelled superseded.</p>') + answers_html(ans)))
        if evr:
            os.makedirs(out_dir, exist_ok=True)
            evidence.write_json(out_dir, evr)
    # D-130: the raw-response pages of every round (stale ones removed), and the links of the round reports copied
    # beside this report (round-<run>.html) pointed at the page that holds each set here
    evidence.write_raw(out_dir, evr)
    evidence.relink_raw_files(out_dir, ev_where)
    secs += ct["tail"]
    notes = NOTES + (((chlayout.DECISION, chlayout.NOTE),) if prev else ())
    secs.append(("notes", "Method notes", "".join('<p class="note" id="note-%s"><b>%s</b> %s</p>' % (k, k, escape(v))
                                                  for k, v in notes)))
    if rp:
        secs.append(("repro", "Reproduction round (P4, not scored)", repro_html(rp, head, rpr, table)))
    if reh:
        secs.append(("rehearsal", "Rehearsal (not scored)", '<p class="note">Full-size rehearsal round on the first '
                     'stack, before the loader setting was frozen. Shown for reference only; not part of any number '
                     'above.</p>' + table(head, _stack_rows([reh]))))
    def lean(r):
        return {k: v for k, v in r.items() if k not in ("per_query", "_boots")}
    doc = {"runs": [lean(r) for r in runs], "merged": mg, "exclusions": exr,
           "repro": dict(lean(rpr), p4=rp) if rpr else None,
           "throughput": tput, "answers": ans, "notes": dict(notes), "tests": ct["data"],
           "ch_layout": {"previous": prev, "labels": {q: chlayout.label(q) for q in mg["queries"] if chlayout.label(q)}
                         if prev else {}},
           "rehearsal": lean(reh) if reh else None, "readings": rd, "extra_round": er,
           "systems": sys_doc,
           "setup": setup_doc,
           # per query, the catalog's explanation of each validation outcome other than match that occurred
           "validation_notes": {q: [{"outcome": o, "text": t} for o, t in rows] for q, rows in ev_notes.items()}}
    if sfr:                     # D-184 / D-185: only when a round left a query out for failed executions
        doc["serial_failures"] = sfr
    from . import summary as summary_mod          # D-366: what the one-page summary needs beyond the report
    doc["summary"] = summary_mod.block(runs, evr)
    # D-233: every failed warm-up execution of the rounds' TC-SER-01 units (recorded, not scored); [] when none failed
    doc["warmup_failures"] = [dict(e, run=r.get("run_id"), query=q) for r in runs
                              for q in sorted(r.get("warmup_failures") or {}, key=_qkey)
                              for e in r["warmup_failures"][q]]
    doc["ch_system"] = ch_system()
    doc["ch_text_forms"] = ch_text_forms(run_paths)      # D-293, D-346: which ClickHouse texts the runs sent
    doc["ch_text_decisions"] = list(CH_TEXT_DECISIONS)
    from . import reused as reused_mod
    rsc = reused_mod.scope(runs)                         # D-294: rounds that read data an earlier run loaded
    if rsc:
        doc["reused_data"] = rsc
    wl = workload_of_runs(run_paths)
    doc["catalog"] = catalog_doc(sorted(set(mg["queries"]) | set(mg.get("one_system") or {}) |
                                        {e["qid"] for e in exr}, key=_qkey), wl)      # D-189, D-211, D-228
    if wl != "w1":
        doc["workload"] = {"id": wl, "note": W2_NOTE}            # D-309: both views say which workload this is
    txt = json.dumps(doc, indent=1, default=str)
    # every test, query, gate, decision and mix id opens its explanation; numbers from the JSON written below
    from . import explain
    from ..catalog import REPO_ROOT
    ct["context"]["ran_texts"] = explain.ran_texts(evr)          # D-250: the texts the runs sent
    ct["context"]["ran_ch_texts"] = explain.ran_ch_texts(evr)    # D-293, D-346: the ClickHouse texts they changed
    ct["context"]["sent_texts"] = explain.sent_texts(evr)        # D-363: the texts a W2 report lists per query
    ex = explain.Explainer(REPO_ROOT, json.loads(txt), ct["context"])
    group_of_sec = {"validity": "validity", "gates": "validity", "cost": "cost", "mmix": "throughput",
                    "throughput": "throughput", "across": "serial", "queries": "serial", "readings": "serial",
                    "knees": "throughput"}
    glance = reused_mod.html(doc.get("reused_data")) + ex.glance(deviation)       # D-294: the rerun's scope first
    if P95["overall"]["geo"]:          # D-442: the P95 reading of the headline, which stays on medians
        w95 = concise.p95_against(mg["overall"].get("geomean"), P95["overall"]["geo"])
        glance += ('<p class="note" id="p95-glance">P95: OS-OPT/CH P95 ratio, geometric mean over the %d queries of the '
                   'headline, %s; per round %s.%s %s</p>' % (P95["overall"]["n"], p95ov(), ", ".join(
                       pv("t|ov|r95|%d" % i, x, px(x)) for i, x in enumerate(P95["overall"]["per_stack"]) if x),
                       # D-459: said plainly when P95 favours the system the medians do not
                       (" The two point different ways: on medians, which decide, %s has the lower hot latency; at "
                        "P95 %s is lower." % (concise._pd("t|ov|side50", "ch" if w95 == "os" else "os",
                                                          concise.NAME["ch" if w95 == "os" else "os"]),
                                              concise._pd("t|ov|side95", w95, concise.NAME[w95]))) if w95 else "",
                       concise.P95_NOTE))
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
            'each; OS-OPT (Amazon OpenSearch Service, Optimized engine) vs CH (open-source ClickHouse, %s)</div>%s'
            '</header>%s<div class="layout"><nav class="toc" aria-label="Contents">%s</nav><main>%s</main></div>%s%s</body>'
            '</html>' % (escape(name), CSS + charts.CSS + explain.CSS + panel.CSS + evidence.CSS,
                          panel.top_bar(name, views=("full", {"concise": concise.FILE, "full": concise.FULL})), title_html,
                         len(runs), escape(SYS_LONG[ch_system()].split(", ", 1)[1]),
                         ('<p class="note" id="workload"><b>%s</b></p>' % escape(doc["workload"]["note"])
                          if doc.get("workload") else ""), comparison_banner(out_dir),
                         panel.toc(toc_groups(secs, ct)), body, panel.PANEL, panel.script()))
    from . import extos, ossystem
    ext_label = extos.label_of_runs(run_paths)          # D-171: None unless a round ran on an external domain or
    ext = extos.external_of_runs(run_paths)             # its spec pins a label (then only the name changes)
    oss = ossystem.of_runs(runs)                        # D-453: the job's os_system names the system instead
    if ossystem.label(oss):
        ext_label = ossystem.label(oss)
    if ext_label:
        html = extos.relabel(html, ext_label, ext)
        if ext:
            html = html.replace("</header>", "</header>" + extos.note_html(extos.env_of(run_paths[0])), 1)
    from ..systems import is_general, os_mode
    from . import osengine
    html = osengine.relabel(html, os_mode())          # D-417: a general-engine job's names; unchanged for OPTIMIZED
    os.makedirs(out_dir, exist_ok=True)
    p = os.path.join(out_dir, "index.html")
    with open(p, "w") as f:
        f.write(html)
    if ext_label:          # D-177: the JSON names the external target as the pages do; else written as before
        txt = json.dumps(extos.relabel_obj(json.loads(txt), ext_label, ext), indent=1, default=str)
    if is_general():       # D-417: and the general engine's names; an OPTIMIZED job's JSON is written as before
        txt = json.dumps(osengine.relabel_obj(json.loads(txt), os_mode()), indent=1, default=str)
    if oss:                # D-453: the record of each round's os_system, kept as written (no relabelling)
        _d = json.loads(txt)
        _d.setdefault("systems", {})["os_system"] = oss
        txt = json.dumps(_d, indent=1, default=str)
    known = account_fills(run_paths)            # D-203: values recorded as <account>, filled from the stack's env
    txt = fill_accounts(txt, known)
    with open(os.path.join(out_dir, "campaign-report.json"), "w") as f:
        f.write(txt)
    # D-122: the concise view beside it (test summary, latency per query, table definitions, query set)
    cp = concise.write(json.loads(txt), out_dir, name, REPO_ROOT, wa=ex.wa, full_html=html)
    if ext_label:
        extos.relabel_file(cp, ext_label, ext)
    osengine.relabel_file(cp, os_mode())
    fill_files(out_dir, known)
    from . import twosyscheck           # D-442: the build refuses a P95 figure the independent check does not reproduce
    chk = twosyscheck.check_dir(out_dir)
    if chk["differences"]:
        raise RuntimeError("P95 check of %s: %d differences, first %s" % (out_dir, chk["differences"], chk["diffs"][:3]))
    return p


def account_fills(run_paths) -> dict:
    """D-203: the fill map (obench.redact.fills) for values the rounds' captures recorded as `<account>` (before
    D-191), from the unmasked env.json the build can read: the stack's own (runs/<stack run>/env.json, beside
    conductor/, which campreport copies from the data bucket) and the run folder's own. Empty when there is none."""
    from ..redact import fills
    envs = []
    for p in run_paths:
        p = os.path.normpath(p)
        for e in (os.path.join(os.path.dirname(os.path.dirname(p)), "env.json"), os.path.join(p, "env.json")):
            if os.path.isfile(e):
                try:
                    with open(e, encoding="utf-8") as f:
                        envs.append(json.load(f))
                except (OSError, ValueError):
                    pass
    return fills(*envs) if envs else {}


def fill_accounts(txt: str, known: dict, html: bool = False) -> str:
    """`txt` with each masked value the fill map names replaced by its recorded value (in an HTML page, the
    escaped forms)."""
    from ..redact import PLACEHOLDER, scrub_str
    if not known:
        return txt
    if not html:
        return scrub_str(txt, known)
    ph = escape(PLACEHOLDER)
    if ph not in txt:
        return txt
    for a in sorted(known, key=len, reverse=True):
        txt = txt.replace(escape(a), escape(known[a]))
    return txt


def fill_files(out_dir: str, known: dict) -> None:
    """The pages written beside campaign-report.json (index.html, the concise view, the round reports) filled as
    fill_accounts does; the JSON files there (evidence) as JSON text."""
    if not known:
        return
    for n in sorted(os.listdir(out_dir)):
        f = os.path.join(out_dir, n)
        if not os.path.isfile(f) or not (n.endswith(".html") or (n.endswith(".json") and n != "campaign-report.json")):
            continue
        with open(f, encoding="utf-8", errors="replace") as fh:
            t = fh.read()
        new = fill_accounts(t, known, html=n.endswith(".html"))
        if new != t:
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(new)


def comparison_banner(out_dir: str) -> str:
    """Which comparison this merged report is, and where the other one is (its directory beside this one); nothing
    when the rounds have one comparison."""
    from ..systems import NAME as SYS_NAME
    from .model import single
    if single():
        return ""
    cur = ch_system()
    other = "cs" if cur == "ch" else "ch"
    base = os.path.basename(out_dir.rstrip("/"))
    odir = base + "-clickstack" if cur == "ch" else base[:-len("-clickstack")]
    return ('<div class="banner">Two comparisons, each scored on its own and never combined: this report is OS-OPT / '
            '%s; CH on this page means that schema. The OS-OPT / %s comparison of the same rounds is the merged '
            'report %s.</div>' % (escape(SYS_NAME[cur]), escape(SYS_NAME[other]), escape(odir)))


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

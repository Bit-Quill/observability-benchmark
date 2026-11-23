# SPDX-License-Identifier: Apache-2.0
"""Readings a campaign report derives from the archived records beside the published numbers (D-93):

- `headline`: the hot latency ratio OS-OPT/CH as published (the headline: every timed execution of TC-SER-01 over the
  round's scored queries, D-256) and, over the same queries, as a second reading over executions that no earlier
  execution of the same text on the same load preceded: the first execution of each text in TC-VAL-01 then TC-VAL-02,
  both systems (records before TC-SER-04 existed), or OS-OPT TC-SER-01 against CH TC-SER-04 (the ClickHouse query
  condition cache off) when the round ran TC-SER-04. With the CH query log archived, also a model: each CH per-query
  ratio scaled by the median server-time ratio of CH's repeats of a text to its first execution (ClickHouse only has a
  server-side record; a model, not a measurement).
- `empty_answers`: per query the share of timed TC-SER-01 executions that returned no row, and the category and
  overall ratios without the queries over EMPTY_LIMIT.
- `knees`: per mix, system and round the knee at 1, 2, 5 and 10 s and at the mix's planned target, from the step
  records of every sweep of that mix (stats.knee_at, with the D-93 tool-limit rule).
- `timeouts`: OS-OPT and CH client timeouts per open-loop step and when the next step started.
- `qlogs_scope`: the time range the timed qlogs queries (OTel v1.2 layout) read and its row count.
- `comparable`: whether the two systems' scored ingest and storage targets are the same.
- `future`: TC-SER-05 (the qlogs queries on the OS-OPT template layout), the drain wait before each open-loop step, gate G-20.
Read-only on the run folders."""
from __future__ import annotations

import json
import math
import os
import statistics

from .. import answers, stats
from . import categories as CATS
from .model import answers_file, ch_unit, val_view

SYS = ("os", "ch")
EMPTY_LIMIT = 0.25            # a query whose answers are empty in more than this share of its executions is marked
OPEN_LOOP_TYPES = ("sweep", "sweep_ingest", "hold", "peak", "saturation_probe", "dashboard")


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _geo(v):
    v = [x for x in v if isinstance(x, (int, float)) and x > 0 and math.isfinite(x)]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _med(v):
    v = [x for x in v if isinstance(x, (int, float))]
    return statistics.median(v) if v else None


def unit_dir(run: str, unit: str) -> str | None:
    man = _rj(os.path.join(run, unit, "manifest.json"))
    if not isinstance(man, dict):
        return None
    atts = man.get("attempts") or []
    cur = man.get("current") or (atts[-1].get("attempt") if atts else None)
    ad = os.path.join(run, unit, "a%s" % cur)
    return ad if os.path.isdir(ad) else None


def _round_of(run: str) -> int | None:
    for u in sorted(os.listdir(run)) if os.path.isdir(run) else []:
        if u.startswith("r") and "-TC-" in u and u[1:u.index("-")].isdigit():
            return int(u[1:u.index("-")])
    return None


def _scores(ratios: dict, ids) -> dict:
    ids = [q for q in ids if ratios.get(q) and not CATS.unscored(q)]     # D-180: unscored queries in no score
    return {"overall": _geo([ratios[q] for q in ids]), "n": len(ids),
            "categories": CATS.scores(lambda s: {"geomean": _geo([ratios[q] for q in s]), "n": len(s)}, ids)}


def _merge_categories(lst) -> dict:
    """Geomean over rounds of each category's per-round geomean."""
    ks = CATS.ordered({k for x in lst for k in (x.get("categories") or {})})
    return {k: _geo([(x.get("categories") or {}).get(k, {}).get("geomean") for x in lst]) for k in ks}


def scored_ids(run: str, rnd: int) -> list:
    """Queries scored in the round, as the round report scores them: passed the answer gate (TC-VAL-01 summary) and
    did not fail G-20 in the round's TC-VAL-02 (D-98)."""
    ad = unit_dir(run, "r%d-TC-VAL-01-both" % rnd)
    v = val_view(_rj(os.path.join(ad, "validation.json"), {}) if ad else {})
    ad2 = unit_dir(run, "r%d-TC-VAL-02-both" % rnd)
    empty = answers.g20_failed(val_view(_rj(os.path.join(ad2, "validation.json"), {}) if ad2 else {}))
    return sorted(q for q, p in ((v or {}).get("summary") or {}).items() if p.get("scored") and q not in empty)


def _round_report(run: str, built_dir: str | None = None) -> dict:
    from .campaign import built_report_dir
    return _rj(os.path.join(built_report_dir(run, built_dir), "report.json"), {}) or {}


def published_ratios(run: str, built_dir: str | None = None) -> dict:
    """{qid: published ratio} from the round's report.json: the run folder's own report/, else the one the campaign
    report built for it in <built_dir>/<run id>/ (campaign.built_report_dir; the run folder itself is read-only)."""
    rep = _round_report(run, built_dir)
    return {q: v.get("ratio") for q, v in (rep.get("per_query") or {}).items() if v.get("ratio")}


def headline_ids(run: str, rnd: int, pub: dict, built_dir: str | None = None, mixed=()) -> list:
    """D-256: the queries the round's headline scores, the set every reading beside it is taken over: those the
    answer gate kept (scored_ids) with a published ratio, less those the round report left out for failed executions
    in a serial latency unit (D-184) or for a changed catalog text (D-147), and less `mixed` (the queries whose rounds
    ran different forms of a D-250 text, which the campaign report leaves out of every round's scores). A query with a
    failed execution has a ratio from its successful samples only; it belongs to the sensitivity reading, not to the
    published one."""
    ex = _round_report(run, built_dir).get("excluded") or {}
    out = set(ex.get("failed") or []) | set(ex.get("changed") or []) | set(mixed)
    return [q for q in ([q for q in scored_ids(run, rnd) if q in pub] or sorted(pub)) if q not in out]


def mixed_forms(main_runs: list) -> set:
    """The queries whose rounds ran different forms of a revised text (D-250, textcheck.mixed), as
    campaign._unpool_mixed leaves them out."""
    from . import textcheck
    return set(textcheck.mixed([textcheck.run_forms(p) for p in main_runs]))


# ------------------------------------------------------------------------------------------- item 1: headline
def first_on_load(run: str, rnd: int, extra: list = ()) -> dict:
    """{system: {qid: [latency ms of the first execution of each text]}} over TC-VAL-01 then TC-VAL-02 (each from the
    round's run, else from an extra run of the same stack, e.g. a validation rerun <run>-val12)."""
    out = {s: {} for s in SYS}
    seen = {s: set() for s in SYS}
    rid = os.path.basename(run.rstrip("/"))
    sibs = [x for x in extra if os.path.basename(x.rstrip("/")).startswith(rid + "-")]
    for tid in ("TC-VAL-01", "TC-VAL-02"):
        ad = next((a for a in (unit_dir(r, "r%d-%s-both" % (rnd, tid)) for r in [run] + sibs) if a), None)
        v = val_view(_rj(os.path.join(ad, "validation.json"), {}) if ad else {})
        for e in (v or {}).get("entries") or []:
            k = (e.get("qid"), e.get("literal_key"))
            for s in SYS:
                x = e.get(s) or {}
                if x.get("status") != "ok" or k in seen[s]:
                    continue
                seen[s].add(k)
                out[s].setdefault(e["qid"], []).append(float(x["latency_ms"]))
    return out


def _hot_medians(run: str, rnd: int, tid: str, system: str) -> dict:
    ad = unit_dir(run, ch_unit("r%d-%s-%s" % (rnd, tid, system)))
    res = _rj(os.path.join(ad, "result.json"), {}) if ad else {}
    return {q: _med(v.get("hot") or []) for q, v in ((res or {}).get("queries") or {}).items() if v.get("hot")}


def ch_repeat_model(run: str, rnd: int) -> dict | None:
    """{qid: median over the TC-SER-01 texts of (median server duration of the text's repeats / its first)}, from the
    archived CH query log of TC-VAL-01, TC-VAL-02, TC-CAL-01, TC-SER-02 and TC-SER-01 (initial queries only, ordered
    by server start time); None when the round has no CH query log."""
    try:
        import pyarrow.parquet as pq
    except ImportError:                                    # pragma: no cover
        return None
    rows = {}
    found = False
    for u in ("TC-VAL-01-both", "TC-VAL-02-both", "TC-SER-02-ch", "TC-SER-01-ch", "TC-CAL-01-ch"):
        ad = unit_dir(run, ch_unit("r%d-%s" % (rnd, u)))
        tel = os.path.join(ad, "telemetry") if ad else ""
        for f in sorted(os.listdir(tel)) if tel and os.path.isdir(tel) else []:
            if not (f.startswith("ch_query_log") and f.endswith(".parquet")):
                continue
            found = True
            t = pq.read_table(os.path.join(tel, f), columns=["type", "query_id", "is_initial_query", "query",
                                                             "query_start_time_microseconds", "query_duration_ms"])
            for r in t.to_pylist():
                if r["type"] not in (b"QueryFinish", "QueryFinish") or not r["is_initial_query"]:
                    continue
                ts = r["query_start_time_microseconds"]
                ts = ts.timestamp() if hasattr(ts, "timestamp") else float(ts)
                rows[(r["query_id"], ts)] = (r["query_id"], r["query"], ts, r["query_duration_ms"])
    if not found:
        return None
    prefix = "r%d-TC-SER-01-ch:" % rnd
    texts = {}
    for qid_s, q, _, _ in rows.values():
        if str(qid_s).startswith(prefix):
            texts.setdefault(q, str(qid_s).split(":")[1])
    by = {}
    for qid_s, q, ts, dur in rows.values():
        if q in texts:
            by.setdefault(q, []).append((ts, dur))
    per = {}
    for q, lst in by.items():
        lst.sort()
        f = lst[0][1]
        reps = [d / f for _, d in lst[1:] if f]
        if reps:
            per.setdefault(texts[q], []).append(statistics.median(reps))
    return {q: statistics.median(v) for q, v in per.items()}


def headline(main_runs: list, extra_runs: list = (), built_dir: str | None = None) -> dict:
    """Per round {published, second, model} and the merged readings (geomean over rounds). built_dir: see
    published_ratios."""
    out = {"rounds": {}, "merged": {}}
    mix = mixed_forms(main_runs)
    for run in main_runs:
        rnd = _round_of(run)
        if rnd is None:
            continue
        rid = os.path.basename(run.rstrip("/"))
        pub = published_ratios(run, built_dir)
        ids = headline_ids(run, rnd, pub, built_dir, mix)
        rec = {"round": rnd, "published": _scores(pub, ids)}
        ser4 = _hot_medians(run, rnd, "TC-SER-04", "ch")
        if ser4:
            os1 = _hot_medians(run, rnd, "TC-SER-01", "os")
            sec = {q: os1[q] / ser4[q] for q in ids if os1.get(q) and ser4.get(q)}
            rec["second"] = dict(_scores(sec, ids), source="TC-SER-04", per_query=sec,
                                 label="OS-OPT TC-SER-01 / CH TC-SER-04 (ClickHouse query condition cache off)")
        else:
            fl = first_on_load(run, rnd, list(extra_runs))
            sec = {q: _med(fl["os"][q]) / _med(fl["ch"][q]) for q in ids
                   if fl["os"].get(q) and fl["ch"].get(q) and _med(fl["ch"][q])}
            if sec:
                rec["second"] = dict(_scores(sec, ids), source="TC-VAL", per_query=sec,
                                     executions={s: sum(len(v) for q, v in fl[s].items() if q in ids) for s in SYS},
                                     label="first execution of each text on the load, both systems (TC-VAL-01, "
                                           "TC-VAL-02)")
        mod = ch_repeat_model(run, rnd)
        if mod:
            sc = {q: pub[q] * mod.get(q, 1.0) for q in ids}
            rec["model"] = dict(_scores(sc, ids), label="CH-only server-time model: each CH per-query result scaled "
                                                        "by its own repeat/first server-time ratio (a model)")
        out["rounds"][rid] = rec
    for key in ("published", "second", "model"):
        vals = [r.get(key) for r in out["rounds"].values()]
        if not vals or not all(vals):
            continue
        out["merged"][key] = {"overall": _geo([v["overall"] for v in vals]),
                              "per_round": [v["overall"] for v in vals],
                              "n": [v["n"] for v in vals],               # D-256: the queries of each round
                              "categories": _merge_categories(vals),
                              "label": vals[0].get("label") or "published: every timed execution (TC-SER-01)",
                              "source": vals[0].get("source")}
    return out


# --------------------------------------------------------------------------------------- item 4: empty answers
def empty_answers(main_runs: list, built_dir: str | None = None) -> dict:
    """{rounds: {run: {system: {qid: {timed, empty, share}}}}, flagged: {qid: max share}, without: scores}."""
    try:
        import pyarrow.parquet as pq
    except ImportError:                                    # pragma: no cover
        return {}
    out = {"rounds": {}, "flagged": {}, "limit": EMPTY_LIMIT}
    pubs = {}
    for run in main_runs:
        rnd = _round_of(run)
        if rnd is None:
            continue
        rid = os.path.basename(run.rstrip("/"))
        pubs[rid] = (run, rnd)
        for s in SYS:
            ad = unit_dir(run, "r%d-TC-SER-01-%s" % (rnd, s))
            p = os.path.join(ad, "requests.parquet") if ad else ""
            if not p or not os.path.exists(p):
                continue
            t = pq.read_table(p, columns=["qid", "purpose", "status", "n_rows"]).to_pylist()
            per = {}
            for r in t:
                if r["purpose"] != "hot" or r["status"] != "ok":
                    continue
                d = per.setdefault(r["qid"], {"timed": 0, "empty": 0})
                d["timed"] += 1
                d["empty"] += 1 if (r["n_rows"] or 0) == 0 else 0
            for q, d in per.items():
                d["share"] = d["empty"] / d["timed"] if d["timed"] else 0.0
                if d["share"] > EMPTY_LIMIT:
                    out["flagged"][q] = max(out["flagged"].get(q, 0.0), d["share"])
            out["rounds"].setdefault(rid, {})[s] = per
    if not out["rounds"]:
        return {}
    fl = set(out["flagged"])
    with_, without = [], []
    mix = mixed_forms(main_runs)
    for rid, (run, rnd) in pubs.items():
        pub = published_ratios(run, built_dir)
        ids = headline_ids(run, rnd, pub, built_dir, mix)
        with_.append(_scores(pub, ids))
        without.append(_scores(pub, [q for q in ids if q not in fl]))
    def merged(lst):
        return {"overall": _geo([x["overall"] for x in lst]), "per_round": [x["overall"] for x in lst],
                "n": [x["n"] for x in lst],
                "categories": _merge_categories(lst)}
    out["with"], out["without"] = merged(with_), merged(without)
    out["ranges"] = {q: {s: [min(v), max(v)] for s in SYS for v in [[out["rounds"][r].get(s, {}).get(q, {}).get(
        "share") for r in out["rounds"] if out["rounds"][r].get(s, {}).get(q)]] if v} for q in sorted(fl)}
    return out


# ------------------------------------------------------------------------------------------------ item 2: knees
def _mix_steps(units: list) -> dict:
    """(round, system, mix) -> {tests, steps (step names prefixed with the test), planned target, slo per test}."""
    out = {}
    for u in units:
        if u.get("type") != "sweep":
            continue
        r = u.get("result") or {}
        mix = r.get("mix") or (u.get("params") or {}).get("mix")
        if not mix or not r.get("steps"):
            continue
        k = (u["round"], u["system"], mix)
        d = out.setdefault(k, {"tests": [], "steps": [], "planned_ms": None, "slo_ms": {}, "engine": {},
                               "max_err": float(r.get("max_error_rate") or 0.001), "scored": True})
        d["tests"].append(u["test"])
        d["scored"] = d["scored"] and u.get("status") == "done"
        planned = (r.get("knee_target") or {}).get("mix_p99_ms") or r.get("slo_p99_ms")
        if not u["test"].endswith("S") or d["planned_ms"] is None:
            d["planned_ms"] = float(planned) if planned else d["planned_ms"]
        d["slo_ms"][u["test"]] = r.get("slo_p99_ms")
        d["engine"][u["test"]] = (r.get("reading") or {}).get("max_rate_at_slo")
        for x in r["steps"]:
            d["steps"].append(dict(x, step="%s:%s" % (u["test"], x["step"])))
    return out


def knees(units: list, targets=stats.KNEE_TARGETS_MS) -> dict:
    """{mix: {system: {round: {target_ms: knee_at record}}, "planned_ms", "tests"}} over the current sweep units. A
    round is `scored` when every sweep unit of the mix in it ended as done; only scored rounds are merged."""
    out = {}
    for (rnd, s, mix), d in sorted(_mix_steps(units).items(), key=lambda kv: (kv[0][2], kv[0][1], kv[0][0])):
        m = out.setdefault(mix, {"planned_ms": d["planned_ms"], "tests": sorted(set(d["tests"])), "systems": {}})
        tg = sorted(set(list(targets) + ([d["planned_ms"]] if d["planned_ms"] else [])))
        searched = {float(x) for x in d["slo_ms"].values() if x}
        rec = {}
        for t in tg:
            k = dict(stats.knee_at(d["steps"], t, d["max_err"]), searched=t in searched)
            if k["kind"] == "gap" and k["searched"]:
                k["kind"] = "knee"          # a sweep's own target: its knee search resolved the knee (D-79)
            k["text"] = stats.knee_text(k)
            rec[str(int(t))] = k
        m["systems"].setdefault(s, {})[str(rnd)] = {"targets": rec, "slo_ms": d["slo_ms"], "engine_knee": d["engine"],
                                                   "scored": d["scored"]}
    for mix, m in out.items():
        for s, rr in m["systems"].items():
            rounds = [r for k, r in rr.items() if k != "merged" and r["scored"]]
            for t in {t for r in rounds for t in r["targets"]}:
                v = [r["targets"].get(t, {}).get("knee_rps") for r in rounds]
                if all(x for x in v):
                    rr.setdefault("merged", {})[t] = {
                        "geomean_knee_rps": _geo(v), "lower_bound": any(r["targets"][t]["lower_bound"] for r in rounds),
                        "kinds": sorted({r["targets"][t]["kind"] for r in rounds})}
    return out


# -------------------------------------------------------------------------------------------- item 7: timeouts
def _parts(res: dict):
    if isinstance(res.get("steps"), list):
        yield "", res
    for k in ("levels", "holds", "peaks", "probes"):
        v = res.get(k)
        for n, x in (v.items() if isinstance(v, dict) else []):
            if isinstance(x, dict) and isinstance(x.get("steps"), list):
                yield "%s %s" % (k[:-1], n), x


OPEN_LOOP_TESTS = ("SAT-PROBE", "TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04", "TC-CON-03S", "TC-CON-05",
                   "TC-HOLD-01", "TC-HOLD-01S", "TC-PEAK-01", "TC-PEAK-01S", "TC-MIX-01", "TC-DSH-01", "TC-ALR-01")
GAP_NS = 20e9


def _instances(p: str) -> list:
    """Step instances of one unit's request records, per client in start order: a new instance when the step label
    changes, after a gap over 20 s, or when a warm-up starts again; with its timeouts and when the next started."""
    import numpy as np
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    t = pq.read_table(p, columns=["step", "purpose", "status", "client", "t_start_ns"])
    out = []
    for cl in pc.unique(t["client"]).to_pylist():
        tc = t.filter(pc.equal(t["client"], cl)) if cl is not None else t.filter(pc.is_null(t["client"]))
        ts = tc["t_start_ns"].to_numpy(zero_copy_only=False)
        order = np.argsort(ts, kind="stable")
        ts = ts[order]
        step = np.array(tc["step"].to_pylist(), dtype=object)[order]
        stat = np.array(tc["status"].to_pylist(), dtype=object)[order]
        purp = np.array(tc["purpose"].to_pylist(), dtype=object)[order]
        bounds = [0]
        for i in range(1, len(ts)):
            if step[i] != step[i - 1] or ts[i] - ts[i - 1] > GAP_NS or (
                    purp[i] == "warmup" and purp[i - 1] != "warmup" and ts[i] - ts[i - 1] > 0.5e9):
                bounds.append(i)
        bounds.append(len(ts))
        inst = []
        for a, b in zip(bounds[:-1], bounds[1:]):
            if b - a < 1:
                continue
            if inst and inst[-1]["step"] == step[a] and ts[a] - inst[-1]["t_last"] <= GAP_NS and not (
                    purp[a] == "warmup" and ts[a] - inst[-1]["t_last"] > 0.5e9):
                inst[-1].update(b=b, t_last=int(ts[b - 1]))
                continue
            inst.append({"step": step[a], "a": a, "b": b, "t_first": int(ts[a]), "t_last": int(ts[b - 1])})
        for k, x in enumerate(inst):
            tmo = np.where(stat[x["a"]:x["b"]] == "timeout")[0]
            x.update(client=cl, n=x["b"] - x["a"], timeouts=int(len(tmo)), next_gap_s=None, next_step=None)
            if len(tmo) and k + 1 < len(inst):
                x["next_step"] = inst[k + 1]["step"]
                x["next_gap_s"] = (inst[k + 1]["t_first"] - int(ts[x["a"] + tmo[-1]])) / 1e9
        out.extend(inst)
    return out


def timeouts(units: list) -> dict:
    """Per system over the open-loop units (TC-ISO-01's closed-loop streams left out): step instances (counted on
    each unit's main client, the one with the most requests), the instances with client timeouts and their
    timeouts (every client), and, for each that had a next instance, the seconds from the start of its last
    timed-out request to the next instance's first request."""
    out = {}
    for u in units:
        if u.get("test") not in OPEN_LOOP_TESTS or u.get("system") not in SYS:
            continue
        p = os.path.join(u.get("dir") or "", "requests.parquet")
        if not os.path.exists(p) or os.path.getsize(p) < 5000:
            continue
        inst = _instances(p)
        n_by = {}
        for x in inst:
            n_by[x["client"]] = n_by.get(x["client"], 0) + x["n"]
        main = max(n_by, key=n_by.get) if n_by else None
        d = out.setdefault(u["system"], {"instances": 0, "with_timeouts": 0, "timeouts": 0, "next": []})
        d["instances"] += sum(1 for x in inst if x["client"] == main)
        for x in inst:
            if not x["timeouts"]:
                continue
            d["with_timeouts"] += 1
            d["timeouts"] += x["timeouts"]
            if x["next_gap_s"] is not None:
                d["next"].append({"run": u.get("run"), "unit": u["unit"], "step": x["step"], "timeouts": x["timeouts"],
                                  "next_step": x["next_step"], "gap_s": round(x["next_gap_s"], 1)})
    for d in out.values():
        g = [x["gap_s"] for x in d["next"]]
        d["with_next"] = len(g)
        d["gap_s"] = [min(g), max(g)] if g else None
    return out


# ------------------------------------------------------------------------------- open-loop window shift (D-94)
WINDOW_SHIFT_TYPES = ("sweep", "hold", "peak", "dashboard")


def window_shift(units: list, repeat_cache: dict | None = None) -> dict | None:
    """Whether the open-loop units (sweep, hold, peak, dashboard) moved each request's window (D-94: the unit result
    carries `window_shift`). A unit without it cycled each query's fixed windows, so the same filter values recurred
    within a step. `repeat_cache` ({"pct", "source"}) is the share of repeated serial texts that ClickHouse's query
    condition cache served, measured outside the report code (CH query log) and passed in with where it was measured."""
    n, without, tests = 0, 0, set()
    for u in units:
        if u.get("type") not in WINDOW_SHIFT_TYPES or u.get("system") not in SYS:
            continue
        r = u.get("result")
        if not isinstance(r, dict):
            continue
        n += 1
        if not r.get("window_shift"):
            without += 1
            tests.add(u.get("test"))
    if not n:
        return None
    out = {"open_loop_units": n, "without": without, "tests_without": sorted(t for t in tests if t)}
    if without and repeat_cache and repeat_cache.get("pct") is not None:
        p = float(repeat_cache["pct"])
        out["repeat_cache_pct"] = int(p) if p.is_integer() else p
        out["repeat_cache_source"] = repeat_cache.get("source") or "this campaign"
    return out


# --------------------------------------------------------------------------------------- item 6: qlogs scope
def _is_qlogs(e: dict) -> bool:
    """A validation entry of a query on the OTel v1.2 layout: `data` (D-104), `suite` Q (entries before D-104), a QA/QB
    source id (archived runs) or a catalog query with `data: qlogs`."""
    q = str(e.get("qid") or "")
    if e.get("data") == "qlogs" or e.get("suite") == "Q" or q[:2] in ("QA", "QB"):
        return True
    try:
        from .. import catalog
        cq = catalog.default().queries.get(q)
    except Exception:  # noqa: BLE001
        return False
    return cq is not None and cq.data == "qlogs"


def qlogs_scope(runs: list, units: list) -> dict | None:
    """The window the timed qlogs queries read (union of the TC-VAL-02 windows of the queries on the OTel v1.2
    layout: every literal set the serial passes and the M-Q mix rotate through) and, in an archived run that has
    it, its rows (QA1, a count over the window, summed over its distinct windows), against the logs rows loaded
    (TC-ING-01). The unified set has no count over the qlogs window, so a current run reports the window only."""
    import datetime as dt
    span, qa1 = [], {}
    for run in runs:
        rnd = _round_of(run)
        ad = unit_dir(run, "r%d-TC-VAL-02-both" % rnd) if rnd else None
        v = val_view(_rj(os.path.join(ad, "validation.json"), {}) if ad else {})
        for e in (v or {}).get("entries") or []:
            if not _is_qlogs(e):
                continue
            lit = e.get("literals") or {}
            if lit.get("t0") and lit.get("t1"):
                span.append((lit["t0"], lit["t1"]))
                if e["qid"] == "QA1" and (e.get("ch") or {}).get("status") == "ok":
                    qa1.setdefault((lit["t0"], lit["t1"]), e.get("literal_key"))
        if span:
            ans = {}
            p = os.path.join(ad, answers_file("ch"))
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        a = json.loads(line)
                        if a.get("qid") == "QA1":
                            ans[a.get("literal_key")] = a
            rows = 0
            for w, lk in qa1.items():
                a = ans.get(lk) or {}
                rows += int(((a.get("rows") or [[0]])[0] or [0])[0] or 0)
            break
    if not span:
        return None
    t0, t1 = min(s[0] for s in span), max(s[1] for s in span)
    fmt = "%Y-%m-%d %H:%M:%S"
    hours = (dt.datetime.strptime(t1, fmt) - dt.datetime.strptime(t0, fmt)).total_seconds() / 3600.0
    hours = int(hours) if float(hours).is_integer() else hours
    total = None
    for u in units:
        if u.get("test") == "TC-ING-01" and u.get("system") == "ch":
            total = ((u.get("result") or {}).get("targets") or {}).get("logs", {}).get("rows") or total
            if total:
                break
    if total is None:
        for u in units:
            if u.get("test") == "TC-ING-01":
                tg = (u.get("result") or {}).get("targets") or {}
                total = (tg.get("qlogs") or tg.get("logs") or {}).get("rows") or total
    return {"t0": t0, "t1": t1, "hours": hours, "windows": len(qa1), "rows": rows or None, "total_rows": total,
            "share": (rows / total) if rows and total else None,
            "win_test": any(u.get("test") == "TC-WIN-01" for u in units)}


# --------------------------------------------------------------------------------------- item 5: comparability
def comparable(units: list) -> dict:
    """{test: {"same": bool, "targets": {system: [scored targets]}}} for TC-ING-01 and TC-STO-01: the scored target of
    each system is its plan target list intersected with the plan's scored targets."""
    out = {}
    ing_sc = next(((u.get("params") or {}).get("scored_targets") for u in units if u.get("test") == "TC-ING-01"
                   and (u.get("params") or {}).get("scored_targets")), None)
    for tid in ("TC-ING-01", "TC-STO-01"):
        tg = {}
        for u in units:
            if u.get("test") != tid:
                continue
            p = u.get("params") or {}
            per = (p.get("targets") or {}).get(u["system"]) or sorted(((u.get("result") or {}).get("targets") or {}))
            sc = p.get("scored_targets") or ing_sc
            tg[u["system"]] = sorted(t for t in per if sc is None or t in sc)
        if len(tg) == 2:
            out[tid] = {"same": tg.get("os") == tg.get("ch"), "targets": tg}
    return out


# ------------------------------------------------------------------------------------------ item 8: future runs
def future(units: list) -> dict:
    """TC-SER-05 (the qlogs queries on obench-qlogs-tpl, OS-OPT) against CH TC-SER-01, its target's ingest and storage, the
    drain wait per open-loop step and gate G-20, when the runs have them."""
    out = {}
    s5 = [u for u in units if u.get("test") == "TC-SER-05"]
    if s5:
        ch1 = {u["round"]: u for u in units if u.get("test") == "TC-SER-01" and u.get("system") == "ch"}
        os1 = {u["round"]: u for u in units if u.get("test") == "TC-SER-01" and u.get("system") == "os"}
        rows = {}
        for u in s5:
            res = u.get("result") or {}
            for q, v in (res.get("queries") or {}).items():
                if not v.get("hot"):
                    continue
                c = ((ch1.get(u["round"]) or {}).get("result") or {}).get("queries", {}).get(q, {})
                o = ((os1.get(u["round"]) or {}).get("result") or {}).get("queries", {}).get(q, {})
                rows.setdefault(q, {})[str(u["round"])] = {
                    "tpl_ms": _med(v["hot"]), "os_ms": _med(o.get("hot") or []), "ch_ms": _med(c.get("hot") or []),
                    "check": (res.get("answers") or {}).get(q)}
        for q, rr in rows.items():
            for r in rr.values():
                r["ratio_tpl_ch"] = r["tpl_ms"] / r["ch_ms"] if r["tpl_ms"] and r["ch_ms"] else None
        ing = {}
        for u in units:
            if u.get("test") in ("TC-ING-01", "TC-STO-01") and u.get("system") == "os":
                v = ((u.get("result") or {}).get("targets") or {}).get("qlogs_tpl")
                if v:
                    ing.setdefault(u["test"], {})[str(u["round"])] = {k: v.get(k) for k in (
                        "rows", "rows_per_s", "seconds", "bytes", "bytes_per_row", "ratio_vs_parquet")}
        out["TC-SER-05"] = {"queries": rows, "qlogs_tpl": ing,
                            "ratio_tpl_ch": _geo([r["ratio_tpl_ch"] for rr in rows.values() for r in rr.values()]),
                            "ratio_os_ch": _geo([r["os_ms"] / r["ch_ms"] for rr in rows.values() for r in rr.values()
                                                 if r["os_ms"] and r["ch_ms"]])}
    dr = []
    for u in units:
        for name, part in _parts(u.get("result") or {}):
            for st in part["steps"]:
                if "drain_s" in st:
                    dr.append({"run": u.get("run"), "unit": u["unit"], "part": name, "step": st.get("step"),
                               "drain_s": st.get("drain_s"), "drain_capped": bool(st.get("drain_capped")),
                               "signal": st.get("drain_signal")})
    if dr:
        out["drain"] = {"steps": dr, "capped": sum(1 for x in dr if x["drain_capped"]),
                        "max_s": max(float(x["drain_s"] or 0) for x in dr)}
    g20 = []
    for u in units:
        for g in _rj(os.path.join(u.get("dir") or "", "gates.json"), []) or []:
            if isinstance(g, dict) and g.get("gate") == "G-20":
                g20.append({"run": u.get("run"), "unit": u["unit"], "status": g.get("status"), "detail": g.get("detail")})
    if g20:
        out["G-20"] = g20
    return out

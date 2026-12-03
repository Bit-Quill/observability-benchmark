# SPDX-License-Identifier: Apache-2.0
"""D-418: the three-system combined summary: ClickHouse, OpenSearch on the Optimized engine (OS-OPT) and OpenSearch
on the general engine (OS-GEN), from the raw unit records.

    obench report --combined CAMPAIGN [CAMPAIGN ...] --three-way --out DIR [...]

Each stack runs two jobs on the same data: job 1 (merged-report group G) times OS-OPT and ClickHouse, job 2 (group
G-GEN) times OS-GEN and ClickHouse again. In both jobs' records the OpenSearch system is `os`; which engine it ran is
the engine mode the run recorded (the run env's `os.engine_mode`, else the merged report's domain config): GENERAL
is OS-GEN, OPTIMIZED or an unrecorded mode is OS-OPT. Each group G is paired with G-GEN of the same campaign; a group
without its counterpart stops the build.

ClickHouse's figures are job 1's (the published method); job 2's ClickHouse executions give the run-to-run spread
only. Job 1 is read and cross-checked exactly as the two-system page reads a run (collect.job, model.build). Job 2 is
read unit by unit (ClickHouse may not be loaded again in it, so its ClickHouse load and storage units are optional)
and cross-checked against its own merged report: execution lists, p90 and p99, errors, first runs, medians, the
overall result, the OpenSearch load rate and storage, and the answer counts.

Query sets (stated on the page): a query not scored on a system is left out of the pairs that include it, and the
three-system row uses the queries scored on all three. A system's query is not scored when it is an unscored catalog
query, when a scored execution of it on that system failed on the engine side (D-184: timeout, rejected, HTTP 5xx)
in TC-SER-01, TC-SER-02 or TC-SER-04, when no timed execution of it succeeded, or, for the job's OpenSearch system,
when the job's run left it out for its answers (TC-VAL-01) or another reason of its scoring: the answer check
compares the job's OpenSearch answers with ClickHouse's on the same data, and ClickHouse's data is the same in both
jobs.

Verdicts: the existing rule (obench.stats.compare_query): faster only when the 95% percentile bootstrap interval of
the ratio of medians excludes 1 and the gap exceeds the pair's noise limit, max(5%, the TC-AA-01 drift p90 of each of
its two systems). OS-OPT/ClickHouse is job 1's own scoring (its seeds; equal to the two-system page). OS-GEN pairs:
B = 10,000 replicates by obench.stats.boot_medians, numerator first, seed crc32('<pair>:<job 2 run>:<query>').
"""
from __future__ import annotations

import math
import os
import statistics as st
import zlib

import numpy as np

from ... import stats
from ... import serialfail
from . import collect
from .model import close, geo, qkey, why

SYSTEMS = ("ch", "opt", "gen")
NAME = {"ch": "ClickHouse", "opt": "OS-OPT", "gen": "OS-GEN", "ch2": "ClickHouse (job 2)"}
LONG = {"ch": "ClickHouse", "opt": "OpenSearch, Optimized engine (OS-OPT)", "gen": "OpenSearch, general engine (OS-GEN)"}
PAIRS = (("opt", "ch"), ("gen", "ch"), ("gen", "opt"))
GEN = "-GEN"
B = 10000


def pkey(p):
    return "%s_%s" % p


def system_of(mode) -> str:
    """The OpenSearch system of an engine mode: GENERAL is OS-GEN; OPTIMIZED, or a mode not recorded, is OS-OPT."""
    return "gen" if str(mode or "").strip().upper() == "GENERAL" else "opt"


def pair_jobs(jobs: list) -> list:
    """[(job 1, job 2)]: each group G with the group G-GEN of the same campaign and workload, in page order."""
    by = {(j["campaign"], j["wl"], j["label"]): j for j in jobs}
    out, miss = [], []
    for j in jobs:
        if j["label"].endswith(GEN):
            if (j["campaign"], j["wl"], j["label"][:-len(GEN)]) not in by:
                miss.append("%s %s has no group %s" % (j["campaign"], j["label"], j["label"][:-len(GEN)]))
            continue
        g = by.get((j["campaign"], j["wl"], j["label"] + GEN))
        if not g:
            miss.append("%s %s has no group %s" % (j["campaign"], j["label"], j["label"] + GEN))
            continue
        if g["stack"] != j["stack"] or g["tier"] != j["tier"]:
            miss.append("%s %s and %s are not of one stack and size" % (j["campaign"], j["label"], g["label"]))
            continue
        out.append((j, g))
    if miss:
        raise ValueError("three-system page: " + "; ".join(miss))
    if not out:
        raise ValueError("three-system page: no group G with a group G-GEN")
    return out


def eng_failed(fails) -> list:
    """The engine-side failed executions (D-184) of a list of failed-execution records."""
    return [f for f in fails or [] if serialfail.kind({"status": f.get("status"), "http_status": f.get("http")})]


def _exists(rdir, unit):
    return os.path.isfile(os.path.join(rdir, unit, "manifest.json"))


def side(raw, rdir: str, s: str) -> dict:
    """One system of one run, unit by unit: {hot, fail, first, nc, nc_fail, aa, ing, sto, dataset}. TC-SER-01 and
    TC-SER-02 must be there; the others are read when they are."""
    sfx = collect.SYS[s]
    ser, _ = collect.serial(raw, rdir, "TC-SER-01", s)
    first, _ = collect.serial(raw, rdir, "TC-SER-02", s)
    out = {"hot": {q: x["hot"] for q, x in ser.items()}, "fail": {q: x["fail"] for q, x in ser.items()},
           "first": {q: x["first"] for q, x in first.items() if x.get("first")}, "nc": {}, "nc_fail": {}}
    if s == "ch" and _exists(rdir, "r1-TC-SER-04-cs"):
        nc, _ = collect.serial(raw, rdir, "TC-SER-04", "ch")
        out["nc"] = {q: x["hot"] for q, x in nc.items()}
        out["nc_fail"] = {q: x["fail"] for q, x in nc.items()}
    out["aa"] = None
    if _exists(rdir, "r1-TC-AA-01-" + sfx):
        d, _ = collect.unit_dir(raw, rdir, "r1-TC-AA-01-" + sfx)
        out["aa"] = raw.jload(os.path.join(d, "result.json")).get("drift_p90")
    out["ing"] = out["sto"] = out["dataset"] = None
    if _exists(rdir, "r1-TC-ING-01-" + sfx):
        cur = [a for a in collect.attempts(raw, rdir, "r1-TC-ING-01-" + sfx) if a["current"]][0]["result"] or {}
        out["ing"] = {"rows": cur.get("rows"), "rows_per_s": cur.get("rows_per_s"), "seconds": cur.get("seconds")}
    if _exists(rdir, "r1-TC-STO-01-" + sfx):
        cur = [a for a in collect.attempts(raw, rdir, "r1-TC-STO-01-" + sfx) if a["current"]][0]["result"] or {}
        tg = {t: (v.get("bytes_on_disk") or collect.sto_target(s, v)["bytes"])
              for t, v in (cur.get("targets") or {}).items()}
        out["sto"] = {"total": sum(v or 0 for v in tg.values()), "targets": tg}
        out["dataset"] = {t: {"bytes": v.get("manifest_bytes"), "rows": v.get("manifest_rows")}
                          for t, v in (cur.get("dataset") or {}).items()}
    return out


def from_job1(J: dict, s: str) -> dict:
    """The same record as side() from job 1's collect.job() data (system `os` or `ch`)."""
    Q = J["queries"]
    out = {"hot": {q: x[s]["hot"] for q, x in Q.items()}, "fail": {q: x[s]["fail"] for q, x in Q.items()},
           "first": {q: x[s]["first"] for q, x in Q.items() if x[s].get("first")},
           "nc": {q: x["ch_nocache"]["hot"] for q, x in Q.items() if s == "ch" and "ch_nocache" in x},
           "nc_fail": {q: x["ch_nocache"]["fail"] for q, x in Q.items() if s == "ch" and "ch_nocache" in x},
           "aa": (J["aa"].get(s) or {}).get("drift_p90")}
    ing = [a for a in J["ing"][s] if a["current"]][0]
    out["ing"] = {k: ing[k] for k in ("rows", "rows_per_s", "seconds")}
    sto = [a for a in J["sto"][s] if a["current"]][0]
    tg = {t: (v.get("bytes_on_disk") or v.get("bytes")) for t, v in sto["targets"].items()}
    out["sto"] = {"total": sum(v or 0 for v in tg.values()), "targets": tg}
    out["dataset"] = {t: {"bytes": v.get("manifest_bytes"), "rows": v.get("manifest_rows")}
                      for t, v in sto["dataset"].items()}
    return out


def failures(x: dict, q: str) -> list:
    """Every engine-side failed scored execution of query q on one system: TC-SER-01 hot, TC-SER-02 first run and
    TC-SER-04 hot, each with its test."""
    out = [dict(f, test="TC-SER-01") for f in eng_failed(x["fail"].get(q))]
    fr = x["first"].get(q)
    if fr and fr.get("status") != "ok" and eng_failed([fr]):
        out.append(dict(fr, test="TC-SER-02"))
    out += [dict(f, test="TC-SER-04") for f in eng_failed(x["nc_fail"].get(q))]
    return out


def env_os(raw, rdir) -> dict:
    p = os.path.join(rdir, "env.redacted.json")
    return (raw.jload(p).get("os") or {}) if os.path.exists(p) else {}


def boot_pair(num, den, seed, thr) -> dict:
    """The verdict rule of obench.stats.compare_query on one round: ratio of medians, its 95% percentile interval
    from B replicates of each median (numerator first, one generator seeded `seed`), called only when the interval
    excludes 1 and |ratio - 1| exceeds thr."""
    rng = np.random.default_rng(seed)
    bo, bd = stats.boot_medians([list(num)], B, rng), stats.boot_medians([list(den)], B, rng)
    r = bo / bd
    ratio = float(np.median(np.asarray(num, float))) / float(np.median(np.asarray(den, float)))
    lo, hi = float(np.percentile(r, 2.5)), float(np.percentile(r, 97.5))
    called = (lo > 1.0 or hi < 1.0) and abs(ratio - 1.0) > thr
    return {"ratio": ratio, "lo": lo, "hi": hi, "thr": thr, "seed": seed, "verdict": ("a" if ratio < 1 else "b")
            if called else "nd"}


def med(xs):
    return float(np.median(np.asarray(xs, float))) if xs else None


def p95_seed(k: str, run1: str, run2: str, q: str) -> int:
    """D-444: the bootstrap seed of a pair's P95 ratio: OS-OPT/ClickHouse uses the two-system report's
    (crc32('p95two:<job 1 run>:<query>'), obench.report.p95two), the OS-GEN pairs the three-system report's
    (crc32('p95:<pair>:<job 2 run>:<query>'), obench.report.threesys)."""
    if k == "opt_ch":
        return zlib.crc32(("p95two:%s:%s" % (run1, q)).encode())
    return zlib.crc32(("p95:%s:%s:%s" % (k, run2, q)).encode())


def p95_add(Q: dict, pairs: dict, S: dict, run1: str, run2: str) -> None:
    """D-444 (the rule of D-441): per query and system the P95 of its timed executions (obench.stats.p95); per pair
    and query the P95 ratio with a 95% interval from B bootstrap replicates of each side's P95
    (obench.stats.boot_quantile, numerator first, one generator seeded p95_seed); per pair the geometric mean of the
    P95 ratios over the pair's queries with the interval of the replicates' geometric mean. Verdicts, counts, the
    noise limits and the ClickHouse run-to-run spread stay on medians."""
    for q, x in Q.items():
        x["p95"] = {s: (stats.p95(S[s]["hot"][q]) if S[s]["hot"].get(q) else None) for s in ("ch", "opt", "gen", "ch2")}
    for k, P in pairs.items():
        a, b = P["a"], P["b"]
        logs = []
        for q in P["queries"]:
            num, den = list(S[a]["hot"][q]), list(S[b]["hot"][q])
            rng = np.random.default_rng(p95_seed(k, run1, run2, q))
            r = stats.boot_quantile([num], 95, B, rng) / stats.boot_quantile([den], 95, B, rng)
            Q[q]["cmp"][k]["p95"] = {"ratio": stats.p95(num) / stats.p95(den), "lo": float(np.percentile(r, 2.5)),
                                     "hi": float(np.percentile(r, 97.5))}
            logs.append(np.log(r))
        g = np.exp(np.vstack(logs).mean(axis=0)) if logs else None
        P["p95"] = {"geo": geo([Q[q]["cmp"][k]["p95"]["ratio"] for q in P["queries"]]),
                    "lo": float(np.percentile(g, 2.5)) if logs else None,
                    "hi": float(np.percentile(g, 97.5)) if logs else None}


def _report_checks(label, R, run, X, problems):
    """Job 2 against its own merged report (the values both hold)."""
    def check(ok, msg):
        if not ok:
            problems.append("%s: %s" % (label, msg))
    r0 = R["runs"][0]
    check(r0.get("run_id") == run, "run id %s vs %s" % (r0.get("run_id"), run))
    pt = R["tests"]["per_test"]
    for q, by in (pt.get("TC-SER-01") or {}).items():
        for s in ("os", "ch"):
            rr = (((by or {}).get(s) or {}).get("rounds") or {}).get("1")
            hot = X[s]["hot"].get(q) or []
            if not rr or not hot:
                continue
            check(len(rr["ms"]) == len(hot) and all(abs(a - b) <= 0.0051 for a, b in zip(sorted(rr["ms"]),
                                                                                          sorted(hot))),
                  "%s %s hot list" % (q, s))
            p = collect.pcts(hot)
            check(abs(rr["p90"] - p["p90"]) < 6e-4 and abs(rr["p99"] - p["p99"]) < 6e-4, "%s %s p90/p99" % (q, s))
            check(int(rr.get("errors") or 0) == len(X[s]["fail"].get(q) or []), "%s %s errors" % (q, s))
    for q, by in (pt.get("TC-SER-02") or {}).items():
        for s in ("os", "ch"):
            f2 = (((by or {}).get(s) or {}).get("rounds") or {}).get("1")
            fr = X[s]["first"].get(q)
            if f2 and fr and fr.get("status") == "ok":
                check(abs(f2 - fr["ms"]) < 6e-4, "%s %s first" % (q, s))
    mq = R["merged"]["queries"]
    for q, m in mq.items():
        if X["os"]["hot"].get(q) and X["ch"]["hot"].get(q):
            check(close(m.get("os_ms"), med(X["os"]["hot"][q]), 1e-6) and
                  close(m.get("ch_ms"), med(X["ch"]["hot"][q]), 1e-6), "%s medians" % q)
    unsc = set((R.get("catalog") or {}).get("unscored") or {})
    failed = set((r0.get("excluded") or {}).get("failed") or [])
    sc = [q for q in r0.get("scored_ids") or [] if q not in failed and q not in unsc and q in mq
          and X["os"]["hot"].get(q) and X["ch"]["hot"].get(q)]
    ov = r0.get("overall") or {}
    if sc:
        check(len(sc) == ov.get("n"), "overall n %d vs %s" % (len(sc), ov.get("n")))
        g = geo([med(X["os"]["hot"][q]) / med(X["ch"]["hot"][q]) for q in sc])
        check(close(g, ov.get("geomean"), 1e-9), "overall %s vs %s" % (g, ov.get("geomean")))
    ing = (pt.get("TC-ING-01") or {}).get("os") or {}
    if X["os"]["ing"] and ing.get("mean_rows_per_s") is not None:
        check(close(X["os"]["ing"]["rows_per_s"], ing["mean_rows_per_s"], 1e-6), "os ingest")
    rsum = ((((pt.get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}).get("bytes") or {})
    if X["os"]["sto"] and (rsum.get("os_disk") or {}).get("total") is not None:
        check(X["os"]["sto"]["total"] == rsum["os_disk"]["total"], "os storage")
    for t in ("TC-VAL-01", "TC-VAL-02"):
        b = (pt.get(t) or {}).get("1") or {}
        if b.get("counts") is not None:
            check(b["counts"] == X["val"][t]["counts"], "%s counts" % t)
    return sc


def val(raw, rdir):
    out = {}
    for t in ("TC-VAL-01", "TC-VAL-02"):
        d, _ = collect.unit_dir(raw, rdir, "r1-%s-both" % t)
        r = raw.jload(os.path.join(d, "result.json"))
        out[t] = {"counts": r.get("counts"), "excluded": r.get("excluded")}
    return out


def leftout(X: dict, s: str, cand: list, own: dict | None) -> dict:
    """{query: (code, detail)} of the candidate queries one system does not score. `own` (the job's OpenSearch
    system): {answers, failed, scored, reasons} of the job's run; a query its run left out for its answers, or for a
    reason other than a failed execution, counts against the job's OpenSearch system."""
    out = {}
    for q in cand:
        fl = failures(X[s], q)
        if fl:
            out[q] = ("failed", fl)
        elif not X[s]["hot"].get(q):
            out[q] = ("no_timing", None)
        elif own is not None and q in own["answers"]:
            out[q] = ("answers", (own["reasons"] or {}).get(q))
        elif own is not None and q not in own["scored"] and q not in own["failed"]:
            out[q] = ("other", (own["reasons"] or {}).get(q) or "not in the run's scored set")
    return out


def block(raw, M1job: dict, J1: dict, j2: dict, R2: dict, problems: list) -> dict:
    """One stack's three-system figures. M1job: job 1 in the two-system model; J1: its collect.job() data; j2: the
    resolved job 2; R2: job 2's merged report."""
    rdir1 = raw.path(M1job["stack"], "conductor", M1job["run"])
    rdir2 = raw.path(j2["stack"], "conductor", j2["run"])
    S = {"opt": from_job1(J1, "os"), "ch": from_job1(J1, "ch")}
    X2 = {"os": side(raw, rdir2, "os"), "ch": side(raw, rdir2, "ch")}
    X2["val"] = val(raw, rdir2)
    S["gen"], S["ch2"] = X2["os"], X2["ch"]
    sc2 = _report_checks(j2["label"], R2, j2["run"], X2, problems)
    mode1 = env_os(raw, rdir1).get("engine_mode") or (((M1job.get("hw") or {}).get("os") or {})
                                                       .get("domain_config") or {}).get("engine_mode")
    hw2 = ((R2.get("systems") or {}).get("hardware") or {}).get(j2["run"]) or {}
    mode2 = env_os(raw, rdir2).get("engine_mode") or ((hw2.get("os") or {}).get("domain_config") or {}).get(
        "engine_mode")
    if system_of(mode1) != "opt" or system_of(mode2) != "gen":
        raise ValueError("%s %s: job 1's domain must be OS-OPT and job 2's OS-GEN (engine modes %s and %s)" % (
            M1job["campaign"], M1job["label"], mode1, mode2))
    for m, (hwm, nm) in ((mode1, (M1job.get("hw"), "job 1")), (mode2, (hw2, "job 2"))):
        dc = ((hwm or {}).get("os") or {}).get("domain_config") or {}
        if dc.get("engine_mode") and m and dc["engine_mode"] != m:
            problems.append("%s %s: engine mode %s in the run env, %s in the merged report" % (
                M1job["label"], nm, m, dc["engine_mode"]))
    r02 = R2["runs"][0]
    unsc = set(M1job["catalog_unscored"]) | set((R2.get("catalog") or {}).get("unscored") or {})
    timed = set(S["opt"]["hot"]) | set(S["ch"]["hot"]) | set(S["gen"]["hot"]) | set(S["ch2"]["hot"])
    cand = sorted([q for q in timed if q not in unsc], key=qkey)
    own1 = {"answers": set(M1job["excluded"]["answers"]), "failed": set(M1job["excluded"]["failed"]),
            "scored": set(M1job["scored_ids"]), "reasons": M1job["reasons"]}
    own2 = {"answers": set((r02.get("excluded") or {}).get("answers") or []),
            "failed": set((r02.get("excluded") or {}).get("failed") or []),
            "scored": set(r02.get("scored_ids") or []), "reasons": r02.get("exclusion_reasons") or {}}
    # D-184 cross-check: the run's failed set is the queries with an engine-side failure on either of its systems
    for lab, own, a, b in ((M1job["label"], own1, "opt", "ch"), (j2["label"], own2, "gen", "ch2")):
        raw_failed = {q for q in timed if failures(S[a], q) or failures(S[b], q)}
        if raw_failed != own["failed"]:
            problems.append("%s: failed queries %s in the raw records, %s in the merged report" % (
                lab, sorted(raw_failed), sorted(own["failed"])))
    out = {"opt": leftout(S, "opt", cand, own1), "ch": leftout(S, "ch", cand, None),
           "gen": leftout(S, "gen", cand, own2), "ch2": leftout(S, "ch2", cand, None)}
    scored = {s: [q for q in cand if q not in out[s]] for s in SYSTEMS}
    # the OS-OPT/ClickHouse set is job 1's own scored set, as on the two-system page
    oc = [q for q in scored["opt"] if q in scored["ch"]]
    if oc != M1job["scored"]:
        problems.append("%s: OS-OPT/ClickHouse queries %s, job 1 scored %s" % (M1job["label"], oc, M1job["scored"]))
    thr = {s: S[s]["aa"] for s in ("ch", "opt", "gen")}
    Q = {}
    for q in sorted(timed, key=qkey):
        row = {"q": q, "title": (M1job["queries"].get(q) or {}).get("title"), "unscored": q in unsc,
               "med": {s: med(S[s]["hot"].get(q)) for s in ("ch", "opt", "gen", "ch2")},
               "n": {s: len(S[s]["hot"].get(q) or []) for s in ("ch", "opt", "gen", "ch2")},
               "out": {s: out[s][q][0] for s in ("ch", "opt", "gen", "ch2") if q in out[s]},
               "failed": {s: len(failures(S[s], q)) for s in ("ch", "opt", "gen", "ch2") if failures(S[s], q)},
               "cmp": {}}
        for a, b in PAIRS:
            if q in scored[a] and q in scored[b]:
                if (a, b) == ("opt", "ch"):
                    c = M1job["queries"][q]["cmp"]
                    v = {"ch": "b", "os": "a", "nd": "nd"}[c["verdict"]]
                    row["cmp"][pkey((a, b))] = {"ratio": c["ratio"], "lo": c["lo"], "hi": c["hi"], "thr": c["thr"],
                                                "verdict": v, "seed": c["seed"]}
                else:
                    t = max([stats.TIE_MIN] + [x for x in (thr[a], thr[b]) if x is not None])
                    seed = zlib.crc32(("%s:%s:%s" % (pkey((a, b)), j2["run"], q)).encode())
                    row["cmp"][pkey((a, b))] = boot_pair(S[a]["hot"][q], S[b]["hot"][q], seed, t)
                row["cmp"][pkey((a, b))]["faster"] = {"a": a, "b": b, "nd": "nd"}[row["cmp"][pkey((a, b))]["verdict"]]
        if q in scored["ch"] and S["ch2"]["hot"].get(q) and "ch2" not in row["out"]:
            row["spread"] = row["med"]["ch2"] / row["med"]["ch"]
        Q[q] = row
    three = [q for q in cand if all(q in scored[s] for s in SYSTEMS)]
    pairs = {}
    for a, b in PAIRS:
        k = pkey((a, b))
        qs = [q for q in cand if k in Q[q]["cmp"]]
        pairs[k] = {"a": a, "b": b, "n": len(qs), "queries": qs,
                    "geo": geo([Q[q]["cmp"][k]["ratio"] for q in qs]),
                    "thr": max([stats.TIE_MIN] + [x for x in (thr[a], thr[b]) if x is not None]),
                    "count": {v: sum(1 for q in qs if Q[q]["cmp"][k]["faster"] == v) for v in (a, b, "nd")}}
    p0 = pairs["opt_ch"]
    p95_add(Q, pairs, S, M1job["run"], j2["run"])                       # D-444: the numbers the page shows
    if p0["n"] and not close(p0["geo"], M1job["overall"]["ratio"], 1e-9):
        problems.append("%s: OS-OPT/ClickHouse overall %s vs job 1 %s" % (M1job["label"], p0["geo"],
                                                                           M1job["overall"]["ratio"]))
    sp = [q for q in cand if Q[q].get("spread")]
    lrs = sorted(abs(math.log(Q[q]["spread"])) for q in sp)
    worst = max(sp, key=lambda q: abs(math.log(Q[q]["spread"]))) if sp else None
    spread = {"n": len(sp), "geo": geo([Q[q]["spread"] for q in sp]),
              "med_change": (math.exp(st.median(lrs)) - 1) if lrs else None,
              "p90_change": (math.exp(lrs[min(len(lrs) - 1, int(math.ceil(0.9 * len(lrs))) - 1)]) - 1) if lrs else None,
              "worst": worst, "max": Q[worst]["spread"] if worst else None}
    from .settings import tracked
    sysd2 = R2.get("systems") or {}
    oss2 = list((sysd2.get("os_cluster_settings") or {}).values())
    dom = {"opt": {"mode": mode1 or "not recorded", "version": (M1job.get("versions") or {}).get("os_version_number"),
                   "sw": M1job.get("service_software"), "settings": tracked(M1job)[0],
                   "domain": env_os(raw, rdir1).get("domain")},
           "gen": {"mode": mode2 or "not recorded",
                   "version": ((sysd2.get("versions") or {}).get(j2["run"]) or {}).get("os_version_number"),
                   "sw": r02.get("service_software"),
                   "settings": tracked({"os_settings": oss2[0] if len(oss2) == 1 else None})[0],
                   "domain": env_os(raw, rdir2).get("domain")}}
    keys = sorted(set(dom["opt"]["settings"]) | set(dom["gen"]["settings"]))
    set_diff = [k for k in keys if dom["opt"]["settings"].get(k) != dom["gen"]["settings"].get(k)]
    ds = S["opt"]["dataset"] or {}
    if S["gen"]["dataset"] and S["gen"]["dataset"] != ds:
        problems.append("%s: the Parquet source of job 2 differs from job 1's" % j2["label"])
    return {"wl": M1job["wl"], "tier": M1job["tier"], "label": M1job["label"], "label_gen": j2["label"],
            "campaign": M1job["campaign"], "stack": M1job["stack"], "run": M1job["run"], "run_gen": j2["run"],
            "rows": M1job["rows"], "queries": Q, "cand": cand, "scored": scored, "three": three,
            "gm": {s: geo([Q[q]["med"][s] for q in three]) for s in SYSTEMS}, "pairs": pairs,
            "gm95": {s: geo([Q[q]["p95"][s] for q in three]) for s in SYSTEMS},                      # D-444
            "left": {s: {q: list(v) if v[0] != "failed" else ["failed", [
                dict({k: f.get(k) for k in ("test", "status", "http", "ms")}, err=why({"status": f.get("status"),
                                                                         "err": f.get("err") or ""}))
                for f in v[1]]]
                         for q, v in out[s].items()} for s in ("ch", "opt", "gen", "ch2")},
            "aa": thr, "spread": spread,
            "sto": {s: S[s]["sto"] for s in ("ch", "opt", "gen", "ch2")},
            "parquet": {t: v["bytes"] for t, v in ds.items()},
            "ing": {s: S[s]["ing"] for s in ("ch", "opt", "gen", "ch2")},
            "val": {"opt": {t: M1job["val"][t]["counts"] for t in M1job["val"]},
                    "gen": {t: X2["val"][t]["counts"] for t in X2["val"]}},
            "val_excl": {"opt": {t: list(M1job["val"][t]["excluded"] or []) for t in M1job["val"]},
                         "gen": {t: list(X2["val"][t]["excluded"] or []) for t in X2["val"]}},
            "dom": dom, "set_keys": keys, "set_diff": set_diff, "sc2": sc2}


def build3(campaigns, homes, raw_dir, fetch=True, title=None, log=print, s3=None, bucket=None):
    """(page, manifest, numbers, model, check result) of the three-system page; nothing is written."""
    import datetime as _dt
    import json
    from . import model as model_mod, resolve
    from .three_page import CHECK_MARK, render3
    from .. import combined3check
    jobs, reports = resolve(campaigns, homes, bucket)
    pairs = pair_jobs(jobs)
    raw = collect.Raw(raw_dir)
    if fetch:
        for j in jobs:
            if not j["bucket"]:
                raise ValueError("no data bucket in the bindings of %s" % j["campaign"])
            raw.fill(j["bucket"], j["stack"], j["run"], s3=s3, log=log)
    j1s = [a for a, _ in pairs]
    D = collect.collect(raw, [{k: j[k] for k in ("wl", "tier", "label", "stack", "run", "campaign", "s3", "unscored")}
                              for j in j1s], log=log)
    for d, j in zip(D["jobs"], j1s):
        d["report"] = j["report"]
    M1, problems = model_mod.build(D, {j["report"]: reports[j["report"]] for j in j1s})
    blocks = []
    for (a, g), mj, J1 in zip(pairs, M1["jobs"], D["jobs"]):
        R1 = reports[a["report"]]["doc"]
        mj = dict(mj, scored_ids=list(R1["runs"][0].get("scored_ids") or []),
                  catalog_unscored=sorted((R1.get("catalog") or {}).get("unscored") or {}))
        blocks.append(block(raw, mj, J1, g, reports[g["report"]]["doc"], problems))
    if problems:
        raise ValueError("the raw records and the merged reports differ: %s" % "; ".join(problems[:20]))
    files = dict(raw.used)
    M = {"version": 1, "kind": "combined-three", "blocks": blocks, "raw_files": files,
         "earlier_files": collect.earlier(raw),
         "inputs": [{"file": "campaign-report.json of %s %s" % (j["campaign"], j["label"]),
                     "sha256": reports[j["report"]]["sha256"]} for a, g in pairs for j in (a, g)],
         "hw": M1["jobs"][0].get("hw"), "cost": M1["jobs"][0].get("cost"),
         "serial_params": M1["jobs"][0].get("serial_params"), "versions": M1["jobs"][0].get("versions"),
         "catalog": M1["catalog"]}
    buckets = sorted({j["bucket"] for j in jobs if j["bucket"]})
    now = _dt.datetime.now(_dt.timezone.utc)
    built = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    page, kv, info = render3(M, runs_uri=" and ".join("s3://%s/runs/" % b for b in buckets),
                             built=now.strftime("%Y-%m-%d %H:%M:%S UTC"), title=title)
    spec = [{"wl": b["wl"], "label": b["label"], "label_gen": b["label_gen"], "stack": b["stack"], "run": b["run"],
             "run_gen": b["run_gen"], "report": a["report"], "report_gen": g["report"], "campaign": b["campaign"]}
            for b, (a, g) in zip(blocks, pairs)]
    res = combined3check.check(kv, raw_dir, spec, files=files)
    man = {"version": 1, "kind": "combined-three", "built": built, "title": info["title"],
           "campaigns": list(dict.fromkeys(campaigns)),
           "runs": [{"campaign": j["campaign"], "workload": j["wl"], "tier": j["tier"], "label": j["label"],
                     "run": j["run"], "stack": j["stack"],
                     "system": "OS-GEN + ClickHouse" if j["label"].endswith(GEN) else "OS-OPT + ClickHouse"}
                    for a, g in pairs for j in (a, g)],
           "inputs": [{"file": reports[j["report"]]["file"], "sha256": reports[j["report"]]["sha256"]}
                      for a, g in pairs for j in (a, g)],
           "raw_files": len(files), "raw_bytes": sum(v["bytes"] for v in files.values()), "live": False,
           "check": {"values": res["checked"], "differences": len(res["diffs"]), "at": built,
                     "by": "obench.report.combined3check"}}
    note = ("<p><b>Independent check.</b> obench.report.combined3check, a second implementation that shares no code "
            "with the page's generator, recomputed every number on this page from the raw records listed below. It "
            "ran when the page was built, %s: %d values checked, %d differences.</p>") % (
        built.replace("T", " ").replace("Z", " UTC"), res["checked"], len(res["diffs"]))
    page = page.replace(CHECK_MARK, note)
    json.dumps(M)                                      # the model must be plain JSON
    return page, man, kv, M, res


def write3(campaigns, homes, out_dir, log=print, **kw) -> int:
    """Build, check, write the three-system page. 0 when written; 2 when the check found a difference."""
    import json
    page, man, kv, M, res = build3(campaigns, homes, kw.pop("raw_dir", None) or os.path.join(out_dir, "raw"),
                                   log=log, **kw)
    if res["diffs"]:
        for d in res["diffs"][:50]:
            log("combined3 check: DIFF %s" % (d,))
        log("combined3 check: %d values checked, %d differ; nothing written" % (res["checked"], len(res["diffs"])))
        return 2
    os.makedirs(out_dir, exist_ok=True)
    for name, body in (("summary.html", page), ("summary.json", json.dumps(man, indent=1, sort_keys=True) + "\n"),
                       ("page-numbers.json", json.dumps(kv, indent=0) + "\n"),
                       ("model.json", json.dumps(M, separators=(",", ":"), sort_keys=True)),
                       ("check.json", json.dumps(res, indent=1, default=str) + "\n")):
        tmp = os.path.join(out_dir, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(out_dir, name))
    log("%s (%d numbers, check %d values, 0 differences)" % (os.path.join(out_dir, "summary.html"), len(kv),
                                                            res["checked"]))
    return 0

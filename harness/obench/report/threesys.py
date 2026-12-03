# SPDX-License-Identifier: Apache-2.0
"""D-423: the three-system round report of one stack (ClickHouse, OS-OPT and OS-GEN), from the stack's two merged
reports only.

    obench report --three-system G_DIR G_GEN_DIR --out OUT

G_DIR is the merged report of job 1 (group G: OS-OPT and ClickHouse, loaded fresh), G_GEN_DIR the merged report of
job 2 (group G-GEN: OS-GEN and ClickHouse again on job 1's ClickHouse data). Each holds campaign-report.json; nothing
else is read (no run folders, no network), so the report can be built wherever the two merged reports are. OUT gets
concise.html, index.html (the full view), report-3sys.json (every figure the pages show) and check.json (the
independent check, obench.report.threesyscheck); the build stops, writing nothing, when the check finds a difference.

Which engine a job ran is read from its own document (report.osengine.doc_mode: the hardware records of its rounds).
A pair of documents is refused unless G is OPTIMIZED and G-GEN GENERAL, both are one round of the same stack, tier,
workload and campaign, and their dataset manifests are the same file (systems.datasets manifest_sha256).

Pairs:
- OS-OPT vs ClickHouse: job 1's own scoring (summary.runs[run].queries, runs[0].overall), every figure equal to G's.
- OS-GEN vs ClickHouse: job 2's own scoring, every figure equal to G-GEN's (job 2's ClickHouse).
- OS-GEN vs OS-OPT: across the two jobs, by the verdict rule of obench.stats.compare_query with the conventions of
  the D-418 combined page (combined/three.py): B = 10,000 replicates by obench.stats.boot_medians, numerator (OS-GEN)
  first, one generator seeded crc32('gen_opt:<job 2 run>:<query>'); the noise limit is max(5%, each system's
  TC-AA-01 drift p90). The replicates are drawn from the execution lists the merged reports keep (TC-SER-01 round 1,
  in execution order, 0.01 ms resolution); the ratio is the ratio of the two documents' medians. The overall interval
  is obench.stats.suite_score's (the replicates' geometric mean, same replicate index).

Query sets: a system scores a query when the query is not an unscored catalog query, the job's merged report has
its median, the job's run did not leave it out for its answers (TC-VAL-01; the job's OpenSearch system only) or for
a reason other than a failed execution, and no scored execution of it failed on that system (runs[0].serial_failures
names the system; a failed query the document does not attribute counts against both systems of its job). A pair
uses the queries scored on both of its systems; "all three" the queries scored on all three. ClickHouse in the
all-three view is job 1's (the published method); job 2's ClickHouse is the stability control (job 2 / job 1).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import zlib

import numpy as np

from .. import stats
from ..systems import GENERAL, OPTIMIZED
from .combined.three import B, PAIRS, pkey
from .osengine import doc_mode

SYS = ("ch", "opt", "gen")
SYS4 = ("ch", "opt", "gen", "ch2")
NAME = {"ch": "ClickHouse", "opt": "OS-OPT", "gen": "OS-GEN", "ch2": "ClickHouse (job 2)"}
SHORT = {"ch": "CH", "opt": "OS-OPT", "gen": "OS-GEN", "ch2": "CH job 2"}
LONG = {"ch": "ClickHouse (ClickStack tables)", "opt": "OpenSearch 3.9, Optimized engine (OS-OPT)",
        "gen": "OpenSearch 3.9, general engine (OS-GEN)", "ch2": "ClickHouse, measured again in job 2"}
JOB = {"ch": 1, "opt": 1, "gen": 2, "ch2": 2}
DOCSYS = {"ch": "ch", "opt": "os", "gen": "os", "ch2": "ch"}     # the system key in the job's own document
OUT_TEXT = {"failed": "a scored execution failed", "no_timing": "the job's merged report holds no median for it",
            "answers": "answers differed from the reference (TC-VAL-01)", "other": "left out by the job's scoring",
            "unscored": "unscored catalog query"}


# ------------------------------------------------------------------ D-453: N systems
#
# A stack's systems are its jobs in spec order: job 1 gives ClickHouse (`ch`) and its OpenSearch system (`opt`), job 2
# one more OpenSearch system (`gen`) and its ClickHouse (`ch2`), each later job k another (`os<k>`, `ch<k>`). Job k's
# ClickHouse is the stability control of job 1's (job k / job 1). The keys of jobs 1 and 2 are the three-system
# report's, so a stack of two jobs gives the same model and pages as before.

def os_key(j: int) -> str:
    return {1: "opt", 2: "gen"}.get(j, "os%d" % j)


def ch_key(j: int) -> str:
    return "ch" if j == 1 else "ch%d" % j


def layout(n: int) -> dict:
    """The system keys of a stack of n jobs: {sys (compared: ClickHouse of job 1, then each OpenSearch system),
    sys4 (sys and the ClickHouse controls), os, ctl (the controls), job {key: job}, ch_of {OpenSearch key: its job's
    ClickHouse}, docsys {key: the system key in the job's own document}, pairs [(a, b)]: each OpenSearch system
    against ClickHouse in job order, then each pair of OpenSearch systems, the later job first}."""
    oss = [os_key(j) for j in range(1, n + 1)]
    ctl = [ch_key(j) for j in range(2, n + 1)]
    job = {os_key(j): j for j in range(1, n + 1)}
    job.update({ch_key(j): j for j in range(1, n + 1)})
    pairs = [(s, "ch") for s in oss] + [(oss[k], oss[i]) for i in range(n) for k in range(i + 1, n)]
    pairs = pairs[:n] + sorted(pairs[n:], key=lambda p: (job[p[1]], job[p[0]]))
    return {"sys": ["ch"] + oss, "sys4": ["ch"] + oss + ctl, "os": oss, "ctl": ctl, "job": job,
            "ch_of": {os_key(j): ch_key(j) for j in range(1, n + 1)},
            "docsys": {k: ("ch" if k in ["ch"] + ctl else "os") for k in job}, "pairs": pairs}


def os_system(doc: dict) -> str | None:
    """D-453: the short name of a job's OpenSearch system as its merged report records it (`systems.os_system`, by
    run: the campaign job's `params.os_system`), else None."""
    rec = ((doc or {}).get("systems") or {}).get("os_system") or {}
    rs = [r.get("run_id") for r in (doc or {}).get("runs") or []]
    names = sorted({str(rec[r]) for r in rs if rec.get(r)})
    return names[0] if len(names) == 1 else None


def names(docs: list, modes: dict) -> dict:
    """{key: {name, short, long}} of every system. An OpenSearch system is named by its os_system when its job
    records one, else as today (jobs 1 and 2: OS-OPT, OS-GEN; a later job by its engine and job number)."""
    n = len(docs)
    L = layout(n)
    out = {}
    for j, d in enumerate(docs, 1):
        k = os_key(j)
        nm = os_system(d)
        gen = modes.get(k) == GENERAL
        if nm is None:
            out[k] = {"name": NAME.get(k) or "%s (job %d)" % ("OS-GEN" if gen else "OS-OPT", j),
                      "short": SHORT.get(k) or "%s job %d" % ("OS-GEN" if gen else "OS-OPT", j),
                      "long": LONG.get(k) or "OpenSearch 3.9, %s engine (%s, job %d)" % (
                          "general" if gen else "Optimized", "OS-GEN" if gen else "OS-OPT", j)}
        else:
            out[k] = {"name": nm, "short": nm, "long": "OpenSearch 3.9, %s engine (%s)" % (
                "general" if gen else "Optimized", nm)}
            if nm == NAME.get(k):
                out[k]["long"] = LONG[k]
        c = ch_key(j)
        out[c] = {"name": NAME.get(c) or "ClickHouse (job %d)" % j, "short": SHORT.get(c) or "CH job %d" % j,
                  "long": LONG.get(c) or "ClickHouse, measured again in job %d" % j}
    seen = {}
    for k in L["os"]:
        seen.setdefault(out[k]["short"], []).append(k)
    for nm, ks in seen.items():
        if len(ks) > 1:
            raise ValueError("two OpenSearch systems of the stack are both named %s (jobs %s)" % (
                nm, ", ".join(str(L["job"][k]) for k in ks)))
    return out


def _rj(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load(path: str) -> dict:
    """{doc, file, sha256, dir} of a merged report: a directory holding campaign-report.json, or the file."""
    p = os.path.join(path, "campaign-report.json") if os.path.isdir(path) else path
    with open(p, "rb") as f:
        raw = f.read()
    return {"doc": json.loads(raw), "file": os.path.abspath(p), "sha256": hashlib.sha256(raw).hexdigest(),
            "dir": os.path.dirname(os.path.abspath(p)), "group": os.path.basename(os.path.dirname(os.path.abspath(p)))}


def _run(doc):
    rs = doc.get("runs") or []
    if len(rs) != 1:
        raise ValueError("a three-system round report needs one round per job; this document has %d" % len(rs))
    return rs[0]


def _manifest(doc):
    ds = ((doc.get("systems") or {}).get("datasets") or {})
    return {t: (v or {}).get("manifest_sha256") for t, v in ds.items()}


def _workload(doc):
    ds = ((doc.get("systems") or {}).get("datasets") or {})
    w = [(v or {}).get("workload") for v in ds.values() if (v or {}).get("workload")]
    return (w[0] if w else (doc.get("workload") or {}).get("id") or "w1").upper()


def validate(d1: dict, d2: dict, *more: dict) -> dict:
    """The facts every document must share; ValueError naming every one that differs. Job 1 ran the Optimized
    engine, every later job the general engine."""
    docs = [d1, d2] + list(more)
    problems = []
    m1 = doc_mode(d1)
    ms = [doc_mode(d) for d in docs]
    if m1 != OPTIMIZED:
        problems.append("the first document (job 1) ran engine mode %s, not OPTIMIZED" % m1)
    for j, m in enumerate(ms[1:], 2):
        if m != GENERAL:
            problems.append("the %s document (job %d) ran engine mode %s, not GENERAL" % (
                {2: "second", 3: "third", 4: "fourth"}.get(j, "job %d's" % j), j, m))
    r1 = _run(d1)
    t1 = sorted(_manifest(d1))
    for d in docs[1:]:
        r2 = _run(d)
        if r1.get("stack") != r2.get("stack"):
            problems.append("stacks %s and %s differ" % (r1.get("stack"), r2.get("stack")))
        t2 = sorted(_manifest(d))
        if t1 != t2:
            problems.append("tiers %s and %s differ" % (t1, t2))
        elif _manifest(d1) != _manifest(d):
            problems.append("the dataset manifests differ (%s vs %s)" % (_manifest(d1), _manifest(d)))
        if _workload(d1) != _workload(d):
            problems.append("workloads %s and %s differ" % (_workload(d1), _workload(d)))
    ns = [(_run(d).get("record") or {}).get("name") for d in docs]
    n1 = ns[0]
    for n2 in ns[1:]:
        if n1 and n2 and n1 != n2:
            problems.append("campaigns %s and %s differ" % (n1, n2))
    if problems:
        raise ValueError(("not one OPTIMIZED and one GENERAL run of the same stack data: " if len(docs) == 2 else
                          "not one OPTIMIZED and %d GENERAL runs of the same stack data: " % (len(docs) - 1))
                         + "; ".join(problems))
    return {"tier": t1[0] if t1 else None, "stack": r1.get("stack"), "wl": _workload(d1),
            "campaign": n1 or next((n for n in ns if n), None), "manifest": _manifest(d1),
            "modes": {os_key(j): m for j, m in enumerate(ms, 1)}}


def qkey(q):
    import re
    m = re.match(r"([A-Za-z]*)(\d+)(.*)", str(q))
    return (m.group(1), int(m.group(2)), m.group(3)) if m else (str(q), 0, "")


def geo(xs):
    xs = [x for x in xs if x is not None]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


def _failed_on(r: dict) -> dict:
    """{query: {doc system: [failure records]}} of the job's failed set (runs[0].excluded.failed)."""
    failed = list((r.get("excluded") or {}).get("failed") or [])
    sf = r.get("serial_failures") or {}
    out = {}
    for q in failed:
        recs = sf.get(q) or []
        by = {}
        for f in recs:
            by.setdefault(f.get("system"), []).append({k: f.get(k) for k in ("test", "failed", "total", "kinds",
                                                                              "http", "reasons")})
        if not by:                          # the document does not say which system failed
            by = {"os": [{"test": None, "failed": None, "total": None, "kinds": None, "http": None,
                          "reasons": ["failed execution; the document does not name the system"]}], "ch": None}
            by["ch"] = by["os"]
        out[q] = by
    return out


def _job_side(doc: dict, s: str, ds: str | None = None) -> dict:
    """One system of one job: medians, execution lists, failures, scoring and drift, from its document. `ds`: the
    system key in the document (os or ch), by default the three-system key's."""
    r = _run(doc)
    run = r["run_id"]
    ds = ds or DOCSYS[s]
    mq = (doc.get("merged") or {}).get("queries") or {}
    ser = ((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-01") or {}
    med = {q: v.get(ds + "_ms") for q, v in mq.items() if v.get(ds + "_ms") is not None}
    ms, rnd = {}, {}
    for q, by in ser.items():
        rr = (((by or {}).get(ds) or {}).get("rounds") or {}).get("1") or {}
        if rr.get("ms"):
            ms[q] = list(rr["ms"])
        if rr:
            rnd[q] = {k: rr.get(k) for k in ("n", "p50", "p90", "p99", "max", "errors")}
    fo = _failed_on(r)
    return {"run": run, "med": med, "ms": ms, "rounds": rnd,
            "failed": {q: v[ds] for q, v in fo.items() if v.get(ds)},
            "answers": set((r.get("excluded") or {}).get("answers") or []) if ds == "os" else set(),
            "scored_ids": set(r.get("scored_ids") or []), "job_failed": set(fo),
            "reasons": r.get("exclusion_reasons") or {},
            "aa": (((doc.get("summary") or {}).get("runs") or {}).get(run) or {}).get("aa_drift_p90", {}).get(ds)}


def leftout(x: dict, q: str, own: bool):
    """(code, detail) when a system does not score query q, else None. `own`: the job's OpenSearch system."""
    if q in x["failed"]:
        return ("failed", x["failed"][q])
    if x["med"].get(q) is None:
        return ("no_timing", None)
    if own and q in x["answers"]:
        return ("answers", x["reasons"].get(q))
    if own and q not in x["scored_ids"] and q not in x["job_failed"]:
        return ("other", x["reasons"].get(q) or "not in the job's scored set")
    return None


def _verdict(reading: str, a: str, b: str) -> str:
    """The faster system of a pair from a merged report's reading (os = the pair's first system)."""
    return {"lower latency: os": a, "lower latency: ch": b}.get(reading, "nd")


def boot_ratio(num, den, seed):
    """B replicates of median(num) / median(den): obench.stats.boot_medians, numerator first, one generator."""
    rng = np.random.default_rng(seed)
    return stats.boot_medians([list(num)], B, rng) / stats.boot_medians([list(den)], B, rng)


def cross_pair(gen: dict, opt: dict, q: str, run2: str, thr: float, k: str = "gen_opt",
               ab: tuple = ("gen", "opt")) -> dict:
    """One OpenSearch system against another (the later job's first; OS-GEN vs OS-OPT by default) for one query: the
    compare_query rule with the D-418 seed crc32('<pair>:<job 2 run>:<query>')."""
    seed = zlib.crc32(("%s:%s:%s" % (k, run2, q)).encode())
    r = boot_ratio(gen["ms"][q], opt["ms"][q], seed)
    ratio = gen["med"][q] / opt["med"][q]
    lo, hi = float(np.percentile(r, 2.5)), float(np.percentile(r, 97.5))
    called = (lo > 1.0 or hi < 1.0) and abs(ratio - 1.0) > thr
    return {"ratio": ratio, "lo": lo, "hi": hi, "thr": thr, "seed": seed,
            "faster": (ab[0] if ratio < 1 else ab[1]) if called else "nd", "_boot": r}


def _own_pair(doc: dict, a: str, b: str, qs: list) -> tuple:
    """A job's own scoring of its OpenSearch system (a) against its ClickHouse (b): per-query and overall."""
    r = _run(doc)
    sq = (((doc.get("summary") or {}).get("runs") or {}).get(r["run_id"]) or {}).get("queries") or {}
    per = {}
    for q in qs:
        c = sq.get(q)
        if c is None:
            raise ValueError("%s: no scoring of %s in summary.runs" % (r["run_id"], q))
        per[q] = {"ratio": c["ratio"], "lo": c["lo"], "hi": c["hi"], "thr": c["threshold"],
                  "faster": _verdict(c.get("reading"), a, b)}
    ov = r.get("overall") or {}
    return per, {"geo": ov.get("geomean"), "lo": ov.get("lo"), "hi": ov.get("hi"), "n": ov.get("n")}


def _pertest(doc, t):
    return (((doc.get("tests") or {}).get("per_test") or {}).get(t)) or {}


def _sections(dl: list, rl: list, L: dict) -> dict:
    """The sections beside latency, per system, from the job each system ran in (dl, rl: each job's document and
    run, in job order; L: layout())."""
    docs = {s: dl[L["job"][s] - 1] for s in L["sys4"]}
    out = {"storage": {}, "load": {}, "load_errors": {}, "first": {}, "window": {}, "answers": {}, "settings": {}, "hw": {},
           "versions": {}, "cost": {}, "attempts": {}, "notrun": {}, "cal": {}, "gates": {}, "warmup": {},
           "serial_failures": {}, "superseded": {}, "compression": {}, "parquet": None}
    for s in L["sys4"]:
        d, ds = docs[s], L["docsys"][s]
        sto = _pertest(d, "TC-STO-01")
        out["storage"][s] = {k.split("/", 1)[1]: (v.get("rounds") or {}).get("1") for k, v in sto.items()
                             if k.startswith(ds + "/") and (v.get("rounds") or {}).get("1")}
        summ = (sto.get("summary") or {}).get("1") or {}
        tot = ((summ.get("bytes") or {}).get(ds + "_disk") or {}).get("total")
        out["storage"][s] = {"targets": out["storage"][s], "total_bytes": tot}
        if any(x[0] == ds for x in sto.get("append_only") or []):     # D-446: an append-only load of this system
            out["storage"][s]["append_only"] = sorted(int(x[1]) for x in sto["append_only"] if x[0] == ds)
        if any(x[0] == ds for x in sto.get("append_only_job") or []):     # D-458: the job's own setting (D-455)
            out["storage"][s]["append_only_job"] = sorted(int(x[1]) for x in sto["append_only_job"] if x[0] == ds)
        comp = (summ.get("compression") or {}).get(ds)
        if comp is not None and s in L["sys"]:
            out["compression"][s] = comp
        if out["parquet"] is None and (summ.get("bytes") or {}).get("parquet"):
            out["parquet"] = summ["bytes"]["parquet"]
        ing = _pertest(d, "TC-ING-01").get(ds) or {}
        r1 = (ing.get("rounds") or {}).get("1")
        out["load"][s] = None if not r1 else {
            "rows": r1.get("rows"), "seconds": r1.get("seconds"), "rows_per_s": r1.get("rows_per_s"),
            "timings": (ing.get("timings") or {}).get("1")}
        # every load error of every attempt, read whether or not the load has a result (a failed load has none):
        # the current attempt's (D-176) and those of each earlier attempt of a load unit rerun in place (D-427)
        out["load_errors"][s] = {"current": ing.get("load_errors") or {}, "earlier": ing.get("load_errors_earlier") or {},
                                 # D-437: a rerun's load-setting override, per round; D-458: an OpenSearch load's only
                                 # (every override key is an OpenSearch loader setting)
                                 "override": {r: v["loader_override"] for r, v in (ing.get("rounds") or {}).items()
                                              if (v or {}).get("loader_override") and ds == "os"},
                                 # D-448: a request the load's own records do not show applied
                                 "not_applied": {r: v["loader_override_not_applied"]
                                                 for r, v in (ing.get("rounds") or {}).items()
                                                 if (v or {}).get("loader_override_not_applied") and ds == "os"}}
        jsrc = {r: "job" for r, v in (ing.get("rounds") or {}).items()
                if (v or {}).get("loader_override_source") == "job" and ds == "os"}
        if jsrc:                                # D-458: only for a job's own override (D-455)
            out["load_errors"][s]["override_source"] = jsrc
        f = _pertest(d, "TC-SER-02")
        out["first"][s] = {q: (((v or {}).get(ds) or {}).get("rounds") or {}).get("1") for q, v in f.items()
                           if (((v or {}).get(ds) or {}).get("rounds") or {}).get("1") is not None}
        w = (_pertest(d, "TC-WIN-01").get("points") or {})
        out["window"][s] = {q: ((v or {}).get(ds) or {}).get("1") for q, v in w.items()
                            if ((v or {}).get(ds) or {}).get("1")}
        cal = (_pertest(d, "TC-CAL-01").get(ds) or {}).get("rounds", {}).get("1")
        out["cal"][s] = {k: cal.get(k) for k in ("p50", "p90", "p99", "n")} if cal else None
    for j, (d, run) in enumerate(zip(dl, rl), 1):
        r = _run(d)
        sysd = d.get("systems") or {}
        out["answers"][j] = {t: (_pertest(d, t).get("1") or None) for t in ("TC-VAL-01", "TC-VAL-02")}
        out["settings"][j] = ((sysd.get("os_cluster_settings") or {}).get(run) or {}).get("settings") or (
            ((((sysd.get("os_cluster_settings") or {}).get(run) or {}).get("timed") or {}).get("start")) or {})
        out["hw"][j] = (sysd.get("hardware") or {}).get(run) or {}
        out["versions"][j] = (sysd.get("versions") or {}).get(run) or {}
        out["cost"][j] = ((d.get("tests") or {}).get("cost") or {}).get("1")
        out["attempts"][j] = r.get("attempts") or []
        out["notrun"][j] = [x.get("test") for x in (d.get("tests") or {}).get("not_run") or []]
        out["gates"][j] = ((d.get("tests") or {}).get("gates") or {}).get("counts")
        out["warmup"][j] = r.get("warmup_failures") or {}
        out["serial_failures"][j] = r.get("serial_failures") or {}
        out["superseded"][j] = (d.get("tests") or {}).get("superseded") or []
        rr = (d.get("tests") or {}).get("reruns") or []
        if rr:                  # D-462: only when a unit of the job was rerun, so other models are unchanged
            out.setdefault("reruns", {})[j] = rr
    return out


# ------------------------------------------------------------------ D-431, D-432, D-434

ROWS_SHOWN = 10        # differing rows shown per literal set in a query's detail view
BUILDER_FILES = ("threesys.py", "threesys_page.py", "threesys_detail.py", "threesyscheck.py")


def builder_version() -> str:
    """D-434: the sha256 of the three-system builder's own source files (in this order): a report built by other
    code is built again."""
    h = hashlib.sha256()
    here = os.path.dirname(os.path.abspath(__file__))
    for f in BUILDER_FILES:
        p = os.path.join(here, f)
        h.update(f.encode() + b"\0")
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                h.update(fh.read())
        h.update(b"\0")
    return h.hexdigest()


def evidence_files(R: dict) -> list:
    """The answer evidence files of a merged report directory (evidence.json lists them, D-121)."""
    idx = os.path.join(R["dir"], "evidence.json")
    if not os.path.isfile(idx):
        return []
    return [os.path.join(R["dir"], f["file"]) for f in _rj(idx).get("files") or []
            if f.get("file") and os.path.isfile(os.path.join(R["dir"], f["file"]))]


def evidence(R: dict) -> dict:
    """{query: [literal set]} of a job's answer checks (TC-VAL-01, TC-VAL-02): the texts sent, the literals, the
    outcome and reason, each side's status, HTTP status, rows and bytes, and the first ROWS_SHOWN differing rows with
    their per-column marks. Empty when the directory holds no evidence."""
    out = {}
    for p in evidence_files(R):
        for x in _rj(p).get("sets") or []:
            rec = x.get("record") or {}
            rows = [r for r in rec.get("rows_shown") or [] if set(str(r.get("cls") or "")) - {"=", "*"}]
            out.setdefault(x.get("qid"), []).append({
                "test": x.get("test"), "set": x.get("literal_set"), "literals": x.get("literals") or {},
                "outcome": x.get("outcome"), "reason": x.get("reason") or "",
                "g13": (x.get("g13") or {}).get("reason") or "",
                "texts": {k: (x.get("texts") or {}).get(k) for k in ("os", "ch")},
                "side": {k: {f: (x.get(k) or {}).get(f) for f in ("status", "http_status", "n_rows", "n_bytes",
                                                                 "error")} for k in ("os", "ch")},
                "columns": rec.get("columns") or [], "differing_rows": rec.get("differing_rows"),
                "rows": rows[:ROWS_SHOWN], "raw_page": x.get("raw_page")})
    for q in out:
        out[q].sort(key=lambda y: (str(y["test"]), int(y["set"] or 0)))
    return out


def raw_pages(R: dict) -> dict:
    """{query: raw response page file} beside a merged report (D-130)."""
    out = {}
    for f in sorted(os.listdir(R["dir"])):
        m = re.match(r"^raw-([A-Za-z0-9]+)\.html$", f)
        if m:
            out[m.group(1)] = f
    return out


SECRET = re.compile(r"(?i)(password|passwd|secret|token|credential|access_key|private_key|session_key)")


def withhold(x):
    """A copy of a record with every value under a key that may carry a secret replaced by 'withheld'."""
    if isinstance(x, dict):
        return {k: ("withheld" if SECRET.search(str(k)) else withhold(v)) for k, v in x.items()}
    if isinstance(x, list):
        return [withhold(v) for v in x]
    return x


def schema_root() -> str:
    """The code tree's schemas/ folder (the repository root beside harness/)."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "schemas")


def schema_files(docs: dict) -> list:
    """D-431: every schema file a job recorded (systems.schemas.run_schema_files, its sha256 at the run), each
    compared with the code tree's file of the same path: [{path, sha256, jobs, status, text}]. status: 'match'
    (text is the file), 'differs' (the code tree's sha256 is given, the text is not shown), 'missing'."""
    rec = {}
    for j, d in docs.items():
        files = ((((d.get("systems") or {}).get("schemas") or {}).get("run_schema_files") or {}).get("files")) or {}
        for p, h in files.items():
            rec.setdefault((p, h), []).append(j)
    root = schema_root()
    out = []
    for (p, h), jobs in sorted(rec.items()):
        f = os.path.normpath(os.path.join(root, p))
        ent = {"path": p, "sha256": h, "jobs": jobs, "status": "missing", "text": None, "tree_sha256": None}
        if os.path.isfile(f) and os.path.commonpath([os.path.abspath(f), os.path.abspath(root)]) == \
                os.path.abspath(root):
            with open(f, "rb") as fh:
                raw = fh.read()
            ent["tree_sha256"] = hashlib.sha256(raw).hexdigest()
            if ent["tree_sha256"] == h:
                ent["status"], ent["text"] = "match", raw.decode("utf-8", "replace")
            else:
                ent["status"] = "differs"
        out.append(ent)
    return out


def appendix(R1: dict, R2: dict, *more: dict) -> dict:
    """D-431: the versions and the configuration of each system as each job's merged report recorded them."""
    docs = {j: R["doc"] for j, R in enumerate([R1, R2] + list(more), 1)}
    out = {"jobs": {}, "schema_files": schema_files(docs)}
    for j, d in docs.items():
        r0 = _run(d)
        run = r0["run_id"]
        sysd = d.get("systems") or {}
        tier = sorted((sysd.get("datasets") or {}))
        ds = ((sysd.get("datasets") or {}).get(tier[0]) if tier else None) or {}
        live = ((sysd.get("os_live") or {}).get(run)) or {}
        chl = (((sysd.get("schemas") or {}).get("ch_live") or {}).get(run)) or {}
        setup = ((d.get("setup") or [{}])[0].get("values") or {})
        out["jobs"][j] = withhold({
            "run": run, "code_hash": (r0.get("record") or {}).get("code_hash"),
            "spec_hash": (r0.get("record") or {}).get("spec_hash"), "plan": r0.get("plan"),
            "service_software": r0.get("service_software"),
            "versions": (sysd.get("versions") or {}).get(run) or {},
            "identity": (sysd.get("os_identity") or {}).get(run) or {},
            "hardware": (sysd.get("hardware") or {}).get(run) or {},
            "ec2_hosts": [{k: h.get(k) for k in ("role", "instance_type", "az", "az_id")}     # ids: the full
                          for h in (sysd.get("ec2_hosts") or {}).get(run) or []],          # two-system report
            "dataset": {k: ds.get(k) for k in ("manifest_sha256", "generator", "generator_version", "seed",
                                               "workload", "tier", "rows", "window")},
            "domain": live.get("domain") or {}, "captured_at": live.get("captured_at"),
            "indices": {i: {k: v.get(k) for k in ("settings", "mapping", "primaries", "replicas", "docs",
                                                  "store_bytes")} for i, v in (live.get("indices") or {}).items()},
            "os_setup": {k: setup.get("os", {}).get(k) for k in ("sort", "afm", "afm_cluster")},
            "logs_layout": (sysd.get("os_logs_layout") or {}).get(run) or {},
            "caches": (sysd.get("caches") or {}).get(run) or {},
            "ch_tables": (setup.get("ch") or {}).get("tables") or {},
            "ch_cluster": (setup.get("ch") or {}).get("cluster") or {},
            "ch_nodes": [{k: n.get(k) for k in ("node", "version", "timezone", "ddl_sha256",
                                                "server_settings_changed", "merge_tree_settings_changed",
                                                "settings_changed")} for n in chl.get("nodes") or []],
            "ch_query_settings": {t: (v or {}).get("settings") for t, v in (setup.get("perquery") or {}).items()},
            "loader": {s: (v or {}).get("loader") for s, v in (r0.get("ingest") or {}).items()},
            "serial_params": (d.get("tests") or {}).get("serial_params") or {},
            "protocol": {k: (setup.get("protocol") or {}).get(k) for k in ("serial_params", "literal_sets",
                                                                           "concurrent")},
            "connections": (d.get("tests") or {}).get("connections") or {}})
    return out


def _spread_of(vals: dict) -> dict:
    """A ClickHouse control over its queries {query: job k / job 1}: count, geometric mean, the largest change and
    its query, the median change."""
    sp = list(vals)
    lrs = sorted(abs(math.log(vals[q])) for q in sp)
    worst = max(sp, key=lambda q: abs(math.log(vals[q]))) if sp else None
    return {"n": len(sp), "geo": geo([vals[q] for q in sp]), "worst": worst,
            "max": vals[worst] if worst else None,
            "med_change": (math.exp(float(np.median(lrs))) - 1) if lrs else None}


def _spread95(Q, cand, c="ch2") -> dict:
    """D-441: the ClickHouse control on P95: job k / job 1 per query, as the median control is."""
    f = "spread95" if c == "ch2" else "spread95_" + c
    return _spread_of({q: Q[q][f] for q in cand if Q[q].get(f) is not None})


PAIR_SIDES = {"opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch2"), "gen_opt": ("gen", "opt")}


def p95_seed(k: str, run2: str, q: str) -> int:
    """D-441: the bootstrap seed of a pair's P95 ratio for one query."""
    return zlib.crc32(("p95:%s:%s:%s" % (k, run2, q)).encode())


def p95_block(Q: dict, pairs: dict, cand: list, scored: dict, three: list, run2: str, sides=None, ctl=("ch2",)) -> None:
    """D-441: the numbers the pages show. Per query and system the P95 of its timed executions (obench.stats.p95)
    and their count; per pair and query the P95 ratio (first system over second, ClickHouse of job 2 in OS-GEN vs
    CH) with a 95% interval from B bootstrap replicates of each side's P95 (obench.stats.boot_quantile, numerator
    first, one generator seeded p95_seed); per pair the geometric mean of the P95 ratios over the pair's queries
    with the interval of the replicates' geometric mean (as obench.stats.suite_score); per system the geometric
    mean of the P95s over the queries scored on all three; the ClickHouse control as job 2 / job 1 P95. Verdicts,
    counts and the stored scores stay on medians."""
    for q, x in Q.items():
        x["p95"] = {s: (stats.p95(v) if v else None) for s, v in x["ms"].items()}
        x["nx"] = {s: len(v or []) for s, v in x["ms"].items()}
    for k, P in pairs.items():
        a, b = (sides or PAIR_SIDES)[k]
        logs = []
        for q in P["queries"]:
            num, den = Q[q]["ms"].get(a), Q[q]["ms"].get(b)
            if not num or not den:
                raise ValueError("%s %s: no execution list for its P95" % (k, q))
            rng = np.random.default_rng(p95_seed(k, run2, q))
            r = stats.boot_quantile([list(num)], stats.P95, B, rng) / stats.boot_quantile([list(den)], stats.P95, B,
                                                                                            rng)
            Q[q]["cmp"][k]["p95"] = {"ratio": stats.p95(num) / stats.p95(den), "lo": float(np.percentile(r, 2.5)),
                                     "hi": float(np.percentile(r, 97.5)), "seed": p95_seed(k, run2, q)}
            logs.append(np.log(r))
        if logs:
            g = np.exp(np.vstack(logs).mean(axis=0))
            P["p95"] = {"geo": geo([Q[q]["cmp"][k]["p95"]["ratio"] for q in P["queries"]]),
                        "lo": float(np.percentile(g, 2.5)), "hi": float(np.percentile(g, 97.5))}
        else:
            P["p95"] = {"geo": None, "lo": None, "hi": None}
    for q, x in Q.items():
        for c in ctl:
            f = "spread" if c == "ch2" else "spread_" + c
            if x.get(f) is not None:
                x[f.replace("spread", "spread95")] = x["p95"][c] / x["p95"]["ch"]


def build_model(R1: dict, R2: dict, *more: dict) -> dict:
    """Every figure of the N-system report, from the stack's loaded documents in job order (load())."""
    Rs = [R1, R2] + list(more)
    dl = [R["doc"] for R in Rs]
    n = len(Rs)
    L = layout(n)
    meta = validate(*dl)
    rl = [_run(d)["run_id"] for d in dl]
    run1, run2 = rl[0], rl[1]
    J = L["job"]
    X = {s: _job_side(dl[J[s] - 1], s, L["docsys"][s]) for s in L["sys4"]}
    cat = dl[0].get("catalog") or {}
    unsc = set()
    for d in dl:
        unsc |= set((d.get("catalog") or {}).get("unscored") or {})
    allq = set()
    for s in L["sys4"]:
        allq |= set(X[s]["med"]) | set(X[s]["ms"]) | set(X[s]["failed"])
    allq = sorted(allq, key=qkey)
    cand = [q for q in allq if q not in unsc]
    left = {s: {} for s in L["sys4"]}
    for s in L["sys4"]:
        for q in cand:
            lo = leftout(X[s], q, s in L["os"])
            if lo:
                left[s][q] = list(lo)
    scored = {s: [q for q in cand if q not in left[s]] for s in L["sys4"]}
    # each job's own pair set is its document's: check that the rule above gives it
    for j, d in enumerate(dl, 1):
        a, b = os_key(j), ch_key(j)
        r = _run(d)
        own = [q for q in (r.get("scored_ids") or []) if q not in unsc
               and q not in set((r.get("excluded") or {}).get("failed") or [])
               and q not in set((r.get("excluded") or {}).get("answers") or [])]
        mine = [q for q in cand if q in scored[a] and q in scored[b]]
        if sorted(own, key=qkey) != mine:
            raise ValueError("job %d: the pair's queries %s differ from the document's scored set %s" % (
                j, mine, sorted(own, key=qkey)))
    # a pair (a, b) and the systems it compares: an OpenSearch system against its own job's ClickHouse
    sides = {pkey((a, b)): (a, L["ch_of"][a] if b == "ch" else b) for a, b in L["pairs"]}
    pq = {k: [q for q in cand if q in scored[a] and q in scored[b]] for k, (a, b) in sides.items()}
    three = [q for q in cand if all(q in scored[s] for s in L["sys"])]
    per, own_ov = {}, {}
    for j, d in enumerate(dl, 1):
        k = pkey((os_key(j), "ch"))
        per[k], own_ov[k] = _own_pair(d, os_key(j), "ch", pq[k])
    for a, b in L["pairs"]:
        k = pkey((a, b))
        if b == "ch":
            continue
        thr = max([stats.TIE_MIN] + [x for x in (X[a]["aa"], X[b]["aa"]) if x is not None])
        missing = [q for q in pq[k] if not X[a]["ms"].get(q) or not X[b]["ms"].get(q)]
        if missing:
            raise ValueError("no execution list in TC-SER-01 round 1 for %s" % missing)
        per[k] = {q: cross_pair(X[a], X[b], q, run2, thr, k, (a, b)) for q in pq[k]}
    pairs = {}
    for (a, b) in L["pairs"]:
        k = pkey((a, b))
        qs = pq[k]
        P = {"a": a, "b": b, "n": len(qs), "queries": qs, "geo": geo([per[k][q]["ratio"] for q in qs]),
             "count": {v: sum(1 for q in qs if per[k][q]["faster"] == v) for v in (a, b, "nd")}}
        if b == "ch":
            j = J[a]
            ov = own_ov[k]
            bb = sides[k][1]
            nm = "OS-OPT" if j == 1 else ("OS-GEN" if j == 2 else a)
            P.update(lo=ov["lo"], hi=ov["hi"], thr=max([stats.TIE_MIN] + [x for x in (X[a]["aa"], X[bb]["aa"])
                                                                           if x is not None]),
                     source="job %d's own scoring (report %s)" % (j, "G" if j == 1 else (
                         "G-GEN" if j == 2 else Rs[j - 1]["group"])))
            if ov["n"] != len(qs) or abs(P["geo"] - ov["geo"]) > 1e-9 * ov["geo"]:
                raise ValueError("%s vs ClickHouse: %d queries, %s; job %d's overall %s over %s" % (
                    nm, len(qs), P["geo"], j, ov["geo"], ov["n"]))
            P["geo"] = ov["geo"]               # the document's own figure (equal to the recomputed one)
        else:
            if qs:
                gb = np.exp(np.vstack([np.log(per[k][q]["_boot"]) for q in qs]).mean(axis=0))
                P.update(lo=float(np.percentile(gb, 2.5)), hi=float(np.percentile(gb, 97.5)))
            else:
                P.update(lo=None, hi=None)
            P.update(thr=max([stats.TIE_MIN] + [x for x in (X[a]["aa"], X[b]["aa"]) if x is not None]),
                     source="across the two jobs (the D-418 rule and seeds)" if (a, b) == ("gen", "opt") else
                     "across jobs %d and %d (the D-418 rule, seeds of job 2's run)" % (J[b], J[a]))
        pairs[k] = P
    for a, b in L["pairs"]:
        if b != "ch":
            for q in per[pkey((a, b))]:
                per[pkey((a, b))][q].pop("_boot")
    cats = cat.get("categories") or {}
    titles = cat.get("titles") or {}
    Q = {}
    for q in allq:
        Q[q] = {"q": q, "title": titles.get(q), "cats": list(cats.get(q) or []), "unscored": q in unsc,
                "med": {s: X[s]["med"].get(q) for s in L["sys4"]},
                "rounds": {s: X[s]["rounds"].get(q) for s in L["sys4"]},
                "ms": {s: X[s]["ms"].get(q) for s in L["sys4"]},                # D-432: every timed execution
                "out": {s: left[s][q][0] for s in L["sys4"] if q in left[s]},
                "cmp": {k: per[k][q] for k in per if q in per[k]}}
        for c in L["ctl"]:
            if q in scored["ch"] and q in scored[c]:
                Q[q]["spread" if c == "ch2" else "spread_" + c] = X[c]["med"][q] / X["ch"]["med"][q]
    spreads = {c: _spread_of({q: Q[q]["spread" if c == "ch2" else "spread_" + c] for q in cand
                              if Q[q].get("spread" if c == "ch2" else "spread_" + c) is not None})
               for c in L["ctl"]}
    p95_block(Q, pairs, cand, scored, three, run2, sides, L["ctl"])   # D-441: the numbers the pages show
    level = [c for c in (cat.get("order") or []) if c.startswith("lvl")]
    nms = names(dl, meta["modes"])
    M = {"version": 1, "kind": "three-system-round" if n == 2 else "multi-system-round", **meta,
         "runs": {os_key(j): r for j, r in enumerate(rl, 1)},
         "groups": {os_key(j): R["group"] for j, R in enumerate(Rs, 1)},
         "inputs": [{"job": j, "group": R["group"], "file": os.path.basename(R["file"]), "sha256": R["sha256"],
                     "run": rl[j - 1], "engine_mode": meta["modes"][os_key(j)]} for j, R in enumerate(Rs, 1)],
         "labels": {os_key(j): ((d.get("systems") or {}).get("hardware") or {}).get(rl[j - 1], {}).get(
             "os", {}).get("label") for j, d in enumerate(dl, 1)},
         "plans": {os_key(j): _run(d).get("plan") for j, d in enumerate(dl, 1)},
         "queries": Q, "order": allq, "cand": cand, "scored": scored, "three": three, "pairs": pairs,
         "left": left, "aa": {s: X[s]["aa"] for s in L["sys4"]},
         "gm": {s: geo([X[s]["med"][q] for q in three]) for s in L["sys"]},
         "gm95": {s: geo([Q[q]["p95"][s] for q in three]) for s in L["sys"]},                    # D-441
         "spread95": _spread95(Q, cand),
         "spread": spreads.get("ch2"), "levels": [[c, (cat.get("labels") or {}).get(c, c)] for c in level],
         "unscored": sorted(unsc, key=qkey),
         "serial_params": ((dl[0].get("tests") or {}).get("serial_params"))}
    if n > 2:                                  # D-453: the stack's systems, their names and pairs
        M.update(nsys=n + 1, systems=L, names=nms, sides={k: list(v) for k, v in sides.items()},
                 spreads=spreads, spreads95={c: _spread95(Q, cand, c) for c in L["ctl"]})
    elif any(nms[k]["short"] != SHORT[k] for k in L["os"]):
        M["names"] = nms                       # D-453: a two-job stack whose jobs record os_system names
    M.update(_sections(dl, rl, L))
    M["evidence"] = {j: evidence(R) for j, R in enumerate(Rs, 1)}          # D-432
    M["raw_pages"] = {j: raw_pages(R) for j, R in enumerate(Rs, 1)}
    M["appendix"] = appendix(*Rs)                                          # D-431
    M["builder"] = builder_version()                                       # D-434
    json.dumps(M)
    return M


def model_file(M: dict) -> str:
    """The model file of a report: report-3sys.json for three systems, report-<N>sys.json for N."""
    return "report-%dsys.json" % int(M.get("nsys") or 3)


def write(g_dir: str, gen_dir: str, out: str, log=print, more=()) -> int:
    """Build, check and write both views; 0 when written, 2 when the check found a difference (nothing written).
    `more`: the merged report directories of the stack's later jobs (job 3, ...), in job order."""
    from . import threesys_page, threesyscheck
    import datetime as _dt
    Rs = [load(g_dir), load(gen_dir)] + [load(x) for x in more]
    M = build_model(*Rs)
    built = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    M["built"] = built
    pages, kv = threesys_page.render(M)
    res = threesyscheck.check(pages, *[R["file"] for R in Rs])
    if res["differences"]:
        for d in res["diffs"][:50]:
            log("three-system check: DIFF %s" % (d,))
        log("three-system check: %d values checked, %d differ; nothing written" % (res["values"],
                                                                                  res["differences"]))
        return 2
    note = threesys_page.check_note(res, built, len(Rs))
    os.makedirs(out, exist_ok=True)
    M["check"] = {"values": res["values"], "differences": res["differences"], "at": built,
                  "by": "obench.report.threesyscheck"}
    M["numbers"] = kv
    for name, body in (("concise.html", pages["concise"].replace(threesys_page.CHECK_MARK, note)),
                       ("index.html", pages["full"].replace(threesys_page.CHECK_MARK, note)),
                       (model_file(M), json.dumps(M, indent=1, sort_keys=True, default=str) + "\n"),
                       ("check.json", json.dumps(res, indent=1, default=str) + "\n")):
        tmp = os.path.join(out, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(out, name))
    log("%s and %s (%d numbers; check: %d values, 0 differences)" % (
        os.path.join(out, "concise.html"), os.path.join(out, "index.html"), len(kv), res["values"]))
    return 0


def write_n(dirs: list, out: str, log=print) -> int:
    """D-453: the report of a stack of len(dirs) jobs (merged report directories in job order)."""
    if len(dirs) < 2:
        raise ValueError("a multi-system report needs at least two jobs, got %d" % len(dirs))
    return write(dirs[0], dirs[1], out, log=log, more=tuple(dirs[2:]))


def main(argv) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --three-system",
                                 description="multi-system round report of one stack from its merged reports "
                                             "(G, G-GEN, then each later job's), in job order")
    ap.add_argument("--three-system", nargs="+", required=True, metavar="G_DIR")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        if len(a.three_system) < 2:
            ap.error("--three-system needs the merged reports of at least two jobs")
        return write_n(a.three_system, a.out)
    except ValueError as ex:
        print("obench report --three-system: %s" % ex)
        return 2

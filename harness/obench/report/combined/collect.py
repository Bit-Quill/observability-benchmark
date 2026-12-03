# SPDX-License-Identifier: Apache-2.0
"""The combined summary's data from the raw unit records (D-406).

For each run: the counted attempt of each unit (`manifest.json` `current`) and its `requests.parquet` and
`result.json`, read from a local copy of `runs/<stack>/conductor/<run>/` (`Raw`, which can fill itself from the data
bucket first). Every file read is recorded with its size and SHA-256. Each unit's own `result.json` is checked
against the executions recomputed from its `requests.parquet`; a difference stops the build.

Bootstrap: B = 10,000 percentile intervals with the run's own seeds (the query's index in the scoring's order, scored
queries first; obench.stats.boot_medians, as the run's scoring used it), and the decile differences with a second
2,000-resample bootstrap seeded with crc32("<run>:<query>").
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import zlib

import numpy as np

from ... import stats

B = 10000
SYS = {"os": "os", "ch": "cs"}          # unit suffix of each system (ClickHouse runs the ClickStack schema: "-cs")
# the raw files the page reads: run-level records, each unit's manifest, and each attempt's result and executions
WANT = re.compile(r"^(?:[a-z0-9_.-]+\.json|r1-[A-Za-z0-9-]+/manifest\.json|"
                  r"r1-[A-Za-z0-9-]+/a[0-9]+/(?:result\.json|requests\.parquet))$")
RUN_FILES = ("run.json", "versions.lock.json", "dataset-summary.json", "state.json", "os-query-settings.json")


class Raw:
    """A local copy of the runs prefix (<root>/<stack>/conductor/<run>/...). rd() records each file it reads."""

    def __init__(self, root: str):
        self.root = root
        self.used = {}

    def path(self, *p) -> str:
        return os.path.join(self.root, *p)

    def exists(self, *p) -> bool:
        return os.path.exists(self.path(*p))

    def rd(self, p: str) -> bytes:
        with open(p, "rb") as f:
            b = f.read()
        self.used[os.path.relpath(p, self.root)] = {"bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()}
        return b

    def jload(self, p: str):
        return json.loads(self.rd(p))

    def fill(self, bucket: str, stack: str, run: str, s3=None, log=print) -> int:
        """Download the files the page reads from s3://<bucket>/runs/<stack>/conductor/<run>/ that are not here yet
        (read-only on the bucket). Returns the number of files fetched."""
        if s3 is None:
            import boto3
            s3 = boto3.client("s3")
        pre = "runs/%s/conductor/%s/" % (stack, run)
        n = 0
        for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=pre):
            for o in pg.get("Contents", []):
                rel = o["Key"][len(pre):]
                if not WANT.match(rel):
                    continue
                dst = self.path(stack, "conductor", run, rel)
                if os.path.exists(dst) and os.path.getsize(dst) == o["Size"]:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + ".tmp"
                s3.download_file(bucket, o["Key"], tmp)
                os.replace(tmp, dst)
                n += 1
        log("raw %s/%s: %d files fetched" % (stack, run, n))
        return n


def unit_dir(raw: Raw, run_dir, unit):
    """(dir of the attempt that counts, manifest): the manifest's `current` attempt."""
    m = raw.jload(os.path.join(run_dir, unit, "manifest.json"))
    return os.path.join(run_dir, unit, "a%d" % m["current"]), m


def requests(raw: Raw, d):
    import pyarrow.parquet as pq
    t = pq.read_table(io.BytesIO(raw.rd(os.path.join(d, "requests.parquet")))).to_pylist()
    return sorted(t, key=lambda r: (r["t_start_ns"] or 0))


def pcts(v):
    a = np.asarray(v, float)
    if not a.size:
        return None
    q = np.percentile(a, [10, 20, 25, 30, 40, 50, 60, 70, 75, 80, 90, 95, 99])
    return {"n": int(a.size), "p50": float(np.median(a)), "p90": float(q[10]), "p95": float(q[11]),
            "p99": float(q[12]), "p25": float(q[2]), "p75": float(q[8]), "min": float(a.min()), "max": float(a.max()),
            "mean": float(a.mean()), "dec": [float(x) for x in (q[0], q[1], q[3], q[4], q[5], q[6], q[7], q[9], q[10])]}


def boot(os_ms, ch_ms, seed, dseed):
    """The run's own scoring bootstrap, reproduced: rng = default_rng(seed), B replicates of each system's median
    by obench.stats.boot_medians. The ratio interval equals the report's; the difference interval comes from the
    same replicates. Decile differences: a second percentile bootstrap (seed crc32('<run>:<query>'))."""
    rng = np.random.default_rng(seed)
    bo, bc = stats.boot_medians([list(os_ms)], B, rng), stats.boot_medians([list(ch_ms)], B, rng)
    rat, dif = bo / bc, bo - bc
    a, c = np.asarray(os_ms, float), np.asarray(ch_ms, float)
    r2 = np.random.default_rng(dseed)
    ia = r2.integers(0, a.size, size=(2000, a.size))
    ic = r2.integers(0, c.size, size=(2000, c.size))
    dq = [10, 20, 30, 40, 50, 60, 70, 80, 90]
    dd = np.percentile(a[ia], dq, axis=1) - np.percentile(c[ic], dq, axis=1)

    def lo(x):
        return float(np.percentile(x, 2.5))

    def hi(x):
        return float(np.percentile(x, 97.5))
    return {"ratio_lo": lo(rat), "ratio_hi": hi(rat), "diff_lo": lo(dif), "diff_hi": hi(dif),
            "p_os_slower": float(np.mean(dif > 0)), "seed": seed,
            "dec_diff_lo": [lo(dd[i]) for i in range(9)], "dec_diff_hi": [hi(dd[i]) for i in range(9)],
            "ratio_q": [float(x) for x in np.percentile(rat, np.linspace(2.5, 97.5, 41))],
            "diff_q": [float(x) for x in np.percentile(dif, np.linspace(2.5, 97.5, 41))]}


class Mismatch(Exception):
    """A unit's result.json disagrees with its own requests.parquet."""


def serial(raw: Raw, run_dir, test, side):
    d, m = unit_dir(raw, run_dir, "r1-%s-%s" % (test, SYS[side]))
    res = raw.jload(os.path.join(d, "result.json"))
    out = {}
    for r in requests(raw, d):
        q = r["qid"]
        x = out.setdefault(q, {"hot": [], "fail": [], "warm": 0, "warm_fail": [], "first": None})
        ok = r["status"] == "ok"
        lat = r["latency_ms"]
        if r["purpose"] in ("hot",):
            if ok:
                x["hot"].append(lat)
            else:
                x["fail"].append({"status": r["status"], "http": r["http_status"], "ms": round(lat or 0, 1),
                                  "new_conn": r["new_conn"], "err": (r["error"] or "")[:1500]})
        elif r["purpose"] == "warmup":
            x["warm"] += 1
            if not ok:
                x["warm_fail"].append({"status": r["status"], "http": r["http_status"], "ms": round(lat or 0, 1)})
        elif r["purpose"] == "first_run":
            x["first"] = {"ms": lat, "status": r["status"],
                          "http": r["http_status"], "err": (r["error"] or "")[:300]}
    # cross-check against the unit's own result.json
    for q, v in (res.get("queries") or {}).items():
        if test == "TC-SER-02":
            if v.get("status") == "ok" and out[q]["first"]["ms"] != v["ms"]:
                raise Mismatch("%s %s %s first run" % (run_dir, test, q))
        else:
            hot = list(v.get("hot") or [])
            if sorted(hot) != sorted(out[q]["hot"]):
                raise Mismatch("%s %s %s %s hot list" % (run_dir, test, side, q))
            if int(v.get("errors") or 0) != len(out[q]["fail"]):
                raise Mismatch("%s %s %s %s errors %s" % (run_dir, test, side, q, v.get("errors")))
    return out, {"attempt": m["current"], "attempts": len(m["attempts"]),
                 "started": m["attempts"][-1].get("started"), "ended": m["attempts"][-1].get("ended")}


def attempts(raw: Raw, run_dir, unit):
    """Every attempt of a unit: [{attempt, current, status, ..., result}]."""
    m = raw.jload(os.path.join(run_dir, unit, "manifest.json"))
    out = []
    for a in m["attempts"]:
        p = os.path.join(run_dir, unit, "a%d" % a["attempt"], "result.json")
        out.append({"attempt": a["attempt"], "current": a["attempt"] == m["current"], "status": a.get("status"),
                    "gates_failed": a.get("gates_failed"), "error": a.get("error"), "started": a.get("started"),
                    "ended": a.get("ended"), "superseded": a.get("superseded"),
                    "result": raw.jload(p) if os.path.exists(p) else None})
    return out


STO_KEYS = ("bytes", "bytes_on_disk", "bytes_per_row", "docs_count", "rows", "data_compressed_bytes",
            "data_uncompressed_bytes", "secondary_indices_compressed_bytes", "segments")
# the identity of each stored table, kept beside the sizes for the re-read on the clusters (--live)
STO_IDENT = ("index", "alias", "table", "creation_date", "pri", "rep", "docs_deleted", "health", "parts",
             "pri_store_bytes", "store_bytes", "members")


def sto_target(side: str, v: dict) -> dict:
    """The size fields of one stored table; D-467: an OpenSearch table's `bytes` is its live segments (the record's
    own `bytes` is the store in records before D-467), as ClickHouse's is its active parts."""
    out = {k: v.get(k) for k in STO_KEYS}
    if side == "os":
        from ...loaders.sizes import os_counted_bytes
        out["bytes"] = os_counted_bytes(v)
    return out


def identity(sto: list) -> dict:
    """The counted storage attempt's identity of each table (index, creation, shards, rows, parts, segments) and
    cluster shape, with the reasons earlier attempts were superseded."""
    cur = [a for a in sto if a["current"]][0]
    res = cur["result"] or {}
    return {"read_at": res.get("read_at"), "cluster": res.get("cluster"),
            "superseded": [{"attempt": a["attempt"], "superseded": a.get("superseded")} for a in sto
                           if not a["current"]],
            "targets": {t: dict({k: v.get(k) for k in STO_IDENT + STO_KEYS if k in v},
                                **{"stats." + k: (v.get("stats") or {}).get(k)
                                   for k in ("segments_count", "merges_current", "primaries_store_bytes",
                                             "total_store_bytes") if k in (v.get("stats") or {})})
                        for t, v in (res.get("targets") or {}).items()}}


def storage_identity(raw: Raw, J: dict) -> dict:
    """{os, ch} identity of the counted storage attempts of one run (for --live-only, without the rest)."""
    rdir = raw.path(J["stack"], "conductor", J["run"])
    return {side: identity(attempts(raw, rdir, "r1-TC-STO-01-" + SYS[side])) for side in ("os", "ch")}


def job(raw: Raw, J: dict) -> dict:
    """The raw-record data of one run. J: {wl, tier, label, stack, run, campaign, s3, unscored}."""
    rdir = raw.path(J["stack"], "conductor", J["run"])
    J = dict(J)
    unsc = set(J.pop("unscored", None) or [])
    for f in RUN_FILES:
        p = os.path.join(rdir, f)
        if os.path.exists(p):
            J["run_json" if f == "run.json" else f.split(".")[0].replace("-", "_")] = raw.jload(p)
    ser, first, s4 = {}, {}, {}
    J["units"] = {}
    for side in ("os", "ch"):
        ser[side], J["units"]["TC-SER-01-" + side] = serial(raw, rdir, "TC-SER-01", side)
        first[side], J["units"]["TC-SER-02-" + side] = serial(raw, rdir, "TC-SER-02", side)
    if os.path.exists(os.path.join(rdir, "r1-TC-SER-04-cs")):
        s4, J["units"]["TC-SER-04-ch"] = serial(raw, rdir, "TC-SER-04", "ch")
    over = {}
    for side in ("os", "ch"):
        u = "r1-TC-SER-06-" + SYS[side]
        if os.path.exists(os.path.join(rdir, u)):
            d, _ = unit_dir(raw, rdir, u)
            over[side] = (raw.jload(os.path.join(d, "result.json")).get("queries") or {})
    # the scoring's bootstrap order (report/build.py): queries timed on either system, scored ones first, in the
    # order the unit results list them; unscored ones (catalog `unscored`) after them. The scoring's dict of hot
    # samples is filled OpenSearch first: a query timed on ClickHouse only comes after.
    both = ([q for q in sorted(ser["os"]) if ser["os"][q]["hot"]] +
            [q for q in sorted(ser["ch"]) if ser["ch"][q]["hot"] and not ser["os"].get(q, {}).get("hot")])
    seeds = {q: i for i, q in enumerate([q for q in both if q not in unsc] + [q for q in both if q in unsc])}
    Q = {}
    for q in sorted(set(ser["os"]) | set(ser["ch"])):
        o, c = ser["os"].get(q) or {}, ser["ch"].get(q) or {}
        row = {}
        for side, x in (("os", o), ("ch", c)):
            fr = (first[side].get(q) or {}).get("first")
            row[side] = {"hot": x.get("hot", []), "stat": pcts(x.get("hot", [])), "fail": x.get("fail", []),
                         "warm": x.get("warm", 0), "warm_fail": x.get("warm_fail", []), "first": fr}
            ov = (over.get(side) or {}).get(q)
            if ov:
                row[side]["over"] = {"ms": ov.get("ms"), "median_ms": ov.get("median_ms"), "label": ov.get("label"),
                                     "over_limit": ov.get("over_limit"), "limit_s": ov.get("limit_s")}
        if s4.get(q):
            row["ch_nocache"] = {"hot": s4[q]["hot"], "stat": pcts(s4[q]["hot"]), "fail": s4[q]["fail"]}
        if o.get("hot") and c.get("hot"):
            so, sc = row["os"]["stat"], row["ch"]["stat"]
            cmp_ = {"ratio": so["p50"] / sc["p50"], "diff": so["p50"] - sc["p50"],
                    "r90": so["p90"] / sc["p90"], "r95": so["p95"] / sc["p95"], "r99": so["p99"] / sc["p99"],
                    "d90": so["p90"] - sc["p90"], "d95": so["p95"] - sc["p95"], "d99": so["p99"] - sc["p99"],
                    "dec_diff": [a - b for a, b in zip(so["dec"], sc["dec"])]}
            cmp_.update(boot(o["hot"], c["hot"], seeds[q], zlib.crc32(("%s:%s" % (J["run"], q)).encode())))
            row["cmp"] = cmp_
        Q[q] = row
    J["queries"] = Q
    # A/A noise floor (TC-AA-01): two back-to-back passes per system
    J["aa"] = {}
    for side in ("os", "ch"):
        u = "r1-TC-AA-01-" + SYS[side]
        if not os.path.exists(os.path.join(rdir, u)):
            continue
        d, _ = unit_dir(raw, rdir, u)
        r = raw.jload(os.path.join(d, "result.json"))
        p1, p2 = (r.get("passes") or [{}, {}])[:2]
        per = {}
        for q in sorted(r.get("drift") or {}):
            a, b = (p1.get(q) or {}).get("hot") or [], (p2.get(q) or {}).get("hot") or []
            ma, mb = (float(np.median(a)) if a else None), (float(np.median(b)) if b else None)
            per[q] = {"drift": r["drift"][q], "m1": ma, "m2": mb, "d_ms": (abs(mb - ma) if ma and mb else None)}
        J["aa"][side] = {"drift_p90": r.get("drift_p90"), "per": per}
    # time windows (TC-WIN-01)
    J["win"] = {}
    for side in ("os", "ch"):
        u = "r1-TC-WIN-01-" + SYS[side]
        if not os.path.exists(os.path.join(rdir, u)):
            continue
        d, _ = unit_dir(raw, rdir, u)
        r = raw.jload(os.path.join(d, "result.json"))
        w = {}
        for q, cells in (r.get("queries") or {}).items():
            w[q] = {k: {"hot": v.get("hot") or [], "p50": (v.get("summary") or {}).get("p50"),
                        "p90": (v.get("summary") or {}).get("p90"), "n": (v.get("summary") or {}).get("n"),
                        "complete": v.get("complete"), "skipped": v.get("skipped"), "failed": v.get("failed") or [],
                        "timeouts": v.get("timeouts")} for k, v in cells.items()}
        J["win"][side] = {"windows": r.get("windows"), "result_cap": r.get("result_cap"), "queries": w}
    # request-path floors (TC-CAL-01 no-op, TC-CAL-02 frontend/engine/pull)
    J["cal"] = {}
    for side in ("os", "ch"):
        x = {}
        u1 = "r1-TC-CAL-01-" + SYS[side]
        if os.path.exists(os.path.join(rdir, u1)):
            d, m = unit_dir(raw, rdir, u1)
            r = raw.jload(os.path.join(d, "result.json"))
            x["noop"] = {k: (r.get("noop") or {}).get(k) for k in ("p50", "p90", "p99", "n")}
            x["noop_fresh"] = {k: (r.get("noop_fresh") or {}).get(k) for k in ("p50", "p99", "n")}
            x["cal_attempts"] = len(m["attempts"])
        u2 = "r1-TC-CAL-02-" + SYS[side]
        if os.path.exists(os.path.join(rdir, u2)):
            d, _ = unit_dir(raw, rdir, u2)
            r = raw.jload(os.path.join(d, "result.json"))
            x["floor"] = {k: {kk: v.get(kk) for kk in ("p50", "p90", "p99", "n", "errors", "request")}
                          for k, v in (r.get("kinds") or {}).items()}
        J["cal"][side] = x
    # load, storage, answers: every attempt, the counted one flagged
    J["ing"], J["sto"], J["val"], J["sto_ident"] = {}, {}, {}, {}
    for side in ("os", "ch"):
        J["ing"][side] = [{"attempt": a["attempt"], "current": a["current"], "status": a["status"],
                           "rows": (a["result"] or {}).get("rows"), "seconds": (a["result"] or {}).get("seconds"),
                           "rows_per_s": (a["result"] or {}).get("rows_per_s"),
                           "targets": {t: {k: v.get(k) for k in ("rows", "rows_per_s", "seconds", "errors",
                                                                  "item_retries", "items_failed", "rejected",
                                                                  "ambiguous_requests", "requests",
                                                                  "time_to_queryable_s", "time_to_settled_s")}
                                       for t, v in ((a["result"] or {}).get("targets") or {}).items()}}
                          for a in attempts(raw, rdir, "r1-TC-ING-01-" + SYS[side])]
        sto = attempts(raw, rdir, "r1-TC-STO-01-" + SYS[side])
        J["sto"][side] = [{"attempt": a["attempt"], "current": a["current"], "status": a["status"],
                           "gates_failed": a["gates_failed"], "started": a["started"], "ended": a["ended"],
                           "read_at": (a["result"] or {}).get("read_at"),
                           "targets": {t: sto_target(side, v)
                                       for t, v in ((a["result"] or {}).get("targets") or {}).items()},
                           "dataset": {t: {k: v.get(k) for k in ("manifest_bytes", "manifest_rows")}
                                       for t, v in ((a["result"] or {}).get("dataset") or {}).items()}}
                          for a in sto]
        J["sto_ident"][side] = identity(sto)
    for t in ("TC-VAL-01", "TC-VAL-02"):
        d, _ = unit_dir(raw, rdir, "r1-%s-both" % t)
        r = raw.jload(os.path.join(d, "result.json"))
        J["val"][t] = {"counts": r.get("counts"), "excluded": r.get("excluded"), "scored": r.get("scored"),
                       "n_queries": r.get("queries"), "status": r.get("status")}
    # every unit and attempt of the run, for the reruns table
    J["unit_attempts"] = {}
    for u in sorted(os.listdir(rdir)):
        mf = os.path.join(rdir, u, "manifest.json")
        if not (u.startswith("r1-") and os.path.isfile(mf)):
            continue
        m = raw.jload(mf)
        J["unit_attempts"][m["unit"]] = [{k: a.get(k) for k in ("attempt", "status", "gates_failed", "error",
                                                                "started", "ended")} for a in m["attempts"]]
    return J


def collect(raw: Raw, jobs: list, log=print) -> dict:
    """data: {built_from, bootstrap, jobs: [...], files: {relpath: {bytes, sha256}}}."""
    data = {"built_from": "raw unit records", "bootstrap": {"B": B, "interval": "percentile 2.5-97.5",
                                                            "seed": "crc32('<run>:<query>')"}, "jobs": []}
    for j in jobs:
        data["jobs"].append(job(raw, j))
        log("collected %s %d queries" % (j["run"], len(data["jobs"][-1]["queries"])))
    data["files"] = raw.used
    data["earlier_files"] = earlier(raw)
    return data


def earlier(raw: Raw) -> list:
    """The files read from an attempt the unit's manifest does not count (the rerun notes quote them)."""
    out, cur = [], {}
    for rel in sorted(raw.used):
        m = re.match(r"^([^/]+)/conductor/([^/]+)/(r1-[^/]+)/a([0-9]+)/", rel)
        if not m:
            continue
        mf = raw.path(m.group(1), "conductor", m.group(2), m.group(3), "manifest.json")
        if mf not in cur:
            with open(mf) as f:
                cur[mf] = json.load(f)["current"]
        if int(m.group(4)) != cur[mf]:
            out.append(rel)
    return out

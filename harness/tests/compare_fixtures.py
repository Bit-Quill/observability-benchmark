# SPDX-License-Identifier: Apache-2.0
"""D-189: the synthetic campaign-report.json files that obench.report.compare and Mission Control's compare.ts are
both tested against (mission-control/src/fixtures/compare/), and the expected comparison of them (expected.json).

    python tests/compare_fixtures.py        write the fixtures and expected.json again (from harness/)

Five campaigns: tier S with OpenSearch 3.7 on our domain (two rounds), 3.9 external without and with dedicated cluster
managers (one round each, a newer code tree, one more test); tier M with a report built before D-189 and D-188 (no
per-query bootstrap spread, catalog, plan or identity block) and a 3.9 one on a different dataset manifest. Every
value is made up; the endpoint is the tests' documented placeholder.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.normpath(os.path.join(HERE, "..", "..", "mission-control", "src", "fixtures", "compare"))
NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"]
HOST = "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz."   # + region + ".es.amazonaws.com"
CATALOG = {
    "categories": {"Q1": ["lvl1", "sre"], "Q2": ["lvl1", "search"], "Q3": ["lvl2", "sre"], "Q4": ["lvl2", "apm"],
                   "Q5": ["lvl3", "apm", "search"], "Q6": ["lvl3", "dash"], "Q25": ["lvl3", "search"]},
    "titles": {"Q1": "Errors per minute", "Q2": "Find a trace id", "Q3": "Top services by errors",
               "Q4": "Slowest endpoints", "Q5": "Latency percentiles", "Q6": "Dashboard tile", "Q25": "Phrase in eval"},
    "labels": {"lvl1": "Level 1: Filter and count", "lvl2": "Level 2: Group-by count", "lvl3": "Level 3: Top-N",
               "sre": "SRE / on-call", "apm": "APM", "search": "Search", "dash": "Dashboards"},
    "order": ["lvl1", "lvl2", "lvl3", "sre", "apm", "search", "dash"],
}
TESTS = ["TC-ENV-01", "TC-CAL-01", "TC-ING-01", "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04"]
QS = ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q25"]


def _geo(v):
    v = [x for x in v if x]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _exec(p50, k, r, n=20):
    """n made-up timed executions around a p50 (D-197), in execution order."""
    return [round(p50 * (0.9 + 0.2 * (((7 * j + 3 * k + r) % n) / (n - 1))), 2) for j in range(n)]


def d197(pt, queries, rounds, os_scale, ch_scale, exec_ms):
    """The per-test fields the comparison view reads (D-197): TC-SER-01 tails (and, with exec_ms, the timed
    executions), TC-ING-01, TC-CAL-01/02 per round, TC-VAL-01."""
    pt["TC-SER-01"] = {}
    for k, (q, v) in enumerate(sorted(queries.items())):
        e = {}
        for s, key in (("os", "per_stack_os_ms"), ("ch", "per_stack_ch_ms")):
            rs = {}
            for r, p50 in enumerate(v[key]):
                if not p50:
                    continue
                rs[str(r + 1)] = {"p50": p50, "p90": round(p50 * 1.2, 4), "p99": round(p50 * 1.5, 4), "n": 20,
                                  "max": round(p50 * 1.6, 4), "errors": 1 if (s == "os" and q == "Q3") else 0}
                if exec_ms:
                    rs[str(r + 1)]["ms"] = _exec(p50, k, r)
                    rs[str(r + 1)]["p50_log_sd"] = round(0.01 + 0.002 * k + 0.001 * r, 6)    # D-199
            if rs:
                e[s] = {"rounds": rs}
        pt["TC-SER-01"][q] = e
    rr = [str(r + 1) for r in range(rounds)]
    pt["TC-ING-01"] = {s: {"rounds": {r: {"rows": 200085620, "seconds": round(200085620 / rate, 3), "rows_per_s": rate}
                                      for r in rr}, "mean_rows_per_s": rate,
                           "timings": {r: {"logs": {"time_to_queryable_s": 85.1 * sc, "time_to_settled_s": 121.5 * sc},
                                           "spans": {"time_to_queryable_s": 8.7 * sc, "time_to_settled_s": 38.9 * sc}}
                                       for r in rr}}
                       for s, rate, sc in (("os", 178389.09 * os_scale, os_scale), ("ch", 1452811.5 / ch_scale, 0.1))}
    pt["TC-CAL-01"].update({s: dict(pt["TC-CAL-01"][s], rounds={r: {"p50": pt["TC-CAL-01"][s]["geomean_p50"], "n": 1000}
                                                                 for r in rr}) for s in ("os", "ch")})
    pt["TC-VAL-01"] = {r: {"counts": {"match": 5, "approx": 1, "error": 1, "mismatch": 1}, "scored": 7, "checked": 8,
                           "by_outcome": {"mismatch": ["Q4"], "error": ["Q25"], "approx": ["Q6"]}} for r in rr}   # D-209


def campaign(name, tier, rounds, os_scale, ch_scale, ident, common, code, plan_hash, manifest, *, new=True, cal02=False,
             excl=(), serial=(), exec_ms=False):
    """One campaign-report.json with the fields obench.report.compare reads."""
    runs, ids, hw, vers = [], {}, {}, {}
    for r in range(1, rounds + 1):
        rid = "stk%d-%s-%s" % (r, name, "ab"[r - 1])
        runs.append({"run_id": rid, "rounds": [r], "record": {"code_hash": code * 8, "name": name, "job": name + "-a",
                                                               "kind": "round", "round_index": r, "scored": True},
                     **({"plan": {"name": "p0-%s" % tier, "hash": plan_hash * 8}} if new else {})})
        i = dict(ident)
        i["az_id"] = ident["az_id"][r - 1]
        if new:
            ids[rid] = i
        hw[rid] = {"region": i["region"], "az_id": i["az_id"], "topology": "headline-v2" + ("-extos" if i["external"] else ""),
                   "os": {"count": 3, "instance_type": "or2.4xlarge.search",
                          "masters": {"count": 3, "instance_type": "m7g.large.search"} if i["mgr"] else {},
                          # D-207: what an external domain's owner declared; a domain of the stack's own volumes
                          **({"declared": dict({"az": "single AZ (owner's zone name %sa; AZ ID unknown)" % i["region"]},
                                               **({} if i["mgr"] else {"storage": "gp3 1000 GiB / 9000 IOPS / 1000 "
                                                                                  "MiB/s per node"}))}
                             if i["external"] else {"ebs": {"gb": 1000, "iops": 9000, "throughput": 1000},
                                                    "engine_mode": "OPTIMIZED"})}}       # D-230
        vers[rid] = {"os_version_number": i["os_version"], "os_engine_version": "OpenSearch_" + i["os_version"][:3],
                     "ch_versions": ["26.10.5.57"]}
    queries = {}
    for k, q in enumerate(QS):
        po = [round(os_scale * (20 + 13 * k) * (1 + 0.07 * r), 4) for r in range(rounds)]
        pc = [round(ch_scale * (6 + 2.5 * k) * (1 + 0.03 * ((r + k) % 2)), 4) for r in range(rounds)]
        if q == "Q25":                  # timed on one system only: never scored
            pc = [None] * rounds
        rat = [a / b if a and b else None for a, b in zip(po, pc)]
        queries[q] = {"geomean": _geo(rat), "per_stack": rat, "n": sum(1 for x in rat if x), "common": q in common,
                      "os_ms": _geo(po), "ch_ms": _geo(pc), "per_stack_os_ms": po, "per_stack_ch_ms": pc,
                      "readings": ["lower latency: ch"] * rounds}
        if new:
            queries[q]["per_stack_log_sd"] = [round(0.02 + 0.004 * k + 0.003 * r, 6) for r in range(rounds)]
    per = [_geo([queries[q]["per_stack"][r] for q in common]) for r in range(rounds)]
    overall = {"geomean": _geo(per), "spread": (max(per) / min(per)) if rounds > 1 else None, "per_stack": per,
               "n": len(common), "per_stack_ci": [[x * 0.97, x * 1.03] for x in per], "per_stack_own": per,
               "n_own": [len(common)] * rounds}
    pt = {"TC-SER-02": {q: {"os": {"geomean_ms": queries[q]["os_ms"] * 1.4}, "ch": {"geomean_ms": queries[q]["ch_ms"] * 1.1
                                                                                    if queries[q]["ch_ms"] else None}}
                        for q in QS},
          "TC-CAL-01": {"os": {"geomean_p50": 2.25 * os_scale}, "ch": {"geomean_p50": 1.64 * ch_scale}}}
    if cal02:
        pt["TC-CAL-02"] = {"os": {"differences": {"engine_minus_frontend_p50_ms": 3.443, "pull_unique_minus_engine_p50_ms":
                                                  14.652, "pull_same_minus_engine_p50_ms": 12.264},
                                  "rounds": {"1": {"frontend": {"p50": 1.47}, "engine": {"p50": 4.913},
                                                   "pull_unique": {"p50": 19.565}, "pull_same": {"p50": 17.177}}}},
                           "ch": {"rounds": {"1": {"differences": {"engine_minus_frontend_p50_ms": -0.027,
                                                                   "pull_unique_minus_engine_p50_ms": 17.165,
                                                                   "pull_same_minus_engine_p50_ms": 15.631},
                                                   "frontend": {"p50": 1.62}, "engine": {"p50": 1.593},
                                                   "pull_unique": {"p50": 18.758}, "pull_same": {"p50": 17.224}}}}}
    if new:
        d197(pt, queries, rounds, os_scale, ch_scale, exec_ms)
    doc = {"runs": runs,
           "merged": {"overall": overall, "queries": queries, "common": {"ids": list(common), "n": len(common), "unscored": []},
                      "ingest": {"os": {"mean": 178389.09 * os_scale}, "ch": {"mean": 1452811.5 / ch_scale}}},
           "exclusions": [{"qid": q, "per_run": why} for q, why in excl],
           "tests": {"tests_ran": TESTS + (["TC-CAL-02"] if cal02 else []), "per_test": pt},
           "systems": {"datasets": {tier: {"manifest_sha256": manifest * 64}}, "hardware": hw, "versions": vers}}
    if new:
        doc["systems"]["os_identity"] = {rid: {
            "system": "OS 3.9 (external)" if ident["external"] else "OS-OPT", "external": ident["external"],
            "endpoint": HOST + ident["region"] + (".es-test.amazonaws.com" if ident["external"] else
                                                  ".es.amazonaws.com"), "region": ident["region"], "domain_name": "bench-dom",
            "arn": "arn:aws:es:%s:<account>:domain/bench-dom" % ident["region"],
            "arn_source": "given by the operator", "os_version": ident["os_version"],
            "os_engine_version": "OpenSearch_" + ident["os_version"], "data_nodes": "3 x or2.4xlarge.search",
            "masters": ident["masters"], "topology_source": "declared by the domain owner, not verified"
            if ident["external"] else "deployed by the stack", "az_id": ident["az_id"][k],
            "az_choice": "the AZ ID of the domain's subnet" if ident["external"] else None, "ch_versions": ["26.10.5.57"],
            **(ident.get("build") or {}),                                                      # D-271
            **(ident.get("cfg") or {})}                                                        # D-275
            for k, rid in enumerate(r["run_id"] for r in runs)}
        if ident.get("cs"):                       # D-271: the cluster settings record of each round
            doc["systems"]["os_cluster_settings"] = {r["run_id"]: ident["cs"] for r in runs}
        if ident.get("sp"):                       # D-274: the shard placement record of each round
            doc["systems"]["os_shard_placement"] = {r["run_id"]: ident["sp"] for r in runs}
        doc["catalog"] = CATALOG
        st = {"codec": "best_compression", "number_of_shards": "6",                      # D-230: live index settings
              **({"parquet": {"sparse_leaf": "auto"}} if ident["os_version"].startswith("3.9") else {})}
        doc["systems"]["os_live"] = {r["run_id"]: {"captured_at": "2026-01-01T01:00:00Z", "indices": {
            "obench-logs-r1": {"settings": st}, "obench-spans-r1": {"settings": st}}} for r in runs}
    if serial:
        doc["serial_failures"] = list(serial)
    if new:
        doc["ch_system"] = "cs"
        doc["tests"]["cost"] = {str(r): {"hours": 1.25 * r, "usd_per_h": 11.48, "usd": round(14.35 * r, 2),
                                         "sut_usd_per_h": {"os": 5.38, "ch": 3.16}}
                                for r in range(1, rounds + 1)}
        doc["tests"]["serial_params"] = {"warmup": 10, "min_iter": 5, "max_iter": 20, "max_s": 120, "timeout_s": 60}
        if exec_ms:                                   # D-211: a query OpenSearch never answered
            doc["merged"]["one_system"] = {"Q7": {"os_ms": None, "ch_ms": 40.0 * ch_scale, "per_stack_os_ms":
                                                  [None] * rounds, "per_stack_ch_ms": [40.0 * ch_scale] * rounds}}
        if ident["external"]:                         # D-214: a target that did not settle
            for v in pt["TC-ING-01"]["os"]["timings"].values():
                v["spans"] = {"time_to_queryable_s": v["spans"]["time_to_queryable_s"], "time_to_settled_s": None,
                              "note": "not settled after 847 s", "watch_max_s": 600.0}
        if ident["external"] and exec_ms:            # D-200: a report built with the own-cost fields
            for v in doc["tests"]["cost"].values():
                v.update(os_external=True, own_usd_per_h=6.1, own_usd=round(v["hours"] * 6.1, 4),
                         external_os_usd_per_h=5.38, external_os_usd=round(v["hours"] * 5.38, 4))
        if serial:                                    # D-202: a round that needed a second attempt
            runs[0]["attempts"] = [
                {"attempt": 1, "conductor_run": runs[0]["run_id"][:-2], "start": "2026-01-01T21:19:33Z",
                 "end": "2026-01-01T23:49:30Z", "outcome": "halted: blocked_answers; row identity (G-03) failed after "
                 "the load", "ended_by": "restart by restart-%s@t1 at 2026-01-02T02:13:30Z" % name, "auto": False,
                 "cause": {"text": "r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z: concurrent load: a client loader "
                                   "failed: os loader, 101 files: 30 failed, 71 not sent after a failure; OpenSearch "
                                   "answered HTTP 500 translog_upload_failed_exception (the error names bulks 902, 905); then G-03 "
                                   "failed (load-check.json missing); the conductor halted at 2026-01-01T23:49:30Z: "
                                   "row identity (G-03) failed after the load"}},
                {"attempt": 2, "conductor_run": runs[0]["run_id"], "start": "2026-01-02T02:32:35Z",
                 "end": "2026-01-02T07:53:30Z", "outcome": "done", "ended_by": None, "auto": False, "current": True}]
            doc["tests"]["cost"]["1"].update(scored_attempt_only=True, earlier_attempts=[{   # D-213
                "attempt": 1, "start": "2026-01-01T21:19:33Z", "end": "2026-01-01T23:49:30Z",
                "next_start": "2026-01-02T02:32:35Z", "running_h": 2.4992, "halted_h": 2.7181, "usd_per_h": 11.48,
                "running_usd": 28.6908, "halted_usd": 31.2038,
                "end_record": "the conductor's halt record"}])                                      # D-246
        if serial:
            runs[0]["sensitivity"] = {"overall": {"geomean": overall["geomean"] * 1.05, "n": len(common) + 1},
                                      "added": [x["query"] for x in serial]}
    return doc


ERR = "answer gate: TC-VAL-01 error in 3 of 3 literal sets: execution failed: os error, ch ok"


def _cs(kind, settings, absent=()):
    """D-271: a cluster settings record (obench.report.clustersettings.run_record); made-up values."""
    st = {k: ({"absent": True} if v is None else {"value": v[0], "source": v[1]}) for k, v in settings.items()}
    return {"recorded_by": kind, "units": 9, "first_unit": "r1-COMPAT-os", "settings": dict(sorted(st.items())),
            "absent_entries": list(absent), "changed": []}


OLD4 = {"analytics.shard_bucket_oversampling_factor": ("1.5", "default"), "plugins.ppl.join.subsearch_maxout":
        ("50000", "default"), "plugins.query.size_limit": ("10000", "default"),
        "search.concurrent.max_slice_count": ("8", "persistent")}
NEW_A = dict(OLD4, **{"analytics.query.distributed.qtf.min_saved_bytes": ("1048576", "default"),
                      "analytics.query.distributed_engine": ("true", "persistent"),
                      "cluster.ignore_dot_indexes": ("true", "persistent"),
                      "plugins.intelligence.enabled": ("false", "default")})
NEW_B = dict(NEW_A, **{"search.concurrent.max_slice_count": ("16", "persistent"),
                       "analytics.query.distributed.qtf.min_saved_bytes": ("0", "persistent"),
                       "analytics.query.distributed.window_topn": ("false", "persistent"),
                       "dsl.query_executor.example.enabled": (["a", "b"], "default")})
ABSENT = ["search.concurrent_segment_search.", "dsl.query_executor.", "plugins.calcite."]


def docs() -> list:
    os37 = {"os_version": "3.7.0", "external": False, "mgr": True, "region": "us-west-2", "az_id": ["usw2-az1", "usw2-az2"],
            "masters": "3 x m7g.large.search dedicated cluster-manager nodes", "cs": _cs("before D-271", OLD4)}
    build = {"os_build": "unknown", "os_build_date": "2026-01-01T00:00:00Z", "os_lucene_version": "10.5.1"}
    nomgr = {"os_version": "3.9.0", "external": True, "mgr": False, "region": "eu-west-1", "az_id": ["euw1-az2"],
             "masters": "none: the data nodes are cluster-manager eligible", "build": build,
             "cs": _cs("D-271", NEW_A, ABSENT)}
    mgr = dict(nomgr, mgr=True, az_id=["euw1-az3"], masters="3 x m7g.large.search dedicated cluster managers",
               build=dict(build, os_build_date="2026-01-02T00:00:00Z"), cs=_cs("D-271", NEW_B, ABSENT[:1]),
               # D-274, D-275: a placement record (its line) and the domain configuration as an external domain gives it
               sp={"line": "logs 2/2/2, spans 2/2/2, balanced; total_shards_per_node not set"},
               cfg={"domain_config": "version OpenSearch 3.9", "domain_config_source": "declared by the owner, not verified"})
    sf = {"run": "stk1-flv-s-os39-mgr-a", "round": 1, "query": "Q4", "system": "os", "test": "TC-SER-01", "failed": 5,
          "total": 5, "kinds": {"timeout": 5}, "http": [], "reasons": ["no answer within 60 s (client read timeout)"],
          "probe": "83,031 ms"}
    sf503 = {"run": "stk1-flv-s-os39-mgr-a", "round": 1, "query": "Q6", "system": "os", "test": "TC-SER-02", "failed": 1,
             "total": 1, "kinds": {"engine_error": 1}, "http": [503], "reasons": ["shards unavailable to this query"],
             "probe": "not probed"}
    out = [
        campaign(NAMES[0], "S", 2, 4.0, 1.0, os37, ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "a", "1a", "e",
                 excl=[("Q25", [ERR, ERR])], exec_ms=True),
        campaign(NAMES[1], "S", 1, 2.0, 0.96, nomgr, ["Q1", "Q2", "Q3", "Q4", "Q5"], "b", "1a", "e", cal02=True,
                 excl=[("Q25", [ERR]), ("Q6", ["answer gate: TC-VAL-02 G-20: empty answers in 2 of 3 literal sets"])]),
        campaign(NAMES[2], "S", 1, 1.8, 1.02, mgr, ["Q1", "Q2", "Q3", "Q5", "Q6"], "b", "1a", "e", cal02=True,
                 excl=[("Q25", [ERR]), ("Q4", ["failed executions in a serial latency unit (D-184): OS-OPT 5 of 5"])],
                 serial=[sf, sf503], exec_ms=True),
        campaign(NAMES[3], "M", 1, 5.0, 1.0, os37, ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "c", "2b", "f", new=False,
                 excl=[("Q25", [ERR])]),
        campaign(NAMES[4], "M", 1, 2.4, 0.99, nomgr, ["Q1", "Q2", "Q3", "Q4", "Q6"], "b", "2b", "d", cal02=True,
                 excl=[("Q25", [ERR]), ("Q5", ["answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: row 0 differs"])]),
    ]
    # D-280: the schema files the runs recorded (the D-133 cluster-settings file on the 3.7 campaign; none on the 3.9
    # one); D-283: load errors (a 502 bulk re-sent and accepted; bulks without an answer, unresolved)
    out[0]["systems"]["schemas"] = {"schema_files": {
        "opensearch/cluster-settings.json": "9203d5d71691f3bbb7a5bdae3fa821cf4328c451f9718246edeabef2b6572896",
        "opensearch/obench-logs-index.json": "1" * 64}}
    # D-286: the 3.9 one as a report built from D-286 on gives it: what each round run recorded (versions.lock.json),
    # beside the hashes of the tree that built the report
    out[1]["systems"]["schemas"] = {"run_schema_files": {
        "files": {"opensearch/obench-logs-index.json": "2" * 64}, "agree": True,
        "by_run": {"stk1-flv-s-os39-nomgr-a": {"opensearch/obench-logs-index.json": "2" * 64}},
        "source": "versions.lock.json schema_files of each round run (D-125)"},
        "build_tree_schema_files": {"opensearch/obench-logs-index.json": "3" * 64}}
    ing = out[0]["tests"]["per_test"]["TC-ING-01"]["os"]
    ing["load_errors"] = {"1": {"status": "done", "targets": {"obench-spans-r1": {"groups": [
        {"kind": "bulk", "status": "502", "type": "-", "count": 1, "resent": 1, "accepted_after_resend": 1,
         "unresolved": 0, "not_stored": 0}]}}}}
    out[2]["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"] = {"1": {"status": "done", "targets": {
        "obench-logs-r1": {"groups": [
            {"kind": "item", "status": "500", "type": "i_o_exception", "count": 12, "resent": 12,
             "accepted_after_resend": 10, "unresolved": 2},
            {"kind": "bulk", "status": "no response (connection closed)", "type": "-", "count": 2, "unresolved": 2}]}}}}
    return out


REAL = ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"]            # D-197: the three flavour campaigns, S then M
REAL_DIR = os.path.join(DIR, "real")


def trim(doc: dict) -> dict:
    """What obench.report.compare reads of a campaign-report.json (D-189, D-197), nothing else."""
    pick = lambda d, ks: {k: d[k] for k in ks if isinstance(d, dict) and k in d}
    pt = (doc.get("tests") or {}).get("per_test") or {}
    ing = {s: dict(pick(v, ["mean_rows_per_s", "timings"]), rounds={r: pick(x, ["rows", "seconds", "rows_per_s"])
                                                                    for r, x in (v.get("rounds") or {}).items()})
           for s, v in (pt.get("TC-ING-01") or {}).items() if isinstance(v, dict)}
    c2 = {s: dict(pick(v, ["differences"]), rounds={r: pick(x, ["frontend", "engine", "pull_unique", "pull_same",
                                                                 "differences"]) for r, x in (v.get("rounds") or {}).items()})
          for s, v in (pt.get("TC-CAL-02") or {}).items() if isinstance(v, dict)}
    mg = doc.get("merged") or {}
    return {
        "runs": [pick(r, ["run_id", "rounds", "plan", "attempts"]) | {"record": pick(r.get("record") or {},
                                                                                  ["code_hash", "name"]),
                                                          "sensitivity": pick(r.get("sensitivity") or {},
                                                                              ["overall", "added", "values",
                                                                               "other_gate"])}
                 for r in doc.get("runs") or []],
        "merged": {"overall": pick(mg.get("overall") or {}, ["geomean", "per_stack", "per_stack_ci", "n"]),
                   "queries": {q: pick(v, ["geomean", "os_ms", "ch_ms", "per_stack_log_sd", "per_stack"])
                               for q, v in (mg.get("queries") or {}).items()},
                   "common": pick(mg.get("common") or {}, ["ids", "n"]), "ingest": mg.get("ingest") or {},
                   **({"one_system": mg["one_system"]} if mg.get("one_system") else {})},
        "exclusions": doc.get("exclusions") or [],
        "tests": {"tests_ran": (doc.get("tests") or {}).get("tests_ran") or [],
                  "cost": {r: pick(v, ["hours", "usd", "usd_per_h", "sut_usd_per_h", "os_external", "own_usd_per_h",
                                       "own_usd", "external_os_usd_per_h", "external_os_usd", "scored_attempt_only",
                                       "earlier_attempts"])
                           for r, v in ((doc.get("tests") or {}).get("cost") or {}).items()},
                  **({"serial_params": doc["tests"]["serial_params"]} if (doc.get("tests") or {}).get("serial_params")
                     else {}),
                  "per_test": {"TC-SER-01": pt.get("TC-SER-01") or {}, "TC-SER-02": pt.get("TC-SER-02") or {},
                               "TC-ING-01": ing, "TC-CAL-02": c2, "TC-VAL-01": pt.get("TC-VAL-01") or {},
                               "TC-CAL-01": {s: dict(pick(v, ["geomean_p50"]), rounds={r: pick(x, ["p50", "n"]) for r, x
                                                                                       in (v.get("rounds") or {}).items()})
                                             for s, v in (pt.get("TC-CAL-01") or {}).items() if isinstance(v, dict)}}},
        "systems": {"datasets": {t: pick(v, ["manifest_sha256", "rows"]) for t, v in
                                 ((doc.get("systems") or {}).get("datasets") or {}).items()},
                    "hardware": {rid: dict(pick(h, ["region", "az_id", "topology"]),
                                           os=dict(pick(h.get("os") or {}, ["count", "instance_type", "external",
                                                                            "ebs", "engine_mode", "endpoint"]),
                                                   declared=pick((h.get("os") or {}).get("declared") or {},
                                                                 ["az", "storage"]),
                                                   masters=pick((h.get("os") or {}).get("masters") or {},
                                                                ["count", "instance_type"])),
                                           ch=pick(h.get("ch") or {}, ["count", "instance_type"]),
                                           client_spec=pick(h.get("client_spec") or {}, ["count", "instance_type"]))
                                 for rid, h in ((doc.get("systems") or {}).get("hardware") or {}).items()},
                    "versions": {rid: pick(v, ["os_version_number", "os_engine_version", "ch_versions"])
                                 for rid, v in ((doc.get("systems") or {}).get("versions") or {}).items()},
                    "os_identity": (doc.get("systems") or {}).get("os_identity") or {},
                    **({"os_cluster_settings": doc["systems"]["os_cluster_settings"]}          # D-271
                       if (doc.get("systems") or {}).get("os_cluster_settings") else {}),
                    **({"os_shard_placement": {rid: pick(v or {}, ["line"]) for rid, v in             # D-274
                                               doc["systems"]["os_shard_placement"].items()}}
                       if (doc.get("systems") or {}).get("os_shard_placement") else {}),
                    "os_live": {rid: {"captured_at": v.get("captured_at"), "indices": {
                        n: pick(x, ["settings"]) for n, x in (v.get("indices") or {}).items()}}
                        for rid, v in ((doc.get("systems") or {}).get("os_live") or {}).items()}},
        "serial_failures": doc.get("serial_failures") or [], "ch_system": doc.get("ch_system"),
        **({"warmup_failures": doc["warmup_failures"]} if "warmup_failures" in doc else {}),      # D-233
        "catalog": doc.get("catalog") or {},
    }


def scrub(doc: dict, k: int) -> dict:
    """The repository's rules for test data: the documented placeholder account id, no real endpoint, domain or stack
    name (AGENTS.md); trim() keeps no host, address or instance id. Every number stays as measured."""
    txt = json.dumps(doc, sort_keys=True)
    for i in ((doc.get("systems") or {}).get("os_identity") or {}).values():
        for host in re.findall(r"https://([^\"/]+)", i.get("endpoint") or ""):
            # the endpoint's environment kept as a placeholder label: `es` (production) or `es-test` (any other)
            svc = host.split(".")[-3] if host.count(".") >= 3 else "es"
            txt = txt.replace(host, HOST[len("https://"):] + str(i.get("region")) + (
                ".es.amazonaws.com" if svc == "es" else ".es-test.amazonaws.com"))
        if i.get("domain_name"):
            txt = re.sub(r"\b%s\b" % re.escape(i["domain_name"]), "bench-dom-%d" % k, txt)
    txt = re.sub(r"(?<![0-9.])[0-9]{12}(?![0-9])", "123456789012", txt)
    txt = re.sub(r"\bp0[a-z]{2}[0-9][a-z0-9]*", "stk%d" % k, txt)
    return json.loads(txt)


def write_real(src: str) -> None:
    """D-197: the real-data fixtures from the merged reports in src/<campaign>-<tier>/ (the three flavour campaigns),
    trimmed to what the comparison reads and scrubbed (scrub), and their expected comparison (expected-real.json)."""
    sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..")))
    from obench.report import compare
    os.makedirs(REAL_DIR, exist_ok=True)
    ds, names = [], []
    for t in ("S", "M"):
        for k, c in enumerate(REAL):
            f = os.path.join(src, "%s-%s" % (c, t))
            d = scrub(trim(compare.load(f + ".json" if os.path.isfile(f + ".json") else f)), k + 1)
            with open(os.path.join(REAL_DIR, "%s-%s.json" % (c, t)), "w", encoding="utf-8") as f:
                json.dump(d, f, sort_keys=True, separators=(",", ":"))
                f.write("\n")
            ds.append(d)
            names.append("%s-%s" % (c, t))
    with open(os.path.join(DIR, "expected-real.json"), "w", encoding="utf-8") as f:
        json.dump(compare.compare(ds, names), f, indent=1, sort_keys=True)
        f.write("\n")


def write() -> None:
    sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..")))
    from obench.report import compare
    os.makedirs(DIR, exist_ok=True)
    ds = docs()
    for n, d in zip(NAMES, ds):
        with open(os.path.join(DIR, n + ".json"), "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1, sort_keys=True)
            f.write("\n")
    with open(os.path.join(DIR, "expected.json"), "w", encoding="utf-8") as f:
        json.dump(compare.compare(ds, NAMES), f, indent=1, sort_keys=True)
        f.write("\n")
    print(DIR)


if __name__ == "__main__":
    write()
    if len(sys.argv) > 1:          # python tests/compare_fixtures.py <dir of the flavour campaigns' merged reports>
        write_real(sys.argv[1])

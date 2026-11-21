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


def campaign(name, tier, rounds, os_scale, ch_scale, ident, common, code, plan_hash, manifest, *, new=True, cal02=False,
             excl=(), serial=()):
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
                          "masters": {"count": 3, "instance_type": "m7g.large.search"} if i["mgr"] else {}}}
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
                                                  14.652, "pull_same_minus_engine_p50_ms": 12.264}},
                           "ch": {"rounds": {"1": {"differences": {"engine_minus_frontend_p50_ms": -0.027,
                                                                   "pull_unique_minus_engine_p50_ms": 17.165,
                                                                   "pull_same_minus_engine_p50_ms": 15.631}}}}}
    doc = {"runs": runs,
           "merged": {"overall": overall, "queries": queries, "common": {"ids": list(common), "n": len(common), "unscored": []},
                      "ingest": {"os": {"mean": 178389.09 * os_scale}, "ch": {"mean": 1452811.5 / ch_scale}}},
           "exclusions": [{"qid": q, "per_run": why} for q, why in excl],
           "tests": {"tests_ran": TESTS + (["TC-CAL-02"] if cal02 else []), "per_test": pt},
           "systems": {"datasets": {tier: {"manifest_sha256": manifest * 64}}, "hardware": hw, "versions": vers}}
    if new:
        doc["systems"]["os_identity"] = {rid: {
            "system": "OS 3.9 (external)" if ident["external"] else "OS-OPT", "external": ident["external"],
            "endpoint": HOST + ident["region"] + ".es.amazonaws.com", "region": ident["region"], "domain_name": "bench-dom",
            "arn": "arn:aws:es:%s:<account>:domain/bench-dom" % ident["region"],
            "arn_source": "given by the operator", "os_version": ident["os_version"],
            "os_engine_version": "OpenSearch_" + ident["os_version"], "data_nodes": "3 x or2.4xlarge.search",
            "masters": ident["masters"], "topology_source": "declared by the domain owner, not verified"
            if ident["external"] else "deployed by the stack", "az_id": ident["az_id"][k],
            "az_choice": "the AZ ID of the domain's subnet" if ident["external"] else None, "ch_versions": ["26.10.5.57"]}
            for k, rid in enumerate(r["run_id"] for r in runs)}
        doc["catalog"] = CATALOG
    if serial:
        doc["serial_failures"] = list(serial)
    return doc


ERR = "answer gate: TC-VAL-01 error in 3 of 3 literal sets: execution failed: os error, ch ok"


def docs() -> list:
    os37 = {"os_version": "3.7.0", "external": False, "mgr": True, "region": "us-west-2", "az_id": ["usw2-az1", "usw2-az2"],
            "masters": "3 x m7g.large.search dedicated cluster-manager nodes"}
    nomgr = {"os_version": "3.9.0", "external": True, "mgr": False, "region": "eu-west-1", "az_id": ["euw1-az2"],
             "masters": "none: the data nodes are cluster-manager eligible"}
    mgr = dict(nomgr, mgr=True, az_id=["euw1-az3"], masters="3 x m7g.large.search dedicated cluster managers")
    sf = {"run": "stk1-flv-s-os39-mgr-a", "round": 1, "query": "Q4", "system": "os", "test": "TC-SER-01", "failed": 5,
          "total": 5, "kinds": {"timeout": 5}, "http": [], "reasons": ["no answer within 60 s (client read timeout)"],
          "probe": "83,031 ms"}
    return [
        campaign(NAMES[0], "S", 2, 4.0, 1.0, os37, ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "a", "1a", "e",
                 excl=[("Q25", [ERR, ERR])]),
        campaign(NAMES[1], "S", 1, 2.0, 0.96, nomgr, ["Q1", "Q2", "Q3", "Q4", "Q5"], "b", "1a", "e", cal02=True,
                 excl=[("Q25", [ERR]), ("Q6", ["answer gate: TC-VAL-02 G-20: empty answers in 2 of 3 literal sets"])]),
        campaign(NAMES[2], "S", 1, 1.8, 1.02, mgr, ["Q1", "Q2", "Q3", "Q5", "Q6"], "b", "1a", "e", cal02=True,
                 excl=[("Q25", [ERR]), ("Q4", ["failed executions in a serial latency unit (D-184): OS-OPT 5 of 5"])],
                 serial=[sf]),
        campaign(NAMES[3], "M", 1, 5.0, 1.0, os37, ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "c", "2b", "f", new=False,
                 excl=[("Q25", [ERR])]),
        campaign(NAMES[4], "M", 1, 2.4, 0.99, nomgr, ["Q1", "Q2", "Q3", "Q4", "Q6"], "b", "2b", "d", cal02=True,
                 excl=[("Q25", [ERR]), ("Q5", ["answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: row 0 differs"])]),
    ]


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

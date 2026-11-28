# SPDX-License-Identifier: Apache-2.0
"""The combined summary's page model (D-406): the raw-record data (collect.py) joined with each run's merged report
(catalog, scoring verdicts and intervals, query texts). Every value both carry is cross-checked; the build stops on
any difference (`problems`)."""
from __future__ import annotations

import math
import statistics as st

VERD = {"lower latency: ch": "ch", "lower latency: os": "os", "no measurable difference": "nd"}


def close(a, b, rel=1e-6, ab=1e-6):
    return a is not None and b is not None and abs(a - b) <= max(ab, rel * max(abs(a), abs(b)))


def geo(xs):
    xs = [x for x in xs if x and x > 0]
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


def qkey(q):
    """Catalog order: Q0, Q1, ... and W01, W01R, W02, ..."""
    if q.startswith("W"):
        return (1, int(q[1:].rstrip("R")), q.endswith("R"))
    return (0, int(q[1:]) if q[1:].isdigit() else 0, False)


def why(f):
    """What the client recorded, shortened: the engine's reason for an HTTP error, the limit for a timeout."""
    import re
    if f["status"] == "timeout":
        return "no answer within 60 s (client read timeout)"
    m = re.findall(r'"reason":\s*"([^"]+)"', f["err"] or "")
    return m[0] if m else (f["err"] or "")[:200]


def build(D: dict, reports: dict) -> tuple:
    """(model, problems). D: collect.collect() output, each job with `report` (the key into reports). reports:
    {key: {"doc": campaign-report.json, "sha256": ..., "file": ...}}."""
    problems = []

    def check(ok, msg):
        if not ok:
            problems.append(msg)

    M = {"jobs": [], "inputs": [], "bootstrap": D["bootstrap"], "raw_files": D["files"],
         "earlier_files": D.get("earlier_files") or []}
    cats = {}
    for J in D["jobs"]:
        rep = reports[J["report"]]
        R = rep["doc"]
        M["inputs"].append({"file": "campaign-report.json of %s %s" % (J["campaign"], J["label"]),
                            "sha256": rep["sha256"]})
        r0 = R["runs"][0]
        check(r0["run_id"] == J["run"], "run id %s" % J["run"])
        cat = R["catalog"]
        cats[J["wl"]] = cat
        unsc = set(cat.get("unscored") or {})
        failed = list((r0.get("excluded") or {}).get("failed") or [])
        ans = list((r0.get("excluded") or {}).get("answers") or [])
        mq = R["merged"]["queries"]
        blk = R["summary"]["runs"][J["run"]]["queries"]
        sc = sorted([q for q in r0["scored_ids"] if q not in failed and q not in unsc and q in mq
                     and q in J["queries"] and J["queries"][q].get("cmp")], key=qkey)
        ser = R["tests"]["per_test"]["TC-SER-01"]
        s2 = R["tests"]["per_test"]["TC-SER-02"]
        Q = {}
        for q, x in J["queries"].items():
            row = {"q": q, "title": cat["titles"].get(q), "cats": cat["categories"].get(q) or [],
                   "scored": q in sc, "unscored_reason": (cat.get("unscored") or {}).get(q) if isinstance(
                       cat.get("unscored"), dict) else ("unscored companion (the earlier text of %s)" % q[:-1]
                                                        if q in unsc else None),
                   "excluded": ("failed executions" if q in failed else "answer check" if q in ans else None),
                   "reason": (r0.get("exclusion_reasons") or {}).get(q)}
            for s in ("os", "ch"):
                y = x[s]
                stt = y["stat"]
                fails = [dict(f, err=why(f)) for f in y["fail"]]
                if y["first"] and y["first"].get("status") != "ok":
                    y["first"] = dict(y["first"], err=why(y["first"]))
                row[s] = {"hot": y["hot"], "n": len(y["hot"]), "fail": fails, "warm": y["warm"],
                          "warm_fail": y["warm_fail"], "first": y["first"], "over": y.get("over")}
                if stt:
                    row[s].update({k: stt[k] for k in ("p50", "p90", "p95", "p99", "p25", "p75", "min", "max",
                                                        "mean", "dec")})
                # cross-check with the report's TC-SER-01 round 1 and TC-SER-02
                rr = (((ser.get(q) or {}).get(s) or {}).get("rounds") or {}).get("1")
                if rr and stt:
                    check(all(abs(a - b) <= 0.0051 for a, b in zip(sorted(rr["ms"]), sorted(y["hot"])))
                          and len(rr["ms"]) == len(y["hot"]), "%s %s %s hot list" % (J["label"], q, s))
                    check(abs(rr["p90"] - stt["p90"]) < 6e-4 and abs(rr["p99"] - stt["p99"]) < 6e-4,
                          "%s %s %s p90/p99 %s %s / %s %s" % (J["label"], q, s, rr["p90"], stt["p90"], rr["p99"],
                                                              stt["p99"]))
                    check(int(rr.get("errors") or 0) == len(y["fail"]), "%s %s %s errors" % (J["label"], q, s))
                f2 = (((s2.get(q) or {}).get(s) or {}).get("rounds") or {}).get("1")
                if f2 and y["first"] and y["first"]["status"] == "ok":
                    check(abs(f2 - y["first"]["ms"]) < 6e-4, "%s %s %s first" % (J["label"], q, s))
            if "ch_nocache" in x:
                row["chnc"] = {"hot": x["ch_nocache"]["hot"], "p50": (x["ch_nocache"]["stat"] or {}).get("p50"),
                               "p90": (x["ch_nocache"]["stat"] or {}).get("p90"), "n": len(x["ch_nocache"]["hot"]),
                               "fail": [dict(f, err=why(f)) for f in x["ch_nocache"]["fail"]]}
            c = x.get("cmp")
            if c:
                b = blk.get(q) or {}
                row["cmp"] = {k: c[k] for k in ("ratio", "diff", "r90", "r95", "r99", "d90", "d95", "d99", "diff_lo",
                                                "diff_hi", "ratio_q", "diff_q", "dec_diff", "dec_diff_lo",
                                                "dec_diff_hi", "p_os_slower", "seed")}
                row["cmp"]["boot_lo"], row["cmp"]["boot_hi"] = c["ratio_lo"], c["ratio_hi"]
                # the run's own scoring: ratio, interval, noise limit, verdict
                row["cmp"]["lo"], row["cmp"]["hi"] = b.get("lo"), b.get("hi")
                row["cmp"]["thr"] = b.get("threshold")
                row["cmp"]["verdict"] = VERD.get(b.get("reading"))
                check(close(b.get("ratio"), c["ratio"], 1e-9), "%s %s ratio %s %s" % (J["label"], q, b.get("ratio"),
                                                                                       c["ratio"]))
                if q in mq:
                    check(close(mq[q]["os_ms"], x["os"]["stat"]["p50"], 1e-6) and
                          close(mq[q]["ch_ms"], x["ch"]["stat"]["p50"], 1e-6), "%s %s medians" % (J["label"], q))
                    check(VERD.get((mq[q].get("readings") or [None])[0]) == row["cmp"]["verdict"],
                          "%s %s verdict" % (J["label"], q))
                # the run's own bootstrap, reproduced with its seeds: the interval ends are equal
                if b.get("lo"):
                    check(abs(c["ratio_lo"] - b["lo"]) < 1e-12 and abs(c["ratio_hi"] - b["hi"]) < 1e-12,
                          "%s %s CI %.4f-%.4f vs %.4f-%.4f" % (J["label"], q, c["ratio_lo"], c["ratio_hi"], b["lo"],
                                                               b["hi"]))
            Q[q] = row
        # overall, from the scored set
        ov = r0["overall"]
        my_geo = geo([Q[q]["cmp"]["ratio"] for q in sc])
        check(len(sc) == ov["n"], "%s n %d vs %d" % (J["label"], len(sc), ov["n"]))
        check(close(my_geo, ov["geomean"], 1e-9), "%s overall %s vs %s" % (J["label"], my_geo, ov["geomean"]))
        fq = [q for q in sc if (Q[q]["os"]["first"] or {}).get("status") == "ok" and
              (Q[q]["ch"]["first"] or {}).get("status") == "ok"]
        cnt = {k: [q for q in sc if Q[q]["cmp"]["verdict"] == k] for k in ("ch", "os", "nd")}
        aa = {s: (J["aa"].get(s) or {}).get("drift_p90") for s in ("os", "ch")}
        nc = [q for q in sc if Q[q].get("chnc") and Q[q]["chnc"]["p50"]]
        # storage and load, counted attempts (with every attempt kept)
        sto = {}
        for s in ("os", "ch"):
            cur = [a for a in J["sto"][s] if a["current"]][0]
            sto[s] = {"total": sum((t.get("bytes_on_disk") or t.get("bytes") or 0) for t in cur["targets"].values()),
                      "targets": {t: (v.get("bytes_on_disk") or v.get("bytes")) for t, v in cur["targets"].items()},
                      "attempts": [{"attempt": a["attempt"], "current": a["current"], "status": a["status"],
                                    "gates_failed": a["gates_failed"], "read_at": a["read_at"],
                                    "total": sum((t.get("bytes_on_disk") or t.get("bytes") or 0)
                                                 for t in a["targets"].values()),
                                    "targets": {t: (v.get("bytes_on_disk") or v.get("bytes"))
                                                for t, v in a["targets"].items()}} for a in J["sto"][s]]}
        cur_os = [a for a in J["sto"]["os"] if a["current"]][0]
        cur_ch = [a for a in J["sto"]["ch"] if a["current"]][0]
        pqb = sum((v.get("manifest_bytes") or 0) for v in cur_os["dataset"].values())
        # the Parquet source per table, as both systems' counted storage units read it
        pq_t = {t: {"bytes": v.get("manifest_bytes"), "rows": v.get("manifest_rows")}
                for t, v in cur_os["dataset"].items()}
        check(pq_t == {t: {"bytes": v.get("manifest_bytes"), "rows": v.get("manifest_rows")}
                       for t, v in cur_ch["dataset"].items()}, "%s Parquet source differs between systems" % J["label"])
        rsum = (((R["tests"]["per_test"]["TC-STO-01"]["summary"] or {}).get("1") or {}).get("bytes") or {})
        check(sto["os"]["total"] == (rsum.get("os_disk") or {}).get("total"), "%s os storage %s vs %s" % (
            J["label"], sto["os"]["total"], (rsum.get("os_disk") or {}).get("total")))
        check(sto["ch"]["total"] == (rsum.get("ch_disk") or {}).get("total"), "%s ch storage" % J["label"])
        ing = {}
        for s in ("os", "ch"):
            cur = [a for a in J["ing"][s] if a["current"]][0]
            ing[s] = {"rows": cur["rows"], "rows_per_s": cur["rows_per_s"], "seconds": cur["seconds"],
                      "targets": cur["targets"], "attempts": [{k: a[k] for k in ("attempt", "current", "status",
                                                                                  "rows", "rows_per_s", "targets")}
                                                              for a in J["ing"][s]]}
            check(close(ing[s]["rows_per_s"], R["tests"]["per_test"]["TC-ING-01"][s]["mean_rows_per_s"], 1e-6),
                  "%s %s ingest" % (J["label"], s))
        vb = {t: (R["tests"]["per_test"][t].get("1") or {}) for t in ("TC-VAL-01", "TC-VAL-02")}
        for t in vb:
            check(vb[t].get("counts") == J["val"][t]["counts"], "%s %s counts" % (J["label"], t))
        lerr = []
        for s in ("os", "ch"):
            for t in ((((R["tests"]["per_test"]["TC-ING-01"].get(s) or {}).get("load_errors") or {}).get("1") or {})
                      .get("targets") or {}).values():
                for g in t.get("groups") or []:
                    lerr.append(dict(g, system=s))
        sysd = R.get("systems") or {}
        osset = list((sysd.get("os_cluster_settings") or {}).values())
        job = {"wl": J["wl"], "tier": J["tier"], "label": J["label"], "campaign": J["campaign"], "run": J["run"],
               "stack": J["stack"], "s3": J["s3"],
               "rows": ing["os"]["rows"], "scored": sc, "excluded": {"failed": failed, "answers": ans},
               "reasons": r0.get("exclusion_reasons") or {},
               "overall": {"ratio": ov["geomean"], "lo": ov["lo"], "hi": ov["hi"], "n": ov["n"]},
               "gm": {"os": geo([Q[q]["os"]["p50"] for q in sc]), "ch": geo([Q[q]["ch"]["p50"] for q in sc])},
               "sum": {"os": sum(Q[q]["os"]["p50"] for q in sc), "ch": sum(Q[q]["ch"]["p50"] for q in sc)},
               "pct": {p: geo([Q[q]["os"][p] / Q[q]["ch"][p] for q in sc]) for p in ("p90", "p95", "p99")},
               "gm_pct": {p: {s: geo([Q[q][s][p] for q in sc]) for s in ("os", "ch")} for p in ("p50", "p90", "p95",
                                                                                                 "p99")},
               "first": {"ratio": geo([Q[q]["os"]["first"]["ms"] / Q[q]["ch"]["first"]["ms"] for q in fq]),
                         "n": len(fq), "os": geo([Q[q]["os"]["first"]["ms"] for q in fq]),
                         "ch": geo([Q[q]["ch"]["first"]["ms"] for q in fq])},
               "counts": {k: len(v) for k, v in cnt.items()}, "by_verdict": cnt,
               "aa": aa, "aa_per": {s: (J["aa"].get(s) or {}).get("per") for s in ("os", "ch")},
               "thr": max([0.05] + [v for v in aa.values() if v is not None]),
               "nocache": {"n": len(nc), "ratio": geo([Q[q]["os"]["p50"] / Q[q]["chnc"]["p50"] for q in nc]),
                           "ch_cost": geo([Q[q]["chnc"]["p50"] / Q[q]["ch"]["p50"] for q in nc]),
                           "ratio_same": geo([Q[q]["cmp"]["ratio"] for q in nc])},
               "cal": J["cal"], "win": J["win"], "ing": ing, "sto": sto, "parquet_bytes": pqb,
               "val": {t: {"counts": J["val"][t]["counts"], "excluded": J["val"][t]["excluded"],
                           "by_outcome": vb[t].get("by_outcome")} for t in vb},
               "load_errors": lerr, "serial_failures": R.get("serial_failures") or [],
               "unit_attempts": J["unit_attempts"],
               "versions": (sysd.get("versions") or {}).get(J["run"]),
               "service_software": r0.get("service_software"), "plan": r0.get("plan"),
               "code_hash": (r0.get("record") or {}).get("code_hash"),
               "hw": ((sysd.get("hardware") or {}).get(J["run"])),
               "cost": ((((R.get("tests") or {}).get("cost") or {}).get("1") or {}).get("sut_usd_per_h")),
               "serial_params": (R.get("tests") or {}).get("serial_params"),
               "examples": {q: {"texts": (e.get("texts") or {}), "literals": e.get("literals")}
                            for q, e in (R["summary"].get("examples") or {}).items()},
               "queries": Q,
               # not embedded in the page (page.DROP): the inputs of the storage, settings and re-read sections
               "parquet_t": pq_t, "sto_ident": J.get("sto_ident") or {},
               "os_settings": osset[0] if len(osset) == 1 else None, "n_os_settings_records": len(osset),
               "started": min((a.get("started") or "~") for u in J["unit_attempts"].values() for a in u),
               "ended": max((a.get("ended") or "") for u in J["unit_attempts"].values() for a in u)}
        M["jobs"].append(job)
    M["catalog"] = {wl: {"labels": c["labels"], "order": c["order"]} for wl, c in cats.items()}
    by = {(j["wl"], j["label"]): j for j in M["jobs"]}
    # repeat runs: two or more runs of one workload and tier in one campaign; the first (by label) against each other
    groups = {}
    for j in M["jobs"]:
        groups.setdefault((j["wl"], j["tier"], j["campaign"]), []).append(j["label"])
    M["pairs"] = []
    for (wl, _tier, _c), labels in groups.items():
        for b in labels[1:]:
            a = labels[0]
            A, Bj = by[(wl, a)], by[(wl, b)]
            com = sorted(set(A["scored"]) & set(Bj["scored"]), key=qkey)
            rows = []
            for q in com:
                ca, cb = A["queries"][q]["cmp"], Bj["queries"][q]["cmp"]
                rows.append({"q": q, "ra": ca["ratio"], "rb": cb["ratio"],
                             "lr": abs(math.log(cb["ratio"] / ca["ratio"])),
                             "da": ca["diff"], "db": cb["diff"], "va": ca["verdict"], "vb": cb["verdict"],
                             "b_in_a": ca["lo"] <= cb["ratio"] <= ca["hi"],
                             "a_in_b": cb["lo"] <= ca["ratio"] <= cb["hi"],
                             "os_lr": abs(math.log(Bj["queries"][q]["os"]["p50"] / A["queries"][q]["os"]["p50"])),
                             "ch_lr": abs(math.log(Bj["queries"][q]["ch"]["p50"] / A["queries"][q]["ch"]["p50"]))})
            if not rows:
                continue
            lrs = sorted(r["lr"] for r in rows)
            M["pairs"].append({"a": a, "b": b, "n": len(rows), "rows": rows,
                               "agree": sum(r["va"] == r["vb"] for r in rows),
                               "b_in_a": sum(r["b_in_a"] for r in rows),
                               "med_lr": st.median(lrs),
                               "p90_lr": lrs[min(len(lrs) - 1, int(math.ceil(0.9 * len(lrs))) - 1)],
                               "os_med_lr": st.median(r["os_lr"] for r in rows),
                               "ch_med_lr": st.median(r["ch_lr"] for r in rows),
                               "overall_ba": Bj["overall"]["ratio"] / A["overall"]["ratio"]})
            M["pairs"][-1]["wl"] = wl
    # one verdict per query and run: how consistent is it
    M["consistency"] = {}
    wls = list(dict.fromkeys(j["wl"] for j in M["jobs"]))
    for wl in wls:
        labels = [j["label"] for j in M["jobs"] if j["wl"] == wl]
        qs = sorted(set().union(*[set(by[(wl, lb)]["queries"]) for lb in labels]), key=qkey)
        out = {}
        for q in qs:
            v = [(by[(wl, lb)]["queries"].get(q) or {}).get("cmp", {}).get("verdict")
                 if q in by[(wl, lb)]["scored"] else None for lb in labels]
            got = [x for x in v if x]
            kind = None
            if got:
                kind = ("all_" + got[0]) if len(set(got)) == 1 else "mixed"
            out[q] = {"v": v, "kind": kind, "n": len(got)}
        M["consistency"][wl] = {"labels": labels, "queries": out}
    return M, problems

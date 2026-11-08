# SPDX-License-Identifier: Apache-2.0
"""TC-VAL-01 answer equivalence (joint unit) and TC-CAP-01 capability table (joint unit)."""
from __future__ import annotations

import json
import os

from .. import answers, backends, render, rules
from ..rundir import read_json, write_json


def _dump(path, rows):
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")


def run(ctx) -> dict:
    p = ctx.params
    os_be, ch_be = ctx.backend("os", "ppl"), ctx.backend("ch", "chsql")
    sql_be = None
    rc = ctx.rctx()
    size_limit = int(ctx.env.get("os_size_limit", 10000))
    entries = []
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        for i in range(int(p.get("literal_sets", 3))):
            lit = render.literals(q, ctx.round, i, "val", rc)
            e, ans = answers.check(q, os_be, ch_be, lit, ctx.unit, i, float(p.get("timeout_s", 120)), size_limit,
                                   ctx.seq, join_maxout=None if ctx.env.get("kind") == "fake" else
                                   int(ctx.env.get("os_join_maxout", answers.JOIN_MAXOUT_DEFAULT)))
            if p.get("include_sql_variants", True) and q.text("os", "sql") and ans["os"]["columns"]:
                sql_be = sql_be or ctx.backend("os", "sql")
                t = render.render(q, "os", "sql", lit)
                r = sql_be.execute(t, timeout_s=float(p.get("timeout_s", 120)),
                                   query_id=ctx.qid_for(qid, "sqlvar", e["literal_key"]), capture=True)
                if r.ok:
                    v = rules.compare(answers.resolved_eq(q.equivalence, lit), {"columns": r.columns, "rows": r.rows},
                                      ans["ch"], ref=ans.get("ref"), pred=ans.get("pred"))
                    e["sql_variant"] = {"outcome": v["outcome"], "reason": v["reason"]}
                else:
                    e["sql_variant"] = {"outcome": "error", "reason": r.error}
            entries.append(e)
            for side in ("os", "ch", "ref"):
                if side in ans:
                    _dump(os.path.join(ctx.ad, "answers-%s.jsonl" % side),
                          [{"qid": qid, "literal_set": i, "literal_key": e["literal_key"], **ans[side]}])
    summary = answers.summarize(entries)
    inv = None
    if p.get("invariants", True):
        inv = backends.run_qualify(ctx.env, "G-17", "ch", {"round": ctx.round, "tier": ctx.plan.tier}, ctx.ad)
    write_json(os.path.join(ctx.ad, "validation.json"), {"entries": entries, "summary": summary, "invariants": inv})
    counts = {}
    for s in summary.values():
        counts[s["outcome"]] = counts.get(s["outcome"], 0) + 1
    return {"status": "ok", "counts": counts, "scored": sorted(q for q, s in summary.items() if s["scored"]),
            "excluded": sorted(q for q, s in summary.items() if not s["scored"]), "queries": len(summary)}


def run_capability(ctx) -> dict:
    p = ctx.params
    rc = ctx.rctx()
    rows = []
    for system in ("os", "ch"):
        for qid in ctx.step.queries:
            q = ctx.cat.get(qid)
            for (s, lang) in q.texts:
                if s != system or (lang == "sql" and not p.get("include_sql_variants", True)):
                    continue
                r = ctx.backend(s, lang).explain(render.render(q, s, lang, render.literals(q, ctx.round, 0, "hot", rc)))
                if not r.ok:
                    rows.append({"item": qid, "system": s, "lang": lang, "kind": "parse", "status": "unsupported",
                                 "reason": r.error})
    for qid in p.get("probes") or []:
        q = ctx.cat.get(qid)
        for (s, lang) in q.texts:
            r = ctx.backend(s, lang).execute(render.render(q, s, lang, render.literals(q, ctx.round, 0, "probe", rc)),
                                             timeout_s=60, query_id=ctx.qid_for(qid, "probe", "p"), capture=False)
            rows.append({"item": qid, "title": q.title, "system": s, "lang": lang, "kind": "probe",
                         "status": "supported" if r.ok else "unsupported", "reason": r.error})
    for qid in ctx.cat.ids():
        for side, why in ctx.cat.unsupported(qid).items():
            rows.append({"item": qid, "title": ctx.cat.get(qid).title, "system": side,
                         "lang": backends.LANG_OF.get(side, side), "kind": "catalog", "status": "unsupported",
                         "reason": why})
    for r_ in range(1, ctx.round + 1):
        val = None
        for a in reversed(ctx.run.attempts("r%d-TC-VAL-01-both" % r_)):
            val = read_json(ctx.run.p("r%d-TC-VAL-01-both" % r_, "a%d" % a["attempt"], "validation.json"))
            if val:
                break
        errs = {}
        for e in (val or {}).get("entries") or []:
            for side in ("os", "ch"):
                st = (e.get(side) or {})
                if st.get("status") not in (None, "ok") and e["qid"] not in errs:
                    errs[e["qid"]] = (side, st.get("error") or st.get("status"))
        for qid, s in ((val or {}).get("summary") or {}).items():
            if s.get("outcome") == "error" and qid in errs:
                side, why = errs[qid]
                rows.append({"item": qid, "system": side, "lang": backends.LANG_OF[side], "kind": "execute",
                             "round": r_, "status": "unsupported", "reason": str(why)[:500]})
                continue
            if not s.get("scored"):
                rows.append({"item": qid, "system": "both", "kind": "answer", "round": r_,
                             "status": s["outcome"] if s["g13"] == "pass" else "result size (G-13)",
                             "reason": "; ".join(s.get("reasons", [])[:2])})
    return {"status": "ok", "rows": rows}

# SPDX-License-Identifier: Apache-2.0
"""TC-VAL-01 answer equivalence (joint unit) and TC-CAP-01 capability table (joint unit)."""
from __future__ import annotations

import json
import os

from .. import answers, backends, rawresp, render, rules
from ..rundir import read_json, write_json
from .common import ublock


def _dump(path, rows):
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")


def _keep_raw(ad: str, qid: str, i: int, e: dict, ans: dict, variant: str | None = None) -> None:
    """D-130: the OS-OPT and CH bodies of one answer as received, beside its parsed rows (obench.rawresp)."""
    for side in rawresp.SIDES:
        rec = rawresp.line(qid, i, e["literal_key"], e[side], (ans.get("raw") or {}).get(side), variant=variant)
        if rec is not None:
            rawresp.append(os.path.join(ad, rawresp.file_name(side, variant)), rec)


def _uses_qlogs(q) -> bool:
    return any("${os_qlogs}" in (t or "") for t in (q.texts or {}).values())


def run(ctx) -> dict:
    """TC-VAL-01/02. D-94: every literal set gets a window of its own (block = the test id). D-98 G-20
    (`g20_max_empty`): a query empty on both systems in more than that share of its literal sets fails. D-100
    (`os_variants: [qlogs_tpl]`): suite Q queries are also checked on the template-layout index, with literal sets
    of their own, recorded separately (`variants`) and never mixed into the scored summary. D-130
    (`raw_responses`, default true): the OS-OPT and CH response body of every answer is kept as received in
    raw-os.jsonl.gz and raw-ch.jsonl.gz, the OpenSearch SQL variant's in raw-os-sql.jsonl.gz and each os_variants
    index's in raw-<variant>-os.jsonl.gz and raw-<variant>-ch.jsonl.gz (obench.rawresp); these executions are not
    timed."""
    p = ctx.params
    os_be, ch_be = ctx.backend("os", "ppl"), ctx.backend("ch", "chsql")
    sql_be = None
    rc = ctx.rctx()
    ub = ublock(ctx)
    size_limit = int(ctx.env.get("os_size_limit", 10000))
    n_sets = int(p.get("literal_sets", 3))
    keep_raw = bool(p.get("raw_responses", True))
    entries, variants = [], {}
    maxout = None if ctx.env.get("kind") == "fake" else int(ctx.env.get("os_join_maxout",
                                                                         answers.JOIN_MAXOUT_DEFAULT))
    for v in p.get("os_variants") or []:
        key = "os_" + str(v)
        rcv = ctx.rctx()
        if key not in rcv.targets:
            raise KeyError("render targets have no %s" % key)
        rcv.targets = dict(rcv.targets, os_qlogs=rcv.targets[key])
        ents = []
        for qid in ctx.step.queries:
            q = ctx.cat.get(qid)
            if not _uses_qlogs(q):
                continue
            for i in range(n_sets):
                lit = render.literals(q, ctx.round, n_sets + i, "val", rcv, block=ub)
                e, ans = answers.check(q, os_be, ch_be, lit, ctx.unit + ":" + str(v), i,
                                       float(p.get("timeout_s", 120)), size_limit, ctx.seq, join_maxout=maxout,
                                       raw=keep_raw)
                e["os_target"] = str(v)
                ents.append(e)
                _dump(os.path.join(ctx.ad, "answers-%s-os.jsonl" % v),
                      [{"qid": qid, "literal_set": i, "literal_key": e["literal_key"], **ans["os"]}])
                _keep_raw(ctx.ad, qid, i, e, ans, variant=str(v))
        variants[str(v)] = {"entries": ents, "summary": answers.summarize(ents, p.get("g20_max_empty"))}
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        for i in range(n_sets):
            lit = render.literals(q, ctx.round, i, "val", rc, block=ub)
            e, ans = answers.check(q, os_be, ch_be, lit, ctx.unit, i, float(p.get("timeout_s", 120)), size_limit,
                                   ctx.seq, join_maxout=maxout, raw=keep_raw)
            if p.get("include_sql_variants", True) and q.text("os", "sql") and ans["os"]["columns"]:
                sql_be = sql_be or ctx.backend("os", "sql")
                t = render.render(q, "os", "sql", lit)
                r = sql_be.execute(t, timeout_s=float(p.get("timeout_s", 120)),
                                   query_id=ctx.qid_for(qid, "sqlvar", e["literal_key"]), capture=True,
                                   **({"raw": True} if keep_raw else {}))
                rec = rawresp.line(qid, i, e["literal_key"], {"status": r.status, "http_status": r.http_status},
                                   getattr(r, "raw", None))
                if rec is not None:
                    rawresp.append(os.path.join(ctx.ad, rawresp.file_name(rawresp.SQL_SIDE)), rec)
                if r.ok:
                    v = rules.compare(answers.resolved_eq(q.equivalence, lit), {"columns": r.columns, "rows": r.rows},
                                      ans["ch"], ref=ans.get("ref"), pred=ans.get("pred"))
                    e["sql_variant"] = {"outcome": v["outcome"], "reason": v["reason"]}
                else:
                    e["sql_variant"] = {"outcome": "error", "reason": r.error}
            entries.append(e)
            for side in ("os", "ch", "ref", "pred"):     # pred (D-121): the predicate count and fetched rows
                if side in ans:
                    _dump(os.path.join(ctx.ad, "answers-%s.jsonl" % side),
                          [{"qid": qid, "literal_set": i, "literal_key": e["literal_key"], **ans[side]}])
            _keep_raw(ctx.ad, qid, i, e, ans)
    summary = answers.summarize(entries, p.get("g20_max_empty"))
    inv = None
    if p.get("invariants", True):
        inv = backends.run_qualify(ctx.env, "G-17", "ch", {"round": ctx.round, "tier": ctx.plan.tier}, ctx.ad)
    write_json(os.path.join(ctx.ad, "validation.json"), {"entries": entries, "summary": summary, "invariants": inv,
                                                         "variants": variants})
    counts = {}
    for s in summary.values():
        counts[s["outcome"]] = counts.get(s["outcome"], 0) + 1
    out = {"status": "ok", "counts": counts, "scored": sorted(q for q, s in summary.items() if s["scored"]),
           "excluded": sorted(q for q, s in summary.items() if not s["scored"]), "queries": len(summary)}
    if p.get("g20_max_empty") is not None:
        out["g20"] = {"max_empty_share": float(p["g20_max_empty"]),
                      "failed": sorted(q for q, s in summary.items() if s.get("g20") == "fail"),
                      "empty_share": {q: round(s["empty_share"], 4) for q, s in summary.items() if s["empty_sets"]}}
    if variants:
        out["variants"] = {v: {"scored": sorted(q for q, s in d["summary"].items() if s["scored"]),
                               "excluded": sorted(q for q, s in d["summary"].items() if not s["scored"])}
                           for v, d in variants.items()}
    return out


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

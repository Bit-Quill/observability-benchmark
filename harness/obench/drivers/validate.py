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


def _summary_out(summary: dict) -> dict:
    counts = {}
    for s in summary.values():
        counts[s["outcome"]] = counts.get(s["outcome"], 0) + 1
    return {"counts": counts, "scored": sorted(q for q, s in summary.items() if s["scored"]),
            "excluded": sorted(q for q, s in summary.items() if not s["scored"]), "queries": len(summary)}


def _keep_raw(ad: str, qid: str, i: int, e: dict, ans: dict, ch_system: str = "ch", os_too: bool = True) -> None:
    """D-130: the OS-OPT and ClickHouse bodies of one answer as received, beside its parsed rows (obench.rawresp);
    the ClickStack schema's ClickHouse bodies go to raw-ch-cs.jsonl.gz, as its answers go to answers-ch-cs.jsonl."""
    for side in rawresp.SIDES:
        if side == "os" and not os_too:
            continue
        rec = rawresp.line(qid, i, e["literal_key"], e[side], (ans.get("raw") or {}).get(side))
        if rec is not None:
            rawresp.append(os.path.join(ad, rawresp.file_name(side, schema=ch_system)), rec)


def sql_variant_verdict(q, lit: dict, r, entry: dict, ans: dict) -> dict:
    """The OpenSearch SQL variant's answer `r` against the ClickHouse answer of the same literal set. D-149: an error
    unless both executions succeeded (a failed ClickHouse execution has no rows, which an empty variant answer would
    match)."""
    if not r.ok:
        return {"outcome": "error", "reason": r.error}
    if (entry.get("ch") or {}).get("status") != "ok":
        return {"outcome": "error", "reason": "ClickHouse execution failed: %s" % (entry.get("ch") or {}).get("status")}
    v = rules.compare(answers.resolved_eq(q.equivalence, lit), {"columns": r.columns, "rows": r.rows}, ans["ch"],
                      ref=ans.get("ref"), pred=ans.get("pred"))
    return {"outcome": v["outcome"], "reason": v["reason"]}


def run(ctx) -> dict:
    """TC-VAL-01/02. D-94: every literal set gets a window of its own (block = the test id). D-98 G-20
    (`g20_max_empty`): a query empty on both systems in more than that share of its literal sets fails.

    OS-OPT is compared with each ClickHouse schema of the step on the same literal sets (D-158: new plans run the
    ClickStack tables, cs, alone; a step recorded with ch, the exporter tables, and cs also compares the two);
    OS-OPT runs each text once. Each comparison has its own entries and summary, so each
    has its own scored query set: `summary` (the first ClickHouse schema of the step) and `systems.<schema>.summary`
    (any other). The exact references and row fetches of a comparison run on its own ClickHouse schema. D-130
    (`raw_responses`, default true): the OS-OPT and ClickHouse response body of every answer is kept as received in
    raw-os.jsonl.gz, raw-ch.jsonl.gz (exporter) and raw-ch-cs.jsonl.gz (ClickStack), the OpenSearch SQL variant's in
    raw-os-sql.jsonl.gz (obench.rawresp); these executions are not timed."""
    p = ctx.params
    chs = [s for s in ctx.step.systems if s in ("ch", "cs")] or ["cs"]     # D-158: ClickStack in new runs
    os_be = ctx.backend("os", "ppl")
    ch_be = {s: ctx.backend(s, "chsql") for s in chs}
    sql_be = None
    rc = ctx.rctx()
    ub = ublock(ctx)
    size_limit = int(ctx.env.get("os_size_limit", 10000))
    n_sets = int(p.get("literal_sets", 3))
    keep_raw = bool(p.get("raw_responses", True))
    entries = {s: [] for s in chs}
    maxout = None if ctx.env.get("kind") == "fake" else int(ctx.env.get("os_join_maxout",
                                                                         answers.JOIN_MAXOUT_DEFAULT))
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        for i in range(n_sets):
            lit = render.literals(q, ctx.round, i, "val", rc, block=ub)
            got, os_res = {}, None
            for s in chs:
                if q.text(s, "chsql") is None:
                    continue
                e, ans = answers.check(q, os_be, ch_be[s], lit, ctx.unit, i, float(p.get("timeout_s", 120)),
                                       size_limit, ctx.seq, join_maxout=maxout, ch_system=s, os_result=os_res,
                                       raw=keep_raw)
                os_res = ans.pop("_os_result")
                _keep_raw(ctx.ad, qid, i, e, ans, ch_system=s, os_too=s == chs[0])
                got[s] = ans
                if s == chs[0] and p.get("include_sql_variants", True) and q.text("os", "sql") and \
                        ans["os"]["columns"]:
                    sql_be = sql_be or ctx.backend("os", "sql")
                    t = render.render(q, "os", "sql", lit)
                    r = sql_be.execute(t, timeout_s=float(p.get("timeout_s", 120)),
                                       query_id=ctx.qid_for(qid, "sqlvar", e["literal_key"]), capture=True,
                                       **({"raw": True} if keep_raw else {}))
                    rec = rawresp.line(qid, i, e["literal_key"], {"status": r.status, "http_status": r.http_status},
                                       getattr(r, "raw", None))
                    if rec is not None:
                        rawresp.append(os.path.join(ctx.ad, rawresp.file_name(rawresp.SQL_SIDE)), rec)
                    e["sql_variant"] = sql_variant_verdict(q, lit, r, e, ans)
                entries[s].append(e)
                suffix = "" if s == "ch" else "-" + s
                for side in ("os", "ch", "ref", "pred"):     # pred (D-121): the predicate count and fetched rows
                    if side in ans and not (side == "os" and s != chs[0]):
                        _dump(os.path.join(ctx.ad, "answers-%s%s.jsonl" % (side, "" if side == "os" else suffix)),
                              [{"qid": qid, "literal_set": i, "literal_key": e["literal_key"], **ans[side]}])
    summ = {s: answers.summarize(entries[s], p.get("g20_max_empty")) for s in chs}
    inv = None
    if p.get("invariants", True):
        # G-17 on the comparison's ClickHouse schema (ClickStack in new runs, D-158)
        inv = backends.run_qualify(ctx.env, "G-17", chs[0], {"round": ctx.round, "tier": ctx.plan.tier}, ctx.ad)
    first = chs[0]
    doc = {"entries": entries[first], "summary": summ[first], "invariants": inv, "ch_system": first,
           "systems": {s: {"entries": entries[s], "summary": summ[s]} for s in chs if s != first}}
    write_json(os.path.join(ctx.ad, "validation.json"), doc)
    out = {"status": "ok", **_summary_out(summ[first])}
    out["systems"] = {s: _summary_out(summ[s]) for s in chs}
    if p.get("g20_max_empty") is not None:
        out["g20"] = {"max_empty_share": float(p["g20_max_empty"]),
                      "failed": sorted(q for q, s in summ[first].items() if s.get("g20") == "fail"),
                      "empty_share": {q: round(s["empty_share"], 4) for q, s in summ[first].items()
                                      if s["empty_sets"]}}
    return out


def run_capability(ctx) -> dict:
    p = ctx.params
    rc = ctx.rctx()
    rows = []
    for system in ctx.step.systems:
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
        first_ch = (val or {}).get("ch_system") or "ch"         # the step's first ClickHouse schema
        comparisons = [(first_ch, val)] + \
            [(k, v) for k, v in ((val or {}).get("systems") or {}).items()]
        for chs, vd in comparisons:
            errs = {}
            for e in (vd or {}).get("entries") or []:
                for side in ("os", "ch"):
                    st = (e.get(side) or {})
                    if st.get("status") not in (None, "ok") and e["qid"] not in errs:
                        errs[e["qid"]] = (side if side == "os" else chs, st.get("error") or st.get("status"))
            for qid, s in ((vd or {}).get("summary") or {}).items():
                if s.get("outcome") == "error" and qid in errs:
                    side, why = errs[qid]
                    rows.append({"item": qid, "system": side, "lang": backends.LANG_OF[side], "kind": "execute",
                                 "round": r_, "status": "unsupported", "reason": str(why)[:500]})
                    continue
                if not s.get("scored"):
                    rows.append({"item": qid, "system": "both" if chs == first_ch else "os-" + chs, "kind": "answer",
                                 "round": r_,
                                 "status": s["outcome"] if s["g13"] == "pass" else "result size (G-13)",
                                 "reason": "; ".join(s.get("reasons", [])[:2])})
    return {"status": "ok", "rows": rows}

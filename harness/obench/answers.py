# SPDX-License-Identifier: Apache-2.0
"""Answer checker (TC-VAL-01): runs one query with one literal set on OS-OPT and on one ClickHouse schema (`ch`, the
exporter tables, or `cs`, the ClickStack tables), the exact reference and the row checks its rule needs, applies the
rule and the result-size gate G-13. The helper queries are derived from that schema's own ClickHouse text, so no rule
needs a hand-written check query:

  exact reference   quantile( -> quantileExact(, uniq( -> uniqExact(               (D-25)
  rank band         quantile(p)( -> quantileExact(p -/+ w)(, w = min(0.01, (1-p)/2)  (D-25, percentile metrics)
  predicate count   SELECT count() AS n FROM (<text without its final LIMIT>)
  row fetch         SELECT * FROM (<text without its final LIMIT>) WHERE row_id IN (..)
                    or WHERE toUnixTimestamp64Milli(`@timestamp`) IN (..) when only (@timestamp, body) is projected
                    or WHERE request_id IN ('..') for a W2 row (D-308)
Only integers taken from the answers, and W2 request ids checked to be hex, are interpolated into these texts.
"""
from __future__ import annotations

import re

from . import evidence, render, rules

REQUEST_ID = re.compile(r"[0-9a-f]{1,64}")      # the W2 request ids (D-308): the only text a helper query quotes
LIMIT_TAIL = re.compile(r"\s+LIMIT\s+\d+\s*;?\s*$", re.I)
OS_ROW_CAP_DEFAULT = 10000
CH_ROW_LIMIT = 1000


def strip_limit(text: str) -> str:
    return LIMIT_TAIL.sub("", text.strip())


# the key may be a quoted column or a map lookup (D-124: the ClickStack pod column or ResourceAttributes[...])
LIMIT_BY = re.compile(r"\s+LIMIT\s+\d+\s+BY\s+(?:`[^`]+`|[A-Za-z_][\w.`]*)(?:\['[^']*'\])?\s*$", re.I)


def predicate_text(text: str) -> str:
    """The query's row predicate: final LIMIT and a trailing LIMIT n BY removed (a dedup picks any one row per key,
    so the row an engine returned is checked against every row of the predicate, not the one CH picked)."""
    return LIMIT_BY.sub("", strip_limit(text))


def count_text(ch_text: str) -> str:
    return "SELECT count() AS n FROM (%s)" % strip_limit(ch_text)


def fetch_text(ch_text: str, cols: list, rows: list) -> str | None:
    kc = rules.row_key_columns(cols)
    if not kc or not rows:
        return None
    inner = predicate_text(ch_text)
    if kc == ["row_id"]:
        ids = sorted({int(rules.norm(r[cols.index("row_id")])) for r in rows})
        return "SELECT * FROM (%s) WHERE row_id IN (%s)" % (inner, ", ".join(map(str, ids)))
    if kc == ["timestamp", "request_id"]:            # D-308: a W2 row fetch; ids are checked before they are quoted
        ids = sorted({str(r[cols.index("request_id")]) for r in rows} - {""})
        bad = [x for x in ids if not REQUEST_ID.fullmatch(x)]
        if bad:
            raise ValueError("request id %r is not a hex id" % bad[0][:40])
        # D-350: a background line has no request id; it is fetched by its time among the rows without one. The
        # reading's ms is rounded (rules.norm) and ClickHouse's toUnixTimestamp64Milli truncates, so the ms on either
        # side are fetched too; a fetched row no returned row has is never compared
        ms = sorted({int(rules.norm(r[cols.index("timestamp")])) + d for r in rows
                     if str(r[cols.index("request_id")]) == "" for d in (-1, 0, 1)})
        conds = ["request_id IN (%s)" % ", ".join("'%s'" % x for x in ids)] if ids else []
        if ms:
            conds.append("(request_id = '' AND toUnixTimestamp64Milli(timestamp) IN (%s))" % ", ".join(map(str, ms)))
        return "SELECT * FROM (%s) WHERE %s" % (inner, " OR ".join(conds))
    ms = sorted({int(rules.norm(r[cols.index("@timestamp")])) for r in rows})
    return "SELECT * FROM (%s) WHERE toUnixTimestamp64Milli(`@timestamp`) IN (%s)" % (inner, ", ".join(map(str, ms)))


def query_id(unit: str, qid: str, purpose: str, lk: str, n) -> str:
    return "%s:%s:%s:%s:%s" % (unit, qid, purpose, lk, n)


def resolved_eq(eq: dict, lit: dict) -> dict:
    out = {}
    for k, v in (eq or {}).items():
        out[k] = render.expand(v, lit) if isinstance(v, str) and "${" in v else v
    return out


def is_cap_query(eq: dict) -> bool:
    return "os_size_limit" in str((eq or {}).get("n", ""))


def _ans(res):
    return {"columns": list(res.columns or []), "rows": list(res.rows or [])}


def _side(res):
    return {"status": res.status, "n_rows": res.n_rows, "n_bytes": res.n_bytes, "error": res.error,
            "http_status": res.http_status, "latency_ms": round(res.latency_ms, 3)}


JOIN_MAXOUT_DEFAULT = 50000
JOIN_LIMIT_IN_PLAN = "JOIN_SUBSEARCH_MAXOUT"      # the plan node type of the PPL join's right-side cap


def join_limit_in_plan(os_be, os_text: str) -> bool | None:
    """Whether OS-OPT's plan for this text caps the join's right side (D-182). True when the `_explain` plan holds a
    JOIN_SUBSEARCH_MAXOUT limit, False when it holds none, None when the plan could not be read. On the analytics
    engine route of an OPTIMIZED domain the plan holds none, and the join reads its whole right side."""
    r = os_be.explain(os_text)
    if not r.ok or not r.rows:
        return None
    return JOIN_LIMIT_IN_PLAN in str(r.rows[0][0])


def g13(q, eq, os_res, ch_res, size_limit: int, right: dict | None = None) -> dict:
    cap = is_cap_query(eq)
    out = {"os_rows": os_res.n_rows, "ch_rows": ch_res.n_rows, "size_limit": size_limit, "cap_query": cap}
    if cap:
        ok = os_res.n_rows == size_limit and ch_res.n_rows == size_limit
        out["reason"] = "" if ok else "the cap query must return exactly the size limit on both engines"
    else:
        # a query whose head returns `max_rows` rows by design (Q6: newest 1,000 logs, D-104) may reach that count
        cap_rows = int((getattr(q, "meta", None) or {}).get("max_rows") or 0)
        ch_ok = ch_res.n_rows <= cap_rows if cap_rows else ch_res.n_rows < CH_ROW_LIMIT
        ok = os_res.n_rows < size_limit and (os_res.n_rows <= cap_rows if cap_rows else True) and ch_ok
        out["reason"] = "" if ok else "answer at or above the row limit (OS-OPT truncates silently at the size limit)"
        if cap_rows:
            out["max_rows"] = cap_rows
    if right is not None:
        out["join_right"] = right
        # D-182: only a plan that caps the right side can drop rows; an unread plan is treated as capped
        capped = right.get("in_plan") is not False
        if capped and (right.get("rows") is None or right["rows"] >= right["maxout"]):
            ok = False
            out["reason"] = ("join right side %s rows >= subsearch_maxout %d (the PPL join would drop rows)"
                             % (right.get("rows"), right["maxout"])) if right.get("rows") is not None else \
                "join right-side count failed: %s" % right.get("error")
    out["status"] = "pass" if ok else "fail"
    return out


def equivalence_for(q, ch_system: str = "ch") -> dict:
    """The query's answer rule for one ClickHouse schema: the catalog's, with the ClickStack overlay's own fields
    (a join's right-side count on the ClickStack tables) for cs."""
    eq = dict(q.equivalence or {})
    if ch_system == "cs":
        eq.update((getattr(q, "meta", None) or {}).get("cs_equivalence") or {})
    return eq


def check(q, os_be, ch_be, lit: dict, unit: str, i: int, timeout_s: float, size_limit: int, seq: list,
          purpose: str = "val", join_maxout: int | None = JOIN_MAXOUT_DEFAULT, ch_system: str = "ch",
          os_result=None, raw: bool = False) -> dict:
    """One literal set of one query on OS-OPT and one ClickHouse schema. Returns the validation entry and the
    captured answers; answers["_os_result"] is the OS-OPT result, which a caller checking the same literal set on
    the other ClickHouse schema passes back as `os_result` (OS-OPT then runs the text once). raw (D-130):
    answers["raw"] also holds the OS-OPT and ClickHouse response bodies as received ({"os": bytes, "ch": bytes});
    the helper queries (reference, counts, fetches) keep none."""
    lk = render.literal_key(lit)
    eq_src = equivalence_for(q, ch_system)
    eq = resolved_eq(eq_src, lit)

    def run(be, text, p, body=False):
        seq[0] += 1
        kw = {"raw": True} if body else {}      # a backend without raw support is only ever called without it
        return be.execute(text, timeout_s=timeout_s, query_id=query_id(unit, q.id, p, lk, seq[0]), capture=True,
                          **kw)

    os_text, ch_text = render.render(q, "os", "ppl", lit), render.render(q, ch_system, "chsql", lit)
    ro = os_result if os_result is not None else run(os_be, os_text, purpose, raw)
    rc = run(ch_be, ch_text, purpose, raw)
    entry = {"qid": q.id, "data": q.data, "literal_set": i, "literal_key": lk, "rule": eq.get("rule"),
             "rules": rules.rules_used(eq), "literals": {k: v for k, v in lit.items() if not k.startswith("os_")},
             "os": _side(ro), "ch": _side(rc), "texts": {"os": os_text, "ch": ch_text}, "ch_system": ch_system}
    answers = {"os": _ans(ro), "ch": _ans(rc), "_os_result": ro}
    if raw:
        answers["raw"] = {"os": getattr(ro, "raw", None), "ch": getattr(rc, "raw", None)}
    if not (ro.ok and rc.ok):
        entry.update(outcome="error", reason="execution failed: os %s, ch %s" % (ro.status, rc.status))
        return entry, answers
    ref = None
    if render.needs_reference(eq):
        rr = run(ch_be, render.exact_reference(ch_text), "ref")
        if not rr.ok:
            entry.update(outcome="error", reason="exact reference failed: %s" % rr.error)
            return entry, answers
        ref = _ans(rr)
        bt = render.band_references(ch_text) if "percentile" in rules.rules_used(eq) else None
        if bt:
            # D-25: the exact quantiles at the rank band of each percentile level; a value outside the relative
            # tolerance passes when it lies between them
            band = {}
            for side, t in zip(("lo", "hi"), bt):
                br = run(ch_be, t, "ref" + side)
                band[side] = _ans(br) if br.ok else None
            if band["lo"] is not None and band["hi"] is not None:
                ref["band"] = band
        answers["ref"] = ref
    pred = None
    if eq.get("rule") in ("any_n", "sorted_prefix"):
        cr = run(ch_be, count_text(ch_text), "count")
        pred = {"count": int(rules.norm(cr.rows[0][0])) if cr.ok and cr.rows else None, "fetched": {}}
        done = {}                # D-94: the same fetch text (both answers name the same rows) runs once
        for name, a in (("os", answers["os"]), ("ch", answers["ch"])):
            t = fetch_text(ch_text, a["columns"], a["rows"])
            if t is None:
                pred["fetched"][name] = None if rules.row_key_columns(a["columns"]) else {}
                continue
            if t not in done:
                fr = run(ch_be, t, "pred")
                done[t] = _ans(fr) if fr.ok else None
            pred["fetched"][name] = done[t]
        answers["pred"] = pred
    v = rules.compare(eq, answers["os"], answers["ch"], ref=ref, pred=pred)
    entry.update(outcome=v["outcome"], reason=v["reason"], details=v["details"])
    # D-121: what the comparison looked at (columns, pairing, cells per column, the first differing rows)
    entry["check"] = evidence.record(eq, answers["os"], answers["ch"], ref=ref, pred=pred, outcome=v["outcome"])
    right = None
    if eq_src.get("join_right_count") and join_maxout:
        # G-13 / D-35: a PPL join whose plan caps the right side reads at most subsearch_maxout rows of it; count
        # them exactly on CH. D-182: the count is recorded either way, and fails the gate only when the plan caps.
        jr = run(ch_be, render.expand(eq_src["join_right_count"], lit, q.macros).strip(), "joinright")
        try:
            n = int(rules.norm(jr.rows[0][0])) if jr.ok and jr.rows else None
        except (TypeError, ValueError):
            n = None
        right = {"maxout": int(join_maxout), "rows": n, "in_plan": join_limit_in_plan(os_be, os_text),
                 "error": None if n is not None else (jr.error or "no count in the answer")}
    entry["g13"] = g13(q, eq_src, ro, rc, size_limit, right)   # unrendered: the cap query names ${os_size_limit}
    return entry, answers


def empty_answer(e: dict) -> bool:
    """Both systems answered and both answers have no rows (G-20)."""
    o, c = e.get("os") or {}, e.get("ch") or {}
    return o.get("status") == "ok" and c.get("status") == "ok" and not o.get("n_rows") and not c.get("n_rows")


def g20_failed(validation: dict | None) -> set:
    """Queries of a validation document that failed G-20 (D-98); empty when the unit did not apply the gate."""
    return {q for q, p in ((validation or {}).get("summary") or {}).items() if p.get("g20") == "fail"}


def summarize(entries: list, max_empty: float | None = None) -> dict:
    """Per query: match/approx when every literal set matched; mismatch/error otherwise (G-02). max_empty (G-20,
    D-98): a query whose answers are empty on both systems in more than this share of its literal sets fails
    validation and is not scored."""
    per = {}
    for e in entries:
        p = per.setdefault(e["qid"], {"qid": e["qid"], "data": e.get("data"), "sets": 0, "outcomes": [],
                                      "reasons": [], "g13": "pass", "worst_rel_err": {"os": 0.0, "ch": 0.0},
                                      "empty_sets": 0})
        p["sets"] += 1
        p["empty_sets"] += int(empty_answer(e))
        p["outcomes"].append(e["outcome"])
        if e.get("reason"):
            p["reasons"].append(e["reason"])
        if (e.get("g13") or {}).get("status") == "fail":
            p["g13"] = "fail"
        w = (e.get("details") or {}).get("worst_rel_err")
        if w:
            p["worst_rel_err"]["os"] = max(p["worst_rel_err"]["os"], w["os"])
            p["worst_rel_err"]["ch"] = max(p["worst_rel_err"]["ch"], w["ch"])
    for p in per.values():
        o = p["outcomes"]
        if all(x == "match" for x in o):
            p["outcome"] = "match"
        elif all(x in ("match", "approx") for x in o):
            p["outcome"] = "approx"
        elif any(x == "error" for x in o) and not any(x == "mismatch" for x in o):
            p["outcome"] = "error"
        else:
            p["outcome"] = "mismatch"
        p["scored"] = p["outcome"] in ("match", "approx") and p["g13"] == "pass"
        p["empty_share"] = p["empty_sets"] / p["sets"] if p["sets"] else 0.0
        if max_empty is not None:
            p["g20"] = "fail" if p["empty_share"] > float(max_empty) else "pass"
            if p["g20"] == "fail":
                p["scored"] = False
                p["reasons"].append("G-20: empty answers in %d of %d literal sets (limit %.0f%%)" % (
                    p["empty_sets"], p["sets"], 100 * float(max_empty)))
    return per

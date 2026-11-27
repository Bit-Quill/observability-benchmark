# SPDX-License-Identifier: Apache-2.0
"""G-19 (D-88): before a unit times ClickHouse full-text queries, `EXPLAIN indexes = 1` must show the text index
`idx_lower_body` answering each of them, for every pool value the unit can draw. Otherwise the unit fails with the
query and literal named, instead of timing a full scan.

A catalog CH text is a full-text query here when it filters on `lower(Body)`, the text index expression (D-88); Q30 and
Q32 filter with `Body ILIKE`, which reads no index, so they are not (D-293). The
index is in use when the plan reads the virtual column ClickHouse adds for it (`__text_index_idx_lower_body_*`: a direct
read, or a hint whose rows are then checked). The text is explained against the node's `otel_logs_local` (every node
has the same DDL), so the evidence does not depend on how the Distributed table plans its remote shards. Both
ClickHouse schemas have the index (the exporter's and ClickStack's logs tables): each CH unit checks its own schema's
texts on its own database (system ch or cs).

W2 (D-364): a W2 text is checked when it filters on an indexed W2 column, lower(message) (`idx_lower_message`) or
trace_id, span_id or pod (`idx_trace_id`, `idx_span_id`, `idx_pod`, text indexes with the array tokenizer); the plan
must read the virtual column of every index the text filters on, explained against the node's `w2_logs_local`.

D-372: an index also answers a text when the plan is a trivial count read from it alone (`ReadFromTextIndexCount
(Trivial count from text index (<index>, ...))`): ClickHouse 26.10 plans the W2 counts without a time predicate
(D-365) that way, reading no column at all, so the plan has no virtual column to read.
"""
from __future__ import annotations

import itertools
import os
import re

from . import backends, render
from .context import render_context
from .rundir import write_json

INDEX = "idx_lower_body"
MARKER = "__text_index_%s_" % INDEX
EXPR = re.compile(r"\blower\(Body\)")
LOGS = re.compile(r"\botel_logs\b(?!_local)")
W2_INDEXES = ((re.compile(r"\blower\(message\)"), "idx_lower_message"), (re.compile(r"\btrace_id = "), "idx_trace_id"),
              (re.compile(r"\bspan_id = "), "idx_span_id"), (re.compile(r"\bpod = "), "idx_pod"))
W2_TABLE = re.compile(r"\bw2_logs\b(?!_local)")
FILE = os.path.join("compat", "g19-text-index.json")
# unit types that time no catalog query (load, storage, gates, answer checks, the capability table)
UNTIMED = {"qualify", "compat", "ingest", "storage", "capability", "validate", "freshness"}


class TextIndexNotUsed(RuntimeError):
    pass


def indexes_of(ch_text: str | None, workload: str = "w1") -> list:
    """The text indexes a catalog CH text filters on (W1: idx_lower_body; W2: D-364)."""
    if not ch_text:
        return []
    if workload == "w2":
        return [ix for rx, ix in W2_INDEXES if rx.search(ch_text)]
    return [INDEX] if EXPR.search(ch_text) else []


def is_fulltext(ch_text: str | None, workload: str = "w1") -> bool:
    return bool(indexes_of(ch_text, workload))


def uses_index(plan: str, index: str = INDEX) -> bool:
    """The plan reads the index: its virtual column (a direct read or a hint), or a trivial count from it (D-372)."""
    p = plan or ""
    return ("__text_index_%s_" % index) in p or bool(
        re.search(r"ReadFromTextIndexCount \(.*\btext index \(%s\b" % re.escape(index), p))


def literal_sets(q, rc) -> list:
    """Every pool value (rotation and reserved) of each parameter of q, cycled together; window offset 0."""
    vals = {}
    for p in q.params:
        if p in ("window", "os_size_limit"):
            continue
        ls = rc.pools.lists(p)
        seen = []
        for k in ("hot", "first_run", "cold"):
            seen += [v for v in ls.get(k, []) if v not in seen]
        vals[p] = seen
    if not vals:
        return [render.literals(q, 1, 0, "hot", rc)]
    n = max(len(v) for v in vals.values())
    out = []
    for i in range(n):
        lit = render.literals(q, 1, 0, "hot", rc)
        for p, v in vals.items():
            lit[p] = str(v[i % len(v)])
            if p == "phrase":
                lit["phrase_t1"], lit["phrase_t2"] = lit[p].split(" ")[0], lit[p].split(" ")[-1]
        out.append(lit)
    return out


def _ch_text(cat, qid, system="ch"):
    try:
        return cat.get(qid).text(system, "chsql")
    except KeyError:
        return None


def check(be, cat, qids, rc, system: str = "ch") -> dict:
    wl = getattr(cat, "workload", "w1")
    tab, local = (W2_TABLE, "w2_logs_local") if wl == "w2" else (LOGS, "otel_logs_local")
    rows, bad, names = [], [], []
    for qid in dict.fromkeys(qids):
        idxs = indexes_of(_ch_text(cat, qid, system), wl)
        if not idxs:
            continue
        names += [ix for ix in idxs if ix not in names]
        q = cat.get(qid)
        for lit in literal_sets(q, rc):
            sql = tab.sub(local, render.render(q, system, "chsql", lit))
            r = be.explain(sql, options="indexes = 1")
            plan = "\n".join(str(x[0]) for x in (r.rows or []))
            missing = [ix for ix in idxs if not uses_index(plan, ix)]
            used = r.status == "ok" and not missing
            key = {p: lit[p] for p in q.params if p in lit and p != "window"}
            rows.append({"query": qid, "literals": key, "used": used, "explain_status": r.status,
                         "index_lines": [ln.strip() for ln in plan.splitlines() if any(ix in ln for ix in idxs)][:4],
                         "error": r.error})
            if not used:
                bad.append((qid, key, r.error or "plan does not read %s" % ", ".join(
                    "__text_index_%s" % ix for ix in missing)))
    index = INDEX if wl != "w2" else ", ".join(names)
    st = "fail" if bad else ("pass" if rows else "skip")
    detail = ("text index %s not used: %s" % (index, "; ".join("%s %s (%s)" % (q, k, e) for q, k, e in bad[:5]))
              if bad else ("%d explains read %s" % (len(rows), index) if rows else "no full-text query in the unit"))
    return {"status": st, "detail": detail, "checked": rows, "index": index,
            "method": "EXPLAIN indexes = 1 on %s; used = the plan reads __text_index_<index>_* of each index the text"
                      " filters on" % local if wl == "w2" else
                      "EXPLAIN indexes = 1 on otel_logs_local; used = the plan reads %s*" % MARKER}


def require(env, plan, cat, step, round_no: int, ad: str, suffix: str | None = None,
            tier: str | None = None, system: str = "ch") -> dict | None:
    """Run the check for one CH unit (system ch or cs), write its evidence; raise TextIndexNotUsed when an explain
    shows no use. `suffix`/`tier` name the targets a unit loads itself (TC-SCL-01): it is checked on those, after
    its load."""
    wl = getattr(cat, "workload", "w1")
    if step.test.type in UNTIMED or not any(is_fulltext(_ch_text(cat, q, system), wl) for q in step.queries):
        return None
    be = backends.make_backend(env, system, "chsql")
    doc = check(be, cat, step.queries, render_context(env, plan, cat, round_no, suffix=suffix, tier=tier), system)
    doc["system"] = system
    write_json(os.path.join(ad, FILE), doc)
    if doc["status"] == "fail":
        raise TextIndexNotUsed("G-19 (D-88): " + doc["detail"])
    return doc

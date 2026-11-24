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
FILE = os.path.join("compat", "g19-text-index.json")
# unit types that time no catalog query (load, storage, gates, answer checks, the capability table)
UNTIMED = {"qualify", "compat", "ingest", "storage", "capability", "validate", "freshness"}


class TextIndexNotUsed(RuntimeError):
    pass


def is_fulltext(ch_text: str | None) -> bool:
    return bool(ch_text and EXPR.search(ch_text))


def uses_index(plan: str) -> bool:
    return MARKER in (plan or "")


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
    rows, bad = [], []
    for qid in dict.fromkeys(qids):
        if not is_fulltext(_ch_text(cat, qid, system)):
            continue
        q = cat.get(qid)
        for lit in literal_sets(q, rc):
            sql = LOGS.sub("otel_logs_local", render.render(q, system, "chsql", lit))
            r = be.explain(sql, options="indexes = 1")
            plan = "\n".join(str(x[0]) for x in (r.rows or []))
            used = r.status == "ok" and uses_index(plan)
            key = {p: lit[p] for p in q.params if p in lit and p != "window"}
            rows.append({"query": qid, "literals": key, "used": used, "explain_status": r.status,
                         "index_lines": [ln.strip() for ln in plan.splitlines() if INDEX in ln][:4],
                         "error": r.error})
            if not used:
                bad.append((qid, key, r.error or "plan does not read %s" % MARKER.rstrip("_")))
    st = "fail" if bad else ("pass" if rows else "skip")
    detail = ("text index %s not used: %s" % (INDEX, "; ".join("%s %s (%s)" % (q, k, e) for q, k, e in bad[:5]))
              if bad else ("%d explains read %s" % (len(rows), INDEX) if rows else "no full-text query in the unit"))
    return {"status": st, "detail": detail, "checked": rows, "index": INDEX,
            "method": "EXPLAIN indexes = 1 on otel_logs_local; used = the plan reads %s*" % MARKER}


def require(env, plan, cat, step, round_no: int, ad: str, suffix: str | None = None,
            tier: str | None = None, system: str = "ch") -> dict | None:
    """Run the check for one CH unit (system ch or cs), write its evidence; raise TextIndexNotUsed when an explain
    shows no use. `suffix`/`tier` name the targets a unit loads itself (TC-SCL-01): it is checked on those, after
    its load."""
    if step.test.type in UNTIMED or not any(is_fulltext(_ch_text(cat, q, system)) for q in step.queries):
        return None
    be = backends.make_backend(env, system, "chsql")
    doc = check(be, cat, step.queries, render_context(env, plan, cat, round_no, suffix=suffix, tier=tier), system)
    doc["system"] = system
    write_json(os.path.join(ad, FILE), doc)
    if doc["status"] == "fail":
        raise TextIndexNotUsed("G-19 (D-88): " + doc["detail"])
    return doc

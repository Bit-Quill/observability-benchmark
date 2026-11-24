# SPDX-License-Identifier: Apache-2.0
"""The ClickStack texts: queries/catalog/clickstack.yaml holds, for every catalog query with a ClickHouse text, the
same query on the ClickStack tables, written the way ClickStack's own UI (HyperDX) renders it, each change with its
reason. The catalog loader reads them as the `cs` texts of its queries (system cs, obench.chschema).

The rules, from HyperDX's query renderer at the pinned commit (common-utils renderChartConfig.ts and queryParser.ts):
  materialized  a map lookup that a MATERIALIZED column of the table computes is read from that column
                (renderChartConfig.ts `fastifySQL` with metadata.ts `getMaterializedColumnsLookupTable`): the pod and
                namespace of a log row from `__hdx_materialized_k8s.pod.name` / `.namespace.name` (the exporter texts
                read the exporter's `__otel_materialized_*` columns of the same expressions), the log session id
                from `__hdx_materialized_session.id`; the traces table has no k8s materialized column
  kv items      a string equality on a map key, Map['k'] = 'v', becomes has(<Map>Items, concat('k', '=', 'v')) when
                the table has the items column with a text(tokenizer = 'array') index, as both ClickStack tables have
                for every attribute map (queryParser.ts SQLSerializer.eq, the 'KV items index optimization'); an
                empty value also matches an absent key, as Map['k'] = '' does: (has(...) OR NOT mapContains(Map, 'k'))
  tables        otel_spans / otel_spans_local -> otel_traces / otel_traces_local
Everything else is unchanged: other operators (ranges, LIKE, numeric comparisons, inequality) and map lookups in
select and group-by lists stay map lookups, full-text predicates on lower(Body) stay (ClickStack has the same
idx_lower_body), Body ILIKE and Q32's ClickStack order (D-293, already in the catalog text, as the exporter table has
the same sorting key) stay, ServiceName stays a column.

The file is generated from the catalog by `python tools/clickstack_overlay.py` (`--check` reports a stale file), so a
catalog text change shows up as a stale overlay instead of a silently different query.
"""
from __future__ import annotations

import copy
import os
import re

import yaml

from ..catalog import DEFAULT_DIR

PATH = os.path.join(DEFAULT_DIR, "clickstack.yaml")
SCHEMA = "obench-catalog-overlay/1"
TABLES = [(r"\botel_spans_local\b", "otel_traces_local"), (r"\botel_spans\b", "otel_traces")]
TABLE_REASON = "the ClickStack traces table is otel_traces (otel_traces_local on each node)"
MAT_REASON = ("ClickStack's UI reads its MATERIALIZED column %s, which ClickHouse fills from the same map key at "
              "insert (the exporter text reads the exporter's materialized column of that expression)")
SESSION_REASON = ("ClickStack's UI reads its MATERIALIZED column `__hdx_materialized_session.id` "
                  "(= LogAttributes['session.id'], filled at insert) in place of the map lookup")
KV_REASON = ("ClickStack's UI turns a string equality on a map key into a lookup in the key=value items column, "
             "which has a text index (queryParser.ts, KV items index optimization)")
KV_EMPTY_REASON = KV_REASON + "; an empty value also matches an absent key, as the map lookup does"
ITEMS = {"ResourceAttributes": "ResourceAttributeItems", "ScopeAttributes": "ScopeAttributeItems",
         "LogAttributes": "LogAttributeItems", "SpanAttributes": "SpanAttributeItems"}
# which maps have an items column, per signal (the ClickStack logs and traces tables)
ITEMS_OF = {"logs": ("ResourceAttributes", "ScopeAttributes", "LogAttributes"),
            "spans": ("ResourceAttributes", "SpanAttributes")}
KV_EQ = re.compile(r"(?<![\w.`])((?:[a-z]\.)?)(ResourceAttributes|ScopeAttributes|LogAttributes|SpanAttributes)"
                   r"\['((?:[^'\\]|\\.)*)'\]\s*=\s*'((?:[^'\\]|\\.|'')*)'")


def _segment_signal(text: str, data: str) -> list:
    """[(signal, piece)]: a join text reads both tables; each piece of the text gets the signal of the table it is
    closest after (FROM otel_logs ... / FROM otel_spans ...)."""
    if data != "logs+spans":
        return [("spans" if data == "spans" else "logs", text)]
    out, last, sig = [], 0, "logs"
    for m in re.finditer(r"\bFROM\s+(otel_logs|otel_spans|otel_traces)(?:_local)?\b", text):
        out.append((sig, text[last:m.start()]))
        sig = "logs" if m.group(1) == "otel_logs" else "spans"
        last = m.start()
    out.append((sig, text[last:]))
    return out


def kv_items(text: str, data: str, changes: list) -> str:
    out = []
    for sig, piece in _segment_signal(text, data):
        def rep(m, sig=sig):
            pre, mp, key, val = m.groups()
            if mp not in ITEMS_OF[sig]:
                return m.group(0)
            has = "has(%s%s, concat('%s', '=', '%s'))" % (pre, ITEMS[mp], key, val)
            if val == "":
                new = "(%s OR NOT mapContains(%s%s, '%s'))" % (has, pre, mp, key)
                changes.append((m.group(0), new, KV_EMPTY_REASON))
            else:
                new = has
                changes.append((m.group(0), new, KV_REASON))
            return new
        out.append(KV_EQ.sub(rep, piece))
    return "".join(out)


def rewrite(text: str, data: str) -> tuple:
    """(text, changes): an exporter CH text on the ClickStack tables, in ClickStack's UI form. changes:
    [(from, to, reason)]."""
    changes = []
    for m in sorted(set(re.findall(r"`__otel_materialized_[^`]+`", text))):
        new = m.replace("__otel_materialized_", "__hdx_materialized_")
        text = text.replace(m, new)
        changes.append((m, new, MAT_REASON % new))
    if data in ("logs", "logs+spans"):
        pat = r"(?<![\w.`])((?:[a-z]\.)?)LogAttributes\['session\.id'\]"
        if re.search(pat, text):
            text = re.sub(pat, lambda m: m.group(1) + "`__hdx_materialized_session.id`", text)
            changes.append(("LogAttributes['session.id']", "`__hdx_materialized_session.id`", SESSION_REASON))
    text = kv_items(text, data, changes)
    for pat, rep in TABLES:
        if re.search(pat, text):
            text = re.sub(pat, rep, text)
            changes.append((pat.replace("\\b", ""), rep, TABLE_REASON))
    return text, changes


def _dedup(changes: list) -> list:
    seen, out = set(), []
    for c in changes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def expand_macros(text: str, macros: dict) -> str:
    for _ in range(5):
        new = re.sub(r"\$\{([A-Za-z_]\w*)\}", lambda m: macros.get(m.group(1), m.group(0)), text)
        if new == text:
            break
        text = new
    return text


def generate(cat) -> dict:
    """The overlay document for a catalog (written by tools/clickstack_overlay.py). Each text carries the catalog's
    macros already expanded (the ClickStack form of a macro depends on where it is used)."""
    entries = []
    for qid, q in cat.queries.items():
        if q.extra or q.text("ch", "chsql") is None:
            continue
        src = expand_macros(q.text("ch", "chsql"), q.macros).strip() + "\n"
        txt, ch = rewrite(src, q.data)
        ent = {"id": qid, "data": q.data, "cs": txt, "cs_changes": [{"from": a, "to": b, "reason": c}
                                                                     for a, b, c in _dedup(ch)]}
        eq = equivalence_override(q)
        if eq:
            ent["cs_equivalence"] = eq["equivalence"]
            ent["cs_equivalence_reason"] = eq["reason"]
        if not ent["cs_changes"]:
            ent["note"] = "unchanged: the text reads only columns the ClickStack table has under the same name"
        entries.append(ent)
    return {"schema": SCHEMA, "overlay": "clickstack",
            "generated_by": "tools/clickstack_overlay.py from the catalog (do not edit by hand)",
            "system": "cs: ClickHouse on the ClickStack tables, in the form ClickStack's UI renders",
            "texts": entries}


def equivalence_override(q) -> dict | None:
    """The fields of a query's answer rule that read a table: a join's right-side count, on the ClickStack tables."""
    eq = copy.deepcopy(q.equivalence or {})
    if eq.get("join_right_count"):
        t, _ = rewrite(eq["join_right_count"], "spans")
        if t != eq["join_right_count"]:
            return {"equivalence": {"join_right_count": t},
                    "reason": "the join's right-side count reads the ClickStack traces table"}
    return None


# ------------------------------------------------------------------ reading
def load_doc(path: str | None = None) -> dict:
    with open(path or PATH, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    if (doc or {}).get("schema") != SCHEMA or doc.get("overlay") != "clickstack":
        raise ValueError("%s: not the ClickStack overlay (schema %s)" % (path or PATH, SCHEMA))
    return doc

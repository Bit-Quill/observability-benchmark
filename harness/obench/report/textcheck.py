# SPDX-License-Identifier: Apache-2.0
"""D-147: a round's figures for a query are scored only when the round ran the catalog's current text of it.

A run records the texts it sent in its TC-VAL-01 entries (`texts`: the OS-OPT text and the text of the entry's
ClickHouse schema, rendered with the entry's `literals`). A report built later reads the current catalog, so a query
whose text changed since the round ran would be scored on measurements of another query. Each recorded text is
compared with the current template rendered with the same literals; the OS-OPT index names (`${os_logs}`, ...) are not
among the recorded literals and match any text. Blanks are not significant. A query with a recorded text that differs
is reported as changed and left out of that round's scores, with the systems whose text changed.
"""
from __future__ import annotations

import re

from ..render import PLACEHOLDER

_MARK = "\x01%d\x01"


def _norm(s: str) -> str:
    return " ".join(str(s).split())


def matches(template: str, macros: dict, lit: dict, recorded: str) -> bool:
    """True when `recorded` is `template` rendered with `lit` (macros expanded; a placeholder `lit` does not name
    matches any non-empty text)."""
    t = template
    for _ in range(5):
        new = PLACEHOLDER.sub(lambda m: macros[m.group(1)] if m.group(1) in macros else m.group(0), t)
        if new == t:
            break
        t = new
    free = []

    def sub(m):
        if m.group(1) in lit:
            return str(lit[m.group(1)])
        free.append(m.group(1))
        return _MARK % (len(free) - 1)
    pat = re.escape(_norm(PLACEHOLDER.sub(sub, t)))
    for i in range(len(free)):
        pat = pat.replace(re.escape(_MARK % i), "(.+?)")
    return re.fullmatch(pat, _norm(recorded), re.S) is not None


def changed(cat, validation: dict | None) -> dict:
    """{qid: reason} for the queries of one round's validation document (val_view of one comparison) whose recorded
    text differs from the current catalog text in any literal set. A query the catalog no longer has is changed too;
    an entry without recorded texts is not judged (a run written before the texts were recorded)."""
    out = {}
    for e in (validation or {}).get("entries") or []:
        qid, texts = e.get("qid"), e.get("texts") or {}
        if not texts or qid in out:
            continue
        q = cat.queries.get(qid)
        if q is None:
            out[qid] = "the query is no longer in the catalog"
            continue
        lit = e.get("literals") or {}
        diff = []
        for side, (system, lang) in (("os", ("os", "ppl")), ("ch", (e.get("ch_system") or "ch", "chsql"))):
            if side not in texts:
                continue
            tpl = q.text(system, lang)
            if tpl is None or not matches(tpl, q.macros, lit, texts[side]):
                diff.append({"os": "OS-OPT", "ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}[system])
        if diff:
            out[qid] = ("query text changed since the round ran (%s): its measurements are of the earlier text"
                        % ", ".join(diff))
    return out

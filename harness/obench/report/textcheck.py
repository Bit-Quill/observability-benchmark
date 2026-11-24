# SPDX-License-Identifier: Apache-2.0
"""D-147: a round's figures for a query are scored only when the round ran the catalog's current text of it.

A run records the texts it sent in its TC-VAL-01 entries (`texts`: the OS-OPT text and the text of the entry's
ClickHouse schema, rendered with the entry's `literals`). A report built later reads the current catalog, so a query
whose text changed since the round ran would be scored on measurements of another query. Each recorded text is
compared with the current template rendered with the same literals; the OS-OPT index names (`${os_logs}`, ...) are not
among the recorded literals and match any text. Blanks are not significant. A query with a recorded text that differs
is reported as changed and left out of that round's scores, with the systems whose text changed.

A catalog change that a decision records as a revision of the text (REVISIONS) keeps the earlier form valid for the
rounds that ran it: D-250 wrote the PPL distinct counts `distinct_count_approx(x)`, which were `dc(x)` or
`distinct_count(x)` before, so a round that sent the earlier form keeps its own measurements of its own text (its report
shows that text, explain.as_run). The rounds of one report must not pool the two forms: `form` tells which one a
recorded text is, and the campaign report leaves out a query whose rounds ran different forms
(obench.report.campaign).

D-292 rewrote the Q25 and Q36 texts (PPL, and the ClickHouse error count of Q25) that OpenSearch refused with HTTP 400:
a round that sent the earlier form keeps its own records (its report shows that text and the error it got,
explain.as_run). These revisions name their queries and are not pooling forms (`form`, `touched`): the earlier form
never ran on OpenSearch, so no timed measurement of it exists to pool with the current one.
"""
from __future__ import annotations

import re

from ..render import PLACEHOLDER

_MARK = "\x01%d\x01"
# (decision, the side of the recorded texts, pattern of the current form, the earlier forms, the queries it applies to
# or None for every query): a recorded text that matches the template with an earlier form in place of the current one
# is the query as it ran before the decision
Q25_PPL = "IF(LIKE(LOWER(body), '%\"level\":\"error\"%') OR LIKE(LOWER(body), '%\"log\\_level\":\"error\"%'), 1, 0)"
Q25_CH = ("countIf(positionCaseInsensitive(Body, '\"level\":\"error\"') > 0 OR "
          "positionCaseInsensitive(Body, '\"log_level\":\"error\"') > 0)")
Q36_PPL = "spath input=body path=LOG_LEVEL output=LOG_LEVEL"
REVISIONS = (("D-250", "os", re.compile(r"\bdistinct_count_approx\("), ("dc(", "distinct_count("), None),
             ("D-292", "os", re.compile(re.escape(Q25_PPL)), ("IF(match_phrase(body, '\"level\":\"ERROR\"'), 1, 0)",), ("Q25",)),
             ("D-292", "ch", re.compile(re.escape(Q25_CH)), ("countIf(positionCaseInsensitive(Body, '\"level\":\"error\"') > 0)",),
              ("Q25",)),
             ("D-292", "os", re.compile(re.escape(Q36_PPL)), ("spath input=body",), ("Q36",)))


def _old_rx(old: str):
    return re.compile(r"\b" + re.escape(old))


def form(recorded: str, side: str = "os") -> str | None:
    """The revision whose earlier form a recorded text of that side uses ("D-250"), or None (the current form or no
    revision)."""
    t = str(recorded or "")
    for dec, sd, cur, olds, qids in REVISIONS:
        if qids is None and sd == side and not cur.search(t) and any(_old_rx(o).search(t) for o in olds):
            return dec
    return None


def earlier(qid: str, recorded: str, side: str = "os") -> str | None:
    """D-292: the decision of a query-scoped revision whose earlier form a recorded text of that side uses, or None
    (the current form, no recorded text, or no such revision of the query)."""
    t = str(recorded or "")
    for dec, sd, cur, olds, qids in REVISIONS:
        if qids and qid in qids and sd == side and t and not cur.search(t) and any(o in t for o in olds):
            return dec
    return None


def as_earlier(qid: str, text: str, side: str = "os", dec: str = "D-292") -> str:
    """A current text of a query (template or rendered) in the earlier form of its query-scoped revisions `dec`
    of that side (the text a run before the decision sent)."""
    out = text or ""
    for d, sd, cur, olds, qids in REVISIONS:
        if d == dec and qids and qid in qids and sd == side:
            out = cur.sub(lambda _m, o=olds[0]: o, out)
    return out


def touched(recorded: str, side: str = "os") -> bool:
    """A recorded text of that side in the current or an earlier form of a revision."""
    t = str(recorded or "")
    return any(qids is None and sd == side and (cur.search(t) or form(t, side)) for _dec, sd, cur, _o, qids in REVISIONS)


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
            ok = tpl is not None and (matches(tpl, q.macros, lit, texts[side]) or any(
                sd == side and (qids is None or qid in qids) and cur.search(tpl)
                and matches(cur.sub(lambda _m, o=old: o, tpl), q.macros, lit, texts[side])
                for _, sd, cur, olds, qids in REVISIONS for old in olds))
            if not ok:
                diff.append({"os": "OS-OPT", "ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}[system])
        if diff:
            out[qid] = ("query text changed since the round ran (%s): its measurements are of the earlier text"
                        % ", ".join(diff))
    return out


def run_forms(run_path: str) -> dict:
    """{qid: {form}} over every TC-VAL-01 entry the run recorded (latest attempt of each unit; every comparison):
    form() of the PPL text, "current" for the current form. Only queries that a revision touches are listed."""
    import glob
    import json
    import os
    out = {}
    for u in sorted(glob.glob(os.path.join(run_path, "r*-TC-VAL-01-*"))):
        atts = sorted(glob.glob(os.path.join(u, "a*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
        if not atts:
            continue
        try:
            with open(os.path.join(atts[-1], "validation.json"), encoding="utf-8") as f:
                v = json.load(f)
        except (OSError, ValueError):
            continue
        groups = [v.get("entries") or []] + [(x or {}).get("entries") or [] for x in (v.get("systems") or {}).values()]
        for es in groups:
            for e in es:
                t = (e.get("texts") or {}).get("os")
                if t and touched(t):
                    out.setdefault(e.get("qid"), set()).add(form(t) or "current")
    return out


def mixed(runs_forms: list) -> dict:
    """{qid: reason} of the queries whose texts across the given runs (run_forms of each) use more than one form."""
    seen = {}
    for rf in runs_forms:
        for q, fs in (rf or {}).items():
            seen.setdefault(q, set()).update(fs)
    return {q: "the rounds ran different PPL texts (%s): not pooled" % ", ".join(
        "dc / distinct_count before D-250" if f == "D-250" else "distinct_count_approx" for f in sorted(fs, key=str))
        for q, fs in sorted(seen.items()) if len(fs) > 1}

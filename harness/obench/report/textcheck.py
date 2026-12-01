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

D-293 changed the ClickHouse predicate of Q30 and Q32 from `lower(Body) LIKE lower('%frag%')` (the text-index form of
D-88) to `Body ILIKE '%frag%'`, and Q32's order from `Timestamp DESC` to `(toStartOfFiveMinutes(Timestamp), Timestamp)
DESC` (the same order); the PPL texts are unchanged. A round that sent the earlier form keeps its own
measurements of its own text (its report shows that text, explain.as_run with the ClickHouse texts the run recorded).
Both forms were timed, so rounds that ran different forms must not be pooled either: `ch_form` tells which one a
recorded ClickHouse text of these queries is, `run_forms` lists it under the side "ch", and `mixed` leaves such a
query out (obench.report.campaign), as for D-250.

D-346 changed the ClickHouse order of the other newest and oldest N logs texts (Q2, Q6, Q27, Q28: `Timestamp DESC`;
Q4: `Timestamp`) to the sort key's time columns, `(toStartOfFiveMinutes(Timestamp), Timestamp)` in the same direction,
the order Q32 took in D-293; the rows and their order are the same. It is a timed revision like D-293: `ch_form` gives
"D-346" for the earlier form of these queries, and rounds of the two forms are not pooled.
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


class Earlier(str):
    """An earlier form whose replacement keeps a part of the current text: the string is the literal that marks a
    recorded text in that form, `repl` the re.Match.expand() template that builds it from a match of the current
    pattern (D-293: the fragment between the quotes)."""

    def __new__(cls, mark: str, repl: str):
        s = super().__new__(cls, mark)
        s.repl = repl
        return s


def _rep(old):
    """The re.sub replacement that writes the earlier form `old` in place of a match of the current pattern."""
    return (lambda m: m.expand(old.repl)) if isinstance(old, Earlier) else (lambda _m: old)


# D-293: Body ILIKE '<pattern>' now; lower(Body) LIKE lower('<pattern>') before (Q30). Q32 also orders by
# (toStartOfFiveMinutes(Timestamp), Timestamp) DESC, ORDER BY Timestamp DESC before: one revision for both parts, so
# the earlier text is the two changes together
ILIKE_BODY = re.compile(r"\bBody ILIKE '([^']*)'")
LOWER_LIKE = Earlier("lower(Body) LIKE lower('", r"lower(Body) LIKE lower('\1')")
Q32_ORDER = "ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp) DESC"
ILIKE_BODY_Q32 = re.compile(r"\bBody ILIKE '([^']*)'(.*?)" + re.escape(Q32_ORDER), re.S)
LOWER_LIKE_Q32 = Earlier("lower(Body) LIKE lower('", r"lower(Body) LIKE lower('\1')\2ORDER BY Timestamp DESC")
# D-346: the order of the other newest and oldest N logs texts, the sort key's time columns now; Timestamp alone before
KEY_ORDER_DESC = re.compile(re.escape("ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp) DESC LIMIT"))
KEY_ORDER_ASC = re.compile(re.escape("ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp) LIMIT"))
TS_ORDER_DESC = Earlier("ORDER BY Timestamp DESC LIMIT", "ORDER BY Timestamp DESC LIMIT")
TS_ORDER_ASC = Earlier("ORDER BY Timestamp LIMIT", "ORDER BY Timestamp LIMIT")
D314_DESC = ("Q2", "Q6", "Q27", "Q28")
D314_ASC = ("Q4",)
REVISIONS = (("D-250", "os", re.compile(r"\bdistinct_count_approx\("), ("dc(", "distinct_count("), None),
             ("D-292", "os", re.compile(re.escape(Q25_PPL)), ("IF(match_phrase(body, '\"level\":\"ERROR\"'), 1, 0)",), ("Q25",)),
             ("D-292", "ch", re.compile(re.escape(Q25_CH)), ("countIf(positionCaseInsensitive(Body, '\"level\":\"error\"') > 0)",),
              ("Q25",)),
             ("D-292", "os", re.compile(re.escape(Q36_PPL)), ("spath input=body",), ("Q36",)),
             ("D-293", "ch", ILIKE_BODY, (LOWER_LIKE,), ("Q30",)),
             ("D-293", "ch", ILIKE_BODY_Q32, (LOWER_LIKE_Q32,), ("Q32",)),
             ("D-346", "ch", KEY_ORDER_DESC, (TS_ORDER_DESC,), D314_DESC),
             ("D-346", "ch", KEY_ORDER_ASC, (TS_ORDER_ASC,), D314_ASC))
# the query-scoped revisions whose earlier form was timed: rounds of the two forms are not pooled (D-293, D-346)
TIMED_EARLIER = {"D-293", "D-346"}
# the decision of each query whose ClickHouse text a timed revision changed
CH_TEXT_DECISION = {q: dec for dec, sd, _c, _o, qids in REVISIONS if dec in TIMED_EARLIER and sd == "ch"
                    for q in qids}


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
            out = cur.sub(_rep(olds[0]), out)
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


def layout_template(tpl: str | None, layout: str | None) -> str | None:
    """D-315: the PPL template as the run's OS-OPT logs layout renders it: on the daily layout the D-303 newest-N sort
    and the D-314 attribute filter and D-347's helper fields (obench.oslayout.layout_text on the template, whose logs name is `${os_logs}`);
    unchanged on the single layout."""
    if tpl is None or layout not in ("daily", "ch-exact", "ch-exact-np", "ch-exact-gen"):
        return tpl
    from ..oslayout import layout_text
    return layout_text(tpl.strip(), "${os_logs}", layout)          # D-367, D-375: the ch-exact form


def changed(cat, validation: dict | None, layout: str | None = None) -> dict:
    """{qid: reason} for the queries of one round's validation document (val_view of one comparison) whose recorded
    text differs from the current catalog text in any literal set. A query the catalog no longer has is changed too;
    an entry without recorded texts is not judged (a run written before the texts were recorded). `layout` (D-315):
    the run's OS-OPT logs layout; a daily run's PPL texts are compared with the template in that layout's form."""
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
            if side == "os":
                tpl = layout_template(tpl, layout)
            ok = tpl is not None and (matches(tpl, q.macros, lit, texts[side]) or any(
                sd == side and (qids is None or qid in qids) and cur.search(tpl)
                and matches(cur.sub(_rep(old), tpl), q.macros, lit, texts[side])
                for _, sd, cur, olds, qids in REVISIONS for old in olds))
            if not ok:
                diff.append({"os": "OS-OPT", "ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}[system])
        if diff:
            out[qid] = ("query text changed since the round ran (%s): its measurements are of the earlier text"
                        % ", ".join(diff))
    return out


def ch_form(qid: str, recorded: str | None) -> str | None:
    """D-293, D-346: for a query whose ClickHouse text a timed revision changed (CH_TEXT_DECISION), the form a recorded
    ClickHouse text of it uses: the decision ("D-293", "D-346") for the earlier form, "current" for the current one;
    None for any other query or text."""
    t = str(recorded or "")
    for dec, sd, cur, olds, qids in REVISIONS:
        if dec in TIMED_EARLIER and sd == "ch" and qids and qid in qids and t:
            if cur.search(t):
                return "current"
            if any(o in t for o in olds):
                return dec
    return None


def entry_forms(e: dict) -> set:
    """The pooling forms of one recorded validation entry: form() of its PPL text (D-250) when a revision touches it,
    and ch_form() of its ClickHouse text (D-293) as "ch:<form>"."""
    out = set()
    texts = e.get("texts") or {}
    if texts.get("os") and touched(texts["os"]):
        out.add(form(texts["os"]) or "current")
    f = ch_form(e.get("qid"), texts.get("ch"))
    if f:
        out.add("ch:" + f)
    return out


def run_forms(run_path: str) -> dict:
    """{qid: {form}} over every TC-VAL-01 entry the run recorded (latest attempt of each unit; every comparison):
    form() of the PPL text, "current" for the current form, and for D-293 the ClickHouse form as "ch:<form>"
    (entry_forms). Only queries that a revision touches are listed."""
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
                fs = entry_forms(e)
                if fs:
                    out.setdefault(e.get("qid"), set()).update(fs)
    return out


def _form_label(f, qid: str | None = None) -> str:
    if f == "ch:current":
        return {"D-346": "the sort key's order"}.get(CH_TEXT_DECISION.get(qid), "Body ILIKE")
    return {"D-250": "dc / distinct_count before D-250", "ch:D-293": "lower(Body) LIKE before D-293",
            "ch:D-346": "ORDER BY Timestamp before D-346"}.get(f, "distinct_count_approx")


def mixed(runs_forms: list) -> dict:
    """{qid: reason} of the queries whose texts across the given runs (run_forms of each) use more than one form."""
    seen = {}
    for rf in runs_forms:
        for q, fs in (rf or {}).items():
            seen.setdefault(q, set()).update(fs)
    out = {}
    for q, fs in sorted(seen.items()):
        ppl = sorted((f for f in fs if not str(f).startswith("ch:")), key=str)
        chf = sorted((f for f in fs if str(f).startswith("ch:")), key=str)
        why = []
        if len(ppl) > 1:
            why.append("the rounds ran different PPL texts (%s)" % ", ".join(_form_label(f) for f in ppl))
        if len(chf) > 1:
            why.append("the rounds ran different ClickHouse texts (%s)" % ", ".join(_form_label(f, q) for f in chf))
        if why:
            out[q] = "; ".join(why) + ": not pooled"
    return out

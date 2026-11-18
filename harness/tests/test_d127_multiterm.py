# SPDX-License-Identifier: Apache-2.0
"""D-127: Q44, the T1-14 multi-term count. Its four texts (OS-OPT PPL, scored ClickHouse, ClickStack cs_mat and
cs_map) are rendered from the catalog and the overlay, then each is interpreted on a small corpus: the time bounds,
the terms and how they are combined are read from the rendered text itself, and each engine's matching rule is
applied (OS-OPT match: standard-analyzer tokens, lowercased, operator OR unless operator='AND'; ClickHouse hasToken:
maximal runs of ASCII letters and digits of lower(Body)). The corpus holds the terms in order, reversed, separated by
other words and punctuation, in upper case, glued to other characters, one term only, and outside the window, so a
text that drops a term, joins them with OR, matches substrings or needs them in order counts differently. No live
system."""
import re
from pathlib import Path

import pytest

from obench import catalog, render, textidx
from obench.clickstack import overlay

ROOT = Path(__file__).resolve().parents[2]
T0, T1 = "2026-01-08 10:00:00", "2026-01-08 11:00:00"
A, B = "qzv7k2", "mx41pw"            # the two words of a pool phrase "A B" (planted [a-z0-9]+ tokens)
IN, OUT = "2026-01-08 10:30:00", "2026-01-08 11:30:00"

# (timestamp, body, counted?)
CORPUS = [
    (IN, "checkout failed %s %s for order 7" % (A, B), True),                 # phrase order, adjacent
    (IN, "%s retry=3 %s" % (B, A), True),                                    # reversed
    (IN, '{"msg":"%s","detail":"pool exhausted","code":"%s"}' % (A, B), True),  # separated, punctuation
    (IN, "%s ... %s" % (A.upper(), B.upper()), True),                        # upper case
    (IN, "only %s here" % A, False),                                          # B missing
    (IN, "only %s here" % B, False),                                          # A missing
    (IN, "%s%s glued" % (A, B), False),                                       # one token, neither term
    (IN, "x%s %s" % (A, B), False),                                           # A only as a substring
    (OUT, "%s %s outside the window" % (A, B), False),                        # both terms, after t1
    (IN, "nothing to see", False),
]
EXPECTED = sum(1 for *_, c in CORPUS if c)


# ------------------------------------------------------------------ interpreters of the rendered texts
def _ppl_count(text: str) -> int:
    lo = re.search(r"timestamp\s*>=\s*'([^']+)'", text).group(1)
    hi = re.search(r"timestamp\s*<\s*'([^']+)'", text).group(1)
    m = re.search(r"match\(\s*body\s*,\s*'([^']*)'\s*(?:,\s*operator\s*=\s*'(\w+)')?\s*\)", text)
    assert m, text
    terms = re.findall(r"[a-z0-9_]+", m.group(1).lower())       # standard analyzer on these ASCII words
    op = (m.group(2) or "OR").upper()
    assert re.search(r"\|\s*stats\s+count\(\)\s+as\s+hits\s*$", text.strip()), text
    n = 0
    for ts, body, _ in CORPUS:
        if not (lo <= ts < hi):
            continue
        toks = set(re.findall(r"[a-z0-9_]+", body.lower()))
        hit = [t in toks for t in terms]
        n += all(hit) if op == "AND" else any(hit)
    return n


def _ch_count(text: str) -> int:
    assert re.match(r"SELECT\s+count\(\)\s+AS\s+hits\s+FROM\s+otel_logs\s+WHERE\s", text), text
    where = text.split("WHERE", 1)[1]
    assert not re.search(r"\bOR\b", where, re.I), "terms must be combined with AND: " + where
    lo = re.search(r"Timestamp\s*>=\s*'([^']+)'", where).group(1)
    hi = re.search(r"Timestamp\s*<\s*'([^']+)'", where).group(1)
    needles = re.findall(r"hasToken\(\s*lower\(Body\)\s*,\s*lower\('([^']*)'\)\s*\)", where)
    rest = re.sub(r"hasToken\(\s*lower\(Body\)\s*,\s*lower\('[^']*'\)\s*\)|Timestamp\s*[<>]=?\s*'[^']+'|\bAND\b|\s",
                  "", where)
    assert needles and rest == "", "unexpected predicate left: %r" % rest
    n = 0
    for ts, body, _ in CORPUS:
        if not (lo <= ts < hi):
            continue
        toks = set(re.findall(r"[a-z0-9]+", body.lower()))      # hasToken: non-alphanumeric ASCII separates
        n += all(t.lower() in toks for t in needles)
    return n


# ------------------------------------------------------------------ the four texts
@pytest.fixture(scope="module")
def cat():
    return catalog.load(str(ROOT / "queries" / "catalog"))


def _lit():
    return {"t0": T0, "t1": T1, "window": "1h", "phrase": "%s %s" % (A, B), "phrase_t1": A, "phrase_t2": B,
            "os_logs": "obench-logs"}


def _texts(cat) -> dict:
    lay = overlay.layouts(cat)
    q = cat.get("Q44")
    return {"os_ppl": render.render(q, "os", "ppl", _lit()),
            "ch": render.render(q, "ch", "chsql", _lit()),
            "cs_mat": render.render(lay["cs_mat"]["Q44"], "ch", "chsql", _lit()),
            "cs_map": render.render(lay["cs_map"]["Q44"], "ch", "chsql", _lit())}


def test_all_four_forms_count_the_same_documents(cat):
    t = _texts(cat)
    got = {"os_ppl": _ppl_count(t["os_ppl"])}
    got.update({k: _ch_count(t[k]) for k in ("ch", "cs_mat", "cs_map")})
    assert EXPECTED == 4
    assert got == {k: EXPECTED for k in got}, (got, t)


def test_terms_are_supplied_in_reverse_order(cat):
    t = _texts(cat)
    assert "'%s %s'" % (B, A) in t["os_ppl"] and "operator='AND'" in t["os_ppl"]
    for k in ("ch", "cs_mat", "cs_map"):
        assert t[k].index("lower('%s')" % B) < t[k].index("lower('%s')" % A)


def test_the_interpreters_reject_the_wrong_forms():
    """Sanity of the check itself: an OR, a dropped term or a phrase would not give the multi-term count."""
    base = "source=x | where timestamp >= '%s' and timestamp < '%s' and %s | stats count() as hits"
    assert _ppl_count(base % (T0, T1, "match(body, '%s %s')" % (B, A))) == 7          # default operator OR
    assert _ppl_count(base % (T0, T1, "match(body, '%s', operator='AND')" % A)) == 5   # B dropped
    one = ("SELECT count() AS hits FROM otel_logs WHERE Timestamp >= '%s' AND Timestamp < '%s' "
           "AND hasToken(lower(Body), lower('%s'))" % (T0, T1, A))
    assert _ch_count(one) == 5
    with pytest.raises(AssertionError):
        _ch_count(one + " OR hasToken(lower(Body), lower('%s'))" % B)


def test_q44_is_t1_14_and_q26_no_longer_covers_it(cat):
    q = cat.get("Q44")
    assert q.level == 6 and q.params == ["window", "phrase"] and q.equivalence["rule"] == "exact"
    assert cat.aliases.get("T1-14") == "Q44"
    assert "T1-14" not in (cat.get("Q26").meta.get("covers") or [])
    assert textidx.is_fulltext(q.text("ch", "chsql"))           # G-19 checks the text index answers it

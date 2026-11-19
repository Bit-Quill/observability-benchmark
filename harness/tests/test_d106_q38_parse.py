# SPDX-License-Identifier: Apache-2.0
"""D-106: unified query set v1.22. Q38 parses the key=value access lines the generator writes (method, the uri up to
its query string, duration_ms) with one pattern that the PPL text (Java, named groups) and the ClickHouse text (RE2,
groups unnamed) both carry; lines it does not match are dropped on both engines."""
import os
import re

import pytest
import yaml

from obench import catalog, rules

PPL_PAT = re.compile(r"\| parse body '(.*?)' \|")
CH_PAT = re.compile(r"extractGroups\(Body, '(.*?)'\) AS g")


@pytest.fixture(scope="module")
def q38():
    return catalog.load().get("Q38")


def _patterns(q):
    ppl = PPL_PAT.search(q.texts[("os", "ppl")]).group(1)
    ch = CH_PAT.search(q.texts[("ch", "chsql")]).group(1).replace("\\\\", "\\")   # SQL string literal -> regex
    return ppl, ch


def _py(java_pattern):
    return re.compile(java_pattern.replace("(?<", "(?P<"), re.ASCII)


def _line(status=200, method="GET", path="/api/cart", sep="?", dur=7, suffix=""):
    """An access line as generator/obgen/gen.py writes it."""
    return ('logtype=ws:access http_status=%d method=%s uri="%s%ssession_id=08642e9cd968ef98" bytes=24 duration_ms=%d '
            'user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.1.2 '
            'Safari/537.36" true_client_ip=31.248.249.126 request_id=ff478528bf12f80d%s'
            % (status, method, path, sep, dur, suffix))


def test_one_pattern_in_both_texts(q38):
    ppl, ch = _patterns(q38)
    assert re.sub(r"\(\?<[A-Za-z]\w*>", "(", ppl) == ch
    assert re.findall(r"\(\?<([A-Za-z]\w*)>", ppl) == ["method", "path", "dur"]
    assert "g[1] AS method, g[2] AS path, toInt64OrNull(g[3]) AS d" in q38.texts[("ch", "chsql")]


def test_pattern_uses_only_forms_java_and_re2_read_alike(q38):
    ppl, _ = _patterns(q38)
    for form in ("(?=", "(?!", "(?<=", "(?<!", "(?>", "*+", "++", "?+", "}+"):
        assert form not in ppl
    assert not re.search(r"\\[1-9]|\\k<", ppl)
    assert ppl.startswith("^") and ppl.endswith("[\\s\\S]*")


@pytest.mark.parametrize("kw, want", [
    ({}, ("GET", "/api/cart", "7")),
    ({"method": "POST", "path": "/api/checkout", "dur": 260}, ("POST", "/api/checkout", "260")),
    ({"path": "/api/currency?", "sep": "&"}, ("GET", "/api/currency", "7")),       # the path carries its own '?'
    ({"status": 0, "dur": 0, "suffix": " st579xw7r"}, ("GET", "/api/cart", "0")),  # drawn status 0, planted suffix
])
def test_generated_access_lines_parse(q38, kw, want):
    pat = _py(_patterns(q38)[0])
    m = pat.fullmatch(_line(**kw))                       # Java Matcher.matches()
    assert m is not None and (m["method"], m["path"], m["dur"]) == want
    s = pat.search(_line(**kw))                          # RE2 extractGroups searches
    assert s is not None and s.groups() == m.groups()


@pytest.mark.parametrize("body", [
    '[2026-01-01T00:00:00.000Z] "GET /api/cart HTTP/1.1" 200 - via_upstream - "-" 0 24 7 6 "-" "ua" "id" "h" "u"',
    "GetCartAsync called with userId=abc",
    "",
])
def test_other_lines_do_not_match(q38, body):
    assert _py(_patterns(q38)[0]).fullmatch(body) is None


def test_unmatched_lines_are_dropped_on_both_engines(q38):
    assert "| where method != '' | eval d = cast(dur as int) |" in q38.texts[("os", "ppl")]
    assert "\nWHERE method != ''\nGROUP BY method, path" in q38.texts[("ch", "chsql")]


def test_query_set_version():
    doc = yaml.safe_load(open(os.path.join(catalog.DEFAULT_DIR, "queries.yaml")))
    assert doc["source_version"] == "unified query set v1.23"


# First rows of the answer on tier S (seed 42, 7 days): PPL puts the aggregates before the group keys; the exact
# reference is the ClickHouse text with quantileExact.
OS_COLS = ["n", "avg_ms", "p95_ms", "max_ms", "method", "path"]
OS_ROWS = [[188020, 7.720939261780662, 24.0, 158, "GET", "/api/cart"],
           [181523, 6.2184516562639445, 19.0, 138, "POST", "/api/cart"],
           [173587, 33.58309089966414, 85.0, 216, "GET", "/api/recommendations"]]
CH_COLS = ["method", "path", "n", "avg_ms", "p95_ms", "max_ms"]
CH_ROWS = [["GET", "/api/cart", 188020, 7.720939261780662, 24, 158],
           ["POST", "/api/cart", 181523, 6.2184516562639445, 19, 138],
           ["GET", "/api/recommendations", 173587, 33.58309089966414, 84, 216]]
REF_ROWS = [["GET", "/api/cart", 188020, 7.720939261780662, 24, 158],
            ["POST", "/api/cart", 181523, 6.2184516562639445, 19, 138],
            ["GET", "/api/recommendations", 173587, 33.58309089966414, 86, 216]]


def _cmp(q, os_rows, ch_rows=CH_ROWS):
    return rules.compare(q.equivalence, {"columns": OS_COLS, "rows": os_rows}, {"columns": CH_COLS, "rows": ch_rows},
                         {"columns": CH_COLS, "rows": REF_ROWS})


def test_answer_rule_matches_by_name_and_order(q38):
    assert _cmp(q38, OS_ROWS)["outcome"] == "approx"     # p95 is compared with the exact reference within 10%


def test_answer_rule_checks_order_counts_and_max(q38):
    assert _cmp(q38, [OS_ROWS[1], OS_ROWS[0], OS_ROWS[2]])["outcome"] == "mismatch"
    bad = [r[:] for r in OS_ROWS]
    bad[0][3] = 159
    assert _cmp(q38, bad)["outcome"] == "mismatch"
    far = [r[:] for r in OS_ROWS]
    far[2][2] = 100.0                                    # p95 more than 10% from the exact reference
    assert _cmp(q38, far)["outcome"] == "mismatch"

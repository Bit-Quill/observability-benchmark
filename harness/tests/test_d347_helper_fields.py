# SPDX-License-Identifier: Apache-2.0
"""D-347: on the daily layout a PPL text that returns whole log rows leaves out the fields the layout adds only to
mirror ClickStack's sort key and attribute text indexes, so it returns the same record as on the single layout."""
import json
from pathlib import Path

from obench import catalog, oslayout

REPO = Path(__file__).resolve().parents[2]
WHOLE_ROWS = ["Q3", "Q6", "Q27", "Q33", "Q39"]


def _cat():
    return catalog.load(str(REPO / "queries" / "catalog"))


def test_exactly_the_whole_row_texts_leave_out_the_helpers():
    cat = _cat()
    got = []
    for qid, q in cat.queries.items():
        t = q.text("os", "ppl")
        if not t:
            continue
        before = oslayout.search_like(oslayout.newest_sort(t.strip(), "${os_logs}"), "${os_logs}")
        after = oslayout.layout_text(t.strip(), "${os_logs}")
        if after != before:
            assert after == before + " | fields - " + ", ".join(oslayout.HELPER_FIELDS), qid
            got.append(qid)
    assert sorted(got, key=lambda x: int(x[1:])) == WHOLE_ROWS


def test_the_helpers_are_the_fields_the_daily_template_adds():
    tpl = json.loads((REPO / "schemas" / "opensearch" / "daily" / "obench-logs-ch-exact-template.json").read_text())
    single = json.loads((REPO / "schemas" / "opensearch" / "obench-logs-index.json").read_text())
    props = tpl["template"]["mappings"]["properties"]
    added = {k for k in set(props) - set(single["mappings"]["properties"]) if "properties" not in props[k]}
    assert added == set(oslayout.HELPER_FIELDS)       # the leaf fields the single layout's mapping does not have


def test_other_texts_and_sources_are_unchanged():
    assert oslayout.whole_row_fields("source=L | where a = 1 | fields a, b", "L") == "source=L | where a = 1 | fields a, b"
    assert oslayout.whole_row_fields("source=L | stats count() by b", "L") == "source=L | stats count() by b"
    assert oslayout.whole_row_fields("source=S | head 10", "L") == "source=S | head 10"            # another index
    assert oslayout.whole_row_fields("source=L | dedup a | head 10", "L").endswith(
        "| head 10 | fields - " + ", ".join(oslayout.HELPER_FIELDS))


def test_both_views_say_so():
    assert "D-347" in oslayout.HELPERS_TEXT and all(q in oslayout.HELPERS_TEXT for q in WHOLE_ROWS)

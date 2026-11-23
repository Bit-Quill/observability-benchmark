# SPDX-License-Identifier: Apache-2.0
"""D-266: the OS-OPT spans index sorts on the reference definitions' order again (D-132), service, span name, then
time, all ascending, the order of ClickStack's spans key; the logs sort of D-248 and the caches of D-251 stay."""
import json
from pathlib import Path

from obench.loaders import os_bulk
from obench.report import schemas

REPO = Path(__file__).resolve().parents[2]
OS = REPO / "schemas" / "opensearch"


def _body(name):
    return json.loads((OS / name).read_text())


def test_the_spans_sort_is_service_span_name_time_ascending_on_the_top_level_copy():
    st = _body("obench-spans-index.json")["settings"]
    assert st["index.sort.field"] == ["service_name", "span_name", "timestamp"]
    assert st["index.sort.order"] == ["asc", "asc", "asc"]
    props = _body("obench-spans-index.json")["mappings"]["properties"]
    assert all(f in props for f in st["index.sort.field"])
    ddl = (REPO / "schemas" / "clickhouse" / "clickstack" / "otel_traces.sql").read_text()
    assert "ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))" in ddl
    lg = _body("obench-logs-index.json")["settings"]                     # the logs sort is D-273's
    assert lg["index.sort.field"] == ["@timestamp", "service_name"] and lg["index.sort.order"] == ["asc", "asc"]


def test_the_spans_body_differs_from_the_one_before_d248_only_in_the_cache_settings():
    st = _body("obench-spans-index.json")["settings"]
    legacy = _body("legacy/obench-spans-index.json")["settings"]
    assert legacy["index.sort.field"] == st["index.sort.field"] and legacy["index.sort.order"] == st["index.sort.order"]
    assert "index.queries.cache.enabled" not in st and "index.requests.cache.enable" not in st     # D-251


def test_a_spans_index_with_d248s_sort_or_the_caches_off_is_refused_for_reuse():
    body = os_bulk.index_body({}, "spans", layout_="typed")["settings"]
    live = {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v))
            for k, v in body.items()}
    assert os_bulk.settings_diff(body, live) == []
    d248 = dict(live, **{"index.sort.field": ["service_name", "timestamp"], "index.sort.order": ["asc", "desc"]})
    assert {x["setting"] for x in os_bulk.settings_diff(body, d248)} >= {"index.sort.field", "index.sort.order"}
    before = dict(live, **{"index.queries.cache.enabled": "false", "index.requests.cache.enable": "false"})
    assert {x["setting"] for x in os_bulk.settings_diff(body, before)} == {"index.queries.cache.enabled",
                                                                          "index.requests.cache.enable"}


def test_the_texts_that_state_the_spans_sort():
    dec = (REPO / "docs" / "decisions.md").read_text().splitlines()
    assert "**Sort superseded by D-248, restored by D-266**" in next(x for x in dec if x.startswith("| D-132 |"))
    assert "**Spans sort superseded by D-266; logs sort superseded by D-273**" in next(
        x for x in dec if x.startswith("| D-248 |"))
    assert any(x.startswith("| D-266 |") for x in dec)
    desc = schemas.PURPOSE["opensearch/obench-spans-index.json"][0]
    assert "span name" in desc and "D-266" in desc and "descending" not in desc
    for doc in ("test-plan.md", "data-generation.md"):
        text = (REPO / "docs" / doc).read_text()
        assert "`timestamp` descending (D-248)" not in text, doc
        assert "D-266" in text, doc

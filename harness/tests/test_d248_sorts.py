# SPDX-License-Identifier: Apache-2.0
"""D-248: each OS-OPT index sorts in the order of the published Optimized-engine template, on its top-level
`service_name` copy (D-145); the reuse check treats either sort like any other body setting (D-249)."""
import json
from pathlib import Path

from obench.loaders import os_bulk
from obench.report import explain

REPO = Path(__file__).resolve().parents[2]
OS = REPO / "schemas" / "opensearch"


def _st(name):
    d = json.loads((OS / name).read_text())
    return (d.get("template") or d)["settings"]          # the published templates nest under `template`


def test_both_sorts_take_the_published_templates_order_on_the_top_level_copy():
    lg, sp = _st("obench-logs-index.json"), _st("obench-spans-index.json")
    assert lg["index.sort.field"] == ["service_name", "@timestamp"] and lg["index.sort.order"] == ["asc", "desc"]
    assert sp["index.sort.field"] == ["service_name", "timestamp"] and sp["index.sort.order"] == ["asc", "desc"]
    tl, tt = _st("otel-logs-template.json"), _st("otel-traces-template.json")
    assert tl["index.sort.order"] == lg["index.sort.order"] and tt["index.sort.order"] == sp["index.sort.order"]
    assert tl["index.sort.field"] == ["service.name", "@timestamp"]
    assert tt["index.sort.field"] == ["service.name", "start_time"]
    spans = json.loads((OS / "obench-spans-index.json").read_text())["mappings"]["properties"]
    assert "span_name" in spans and "service_name" in spans and "timestamp" in spans      # only the sort changed


def _live(body):
    return {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v))
            for k, v in body.items()}


def test_an_index_with_the_earlier_ascending_sorts_is_refused_for_reuse():
    for t, old in (("logs", (["service_name", "@timestamp"], ["asc", "asc"])),
                   ("spans", (["service_name", "span_name", "timestamp"], ["asc", "asc", "asc"]))):
        body = os_bulk.index_body({}, t, layout_="typed")["settings"]
        live = _live(body)
        assert os_bulk.settings_diff(body, live) == [], t
        live.update({"index.sort.field": old[0], "index.sort.order": old[1]})
        d = {x["setting"]: x for x in os_bulk.settings_diff(body, live)}
        assert "index.sort.order" in d and d["index.sort.order"]["want"][-1] == "desc", t
        assert d["index.sort.order"]["live"] == old[1], t


def test_the_clickhouse_keys_and_the_texts_that_name_them():
    for schema in ("clickstack", "exporter"):
        ddl = (REPO / "schemas" / "clickhouse" / schema / "otel_logs.sql").read_text()
        assert "ORDER BY (toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)" in ddl, schema
    dec = (REPO / "docs" / "decisions.md").read_text().splitlines()
    assert "**Sort order superseded by D-248**" in next(x for x in dec if x.startswith("| D-145 |"))
    assert "**Sort superseded by D-248**" in next(x for x in dec if x.startswith("| D-132 |"))
    assert any(x.startswith("| D-248 |") for x in dec)
    assert "sorted by 5-minute bucket, then service, then time" in explain.QLAYOUT_TEXT
    plan = (REPO / "docs" / "test-plan.md").read_text()
    assert "every schema sorts by service and time" not in plan

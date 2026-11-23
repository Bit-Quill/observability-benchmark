# SPDX-License-Identifier: Apache-2.0
"""D-248: the OS-OPT logs index sorts in the order of the published Optimized-engine template, on its top-level
`service_name` copy (D-145); the spans sort is D-266's (test_d266_spans_sort.py); the reuse check treats either sort
like any other body setting (D-249)."""
import json
from pathlib import Path

from obench.loaders import os_bulk
from obench.report import explain

REPO = Path(__file__).resolve().parents[2]
OS = REPO / "schemas" / "opensearch"


def _st(name):
    d = json.loads((OS / name).read_text())
    return (d.get("template") or d)["settings"]          # the published templates nest under `template`


def test_the_logs_sort_left_the_published_template_order_for_time_first():
    # D-273 superseded D-248's logs sort (the published template's service asc, time desc) with time, then service
    lg = _st("obench-logs-index.json")
    assert lg["index.sort.field"] == ["@timestamp", "service_name"] and lg["index.sort.order"] == ["asc", "asc"]
    tl = _st("otel-logs-template.json")
    assert tl["index.sort.order"] == ["asc", "desc"] and tl["index.sort.field"] == ["service.name", "@timestamp"]


def _live(body):
    return {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v))
            for k, v in body.items()}


def test_an_index_with_an_earlier_sort_is_refused_for_reuse():
    # logs: D-248's sort, before D-273 (and D-145's before it); spans: D-248's sort, before D-266
    for t, old in (("logs", (["service_name", "@timestamp"], ["asc", "desc"])),
                   ("logs", (["service_name", "@timestamp"], ["asc", "asc"])),
                   ("spans", (["service_name", "timestamp"], ["asc", "desc"]))):
        body = os_bulk.index_body({}, t, layout_="typed")["settings"]
        live = _live(body)
        assert os_bulk.settings_diff(body, live) == [], t
        live.update({"index.sort.field": old[0], "index.sort.order": old[1]})
        d = {x["setting"]: x for x in os_bulk.settings_diff(body, live)}
        assert d and set(d) <= {"index.sort.field", "index.sort.order"}, t
        for k, v in d.items():
            assert v["want"] == body[k] and v["live"] == old[0 if k == "index.sort.field" else 1], (t, k)


def test_the_clickhouse_keys_and_the_texts_that_name_them():
    for schema in ("clickstack", "exporter"):
        ddl = (REPO / "schemas" / "clickhouse" / schema / "otel_logs.sql").read_text()
        assert "ORDER BY (toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)" in ddl, schema
    dec = (REPO / "docs" / "decisions.md").read_text().splitlines()
    assert "**Sort order superseded by D-248**" in next(x for x in dec if x.startswith("| D-145 |"))
    assert "**Sort superseded by D-248, restored by D-266**" in next(x for x in dec if x.startswith("| D-132 |"))
    assert any(x.startswith("| D-248 |") for x in dec)
    assert "sorted by 5-minute bucket, then service, then time" in explain.QLAYOUT_TEXT
    plan = (REPO / "docs" / "test-plan.md").read_text()
    assert "every schema sorts by service and time" not in plan

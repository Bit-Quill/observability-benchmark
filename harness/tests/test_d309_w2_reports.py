# SPDX-License-Identifier: Apache-2.0
"""D-309: the reports of a W2 run read the W2 catalog (versions.lock.json `workload`), the merged report states the
workload in both views, and rounds of two workloads are never merged. A W1 run's reports are unchanged."""
import json

import pytest

from obench.report import campaign


def _run(tmp_path, name, workload=None):
    d = tmp_path / name
    d.mkdir()
    lock = {"plan": {"name": name}}
    if workload:
        lock["workload"] = workload
    (d / "versions.lock.json").write_text(json.dumps(lock))
    return str(d)


def test_workload_of_runs(tmp_path):
    a, b = _run(tmp_path, "a"), _run(tmp_path, "b", "w2")
    assert campaign.workload_of_runs([a]) == "w1" and campaign.workload_of_runs([b, b]) == "w2"
    with pytest.raises(ValueError, match="cannot be merged"):
        campaign.workload_of_runs([a, b])


def test_catalog_doc_of_each_workload():
    w2 = campaign.catalog_doc(["W01", "W19"], "w2")
    assert w2["titles"]["W19"].startswith("Newest 100 rows of one pod") and "lvl6" in w2["order"]
    w1 = campaign.catalog_doc(["Q1"])
    assert "W01" not in w1["titles"] and w1["titles"]["Q1"]
    assert campaign.catalog_doc(["Q1"], "w1") == w1


def test_the_run_model_reads_the_workloads_catalog(tmp_path):
    from obench.report.model import RunModel
    for wl, want in ((None, "w1"), ("w2", "w2")):
        p = _run(tmp_path, "m-%s" % want, wl)
        m = RunModel(p)
        assert m.workload == want and m.cat.workload == want


def test_the_note_names_the_w2_headline_as_its_own():
    assert "never pooled with a W1 geomean" in campaign.W2_NOTE and "W01-W19" in campaign.W2_NOTE


def test_the_storage_table_shows_the_w2_table_and_w1_unchanged():
    from obench.report import storage
    assert storage.targets_of({"w2": {}}, {}) == ("w2",) and storage.targets_of({"logs": {}}, {}) == ("logs", "spans")
    rec = {"targets": {"w2": {"bytes": 400, "rows": 10}}, "checks": [], "dataset": {"w2": {"manifest_bytes": 800,
                                                                                         "manifest_rows": 10}}}
    s = storage.summarize([{"system": "os", "round": 1, "result": rec},
                           {"system": "cs", "round": 1, "result": dict(rec, targets={"w2": {"bytes": 200, "rows": 10}})}])
    assert s["1"]["targets"] == ["w2"] and s["1"]["bytes"]["os_disk"] == {"w2": 400, "total": 400}
    assert s["1"]["ratios"]["os_vs_ch"]["w2"] == 2.0
    h = storage.html(s, lambda head, rows: "|".join(head))
    assert "|w2|total|bytes per row" in h and "logs" not in h
    w1 = {"targets": {"logs": {"bytes": 1, "rows": 1}, "spans": {"bytes": 1, "rows": 1}}, "checks": []}
    assert "targets" not in storage.summarize([{"system": "os", "round": 1, "result": w1}])["1"]


def test_the_comparison_refuses_two_workloads():
    from obench.report import compare
    with pytest.raises(ValueError, match="cannot be compared"):
        compare.compare([{"workload": {"id": "w2"}}, {}])


def test_a_w2_run_has_no_logs_layout_section(tmp_path):
    from obench.report import logslayout
    d = tmp_path / "r"
    d.mkdir()
    (d / "env.redacted.json").write_text(json.dumps({"workload": "w2", "os_logs_layout": {"layout": "single"}}))
    assert logslayout.run_record(str(d)) is None
    (d / "env.redacted.json").write_text(json.dumps({"os_logs_layout": {"layout": "single"}}))
    assert logslayout.run_record(str(d))["layout"] == "single"


def test_the_dataset_summary_and_query_list_of_a_w2_report():
    import os
    from obench.report import concise, envinfo
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    man = json.load(open(os.path.join(root, "samples", "w2", "XS.manifest.json")))
    s = envinfo.summarize(man, {}, "ab" * 32)
    assert s["workload"] == "w2" and s["rows"] == {"w2": 1000000} and s["parquet"]["w2"]["files"] == 4
    h = concise.dataset_html({"systems": {"datasets": {"XS": s}}})
    assert "1,000,000 container log lines (W2)" in h and "Spans" not in h and "abababababababab" in h
    assert envinfo._manifest_sources({"workload": "w2", "datasets": {"S": {"manifest": "/w1/manifest.json"}},
                                      "datasets_w2": {"S": {"manifest": "/w2/manifest.json"}}}, "S")[0] == "/w2"
    doc = {"workload": {"id": "w2"}, "merged": {"queries": {"W01": {"geomean": 1.0}}, "common": {"ids": ["W01"]}}}
    rows = concise.query_rows(doc, {"queries": {"Q1": {}, "Q2": {}}})
    assert [r["id"] for r in rows] == ["W01"]

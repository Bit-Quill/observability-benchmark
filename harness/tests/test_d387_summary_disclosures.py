# SPDX-License-Identifier: Apache-2.0
"""D-387: the summary page and the concise storage section state what the runs recorded: the OpenSearch layout's
differences from ClickHouse, the compression of the stored data, the slice count, and readings that had not settled."""
import json

from obench import oslayout, osspans
from obench.report import concise, summary
from test_d366_summary import make_report


def _with_setup(d, unsettled=False):
    p = d / "campaign-report.json"
    doc = json.loads(p.read_text())
    run = doc["runs"][0]["run_id"]
    doc["systems"]["os_logs_layout"] = {run: {"layout": "ch-exact-np", "spans_layout": "improved-np",
                                              "label": "logs: ch-exact single, no pipeline, spans: improved, no pipeline"}}
    doc["systems"]["os_cluster_settings"] = {run: {"recorded_by": "D-271", "settings": {
        "search.concurrent.max_slice_count": {"value": "16", "source": "persistent"}}}}
    s1 = doc["tests"]["per_test"]["TC-STO-01"]["summary"]["1"]
    s1["compression"] = {"os": {"logs": {"index.parquet.compression_type": {"value": "ZSTD", "source": "settings"},
                                         "index.parquet.compression_level": {"value": "3", "source": "settings"}}},
                         "ch": {"logs": {"columns": {"ZSTD(3)": 30}}}}
    s1["read"] = {"os": {"targets": {"logs": {"settled": not unsettled}, "spans": {"settled": True}}},
                  "ch": {"targets": {"logs": {"settled": True}}}}
    p.write_text(json.dumps(doc))
    return d, doc


def test_the_setup_lines_disclose_the_layout_compression_and_slices(tmp_path):
    d, doc = _with_setup(make_report(tmp_path, "camp", "M-A", "M", "W1", "runa", 1.0, 1))
    lines = dict(summary.setup_of({"doc": doc, "run": doc["runs"][0]["run_id"]})["lines"])
    assert oslayout.NP_FAIRNESS in lines["OpenSearch layout"] and osspans.NP_FAIRNESS in lines["OpenSearch layout"]
    assert lines["Compression"].startswith("As read with the sizes: OS-OPT logs: Parquet ZSTD level 3")
    assert "CH logs: 30 columns ZSTD(3)" in lines["Compression"]
    assert lines["OpenSearch slices"] == "search.concurrent.max_slice_count 16 (persistent)."
    page, _ = summary.build([str(d)])
    assert "under <a href=\"#setup\">Setup</a>" in page and "Disk is the stored size after the load settled." in page


def test_an_unsettled_reading_is_named(tmp_path, monkeypatch):
    d, doc = _with_setup(make_report(tmp_path, "camp", "M-B", "M", "W1", "runb", 1.0, 2), unsettled=True)
    assert summary.unsettled_targets(doc) == ["OS-OPT logs"]
    page, _ = summary.build([str(d)])
    assert "except in" in page and "OS-OPT logs" in page and "read before the merges ended" in page
    from obench.report import storage
    monkeypatch.setattr(storage, "html", lambda *a, **k: "")         # the sentence only; the table has its own tests
    h = concise.storage_html(doc)
    assert "read at the settle limit, before the merges ended, for OS-OPT logs" in h


def test_a_run_without_these_records_reads_as_before(tmp_path):
    d = make_report(tmp_path, "camp", "XS", "XS", "W1", "runc", 1.0, 3)
    doc = json.loads((d / "campaign-report.json").read_text())
    keys = [k for k, _ in summary.setup_of({"doc": doc, "run": "runc"})["lines"]]
    assert not {"OpenSearch layout", "Compression", "OpenSearch slices"} & set(keys)
    page, _ = summary.build([str(d)])
    assert "under <a href=\"#setup\">Setup</a>" not in page


def test_d392_an_unsettled_run_is_left_out_of_the_storage_range_and_marked_pending(tmp_path):
    a, _ = _with_setup(make_report(tmp_path / "a", "camp", "M-A", "M", "W1", "runa", 1.0, 1))
    b, _ = _with_setup(make_report(tmp_path / "b", "camp", "M-B", "M", "W1", "runb", 3.0, 2), unsettled=True)
    page, man = summary.build([str(a), str(b)])
    assert "Storage pending a settled measurement (left out of this range)" in page
    assert "(pending)" in page and "OS-OPT logs not settled" in page
    from obench.report import summarycheck
    assert summarycheck.check(page, [str(a), str(b)])["diffs"] == []     # the independent check agrees


def test_d398_a_failed_storage_reading_is_pending_too(tmp_path):
    from obench.report import summarycheck
    a, _ = _with_setup(make_report(tmp_path / "a", "camp", "M-A", "M", "W1", "runa", 1.0, 1))
    b, doc = _with_setup(make_report(tmp_path / "b", "camp", "M-B", "M", "W1", "runb", 3.0, 2))
    doc["tests"]["per_test"]["TC-STO-01"]["summary"]["1"]["errors"] = ["OS-OPT: w2: rows 9, manifest 10"]
    (b / "campaign-report.json").write_text(json.dumps(doc))
    assert summary.storage_pending(doc) == ["storage unit failed: OS-OPT: w2: rows 9, manifest 10"]
    page, _ = summary.build([str(a), str(b)])
    assert "storage unit failed: OS-OPT: w2: rows 9, manifest 10" in page and "(pending)" in page
    assert summarycheck.check(page, [str(a), str(b)])["diffs"] == []

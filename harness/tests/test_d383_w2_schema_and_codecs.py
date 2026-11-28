# SPDX-License-Identifier: Apache-2.0
"""D-383: the storage readings record each target's compression and both report views show it; the W2 schema table
shows the body with the run's cache policy, and a run of another W2 file version gets the notice the W1 tables have."""
import hashlib
import json

from obench import w2schema
from obench.loaders import sizes
from obench.report import concise, storage
from obench.report.html import table

W2_SETTINGS = {"obench-w2-r1": {
    "settings": {"index.codec": "best_compression", "index.parquet.compression_type": "ZSTD",
                 "index.parquet.compression_level": "3"},
    "defaults": {"index.parquet.compression_type": "LZ4", "index.number_of_shards": "1"}}}


def test_os_compression_prefers_the_index_value():
    c = sizes.os_compression(W2_SETTINGS, "obench-w2-r1")
    assert c == {"index.codec": {"value": "best_compression", "source": "settings"},
                 "index.parquet.compression_type": {"value": "ZSTD", "source": "settings"},
                 "index.parquet.compression_level": {"value": "3", "source": "settings"}}
    assert sizes.os_compression({}, "x") == {}


def _units(with_compression=True):
    os_t = {"w2": {"bytes": 100, "rows": 10, "settled": True}}
    ch_t = {"w2": {"bytes": 50, "rows": 10, "data_compressed_bytes": 40, "data_uncompressed_bytes": 80,
                   "secondary_indices_compressed_bytes": 5, "settled": True}}
    if with_compression:
        os_t["w2"]["compression"] = sizes.os_compression(W2_SETTINGS, "obench-w2-r1")
        ch_t["w2"]["compression"] = {"columns": {"default": 24, "ZSTD(3)": 3}}
    ds = {"w2": {"manifest_bytes": 60, "manifest_rows": 10}}
    return [{"system": "os", "round": 1, "result": {"targets": os_t, "checks": [], "dataset": ds}},
            {"system": "cs", "round": 1, "result": {"targets": ch_t, "checks": [], "dataset": ds}}]


def test_both_views_show_the_compression_of_the_readings():
    sm = storage.summarize(_units())
    line = storage.compression_line(sm["1"])
    assert line == ("Compression as read with the sizes: OS-OPT w2: Parquet ZSTD level 3, index.codec "
                    "best_compression; CH w2: 3 columns ZSTD(3), 24 columns default codec (LZ4).")
    assert line in storage.html(sm, table)
    doc = {"tests": {"per_test": {"TC-STO-01": {"summary": sm}}}, "systems": {"datasets": {"M": {}}}}
    assert line in concise.storage_html(doc)


def test_a_reading_without_compression_renders_as_before():
    sm = storage.summarize(_units(with_compression=False))
    assert "compression" not in sm["1"] and storage.compression_line(sm["1"]) == ""
    assert "Compression as read" not in storage.html(sm, table)


def _run(tmp_path, env, recorded=None, live_settings=None):
    run = tmp_path / "run"
    (run / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (run / "env.json").write_text(json.dumps(env))
    if recorded:
        (run / "versions.lock.json").write_text(json.dumps({"schema_files": {"opensearch/w2/obench-w2-index.json":
                                                                             recorded}}))
    if live_settings is not None:
        (run / "r1-TC-ING-01-os" / "a1" / "os-indices.json").write_text(json.dumps(
            {"indices": {"obench-w2-r1": {"settings": live_settings, "mapping": {}}}}))
    return str(run)


def test_the_w2_body_has_the_run_cache_policy(tmp_path):
    off = concise._w2_schema([_run(tmp_path, {"os_index_caches": "off", "workload": "w2"})])
    body = json.loads(off["osj"])
    assert body["settings"]["index.queries.cache.enabled"] is False
    assert body["settings"]["index.requests.cache.enable"] is False
    dflt = json.loads(concise._w2_schema([])["osj"])
    assert "index.queries.cache.enabled" not in dflt["settings"]


def test_a_run_of_this_file_version_has_no_notice(tmp_path):
    here = hashlib.sha256(w2schema.os_file_text().encode("utf-8")).hexdigest()
    t = concise._w2_schema([_run(tmp_path, {"workload": "w2"}, recorded=here)])
    assert t["loaded"] is None


def test_a_pre_d376_run_gets_the_notice_with_its_settings(tmp_path):
    # the settings a pre-D-376 W2 index reported: no ZSTD, no sorted_set_doc_values key
    live = {"index": {"sort": {"field": ["timestamp"], "order": ["asc"]}, "number_of_shards": "6"}}
    t = concise._w2_schema([_run(tmp_path, {"workload": "w2"}, recorded="0" * 64, live_settings=live)])
    assert t["loaded"]["recorded"] == "0" * 64
    keys = {x["setting"] for x in t["loaded"]["diff"]}
    assert {"index.parquet.compression_type", "index.composite.sorted_set_doc_values.enabled"} <= keys
    assert "another version of this file" in concise._loaded_html(t)

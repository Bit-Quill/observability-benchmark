# SPDX-License-Identifier: Apache-2.0
"""D-321..D-323 in both report views: the cache policy, the Parquet compression per index, the ClickHouse query
settings, the conversion record, the cache counters, the layout label and the spans field table; a run from before
them renders as before."""
import json

from obench.report import caches as rcaches
from obench.report import chexact, logslayout

OFF = {"at": "2026-11-25T19:00:00Z", "before_step": "r1-TC-SER-01", "os_policy": "off",
       "ch_query_settings": {"use_query_condition_cache": 0},
       "os": {"obench-logs-d1-2026.01.01": {
           "kind": "daily logs, day index",
           "index.queries.cache.enabled": {"value": "false", "source": "set on the index"},
           "index.requests.cache.enable": {"value": "false", "source": "set on the index"},
           "parquet": {"index.parquet.compression_type": {"value": "ZSTD", "source": "set on the index"},
                       "index.parquet.compression_level": {"value": "3", "source": "set on the index"},
                       "index.parquet.compression.field": {"value": ["body"] * 100, "source": "set on the index"}}}},
       "ch": {"settings": {"use_query_condition_cache": {"value": "1", "changed": False}}}}


def test_policy_off_block_both_views():
    for concise in (False, True):
        h = rcaches.html({"r": OFF}, concise=concise)
        assert "are off on every OpenSearch index of this run" in h and "D-321" in h
        assert "Earlier rounds ran with both OpenSearch index caches on" in h
        assert "ZSTD level 3 (set on the index); 100 per-field entries" in h
        assert "use_query_condition_cache = 0" in h


def test_old_record_renders_as_before():
    old = {k: v for k, v in OFF.items() if k not in ("os_policy", "ch_query_settings")}
    old["os"] = {"obench-logs-r1": {"kind": "single logs",
                                    "index.queries.cache.enabled": {"value": "true", "source": "engine default"},
                                    "index.requests.cache.enable": {"value": "true", "source": "engine default"}}}
    h = rcaches.html({"r": old})
    assert "left at the engine defaults, on" in h and "Earlier rounds" not in h and "query settings of this run" not in h
    assert ">not read<" in h                         # no Parquet capture before D-319


def test_run_record_reads_conversion_and_counters(tmp_path):
    run = tmp_path / "run"
    (run / "r1-TC-SER-01-os" / "a1").mkdir(parents=True)
    (run / "r1-TC-SER-01-cs" / "a1").mkdir(parents=True)
    (run / "caches.json").write_text(json.dumps(OFF))
    (run / "caches-convert.json").write_text(json.dumps({"conversions": [
        {"index": "obench-logs-r1", "status": "converted", "total_s": 12.5,
         "steps": [{"step": "close", "http": 200, "s": 1.2}, {"step": "open", "http": 200, "s": 3.4}]}]}))
    (run / "r1-TC-SER-01-os" / "a1" / "result.json").write_text(json.dumps({"cache_stats": {
        "before": {}, "after": {"query_cache": {"memory_size_in_bytes": 0}},
        "delta": {"query_cache": {"hit_count": 0, "miss_count": 0, "memory_size_in_bytes": 0},
                  "request_cache": {"hit_count": 0, "miss_count": 0, "memory_size_in_bytes": 0}}}}))
    (run / "r1-TC-SER-01-cs" / "a1" / "result.json").write_text(json.dumps({"cache_stats": {
        "before": {}, "after": {}, "delta": {"QueryConditionCacheHits": 0, "QueryConditionCacheMisses": 0}}}))
    rec = rcaches.run_record(str(run))
    h = rcaches.html({"r": rec})
    assert "obench-logs-r1" in h and "converted" in h and "12.5 s" in h and "close HTTP 200 1.2 s" in h
    assert "query cache: hits 0, misses 0" in h and "QueryConditionCacheHits 0" in h
    assert "CachedReadBufferReadFromCacheBytes 0" in h and "CachedReadBufferReadFromSourceBytes 0" in h
    assert rcaches.run_record(str(tmp_path / "none")) is None


def test_layout_label_and_spans_table(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "env.json").write_text(json.dumps({"os_logs_layout": {"layout": "single"},
                                              "os_spans_layout": {"layout": "improved"}}))
    (run / "os-query-settings.json").write_text("{}")
    rec = logslayout.run_record(str(run))
    assert rec["label"] == "logs: single, spans: improved"
    for concise in (False, True):
        h = logslayout.html({"r": rec}, concise=concise)
        assert "Layout: logs: single, spans: improved." in h and "Spans: what each system indexes" in h
    old = tmp_path / "old"
    old.mkdir()
    (old / "env.json").write_text(json.dumps({"os_logs_layout": {"layout": "single"}}))
    (old / "os-query-settings.json").write_text("{}")
    r2 = logslayout.run_record(str(old))
    assert r2["label"] is None and "Layout:" not in logslayout.html({"r": r2})
    names = [r[2] for r in chexact.SPANS_ROWS]
    assert "trace_id" in names and "span_attr_items" in names


def test_filesystem_cache_setting_and_disks():
    r = json.loads(json.dumps(OFF))
    r["ch_query_settings"]["enable_filesystem_cache"] = 0
    r["ch"]["disks"] = [["default", "Local", "/var/lib/clickhouse/", ""]]
    r["ch"]["filesystem_cache_entries"] = 0
    for concise in (False, True):
        h = rcaches.html({"r": r}, concise=concise)
        assert "enable_filesystem_cache = 0 is set for parity" in h and "Use cache for remote filesystem" in h
        assert "It has no effect on these nodes: no disk has a filesystem cache" in h
        assert "mark cache, uncompressed cache, primary index cache" in h
    r["ch"]["disks"] = [["s3c", "ObjectStorage", "/x/", "/cache/"]]
    assert "It has no effect on these nodes" not in rcaches.html({"r": r})
    from obench import caches
    assert "enable_filesystem_cache" in caches.CH_SETTINGS and "filesystem_caches_path" in caches.CH_SERVER

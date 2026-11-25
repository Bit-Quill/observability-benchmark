# SPDX-License-Identifier: Apache-2.0
"""D-319: the daily logs layout follows the document's 17:25 files: template priority 100, Parquet ZSTD level 3 with
a per-field ZSTD list of 100 fields, a write index without a shard override (the template's 6 shards), and the
pipeline and template named `<logs>-daily`; a run from before D-319 still renders with its own names."""
import json

from obench import oslayout
from obench.report import logslayout

ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


def test_template_settings_of_the_1725_file():
    f = oslayout._file("template", "obench-logs-d1")
    assert f["priority"] == 100 and f["index_patterns"] == ["obench-logs-d1-*"]
    st = f["template"]["settings"]
    assert st["index.parquet.compression_type"] == "ZSTD" and st["index.parquet.compression_level"] == 3
    fields = st["index.parquet.compression.field"]
    assert len(fields) == 100 and len(set(fields)) == 100
    assert st["index.parquet.compression.value"] == ["ZSTD"] * 100
    assert fields[:2] == ["body", "traceId"] and fields[-3:] == ["_id", "_version", "_primary_term"]
    assert {"resource_attr_keys", "log_attr_items", "scope_attr_items"} <= set(fields)
    # every per-field entry is a string field of the mapping (or a metadata field)
    props = f["template"]["mappings"]["properties"]

    def has(path):
        node = props
        parts = path.split(".")
        for i, p in enumerate(parts):
            rest = ".".join(parts[i:])
            if rest in node:
                return True
            if p not in node:
                return False
            node = node[p].get("properties") or {}
        return True
    assert [x for x in fields if not x.startswith("_") and not has(x)] == []
    # the file sets both caches off; the run's cache policy decides them (D-321), so they are not template settings
    assert st["index.queries.cache.enabled"] is False and st["index.requests.cache.enable"] is False
    assert "index.queries.cache.enabled" not in oslayout.TEMPLATE_SETTINGS


def test_day_body_carries_the_compression():
    from obench.loaders.os_bulk import index_body
    b = oslayout.daily_index_body(ENV, "obench-logs-d1")["settings"]
    for k in ("index.parquet.compression_type", "index.parquet.compression_level", "index.parquet.compression.field",
              "index.parquet.compression.value"):
        assert k in b and k in oslayout.TEMPLATE_SETTINGS
    assert b["index.number_of_shards"] == index_body(ENV, "logs")["settings"]["index.number_of_shards"] == 6
    assert "index.parquet.compression_type" not in index_body(ENV, "logs")["settings"]    # the single body: unchanged


def test_write_index_takes_the_template_shards_and_the_daily_pipeline():
    w = oslayout.write_index_body("obench-logs-d1")
    assert w == {"settings": {"index.default_pipeline": "obench-logs-d1-daily"},
                 "aliases": {"obench-logs-d1": {"is_write_index": True}}}
    assert oslayout.write_index_settings(ENV, "obench-logs-d1")["index.number_of_shards"] == 6
    n = oslayout.object_names("obench-logs-d1")
    assert n["pipeline"] == n["template"] == "obench-logs-d1-daily"


def _run(tmp_path, write_primaries):
    run = tmp_path / ("run%d" % write_primaries)
    (run / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (run / "env.json").write_text(json.dumps(ENV))
    srt = {"field": ["ts_bucket_5m", "service_name", "@timestamp"], "order": ["asc"] * 3}
    idx = {"obench-logs-d1-2026.01.01": {"docs": 10, "store_bytes": 10**9, "primaries": 6, "settings": {"sort": srt}},
           "obench-logs-d1-write": {"docs": 0, "store_bytes": 577, "primaries": write_primaries,
                                    "settings": {"sort": srt}}}
    (run / "r1-TC-ING-01-os" / "a1" / "os-indices.json").write_text(json.dumps({"indices": idx}))
    return logslayout.run_record(str(run))


def test_old_runs_render_with_their_own_names(tmp_path):
    old = _run(tmp_path, 1)
    assert old["objects"]["pipeline"] == "obench-logs-d1-ch-exact"
    assert "obench-logs-d1-ch-exact" in logslayout.html({"r": old})
    new = _run(tmp_path, 6)
    assert new["objects"]["pipeline"] == "obench-logs-d1-daily"
    assert "obench-logs-d1-daily" in logslayout.html({"r": new})
    for concise in (False, True):                      # the pipeline note in both views
        h = logslayout.html({"r": new}, concise=concise)
        assert "Only the write index runs the ingest pipeline" in h and "http.response.status_code=200" in h


def test_drop_removes_the_legacy_names_too():
    calls = []

    class O:
        def json(self, m, p, b=None, timeout_s=None):
            calls.append((m, p))
            if p.startswith("/_alias/"):
                return 404, {}
            if m in ("HEAD", "GET") and p.endswith("-ch-exact"):
                return 200, {}
            return 200, {"acknowledged": True}
    out = oslayout.drop(O(), "obench-logs-d1")
    assert ("DELETE", "/_index_template/obench-logs-d1-daily") in calls
    assert ("DELETE", "/_index_template/obench-logs-d1-ch-exact") in calls
    assert ("DELETE", "/_ingest/pipeline/obench-logs-d1-ch-exact") in calls
    assert out["legacy template"] == out["legacy pipeline"] == 200

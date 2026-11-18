# SPDX-License-Identifier: Apache-2.0
"""D-117: the reports state the exact versions, the hardware, the data and the schema of each run."""
import json
import os
import re

from obench.catalog import REPO_ROOT
from obench.report import envinfo


def _w(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(d, f)


def _run(tmp_path, name="r1", ch="26.10.5.57", manifest=True):
    r = tmp_path / name
    _w(str(r / "compat" / "g01-baseline.json"), {"os_engine_version": "OpenSearch_3.7",
                                                 "os_service_software": "OpenSearch_3_7_R20261023-P2",
                                                 "ch_versions": [ch], "ch_git_hashes": ["25ea79f784e12db6d2d1"]})
    _w(str(r / "r1-COMPAT-os" / "a1" / "compat" / "g01.json"), {"current": {"os_version_number": "3.7.0"}})
    _w(str(r / "r1-COMPAT-ch" / "a1" / "compat" / "g01.json"),
       {"ch_nodes": {"a": {}, "b": {}, "c": {}}, "current": {"ch_versions": [ch]}})
    _w(str(r / "r1-TC-ENV-01-ch" / "a1" / "result.json"), {"evidence": {"audits": {
        "ch-1": {"instance_type": "r8g.4xlarge", "nproc": 16, "mem_total_kb": 129538220, "vendor": "ARM",
                 "cpu_model": "Neoverse-V2", "threads_per_core": "1", "numa_nodes": "1", "os": "Ubuntu 24.04.5 LTS",
                 "kernel": "7.0.0-1014-aws"}}}})
    data = tmp_path / ("data-" + name) / "S"
    env = {"region": "us-west-2", "az_id": "usw2-az1", "topology": "headline-v2", "ami": "ami-0123",
           "prices": {"os": 5.226, "ch": 2.8275, "client": 1.156},
           "os": {"count": 3, "instance_type": "or2.4xlarge.search", "engine_mode": "OPTIMIZED", "replicas": 0,
                  "ebs": {"gb": 1000, "iops": 9000, "throughput": 1000},
                  "masters": {"count": 3, "instance_type": "m7g.large.search"}},
           "ch": {"count": 3, "instance_type": "r8g.4xlarge", "version": ch, "tag": "v%s-stable" % ch,
                  "data": {"gb": 1000, "iops": 9000, "throughput": 1000}, "root_gb": 30},
           "clients": [{"instance_type": "c7g.8xlarge"}] * 2, "client_spec": {"root_gb": 400},
           "data_bucket": "obench-data-x-<account>",
           "datasets": {"S": {"manifest": str(data / "manifest.json"), "s3": "datasets/v3/S/42"}}}
    _w(str(r / "env.redacted.json"), env)
    _w(str(r / "versions.lock.json"), {"datasets": {"S": {"sha256": "9fd4e3"}},
                                       "ch_schema": {"files": {"otel_logs.sql": "7ebc69dad236aa"}}})
    if manifest:
        _w(str(data / "manifest.json"), {
            "generator": "obgen", "version": "0.3.0", "seed": 42,
            "tier": {"name": "S", "days": 7, "users": 200000, "nodes": 24, "replicas": 8, "rows_per_file": 1000000},
            "window": {"end": "2026-01-08T00:00:00Z"}, "rows": {"logs": 10, "spans": 8, "trace_instances": 3},
            "files": [{"signal": "logs", "bytes": 640, "rows": 10}, {"signal": "spans", "bytes": 432, "rows": 8}],
            "formats": {"share": {"plain": 0.5, "access": 0.5}}})
        _w(str(data / "check.json"), {"ok": True, "cluster_region": {"us-west-2": 18}})
    return str(r)


def test_run_section_names_versions_hardware_data_schema(tmp_path):
    r = _run(tmp_path)
    from obench.report import schemas
    h = envinfo.run_section(r, REPO_ROOT) + schemas.run_section(r, REPO_ROOT)      # D-125: schema in its own section
    for want in ("OpenSearch_3_7_R20261023-P2", "3.7.0", "26.10.5.57", "v26.10.5.57-stable", "or2.4xlarge.search",
                 "16 vCPU, 128 GiB (AWS published)", "m7g.large.search", "Neoverse-V2", "9000 IOPS", "1000 MiB/s",
                 "c7g.8xlarge", "usw2-az1", "obgen 0.3.0, seed 42", "7 days", "10", "otel_logs", "MergeTree",
                 "ServiceName", "idx_lower_body", "obench-logs"):
        assert want in h, want
    # the summary is kept in the run folder for later builds
    s = json.load(open(os.path.join(r, envinfo.SUMMARY)))
    assert s["S"]["rows"]["logs"] == 10 and s["S"]["parquet"]["spans"]["bytes"] == 432
    assert s["S"]["manifest_sha256"] == "9fd4e3"
    # no host identifiers in the section
    assert "ami-0123" in h and not re.search(r"\bi-0", h) and "10.81." not in h


def test_missing_manifest_says_so_and_redacted_bucket_is_not_used(tmp_path, monkeypatch):
    monkeypatch.delenv("OBENCH_DATASET_BUCKET", raising=False)
    r = _run(tmp_path, manifest=False)
    h = envinfo.run_section(r, REPO_ROOT)
    assert "Dataset summary missing" in h
    assert not os.path.exists(os.path.join(r, envinfo.SUMMARY))


def test_campaign_section_flags_version_differences(tmp_path):
    a, b = _run(tmp_path, "r1"), _run(tmp_path, "r2", ch="26.10.4.207")
    h, doc = envinfo.campaign_section([a, b], REPO_ROOT)
    assert "different versions" in h and not doc["same_versions"]
    h, doc = envinfo.campaign_section([a, a], REPO_ROOT)
    assert "same ClickHouse build" in h and doc["same_versions"] and "S" in doc["datasets"]


def test_ch_schema_parse_reads_the_repo_ddl():
    sql = open(os.path.join(REPO_ROOT, "schemas", "clickhouse", "otel_logs.sql")).read()
    cols, idx, keys = envinfo._ch_table(sql)
    names = [c for c, _ in cols]
    assert names[0] == "RowId" and "Body" in names and "CREATE" not in names
    assert keys["ENGINE ="] == "MergeTree" and keys["ORDER BY"].startswith("(ServiceName")
    assert any(i.startswith("idx_lower_body") for i in idx)


def test_schema_explains_why_the_layouts_differ_and_maps_every_column():
    from obench.report import envinfo
    h = envinfo.schema_html(REPO_ROOT, {})
    assert "Why the two schemas look different" in h and "ClickHouse on the left" in h
    assert "G-03" in h and "D-15" in h
    # every CH column of both tables maps to one OS-OPT field
    for chn, osn in (("otel_logs.sql", "obench-logs-index.json"), ("otel_spans.sql", "obench-spans-index.json")):
        cols = envinfo._ch_table(open(os.path.join(REPO_ROOT, "schemas", "clickhouse", chn)).read())[0]
        d = json.load(open(os.path.join(REPO_ROOT, "schemas", "opensearch", osn)))
        rows = envinfo._mapping_rows(cols, envinfo._os_props(d))
        assert len(rows) == len(cols)
        assert all(r[2] != "(none)" and r[3] and r[4] for r in rows), [r for r in rows if r[2] == "(none)" or not r[4]]
    assert "low_cardinality" in h and "obench-qlogs-tpl" in h


def _checks(run, system, vals, equal=True):
    tg = {"logs": {"equal": equal, "engine": dict(vals["logs"])}, "spans": {"equal": True, "engine": vals["spans"]}}
    if system == "os":
        tg["qlogs"] = {"equal": True, "engine": vals["logs"]}
    _w(os.path.join(run, "r1-TC-ING-01-" + system, "a1", "load-check.json"), {"tier": "S", "targets": tg})


V = {"logs": {"count": 10, "sum_rid_mod_p": 55, "sum_rid7919_mod_p": 77, "sum_body_chars": 900},
     "spans": {"count": 8, "sum_rid_mod_p": 36, "sum_rid7919_mod_p": 44, "sum_duration_mod_p": 123}}


def test_identity_side_by_side_shows_both_systems_and_the_manifest(tmp_path):
    r = _run(tmp_path)
    _checks(r, "ch", V)
    _checks(r, "os", V)
    rows = envinfo.identity_rows(r, {"S": {"checksums": V}})
    assert len(rows) == 12 and all("match" in x[-1] and "mismatch" not in x[-1] for x in rows)
    logs_rows = [x for x in rows if x[0] == "logs" and x[1] == "rows"][0]
    assert logs_rows[2:5] == ["10", "10", "10"]
    assert any("served from otel_logs" in x[3] for x in rows if x[0] == "qlogs")
    h = envinfo.identity_html(rows)
    assert "All 12 values match" in h
    # a value that differs is marked, and the headline says so
    bad = {"logs": dict(V["logs"], count=9), "spans": V["spans"]}
    _checks(r, "os", bad, equal=False)
    rows = envinfo.identity_rows(r, {"S": {"checksums": V}})
    assert sum("mismatch" in x[-1] for x in rows) == 2       # OS logs and qlogs row counts
    assert "2 of 12 values differ" in envinfo.identity_html(rows)
    from obench.report import schemas
    assert "Same rows on both systems" in schemas.run_section(r, REPO_ROOT)


def test_schema_side_by_side_pairs_every_column_and_flags_a_lone_field():
    h = envinfo.schema_html(REPO_ROOT, {})
    assert 'class="sbs"' in h and "Logs side by side" in h and "Spans side by side" in h
    assert "mismatch" not in h and "Full schema files" in h
    cols = envinfo._ch_table(open(os.path.join(REPO_ROOT, "schemas", "clickhouse", "otel_logs.sql")).read())[0]
    d = json.load(open(os.path.join(REPO_ROOT, "schemas", "opensearch", "obench-logs-index.json")))
    flat = envinfo._os_props(d) + [("extra_field", "keyword")]
    html, m, oc, oo = envinfo._sbs(cols, flat, "otel_logs", "obench-logs")
    assert (m, oc, oo) == (len(cols), 0, 1) and "extra_field" in html and "mismatch" in html


def test_old_summary_without_checksums_is_refreshed_from_the_manifest(tmp_path):
    r = _run(tmp_path)
    man = os.path.join(str(tmp_path), "data-r1", "S", "manifest.json")
    d = json.load(open(man))
    d["checksums"] = V
    _w(man, d)
    _w(os.path.join(r, envinfo.SUMMARY), {"S": {"tier": "S", "rows": {"logs": 10}}})
    info = envinfo.collect(r)
    assert info["datasets"]["S"]["checksums"]["logs"]["count"] == 10
    assert "checksums" in json.load(open(os.path.join(r, envinfo.SUMMARY)))["S"]

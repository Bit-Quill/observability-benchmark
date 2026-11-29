# SPDX-License-Identifier: Apache-2.0
"""D-308: the third signal `w2` across the harness (names, datasets, catalog, ClickHouse table, OS-OPT documents and
body, row check, row-fetch key), with W1 behaviour unchanged where no W2 run is involved."""
import json
import os
import sys

import pyarrow.parquet as pq
import pytest

from obench import answers, catalog, chschema, datacheck, plan as plan_mod, render, rowcheck, rules, w2schema
from obench.context import targets_for
from obench.env import names
from obench.loaders import ch_insert, os_bulk, prebuilt, w2docs

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    from obgen import w2
    d = str(tmp_path_factory.mktemp("w2sig"))
    man, pools, _ = w2.generate(d, "XS", 42, 1, {"rows": 30000, "rows_per_file": 10000})
    return d, man


def test_w1_names_targets_signals_and_catalog_unchanged():
    env = {"round": 1, "round_targets": {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                               "clickhouse_database": "obench_r1"}}}
    assert names(env) == {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                          "ch_database": "obench_r1", "cs_database": "obench_r1_cs"}
    assert set(targets_for(env, 1)) == {"load", "os_logs", "os_spans", "clickhouse_database", "clickstack_database"}
    assert datacheck.signals_of({}) == ("logs", "spans") and set(os_bulk.TARGETS) == {"logs", "spans"}
    assert catalog.load_for().workload == "w1" and catalog.load_for("w2").workload == "w2"
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")
    with pytest.raises(ValueError):
        catalog.load_for("w3")


def test_w2_names_and_targets_from_the_load_or_the_round():
    env = {"workload": "w2", "round": 1, "round_targets": {"1": {"load": "r1", "os_logs": "obench-logs-r1",
                                                                  "os_spans": "obench-spans-r1",
                                                                  "clickhouse_database": "obench_r1"}}}
    n = names(env)
    assert (n["os_w2"], n["w2_database"]) == ("obench-w2-r1", "obench_r1_w2")
    env["round_targets"]["1"].update(os_w2="obench-nr2-w2", w2_database="obench_nr2_w2")    # a scratch preview
    assert (names(env)["os_w2"], names(env)["w2_database"]) == ("obench-nr2-w2", "obench_nr2_w2")
    t = targets_for(env, 1)
    assert (t["os_w2"], t["w2_database"]) == ("obench-nr2-w2", "obench_nr2_w2")
    assert datacheck.signals_of(env) == ("w2",)
    assert chschema.database_for(names(env), "cs", "w2") == "obench_nr2_w2"
    assert chschema.database_for(names(env), "cs", "logs") == "obench_r1_cs"


def test_w2_datasets_are_their_own():
    from obench.context import dataset
    man = os.path.join(ROOT, "samples", "w2", "XS.manifest.json")
    env = {"workload": "w2", "datasets": {"XS": {"manifest": "/nonexistent"}}, "datasets_w2": {"XS": {"manifest": man}}}
    assert dataset(env, "XS")["manifest"]["workload"] == "w2"
    with pytest.raises(KeyError):
        dataset({"workload": "w2", "datasets": {"XS": {"manifest": man}}}, "XS")


def test_clickhouse_table_ddl_and_insert():
    assert chschema.table("cs", "w2") == chschema.table("ch", "w2") == "w2_logs"
    assert chschema.local_ddl("cs", "obench_r1_w2", "w2") == w2schema.local_ddl("obench_r1_w2")
    assert chschema.dist_ddl("cs", "obench_r1_w2", "w2", "obench") == w2schema.dist_ddl("obench_r1_w2", "obench")
    sql = ch_insert.insert_sql("obench_r1_w2", "w2", [], "cs")
    from obgen import w2
    cols = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
    assert sql.startswith("INSERT INTO obench_r1_w2.w2_logs (") and cols == w2.COLUMNS
    assert "toIPv4(pod_ip)" in sql and "toIPv4(client_ip)" in sql and sql.endswith("FORMAT Parquet")
    assert "row_id" not in sql


def test_os_documents_body_and_target_spec(ds):
    d, man = ds
    b = next(pq.ParquetFile(os.path.join(d, man["files"][0]["path"])).iter_batches(batch_size=50))
    docs = list(w2docs.docs(b))
    from obgen import w2
    assert len(docs) == 50 and list(docs[0]) == w2.COLUMNS and "row_id" not in docs[0]
    assert docs[0]["timestamp"].endswith("Z") and len(docs[0]["timestamp"].split(".")[1]) == 10
    assert isinstance(docs[0]["http_status"], int) and isinstance(docs[0]["latency_ms"], float)
    assert os_bulk.index_body({}, "w2") == w2schema.os_body()
    assert os_bulk.spec("w2") == ("os_w2", "w2", "w2/obench-w2-index.json") and os_bulk.spec("logs") == os_bulk.TARGETS["logs"]
    assert set(docs[0]) == set(w2schema.os_file()["mappings"]["properties"])


def test_row_check_expected_values_and_readings(ds):
    d, man = ds
    from obench.context import files_for
    exp = rowcheck.expected({"root": d, "manifest": man}, ("w2",))["w2"]
    t = __import__("pyarrow").concat_tables([pq.read_table(os.path.join(d, f["path"])) for f in man["files"]]).drop(
        ["timestamp"]).to_pydict()
    assert exp["totals"]["rows"] == 30000 == sum(exp["groups"].values())
    assert exp["totals"]["status_5xx"] == sum(1 for s in t["http_status"] if s >= 500)
    assert exp["totals"]["bytes_mod_p"] == sum(b % rowcheck.P for b in t["bytes"])
    assert exp["totals"]["trace_ids"] == len({x for x in t["trace_id"] if x})
    from obgen import w2
    assert all(k.split("|")[0] in w2.CONTAINERS for k in exp["groups"])
    q = rowcheck.ch_sql("db", "cs", "w2")
    assert "FROM db.w2_logs" in q["totals"] and q["totals_names"] == list(rowcheck.W2_TOTALS)
    p = rowcheck.os_ppl("obench-w2-r1", "w2")
    assert p["group_cols"] == ("container", "day", "level") and "source=obench-w2-r1" in p["totals"]
    assert files_for({"root": d, "manifest": man}, "w2")


def test_w2_row_fetch_key_and_predicate_text():
    cols = ["timestamp", "message", "request_id"]
    assert rules.row_key_columns(cols) == ["timestamp", "request_id"]
    assert rules.row_key_columns(["row_id", "timestamp", "request_id"]) == ["row_id"]
    assert rules.row_key_columns(["@timestamp", "body", "request_id", "timestamp"]) == ["@timestamp", "body"]
    t = answers.fetch_text("SELECT * FROM w2_logs WHERE x = 1 ORDER BY timestamp DESC LIMIT 100", cols,
                           [["2026-01-01 00:00:01", "m", "ab12"], ["2026-01-01 00:00:02", "m", "0f"]])
    assert t == ("SELECT * FROM (SELECT * FROM w2_logs WHERE x = 1 ORDER BY timestamp DESC) WHERE request_id IN "
                 "('0f', 'ab12')")
    with pytest.raises(ValueError):
        answers.fetch_text("SELECT 1 LIMIT 1", cols, [["t", "m", "x' OR '1'='1"]])
    # D-350: a background line has no request id and is fetched by its time among the rows without one
    t = answers.fetch_text("SELECT * FROM w2_logs WHERE x = 1 LIMIT 100", cols,
                           [["2026-01-01 00:00:01.250", "m", ""], ["2026-01-01 00:00:02", "m", "0f"]])
    assert t == ("SELECT * FROM (SELECT * FROM w2_logs WHERE x = 1) WHERE request_id IN ('0f') OR (request_id = '' "
                 "AND toUnixTimestamp64Milli(timestamp) IN (1767225601249, 1767225601250, 1767225601251))")
    assert answers.fetch_text("SELECT * FROM w2_logs LIMIT 1", cols, [["2026-01-01 00:00:01", "m", ""]]).endswith(
        "WHERE (request_id = '' AND toUnixTimestamp64Milli(timestamp) IN (1767225600999, 1767225601000, 1767225601001))")


def test_a_plan_runs_only_with_its_workloads_catalog(tmp_path):
    from obench.cli import executor_types, load_plan
    w2p = tmp_path / "w2-t.yaml"
    w2p.write_text("schema: obench-plan/1\nname: w2-t\nworkload: w2\ntier: S\nrounds: 1\nsystems: [os, cs]\n"
                   "tests:\n  - {id: TC-SER-01, title: Serial hot latency, type: serial, queries: all}\n")
    p, cat = load_plan(str(w2p))
    assert p.workload == "w2" and cat.workload == "w2" and p.test("TC-SER-01").queries[0] == "W01"
    with pytest.raises(plan_mod.PlanError):
        plan_mod.load(str(w2p), catalog.load(), executor_types())
    with pytest.raises(plan_mod.PlanError):
        plan_mod.load(os.path.join(ROOT, "plans", "p0-M.yaml"), catalog.load_for("w2"), executor_types())
    assert load_plan(os.path.join(ROOT, "plans", "p0-M.yaml"))[0].workload == "w1"


def test_literal_keys_leave_out_the_w2_database():
    a = render.literal_key({"t0": "x", "trace_id": "y", "w2_database": "obench_r1_w2", "os_w2": "obench-w2-r1"})
    assert a == render.literal_key({"t0": "x", "trace_id": "y"})


def test_w1_schema_records_and_w2_records():
    from obench.report import schemas
    w1 = schemas.file_hashes()
    w2 = schemas.file_hashes(workload="w2")
    assert not [n for n in w1 if "/w2/" in n]
    assert sorted(w2) == ["clickhouse/w2/w2_logs.sql", "opensearch/obench-logs-index.json",
                          "opensearch/w2/obench-w2-index.json"]


def test_prepare_lists_w2_datasets_apart(tmp_path):
    from obench import prepare
    man = json.load(open(os.path.join(ROOT, "samples", "w2", "XS.manifest.json")))
    pools_src = open(os.path.join(ROOT, "samples", "w2", "XS.pools.json")).read()

    def fetch(env, prefix, dest, workers=8):          # as loaders.dataset.fetch_dataset: the manifest's files only
        os.makedirs(dest, exist_ok=True)
        json.dump(man, open(os.path.join(dest, "manifest.json"), "w"))
        return {"manifest": man, "files": 4}

    def pools_fetch(env, prefix, d):                   # as prepare.fetch_pools: pools.json from the dataset's prefix
        p = os.path.join(str(d), "pools.json")
        open(p, "w").write(pools_src)
        return p
    env = {"datasets": {"S": {"manifest": "w1"}}}
    prepare.add_w2(env, str(tmp_path), {"S": "datasets/w2/v1/S/seed-42"}, fetch, pools_fetch)
    assert env["datasets"] == {"S": {"manifest": "w1"}}
    assert env["datasets_w2"]["S"]["root"] == str(tmp_path / "w2" / "S")
    assert env["datasets_w2"]["S"]["pools"] == str(tmp_path / "w2" / "S" / "pools.json")
    with pytest.raises(RuntimeError, match="not a W2 dataset"):
        prepare.add_w2({}, str(tmp_path), {"S": "x"}, lambda *a, **k: {"manifest": {"generator": "obgen"}, "files": 1},
                       pools_fetch)


def test_prepare_refuses_a_w2_dataset_without_its_pools(tmp_path):
    """D-359: the manifest does not list pools.json; without it every W2 query would render placeholder literals."""
    from obench import prepare
    man = json.load(open(os.path.join(ROOT, "samples", "w2", "XS.manifest.json")))

    def fetch(env, prefix, dest, workers=8):
        os.makedirs(dest, exist_ok=True)
        return {"manifest": man, "files": 4}
    with pytest.raises(RuntimeError, match="has no pools.json"):
        prepare.add_w2({}, str(tmp_path), {"S": "p"}, fetch, lambda env, prefix, d: None)

    def other(env, prefix, d):
        p = os.path.join(str(d), "pools.json")
        open(p, "w").write(json.dumps({"workload": "w1"}))
        return p
    with pytest.raises(RuntimeError, match="not w2"):
        prepare.add_w2({}, str(tmp_path), {"S": "p"}, fetch, other)


def test_prepare_fetches_w2_pools_from_the_prefix(tmp_path, monkeypatch):
    """D-359: add_w2's default pools fetch is fetch_pools (the dataset prefix's pools.json, as for W1)."""
    from obench import prepare
    man = json.load(open(os.path.join(ROOT, "samples", "w2", "XS.manifest.json")))
    seen = []

    def fake_pools(env, prefix, d):
        seen.append(prefix)
        p = os.path.join(str(d), "pools.json")
        os.makedirs(str(d), exist_ok=True)
        open(p, "w").write(json.dumps({"workload": "w2"}))
        return p
    monkeypatch.setattr(prepare, "fetch_pools", fake_pools)
    env = {}
    prepare.add_w2(env, str(tmp_path), {"XS": "datasets/w2/v3/XS/42"},
                   lambda e, prefix, dest, workers=8: {"manifest": man, "files": 4})
    assert seen == ["datasets/w2/v3/XS/42"] and env["datasets_w2"]["XS"]["pools"].endswith("w2/XS/pools.json")


def test_preload_and_mapping_checks_know_the_w2_index():
    """The S preview on a real domain: the pre-load check asked the W2 manifest for a W1 layout, G-22 for a W1 body."""
    assert os_bulk.preload_check({"manifest": {"workload": "w2"}}, ["w2"], {})["layout"] == "w2"
    body = w2schema.os_body()

    class H:
        def json(self, m, p, b=None, timeout_s=None):
            if p.endswith("/_mapping"):
                return 200, {"obench-w2-r1": {"mappings": {"dynamic": "strict",
                                                           "properties": body["mappings"]["properties"]}}}
            return 200, {"obench-w2-r1": {"settings": {}, "defaults": {"index.mapping.total_fields.limit": "1000"}}}
    r = os_bulk.mapping_check({}, {"w2": "obench-w2-r1"}, H())
    assert r["status"] == "pass", r["detail"]


def test_the_concurrent_clickhouse_load_writes_into_the_w2_database():
    """The S preview's first attempt inserted into the W1 database name (UNKNOWN_TABLE, nothing written)."""
    import inspect
    from obench.loaders import multi
    src = inspect.getsource(multi._ch_worker)
    assert "insert_sql(database(env, system, t), t," in src


def test_w2_files_are_read_in_small_batches_and_every_row_is_sent(ds, monkeypatch, tmp_path):
    """D-352: a W2 file is read 2,000 rows at a time (W1 files 20,000), and every row still reaches a bulk."""
    d, man = ds
    sizes, sent = [], []
    real = pq.ParquetFile.iter_batches

    def spy(self, *a, **kw):
        sizes.append(kw.get("batch_size"))
        return real(self, *a, **kw)

    class Os:
        def json(self, method, path, body=None, **k):
            sent.append(body.count(b"\n") // 2)
            return 200, {"errors": False}
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", spy)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: Os())
    f = os.path.join(d, man["files"][0]["path"])
    st = os_bulk._bulk_file((f, "w2", "obench-w2-r1", "https://x", "us-west-2",
                             {"progress": str(tmp_path), "layout": "single"}))
    assert sizes == [os_bulk.W2_BATCH_ROWS] == [2000]
    assert st["docs"] == sum(sent) == man["files"][0]["rows"] and not st["item_errors"]

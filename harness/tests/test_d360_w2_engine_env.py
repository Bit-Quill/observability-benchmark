# SPDX-License-Identifier: Apache-2.0
"""D-360: a W2 job on a stack with no W1 dataset: the engine writes the job's workload into the run env, the loader
workers take it (and the targets) from jobs.json, and an OS-OPT load of the W2 table alone passes no W1 layout."""
import pytest

from obench.campaign.engine import workload_env
from obench.loaders import multi


def test_the_engine_writes_a_w2_jobs_workload_into_the_run_env():
    assert workload_env({"tiers": ["S"], "workload": "w2"}) == {"workload": "w2"}
    assert workload_env({"tiers": ["S"]}) == {} and workload_env({"workload": "w1"}) == {} and workload_env(None) == {}


def test_a_worker_takes_the_workload_and_targets_from_its_jobs_file():
    env = {"run_id": "r"}
    out = multi.worker_env(env, {"targets": {"os_w2": "obench-w2-r1"}, "workload": "w2", "jobs": []})
    assert out["workload"] == "w2" and out["targets"] == {"os_w2": "obench-w2-r1"}
    assert "workload" not in multi.worker_env({"run_id": "r"}, {"jobs": []})


def test_a_w2_only_load_passes_no_w1_layout():
    jobs = [["w2", "/d/w2/part-000000.parquet"], ["w2", "/d/w2/part-000001.parquet"]]
    assert multi.os_layout_opt({"datasets": {}}, jobs) is None


def test_a_w1_load_still_needs_the_runs_layout():
    jobs = [["logs", "/d/logs/part-000000.parquet"]]
    with pytest.raises(RuntimeError, match="names no index layout"):
        multi.os_layout_opt({"datasets": {}}, jobs)
    assert multi.os_layout_opt({"os_attr_layout": "typed", "datasets": {}}, jobs) == "typed"
    mixed = jobs + [["w2", "/d/w2/part-000000.parquet"]]
    assert multi.os_layout_opt({"os_attr_layout": "typed"}, mixed) == "typed"


def test_the_w2_database_name_holds_in_a_worker_env():
    """The ClickHouse worker failed with KeyError 'w2_database': names() gives the W2 names only under workload w2."""
    from obench import chschema
    from obench.env import names
    env = multi.worker_env({"load": "r1", "clickhouse_database": "obench_r1"}, {"workload": "w2", "jobs": []})
    assert chschema.database_for(names(env), "ch", "w2") == names(env)["w2_database"] == "obench_r1_w2"


def test_the_driver_floor_cross_check_reads_the_w2_database_in_a_w2_run():
    """D-361: TC-CAL-01's ClickHouse cross-check ran the W2 queries in the ClickStack database (UNKNOWN_DATABASE)."""
    from obench.qualify.cal import cross_database
    env = {"load": "r1", "clickhouse_database": "obench_r1"}
    assert cross_database(env, "cs") == "obench_r1_cs" and cross_database(env, "ch") == "obench_r1"
    env["workload"] = "w2"
    assert cross_database(env, "cs") == cross_database(env, "ch") == "obench_r1_w2"

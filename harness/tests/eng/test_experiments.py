# SPDX-License-Identifier: Apache-2.0
"""Offline checks of the load experiments: statistics, node-stats summaries, analysis, policies, request bodies."""
import json

from obench.experiments import bulkfloor, common, infra, snapshot

ENV = {"run_id": "exp1", "account": "123456789012", "region": "us-west-2", "data_bucket": "b-data",
       "owner": "o", "ttl": "2026-01-01T00:00:00Z",
       "os": {"domain": "obench-exp1", "role_arn": "arn:aws:iam::123456789012:role/obench-exp1-host"},
       "exp": {"s3": "s3://b-data/exp/exp1/", "snap_role_arn": "arn:aws:iam::123456789012:role/obench-exp1-snap"}}


def test_linfit_and_pct():
    f = common.linfit([0, 1, 2, 3], [100, 110, 120, 130])
    assert abs(f["a"] - 100) < 1e-9 and abs(f["b"] - 10) < 1e-9 and abs(f["r2"] - 1) < 1e-9
    assert common.pct([1, 2, 3, 4], 0.5) == 2.5
    assert common.pct([], 0.5) is None


def _stats(t_total, write_active, completed, cpu):
    return {"nodes": {"n1": {"name": "d1", "roles": ["data"], "os": {"cpu": {"percent": cpu}},
                             "thread_pool": {"write": {"active": write_active, "queue": 0, "rejected": 0,
                                                       "threads": 4, "completed": completed},
                                             "idle": {"active": 0, "queue": 0, "rejected": 0, "completed": 0}},
                             "indices": {"indexing": {"index_total": t_total, "index_time_in_millis": t_total // 10},
                                         "merges": {"current": 1}, "refresh": {"total": 3}}},
                      "m1": {"name": "m", "roles": ["cluster_manager"]}}}


def test_node_rows_and_summary(tmp_path):
    p = tmp_path / "s.jsonl"
    with open(p, "w") as f:
        for i, t in enumerate((10.0, 12.0, 14.0)):
            for r in common.node_rows(_stats(1000 * i, i, 10 * i, 20 + i), t):
                r["label"] = "a"
                f.write(json.dumps(r) + "\n")
    rows = [json.loads(x) for x in open(p)]
    assert len(rows) == 3 and rows[0]["node"] == "d1" and "tp.write.active" in rows[0]
    s = common.summarize_nodes(p, "a", 0, 100)
    assert s["nodes"]["d1"]["docs_per_s"] == 500.0
    assert s["pools"]["write"]["active_max"] == 2 and "idle" not in s["pools"]
    assert common.summarize_nodes(p, "b", 0, 100)["samples"] == 0


def test_analysis_floor_and_speedup():
    mb = bulkfloor.MB
    steps = [{"phase": "size", "body_bytes": int(s * mb), "latency_ms": {"p50": 200 + 50 * s, "min": 190},
              "took_ms": {"p50": 150 + 50 * s}, "mb_per_s": s} for s in (0.01, 1, 10)]
    steps += [{"phase": "conc", "conc": c, "docs_per_s": 1000 * min(c, 8), "mb_per_s": c,
               "latency_ms": {"p50": 1, "p99": 2}, "domain": {"nodes": {"d": {"cpu_mean": 10}}, "pools": {}},
               "status_counts": {"200": 5}} for c in (1, 8, 16)]
    a = bulkfloor.analyse(steps)
    assert abs(a["size_fit_p50_ms"]["a"] - 200) < 1 and abs(a["size_fit_p50_ms"]["b"] - 50) < 1
    assert a["conc_table"][1]["speedup"] == 8.0 and a["best_conc"]["conc"] == 8


def test_build_bodies_sizes(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from obench.loaders import osdocs
    (tmp_path / "logs").mkdir()
    pq.write_table(pa.table({"x": list(range(5000))}), tmp_path / "logs" / "p0.parquet")
    (tmp_path / "manifest.json").write_text(json.dumps({"files": [{"path": "logs/p0.parquet", "signal": "logs"}]}))
    seen = set()

    def fake_docs(batch, shape, unmapped=None, layout=None):
        seen.add(layout)
        return ({"x": v, "pad": "y" * 100} for v in batch.column(0).to_pylist())
    monkeypatch.setattr(osdocs, "docs", fake_docs)
    r = bulkfloor.build_bodies(str(tmp_path), tmp_path / "out", [0.01, 0.1], n_bodies=2)
    assert seen == {"legacy"}                       # D-164: a manifest without attribute_types needs the legacy layout
    assert json.loads((tmp_path / "out" / "bodies" / "index.json").read_text())["layout"] == "legacy"
    assert "layout" not in r
    for s, lim in (("0.01", 0.01), ("0.1", 0.1)):
        for b in r[s]:
            assert 0 < b["bytes"] <= lim * bulkfloor.MB
            assert b["docs"] * 2 == open(b["file"], "rb").read().count(b"\n")


def test_policies_scope():
    sp = infra.snap_policy(ENV)
    assert sp["Statement"][1]["Resource"] == "arn:aws:s3:::b-data/exp/exp1/*"
    hp = infra.host_exp_policy(ENV)
    acts = {a for s in hp["Statement"] for a in s["Action"]}
    assert "iam:PassRole" in acts and not any(a.endswith("*") for a in acts)
    assert hp["Statement"][0]["Resource"].endswith("role/obench-exp1-snap")


def test_repo_body():
    b = snapshot.repo_body(ENV)
    assert b["settings"]["bucket"] == "b-data" and b["settings"]["base_path"] == "exp/exp1/os-snapshots"
    assert "readonly" not in b["settings"] and snapshot.repo_body(ENV, readonly=True)["settings"]["readonly"]


def test_verdict_diff():
    a = [{"id": "S1", "ppl": {"verdict": "match"}}, {"id": "S2", "ppl": {"verdict": "approx"}}]
    b = [{"id": "S1", "ppl": {"verdict": "match"}}, {"id": "S2", "ppl": {"verdict": "mismatch"}}]
    assert snapshot._verdict_diff(a, b) == [{"query": "S2", "source": "approx", "restored": "mismatch"}]

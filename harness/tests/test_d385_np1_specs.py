# SPDX-License-Identifier: Apache-2.0
"""D-385: the final run's campaign specs: W1 with the no-pipeline layouts on the five chx1 stacks, W2 with the D-376
index on the three w2n stacks; every job loads fresh, runs with the cache policy and requires the slice count."""
import json
from pathlib import Path

import yaml

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.qualify import hooks
from obench.select import Selection

ROOT = Path(__file__).resolve().parents[2]
W1, W1_REF = ROOT / "campaigns" / "p1-os39-np1.yaml", ROOT / "campaigns" / "p1-os39-chx1.yaml"
W2, W2_REF = ROOT / "campaigns" / "p1-os39-np1-w2.yaml", ROOT / "campaigns" / "p1-os39-w2n.yaml"
POL = {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}
SLICES = {"search.concurrent.max_slice_count": "CPU"}      # D-386: 16 on the 16-vCPU data nodes
W1_JOBS = {"p1-np1-xs": ("XA", "XS", "XS"), "p1-np1-s-a": ("SA", "S", "S-A"), "p1-np1-s-b": ("SB", "S", "S-B"),
           "p1-np1-m-a": ("MA", "M", "M-A"), "p1-np1-m-b": ("MB", "M", "M-B")}
W2_JOBS = {"p1-np1-w2-xs": ("WX", "XS"), "p1-np1-w2-s": ("WS", "S"), "p1-np1-w2-m": ("WM", "M")}


def _safe(txt):
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "--new-stack" not in txt


def test_the_w1_plans_are_the_chx1_plans_under_their_own_names():
    for tier in ("XS", "S", "M"):
        p = cli.load_plan(str(ROOT / "plans" / ("p1-np1-full-%s.yaml" % tier)))[0]
        r = cli.load_plan(str(ROOT / "plans" / ("p1-chx1-full-%s.yaml" % tier)))[0]
        assert p.doc.get("name") == "p1-np1-full-%s" % tier and p.tier == r.tier == tier and p.rounds == r.rounds
        assert [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in p.tests] == \
            [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in r.tests]
        assert p.tests[0].id == "TC-ING-01" or any(t.id == "TC-ING-01" for t in p.tests)        # a fresh load


def test_the_w1_spec():
    s = load_spec(str(W1))
    d, ref = s.doc, yaml.safe_load(W1_REF.read_text())
    assert d["name"] == "p1-os39-np1"
    for k in ("schema", "topology", "region", "frozen", "placements", "dataset", "pins"):
        assert d[k] == ref[k], k
    assert {j.id: (j.stack, j.params["tiers"][0], j.params["report_group"]) for j in s.jobs} == W1_JOBS
    for j in s.jobs:
        tier = j.params["tiers"][0]
        assert j.plan == "plans/p1-np1-full-%s.yaml" % tier and j.kind == "round" and j.round == 1
        assert j.loader_from == (["sweep", "sweep-pb"] if tier == "M" else ["sweep"])
        assert j.params["os_logs_layout"] == {"layout": "ch-exact-np", "name": "obench-logs-r1"}
        assert j.params["os_spans_layout"] == {"layout": "improved-np", "name": "obench-spans-i1"}
        assert j.params["os_index_caches"] == "off" and j.params["ch_query_settings"] == POL
        assert j.params["os_expect_cluster_settings"] == SLICES
        assert hooks.expected_settings(j.params) == SLICES
        assert not {"data_from", "os_cache_convert", "run_signal"} & set(j.params)
        assert not j.teardown and not j.needs and j.post_plan is None
        rid = "%s-%s" % ("p1eu1" + j.stack.lower(), j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
    assert d["estimate_h"] == max(j.estimate_h for j in s.jobs)
    txt = W1.read_text()
    _safe(txt)
    for dec in ("D-270", "D-321", "D-323", "D-345", "D-375", "D-377", "D-378", "D-385"):
        assert dec in txt, dec
    assert "--stack XA=" in txt and "--stack MB=" in txt


def test_the_w2_spec():
    s = load_spec(str(W2))
    d, ref = s.doc, yaml.safe_load(W2_REF.read_text())
    assert d["name"] == "p1-os39-np1-w2"
    for k in ("schema", "topology", "region", "frozen", "placements", "dataset", "pins"):
        assert d[k] == ref[k], k
    assert {j.id: (j.stack, j.params["tiers"][0]) for j in s.jobs} == W2_JOBS
    for j in s.jobs:
        tier = j.params["tiers"][0]
        assert j.plan == "plans/w2-%s.yaml" % tier and j.params["workload"] == "w2"
        assert j.params["os_index_caches"] == "off" and j.params["ch_query_settings"] == POL
        assert j.params["os_expect_cluster_settings"] == SLICES
        assert cli.load_plan(str(ROOT / j.plan))[0].workload == "w2"
        assert not j.teardown and not j.needs
        assert j.run_needs == ([] if tier == "XS" else ["p1-np1-w2-xs"])      # XS checks D-376 first
        assert j.params.get("run_signal") == (None if tier == "XS" else "np1-w2-go")   # released after review
    xs = next(j for j in s.jobs if j.id == "p1-np1-w2-xs")
    assert d["estimate_h"] == xs.estimate_h + max(j.estimate_h for j in s.jobs if j.run_needs)
    txt = W2.read_text()
    _safe(txt)
    for dec in ("D-270", "D-321", "D-323", "D-376", "D-378", "D-385"):
        assert dec in txt, dec
    assert "--stack WX=" in txt and "--stack WM=" in txt


def test_the_xs_job_end_to_end_on_the_fake_backend(tmp_path):
    s = load_spec(str(W1))
    job = next(j for j in s.jobs if j.id == "p1-np1-xs")
    cat = catalog.load()
    p = cli.load_plan(str(ROOT / job.plan), cat)[0]
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-np1", "job": job.id, "data_from": None}
    for k in ("os_logs_layout", "os_spans_layout", "os_expect_cluster_settings", "ch_query_settings"):
        env[k] = dict(job.params[k])
    env["os_index_caches"] = job.params["os_index_caches"]
    r = conductor.run(p, cat, env, Selection(round_index=1), str(tmp_path), run_id="np1", report=False)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    st = json.loads((tmp_path / "np1" / "state.json").read_text())
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    man = json.loads(sorted((tmp_path / "np1").glob("r1-TC-ING-01-os/a*/manifest.json"))[-1].read_text())
    assert man["targets"]["os_logs"] == "obench-logs-r1" and man["targets"]["os_spans"] == "obench-spans-i1"

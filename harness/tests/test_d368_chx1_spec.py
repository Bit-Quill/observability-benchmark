# SPDX-License-Identifier: Apache-2.0
"""D-368: the ch-exact logs layout in one index (D-367) on the five kept stacks in parallel (tier XS on XA, tier S on
SA and SB, tier M on MA and MB), every job loading both systems on an empty stack and reporting under its own group."""
import json
from pathlib import Path

import yaml

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.select import Selection

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-chx1.yaml"
JOBS = {"p1-chx1-xs": ("XA", "XS", "XS"), "p1-chx1-s-a": ("SA", "S", "S-A"), "p1-chx1-s-b": ("SB", "S", "S-B"),
        "p1-chx1-m-a": ("MA", "M", "M-A"), "p1-chx1-m-b": ("MB", "M", "M-B")}
POL = {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}


def test_the_plans_are_the_daily_full_plans_under_their_own_names():
    for tier in ("XS", "S", "M"):
        p = cli.load_plan(str(ROOT / "plans" / ("p1-chx1-full-%s.yaml" % tier)))[0]
        r = cli.load_plan(str(ROOT / "plans" / ("p1-nr1-daily-full-%s.yaml" % tier)))[0]
        assert p.doc.get("name") == "p1-chx1-full-%s" % tier and p.tier == r.tier == tier and p.rounds == r.rounds
        for k in ("defaults", "query_sets", "systems", "parallel_systems", "halt", "tuning"):
            assert p.doc.get(k) == r.doc.get(k), (tier, k)
        assert [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in p.tests] == \
            [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in r.tests]


def test_the_spec():
    s = load_spec(str(SPEC))
    d, ref = s.doc, yaml.safe_load((ROOT / "campaigns" / "p1-os39-imp1.yaml").read_text())
    assert d["name"] == "p1-os39-chx1"
    for k in ("schema", "topology", "region", "frozen", "placements", "dataset"):
        assert d[k] == ref[k], k
    assert d["pins"] == ref["pins"]
    assert {j.id: (j.stack, j.params["tiers"][0], j.params["report_group"]) for j in s.jobs} == JOBS
    for j in s.jobs:
        tier = j.params["tiers"][0]
        assert j.plan == "plans/p1-chx1-full-%s.yaml" % tier and j.kind == "round" and j.round == 1
        assert j.params["tiers"] == [tier] and not j.needs and not j.teardown and j.post_plan is None
        assert j.loader_from == (["sweep", "sweep-pb"] if tier == "M" else ["sweep"])
        assert j.params["os_logs_layout"] == {"layout": "ch-exact", "name": "obench-logs-r1"}
        assert j.params["os_spans_layout"] == {"layout": "improved", "name": "obench-spans-i1"}
        assert j.params["os_index_caches"] == "off" and j.params["ch_query_settings"] == POL
        assert j.params["os_label"] == "OS 3.9 ch-exact single"
        assert not {"data_from", "os_cache_convert", "run_signal"} & set(j.params)
        rid = "%s-%s" % ("p1eu1" + j.stack.lower(), j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
    assert d["estimate_h"] == max(j.estimate_h for j in s.jobs) == 9.0
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    for dec in ("D-315", "D-320", "D-321", "D-323", "D-345", "D-367", "D-368"):
        assert dec in txt, dec
    assert "--new-stack" not in txt and "--stack XA=" in txt and "--stack MB=" in txt


def test_every_job_is_its_own_report_group():
    s = load_spec(str(SPEC))

    class Eng:
        spec = s
    gs = campreport.groups(Eng())
    assert sorted(gs) == sorted(g for _, _, g in JOBS.values())
    for g in gs:
        assert [j.id for j in campreport.report_jobs(Eng(), g)] == [k for k, v in JOBS.items() if v[2] == g]


def _run_job(tmp_path, job):
    cat = catalog.load()
    p = cli.load_plan(str(ROOT / job.plan), cat)[0]
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-chx1", "job": job.id, "data_from": None}
    env["os_logs_layout"] = dict(job.params["os_logs_layout"])
    env["os_spans_layout"] = dict(job.params["os_spans_layout"])
    env["os_index_caches"] = job.params["os_index_caches"]
    env["os_cache_convert"] = False
    env["ch_query_settings"] = dict(job.params["ch_query_settings"])
    r = conductor.run(p, cat, env, Selection(round_index=1), str(tmp_path / job.id), run_id="chx", report=False)
    return r, tmp_path / job.id / "chx"


def test_every_job_end_to_end_in_parallel_on_the_fake_backend(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    s = load_spec(str(SPEC))
    with ThreadPoolExecutor(5) as ex:
        res = list(ex.map(lambda j: (j,) + _run_job(tmp_path, j), s.jobs))
    for job, r, run in res:
        assert r["state"] in ("archived", "reported"), (job.id, r.get("halted"))
        st = json.loads((run / "state.json").read_text())
        assert all(x["status"] == "done" for x in st["steps"]), (job.id, [(x["key"], x["status"]) for x in st["steps"]])
        for sysname in ("os", "cs"):
            ing = json.loads(sorted(run.glob("r1-TC-ING-01-%s/a*/result.json" % sysname))[-1].read_text())
            assert sorted(ing["targets"]) == ["logs", "spans"], (job.id, sysname)
        man = json.loads(sorted(run.glob("r1-TC-ING-01-os/a*/manifest.json"))[-1].read_text())
        assert man["targets"]["os_logs"] == "obench-logs-r1" and man["targets"]["os_spans"] == "obench-spans-i1"
        ser = json.loads(sorted(run.glob("r1-TC-SER-01-os/a*/result.json"))[-1].read_text())
        assert "catalog_form" not in ser, job.id         # D-315's reading is for the daily layout only

# SPDX-License-Identifier: Apache-2.0
"""D-302: the next round's layout comparison on the kept p1-os39 stacks: the plans ((a) single, (b) daily, (c)
control), the campaign spec against p1-os39-stowin, and every job end to end on the fake backend through the
conductor, with the merged report of the daily job."""
import json
import re
from pathlib import Path

import pytest
import yaml

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.select import Selection, build_steps

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-nr1.yaml"
SETUP = ["TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-CAL-01", "COMPAT"]
SER = ["TC-CAL-02", "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-06", "TC-SER-04", "TC-AA-01"]


def plan(kind, tier):
    return cli.load_plan(str(ROOT / "plans" / ("p1-nr1-%s-%s.yaml" % (kind, tier))))[0]


@pytest.mark.parametrize("tier", ["S", "M"])
def test_the_plans(tier):
    a, b, c = plan("single", tier), plan("daily", tier), plan("control", tier)
    ser, win = cli.load_plan(str(ROOT / "plans" / ("p1-ser-%s.yaml" % tier)))[0], plan("single", tier)
    sw = cli.load_plan(str(ROOT / "plans" / ("p1-stowin-%s.yaml" % tier)))[0]
    p0 = cli.load_plan(str(ROOT / "plans" / ("p0-%s.yaml" % tier)))[0]
    for p in (a, b, c):
        assert p.tier == tier and p.rounds == p0.rounds
        for k in ("defaults", "query_sets", "systems", "parallel_systems", "halt", "tuning"):
            assert p.doc.get(k) == p0.doc.get(k), (p.name, k)
    assert sorted(t.id for t in a.tests) == sorted(SETUP + SER + ["TC-STO-01", "TC-WIN-01"])
    by = {t.id: t for t in ser.tests}
    by.update({t.id: t for t in sw.tests if t.id in ("TC-STO-01", "TC-WIN-01")})
    for t in a.tests:                                   # every test as the p1-ser and p1-stowin plans give it
        o = by[t.id]
        assert (t.type, t.phase, t.params, t.systems, t.rounds, t.queries) == (
            o.type, o.phase, o.params, o.systems, o.rounds, o.queries), t.id
    sa = build_steps(a, Selection(round_index=1))
    assert not any(s.test.type == "ingest" or s.prereq for s in sa)
    # (b): (a)'s tests, plus the OS-OPT logs load first, storage after it
    assert sorted(t.id for t in b.tests) == sorted([t.id for t in a.tests] + ["TC-ING-01"])
    ing = next(t for t in b.tests if t.id == "TC-ING-01")
    # D-324: (b) also loads the OS-OPT spans, into the Improved spans index
    assert ing.systems == ["os"] and ing.params["targets"] == {"os": ["logs", "spans"]}
    assert ing.params["scored_targets"] == ["logs", "spans"]
    for t in b.tests:
        if t.id != "TC-ING-01":
            o = next(x for x in a.tests if x.id == t.id)
            assert (t.type, t.phase, t.params, t.systems, t.queries) == (o.type, o.phase, o.params, o.systems,
                                                                          o.queries), t.id
    keys = [s.key for s in build_steps(b, Selection(round_index=1))]
    assert keys.index("r1-TC-ING-01") < keys.index("r1-TC-STO-01") < keys.index("r1-TC-VAL-01")
    assert [s.key for s in build_steps(b, Selection(round_index=1)) if s.key != "r1-TC-ING-01"] == \
        [s.key for s in sa if s.key != "r1-TC-STO-01"][:5] + ["r1-TC-STO-01"] + \
        [s.key for s in sa if s.key != "r1-TC-STO-01"][5:]
    # (c): (a)'s TC-SER-01 and its floor
    assert sorted(t.id for t in c.tests) == ["TC-CAL-01", "TC-SER-01"]
    for t in c.tests:
        o = next(x for x in a.tests if x.id == t.id)
        assert (t.params, t.systems, t.queries) == (o.params, o.systems, o.queries)
    sc = {s.key: s.queries for s in build_steps(c, Selection(round_index=1))}
    assert sc["r1-TC-SER-01"] == {s.key: s.queries for s in sa}["r1-TC-SER-01"]


JOBS = {"p1-nr1-cur-s": ("SA", "plans/p1-nr1-single-S.yaml", []),
        "p1-nr1-aa-s": ("SB", "plans/p1-nr1-aa-S.yaml", []),
        "p1-nr1-imp-s": ("SB", "plans/p1-nr1-daily-S.yaml", ["p1-nr1-aa-s"]),
        "p1-nr1-cur-m": ("MA", "plans/p1-nr1-single-M.yaml", []),
        "p1-nr1-imp-m": ("MB", "plans/p1-nr1-daily-full-M.yaml", [])}
POL = {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}


def test_the_spec():
    """D-325: one campaign, four stacks in parallel; no needs between tiers or layouts (only SB's A/A before its
    Improved load, on the same stack)."""
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39-stowin.yaml").read_text())
    d = s.doc
    for k in ("schema", "topology", "region", "dataset", "frozen"):
        assert d[k] == ref[k], k
    # D-343: stowin's pins plus the service-software build of all four stacks
    assert d["pins"] == dict(ref["pins"], os_service_software="OpenSearch_3_9_R20261119-P2")
    assert d["placements"] == {"euw1-az2": ["SA", "MA", "SB", "MB"]} and d["name"] == "p1-os39-nr1"
    assert {j.id: (j.stack, j.plan, j.needs) for j in s.jobs} == JOBS
    old = {j["stack"]: j for j in ref["jobs"]}
    for j in s.jobs:
        tier = "S" if j.stack in ("SA", "SB") else "M"
        o = old["SA" if tier == "S" else "MA"]
        assert (j.kind, j.round, j.loader_from) == (o["kind"], o["round"], o["loader_from"])
        assert j.params["tiers"] == [tier] and not j.teardown and j.post_plan is None and "run_signal" not in j.params
        assert j.params["os_index_caches"] == "off" and j.params["ch_query_settings"] == POL
        rid = "%s-%s" % ("p1eu1" + j.stack.lower(), j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
        imp = "-imp-" in j.id
        assert bool(j.params.get("os_cache_convert")) == ("-cur-" in j.id)
        assert (j.params.get("os_logs_layout") == {"layout": "daily", "name": "obench-logs-d1",
                                                   "pre_filter_shard_size": 1}) == imp
        assert (j.params.get("os_spans_layout") == {"layout": "improved", "name": "obench-spans-i1"}) == imp
        if "-cur-" in j.id:
            assert j.params["data_from"] == o["params"]["data_from"]
    assert s.job("p1-nr1-imp-s").params["data_from"] == {"campaign": "p1-os39-nr1", "job": "p1-nr1-aa-s"}
    assert "data_from" not in s.job("p1-nr1-aa-s").params and "data_from" not in s.job("p1-nr1-imp-m").params
    est = {j.id: j.estimate_h for j in s.jobs}
    crit = max(est["p1-nr1-aa-s"] + est["p1-nr1-imp-s"], est["p1-nr1-cur-s"], est["p1-nr1-cur-m"], est["p1-nr1-imp-m"])
    assert d["estimate_h"] == crit == est["p1-nr1-imp-m"]
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-302" in txt and "campaign-add.sh" in txt and "--stack SB=" in txt and "--stack MB=" in txt
    for dec in ("D-313", "D-315", "D-316", "D-320", "D-321", "D-322", "D-323", "D-325"):
        assert dec in txt, dec


def test_the_aa_and_full_plans():
    """D-325: SB's A/A plan times SA's TC-SER-01 unchanged after a full current-layout load; MB's plan loads both
    systems."""
    aa, a = cli.load_plan(str(ROOT / "plans" / "p1-nr1-aa-S.yaml"))[0], plan("single", "S")
    by = {t.id: t for t in a.tests}
    for t in aa.tests:
        if t.id in by:
            o = by[t.id]
            assert (t.type, t.params, t.systems, t.queries) == (o.type, o.params, o.systems, o.queries), t.id
    ing = next(t for t in aa.tests if t.id == "TC-ING-01")
    assert ing.params["targets"] == {"os": ["logs", "spans"], "cs": ["logs", "spans"]}
    assert {"TC-CAL-01", "TC-CAL-02", "TC-SER-01"} <= {t.id for t in aa.tests}
    f, b = plan("daily-full", "M"), plan("daily", "M")
    assert sorted(t.id for t in f.tests) == sorted(t.id for t in b.tests)
    ing = next(t for t in f.tests if t.id == "TC-ING-01")
    assert ing.params["targets"] == {"os": ["logs", "spans"], "cs": ["logs", "spans"]}
    keys = [k.key for k in build_steps(f, Selection(round_index=1))]
    assert keys.index("r1-TC-ING-01") < keys.index("r1-TC-STO-01") < keys.index("r1-TC-VAL-01")


def test_every_job_writes_its_layout_into_the_run_env():
    """A job without os_logs_layout writes the single layout, so no job inherits another's daily layout."""
    from obench import oslayout, osspans
    s = load_spec(str(SPEC))
    for j in s.jobs:
        x = {"os_logs_layout": dict(j.params.get("os_logs_layout") or {"layout": "single"}),
             "os_spans_layout": dict(j.params.get("os_spans_layout") or {"layout": "current"})}
        assert oslayout.of(x) == ("daily" if "-imp-" in j.id else "single")
        assert osspans.of(x) == ("improved" if "-imp-" in j.id else "current")
        assert oslayout.prefilter(x) == (1 if "-imp-" in j.id else None)


def _env_of(job):
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-nr1", "job": job.id, "data_from": job.params.get("data_from")}
    env["os_logs_layout"] = dict(job.params.get("os_logs_layout") or {"layout": "single"})        # as the engine
    env["os_spans_layout"] = dict(job.params.get("os_spans_layout") or {"layout": "current"})
    env["os_index_caches"] = job.params.get("os_index_caches") or "default"
    env["os_cache_convert"] = bool(job.params.get("os_cache_convert"))
    env["ch_query_settings"] = dict(job.params.get("ch_query_settings") or {})
    return env


def _run_job(tmp_path, job_id):
    cat = catalog.load()
    s = load_spec(str(SPEC))
    job = s.job(job_id)
    p = cli.load_plan(str(ROOT / job.plan), cat)[0]
    r = conductor.run(p, cat, _env_of(job), Selection(round_index=1), str(tmp_path / job_id), run_id="nr",
                      report=False)
    return job, r, tmp_path / job_id / "nr"


def test_all_four_stacks_end_to_end_in_parallel_on_the_fake_backend(tmp_path):
    """D-325: the four stacks' first jobs at once (threads, each its own run), then SB's Improved job after its A/A."""
    from concurrent.futures import ThreadPoolExecutor
    first = ["p1-nr1-cur-s", "p1-nr1-aa-s", "p1-nr1-cur-m", "p1-nr1-imp-m"]
    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda j: _run_job(tmp_path, j), first))
    res.append(_run_job(tmp_path, "p1-nr1-imp-s"))
    for job, r, run in res:
        assert r["state"] in ("archived", "reported"), (job.id, r.get("halted"))
        st = json.loads((run / "state.json").read_text())
        assert all(x["status"] == "done" for x in st["steps"]), (job.id, [(x["key"], x["status"]) for x in st["steps"]])
        ser = json.loads(sorted(run.glob("r1-TC-SER-01-os/a*/result.json"))[-1].read_text())
        loaded = list(run.glob("r1-TC-ING-01-os/a*/result.json"))
        if "-cur-" in job.id:
            assert not loaded and "catalog_form" not in ser
        else:
            ing = json.loads(sorted(loaded)[-1].read_text())
            assert sorted(ing["targets"]) == ["logs", "spans"], job.id
            man = json.loads(sorted(run.glob("r1-TC-ING-01-os/a*/manifest.json"))[-1].read_text())
            if "-imp-" in job.id:
                assert man["targets"]["os_logs"] == "obench-logs-d1" and man["targets"]["os_spans"] == "obench-spans-i1"
                assert sorted(ser["catalog_form"], key=lambda q: int(q[1:])) == ["Q2", "Q4", "Q6", "Q27", "Q28",
                                                                                 "Q32", "Q35"]
            assert list(run.glob("r1-TC-ING-01-cs/a*/result.json")) or job.id == "p1-nr1-imp-s"


@pytest.mark.parametrize("tier", ["S", "M"])
def test_the_reload_fallback_plan(tier):
    """D-322, D-324: (a)'s tests after a load of the OS-OPT logs and spans, for a refused conversion."""
    a, r = plan("single", tier), plan("single-reload", tier)
    assert sorted(t.id for t in r.tests) == sorted([t.id for t in a.tests] + ["TC-ING-01"])
    ing = next(t for t in r.tests if t.id == "TC-ING-01")
    assert ing.params["targets"] == {"os": ["logs", "spans"]} and ing.systems == ["os"]

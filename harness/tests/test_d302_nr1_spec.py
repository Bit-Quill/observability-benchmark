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
    assert ing.systems == ["os"] and ing.params["targets"] == {"os": ["logs"]}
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


def test_the_spec():
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39-stowin.yaml").read_text())
    d = s.doc
    for k in ("schema", "topology", "region", "pins", "placements", "dataset", "frozen"):
        assert d[k] == ref[k], k
    assert d["name"] == "p1-os39-nr1"
    old = {j["stack"]: j for j in ref["jobs"]}
    for st, tier in (("SA", "S"), ("MA", "M")):
        js = [j for j in s.jobs if j.stack == st]
        assert [j.id for j in js] == ["p1-nr1-%s-%s" % (k, tier.lower()) for k in ("single", "daily", "control")]
        assert [j.plan for j in js] == ["plans/p1-nr1-%s-%s.yaml" % (k, tier) for k in ("single", "daily", "control")]
        assert [j.needs for j in js] == [[], [js[0].id], [js[1].id]]
        for j in js:
            o = old[st]
            assert (j.kind, j.round, j.loader_from) == (o["kind"], o["round"], o["loader_from"])
            assert j.params["tiers"] == o["params"]["tiers"] and j.params["data_from"] == o["params"]["data_from"]
            assert "run_signal" not in j.params and not j.teardown and j.post_plan is None
            rid = "%s-%s" % ("p1eu1sa" if st == "SA" else "p1eu1ma", j.id)
            assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
        assert js[1].params["os_logs_layout"] == {"layout": "daily", "name": "obench-logs-d1",
                                                  "pre_filter_shard_size": 1}
        assert js[1].params["os_label"] == "OS 3.9 daily"
        assert "os_logs_layout" not in js[0].params and "os_logs_layout" not in js[2].params
    assert sum(j.estimate_h for j in s.jobs if j.stack == "MA") <= d["estimate_h"]
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-302" in txt and "campaign-add.sh" in txt
    # D-318: the ch-exact daily layout, the pre-filter after the load, the catalog-form reading and the cache check
    for dec in ("D-313", "D-315", "D-316", "D-317", "D-318"):
        assert dec in txt, dec
    est = {j.id: j.estimate_h for j in s.jobs}
    assert (est["p1-nr1-daily-s"], est["p1-nr1-daily-m"], d["estimate_h"]) == (2.0, 6.0, 11.0)


def test_every_job_writes_its_layout_into_the_run_env():
    """A job without os_logs_layout writes the single layout, so (c) never inherits (b)'s daily layout."""
    from obench import oslayout
    s = load_spec(str(SPEC))
    for j in s.jobs:
        x = {"os_logs_layout": dict(j.params.get("os_logs_layout") or {"layout": "single"})}
        assert oslayout.of(x) == ("daily" if "-daily-" in j.id else "single")
        assert oslayout.prefilter(x) == (1 if "-daily-" in j.id else None)


@pytest.mark.parametrize("tier", ["S", "M"])
@pytest.mark.parametrize("kind", ["single", "daily", "control"])
def test_every_job_runs_end_to_end_on_the_fake_backend(tmp_path, tier, kind):
    cat = catalog.load()
    p = cli.load_plan(str(ROOT / "plans" / ("p1-nr1-%s-%s.yaml" % (kind, tier))), cat)[0]
    s = load_spec(str(SPEC))
    job = next(j for j in s.jobs if j.id == "p1-nr1-%s-%s" % (kind, tier.lower()))
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-nr1", "job": job.id, "data_from": job.params["data_from"]}
    env["os_logs_layout"] = dict(job.params.get("os_logs_layout") or {"layout": "single"})
    r = conductor.run(p, cat, env, Selection(round_index=1), str(tmp_path / "runs"), run_id="nr", report=False)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    run = tmp_path / "runs" / "nr"
    st = json.loads((run / "state.json").read_text())
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    dc = json.loads((run / "data-check.json").read_text())["checks"][-1]
    checked = sorted((c["system"], c["signal"]) for c in dc["rounds"]["1"]["checks"])
    if kind == "daily":                  # the OS-OPT logs are loaded here; everything else is proven before
        assert checked == [("cs", "logs"), ("cs", "spans"), ("os", "spans")]
        man = json.loads(sorted(run.glob("r1-TC-ING-01-os/a*/manifest.json"))[-1].read_text())
        assert man["targets"]["os_logs"] == "obench-logs-d1"
        ing = json.loads(sorted(run.glob("r1-TC-ING-01-os/a*/result.json"))[-1].read_text())
        assert sorted(ing["targets"]) == ["logs"]
    else:
        assert checked == [("cs", "logs"), ("cs", "spans"), ("os", "logs"), ("os", "spans")]
        assert not list(run.glob("r1-TC-ING-01-*"))
    assert dc["ok"]
    ser = json.loads(sorted(run.glob("r1-TC-SER-01-os/a*/result.json"))[-1].read_text())
    if kind == "daily":                  # D-315: the unscored catalog-form reading of the rewritten texts
        assert sorted(ser["catalog_form"], key=lambda q: int(q[1:])) == ["Q2", "Q4", "Q6", "Q27", "Q28", "Q32", "Q35"]
        assert all(v["hot"] and "ts_bucket_5m" not in v["text"] for v in ser["catalog_form"].values())
        assert all(v["single"]["hot"] and v["single"]["index"] == "obench-logs-r1" for v in ser["catalog_form"].values())
    else:
        assert "catalog_form" not in ser

# SPDX-License-Identifier: Apache-2.0
"""D-298: TC-STO-01 and TC-WIN-01 on the data the p1-os39 rounds loaded, without a load (D-294 reuse): the plans, the
campaign spec against p1-os39-ser, and both plans end to end on the fake backend through the conductor (the D-294
data check first, then the setup checks, TC-STO-01 and TC-WIN-01 on the reused data) and the merged report."""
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
PLANS = {t: str(ROOT / "plans" / ("p1-stowin-%s.yaml" % t)) for t in ("S", "M")}
SPEC = ROOT / "campaigns" / "p1-os39-stowin.yaml"
SETUP = ["TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-CAL-01", "COMPAT"]


@pytest.mark.parametrize("tier", ["S", "M"])
def test_the_plan_is_the_setup_checks_storage_and_windows_without_a_load(tier):
    plan, _ = cli.load_plan(PLANS[tier])
    ser, _ = cli.load_plan(str(ROOT / "plans" / ("p1-ser-%s.yaml" % tier)))
    head, _ = cli.load_plan(str(ROOT / "plans" / "headline-T0.yaml"))
    assert plan.tier == ser.tier == tier and plan.rounds == ser.rounds
    p0, _ = cli.load_plan(str(ROOT / "plans" / ("p0-%s.yaml" % tier)))
    for k in ("defaults", "query_sets", "systems", "parallel_systems", "halt", "tuning"):
        assert plan.doc.get(k) == p0.doc.get(k), k
    assert sorted(t.id for t in plan.tests) == sorted(SETUP + ["TC-STO-01", "TC-WIN-01"])
    steps = build_steps(plan, Selection(round_index=1))
    assert not any(s.prereq or s.test.type == "ingest" for s in steps)           # no LOAD step is added
    sk = [s for s in build_steps(ser, Selection(round_index=1)) if s.test.id in SETUP]
    assert [(s.key, s.systems, s.queries) for s in steps if s.test.id in SETUP] == [(s.key, s.systems, s.queries)
                                                                                   for s in sk]
    by = {t.id: t for t in head.tests}
    for t in plan.tests:
        o = by[t.id] if t.id in ("TC-STO-01", "TC-WIN-01") else {x.id: x for x in ser.tests}[t.id]
        assert (t.type, t.phase, t.params, t.systems, t.rounds, t.queries) == (
            o.type, o.phase, o.params, o.systems, o.rounds, o.queries), t.id
    win = next(s for s in steps if s.test.id == "TC-WIN-01")
    assert win.queries == ["Q7", "Q18", "Q34", "Q30", "Q26", "Q19", "Q2", "Q11"] and win.systems == ["os", "cs"]
    assert win.test.params == {"windows": ["15m", "1h", "6h", "24h", "7d"], "warmup": 3, "iters": 10, "timeout_s": 60}
    sto = next(s for s in steps if s.test.id == "TC-STO-01")
    assert sto.test.params["targets"] == {"os": ["logs", "spans"], "cs": ["logs", "spans"]}
    keys = [s.key for s in steps]
    assert keys.index("r1-TC-STO-01") < keys.index("r1-TC-WIN-01")


def test_the_campaign_runs_both_tiers_on_the_p1_os39_stacks_and_data():
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39-ser.yaml").read_text())
    d = s.doc
    for k in ("schema", "topology", "region", "pins", "placements", "dataset", "frozen"):
        assert d[k] == ref[k], k
    assert d["name"] == "p1-os39-stowin"
    old = {j["stack"]: j for j in ref["jobs"]}
    js = {j.stack: j for j in s.jobs}
    assert set(js) == set(old) == {"SA", "MA"}
    assert (js["SA"].id, js["MA"].id) == ("p1-os39-stowin-s", "p1-os39-stowin-m")
    assert (js["SA"].plan, js["MA"].plan) == ("plans/p1-stowin-S.yaml", "plans/p1-stowin-M.yaml")
    for st, j in js.items():
        o = old[st]
        assert (j.kind, j.round, j.loader_from, j.params) == (o["kind"], o["round"], o["loader_from"], o["params"]), st
        assert "run_signal" not in j.params and not j.teardown and not j.needs and j.post_plan is None, st
        rid = "%s-%s" % ("p1eu1sa" if st == "SA" else "p1eu1ma", j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
    assert (js["SA"].estimate_h, js["MA"].estimate_h) == (1.0, 1.5)
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-298" in txt and "campaign-add.sh" in txt


@pytest.mark.parametrize("tier", ["S", "M"])
def test_both_plans_run_on_reused_data_after_the_data_check(tmp_path, tier):
    cat = catalog.load()
    plan, _ = cli.load_plan(PLANS[tier], cat)
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-stowin", "job": "p1-os39-stowin-%s" % tier.lower(),
                       "data_from": {"campaign": "p1-os39-repeat-1", "job": "p1-os39-repeat-1-m"}}
    r = conductor.run(plan, cat, env, Selection(round_index=1), str(tmp_path / "runs"), run_id="sw", report=True)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    run = tmp_path / "runs" / "sw"
    names = sorted(p.name for p in run.iterdir())
    assert not [n for n in names if re.match(r"r1-(TC-ING-01|LOAD)-", n)]
    dc = json.loads((run / "data-check.json").read_text())
    [c] = dc["checks"]
    assert c["ok"] and c["tier"] == tier
    st = json.loads((run / "state.json").read_text())
    done = {s["key"]: s for s in st["steps"]}
    for k in ["r1-%s" % t for t in SETUP] + ["r1-TC-STO-01", "r1-TC-WIN-01"]:
        assert done[k]["status"] == "done", (k, done[k]["status"])
    assert c["at"] <= done["r1-TC-ENV-01"]["started"]                       # the data check comes first
    for s in ("os", "cs"):
        res = json.loads(sorted(run.glob("r1-TC-STO-01-%s/a*/result.json" % s))[-1].read_text())
        assert res["status"] == "ok" and not res["check_failures"]
        assert {t: v["rows"] for t, v in res["targets"].items()} == {
            t: res["dataset"][t]["manifest_count"] for t in ("logs", "spans")}
        w = json.loads(sorted(run.glob("r1-TC-WIN-01-%s/a*/result.json" % s))[-1].read_text())
        assert sorted(w["queries"]) == sorted(["Q7", "Q18", "Q34", "Q30", "Q26", "Q19", "Q2", "Q11"])
    # the merged report from the run without its qualification units (the fake qualification evidence has no
    # merged-report shape, as in test_d294)
    import shutil
    rep = tmp_path / "rep" / "sw"
    shutil.copytree(run, rep)
    for p in list(rep.iterdir()):
        if re.match(r"r1-(TC-ENV-0\d|COMPAT|TC-CAL-01)-", p.name):
            shutil.rmtree(p)
    from obench.report.campaign import build_campaign
    out = tmp_path / "out"
    build_campaign([str(rep)], str(out), name="p1-os39-stowin-%s" % tier)
    doc = json.loads((out / "campaign-report.json").read_text())
    assert doc["reused_data"]["storage"] and doc["reused_data"]["no_serial"]
    assert doc["tests"]["per_test"]["TC-STO-01"]["summary"]["1"]["bytes"]["os_disk"]["total"]
    assert doc["tests"]["per_test"]["TC-WIN-01"]["cells"]["rounds"]["1"]
    for page in ("index.html", "concise.html"):
        h = re.sub(r"<[^>]+>", "", (out / page).read_text())
        assert "Tests on loaded data (D-294)" in h and "Storage is measured on this data (TC-STO-01" in h, page
        assert "OS-OPT / CH (on disk)" in h, page

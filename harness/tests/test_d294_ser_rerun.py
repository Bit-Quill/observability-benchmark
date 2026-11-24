# SPDX-License-Identifier: Apache-2.0
"""D-294: the latency tests of the p1-os39 rounds again on their loaded data: the plans (p0 without its load step),
the data check of a run that reads data it did not load, the campaign spec and the merged report's statement."""
import json
import os
from pathlib import Path

import pytest
import yaml

from obench import catalog, cli, conductor, datacheck, rowcheck
from obench.backends import fake
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.select import Selection, build_steps

ROOT = Path(__file__).resolve().parents[2]
PLANS = {t: str(ROOT / "plans" / ("p1-ser-%s.yaml" % t)) for t in ("S", "M")}
SPEC = ROOT / "campaigns" / "p1-os39-ser.yaml"


# ------------------------------------------------------------------ plans
@pytest.mark.parametrize("tier", ["S", "M"])
def test_the_plan_is_the_p0_round_without_its_load(tier):
    plan, _ = cli.load_plan(PLANS[tier])
    ref, _ = cli.load_plan(str(ROOT / "plans" / ("p0-%s.yaml" % tier)))
    assert plan.tier == ref.tier == tier
    steps = build_steps(plan, Selection(round_index=1))
    old = [s for s in build_steps(ref, Selection(round_index=1)) if s.test.id != "TC-ING-01"]
    assert not any(s.prereq or s.test.phase == "load" for s in steps)            # no LOAD step is added
    assert [(s.key, s.systems, s.queries) for s in steps] == [(s.key, s.systems, s.queries) for s in old]
    assert {s.test.id for s in steps} >= {"TC-SER-01", "TC-SER-02", "TC-SER-04", "TC-SER-06", "TC-VAL-01",
                                          "TC-VAL-02", "TC-CAL-01", "TC-CAL-02", "TC-AA-01"}
    by = {t.id: t for t in ref.tests}
    for t in plan.tests:
        o = by[t.id]
        assert (t.type, t.phase, t.params, t.systems, t.rounds, t.queries) == (
            o.type, o.phase, o.params, o.systems, o.rounds, o.queries), t.id
    assert {t.id for t in ref.tests} - {t.id for t in plan.tests} == {"TC-ING-01", "TC-CAP-01"}
    assert plan.doc.get("defaults") == ref.doc.get("defaults") and plan.rounds == ref.rounds


# ------------------------------------------------------------------ the data check
def _envs(knobs=None):
    env = fake.fake_env()
    env["fake"] = dict(knobs or {})
    from obench.context import dataset

    def env_of(s):
        return dict(env, system=s, round=1, _round=1, targets={"os_logs": "obench-logs-r1",
                                                                 "os_spans": "obench-spans-r1",
                                                                 "clickhouse_database": "obench_r1"})
    return env, env_of, dataset(env, "S")


def test_the_data_check_passes_on_data_equal_to_the_dataset():
    env, env_of, ds = _envs()
    rec = datacheck.check(env_of, ["os", "cs"], ds)
    assert rec["ok"] and datacheck.problem(rec) is None
    assert [(c["system"], c["signal"]) for c in rec["checks"]] == [("os", "logs"), ("os", "spans"), ("cs", "logs"),
                                                                    ("cs", "spans")]
    cs = [c for c in rec["checks"] if c["system"] == "cs"]
    assert all(c["schema"]["same"] and c["schema"]["database"] == "obench_r1_cs" for c in cs)
    assert all(c["schema"] is None for c in rec["checks"] if c["system"] == "os")


def test_one_row_off_fails_and_names_the_count():
    env, env_of, ds = _envs({"identity_fail": ["logs@cs"]})
    rec = datacheck.check(env_of, ["os", "cs"], ds)
    why = datacheck.problem(rec)
    assert not rec["ok"] and "cs logs: rows differ: rows" in why and "load the tier again" in why
    assert [c["ok"] for c in rec["checks"]] == [True, True, False, True]


def test_one_group_count_off_fails_and_names_the_group(monkeypatch):
    exp = {"groups": {"svc-a|2026-01-01|9": 10, "svc-b|2026-01-01|9": 5}, "totals": {"rows": 15}}
    monkeypatch.setattr(rowcheck, "expected", lambda ds, sigs: {s: json.loads(json.dumps(exp)) for s in sigs})
    env, env_of, ds = _envs({"group_off": ["spans@os"]})
    rec = datacheck.check(env_of, ["os"], ds)
    why = datacheck.problem(rec)
    assert not rec["ok"] and "os spans: rows differ: 1 groups differ (first svc-a|2026-01-01|9: 11, the dataset 10)" \
        in why


def test_a_missing_table_fails():
    env, env_of, ds = _envs({"data_missing": ["spans@cs"]})
    rec = datacheck.check(env_of, ["os", "cs"], ds)
    why = datacheck.problem(rec)
    assert not rec["ok"] and "cs spans: not readable" in why and "does not exist" in why


def test_a_table_created_from_another_statement_fails():
    env, env_of, ds = _envs({"ddl_differs": ["logs@cs"]})
    rec = datacheck.check(env_of, ["os", "cs"], ds)
    why = datacheck.problem(rec)
    bad = [c for c in rec["checks"] if not c["ok"]]
    assert [(c["system"], c["signal"]) for c in bad] == [("cs", "logs")] and bad[0]["rows"]["equal"]
    assert "the table on fake-cs-1 differs from the current schema file" in why and "ORDER BY (Timestamp)" in why


def test_the_normalized_comparison_ignores_only_form():
    from obench.clickstack import ddl as csddl
    from obench.loaders.ch_insert import local_ddl
    sql = local_ddl("obench_r1_cs", "logs", {}, "cs")
    live = sql.replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE").replace("\n", " ")
    assert csddl.diff(sql, live) == []
    assert csddl.diff(sql, live.replace("ORDER BY", "ORDER BY (Timestamp), ", 1)) != []


# ------------------------------------------------------------------ the conductor
def test_a_run_without_a_load_checks_its_data_before_the_first_unit(tmp_path):
    cat = catalog.load()
    plan, _ = cli.load_plan(PLANS["S"], cat)
    r = conductor.run(plan, cat, fake.fake_env(), Selection(round_index=1), str(tmp_path), run_id="ok", report=False)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    rec = json.loads((tmp_path / "ok" / "data-check.json").read_text())
    [c] = rec["checks"]
    assert c["ok"] and c["tier"] == "S" and set(c["rounds"]) == {"1"}
    assert {(x["system"], x["signal"]) for x in c["rounds"]["1"]["checks"]} == {
        ("os", "logs"), ("os", "spans"), ("cs", "logs"), ("cs", "spans")}


def test_a_run_whose_data_differs_halts_before_any_unit(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(conductor.Conductor, "run_unit", lambda self, *a: ran.append(a))
    cat = catalog.load()
    plan, _ = cli.load_plan(PLANS["M"], cat)
    env = fake.fake_env()
    env["fake"] = {"ddl_differs": ["spans@cs"]}
    r = conductor.run(plan, cat, env, Selection(round_index=1), str(tmp_path), run_id="bad", report=False)
    assert r["state"] == "preflight_failed" and not ran
    assert "cs spans: the table on fake-cs-1 differs" in r["halted"]["reason"]
    assert json.loads((tmp_path / "bad" / "data-check.json").read_text())["checks"][-1]["ok"] is False


def test_a_run_that_loads_is_not_checked_again(tmp_path):
    cat = catalog.load()
    plan, _ = cli.load_plan(str(ROOT / "plans" / "p0-S.yaml"), cat)
    from obench.rundir import RunDir
    rd = RunDir(str(tmp_path), "x")
    os.makedirs(rd.path, exist_ok=True)
    for sel, want in ((Selection(round_index=1), {}), (Selection.from_args(only="TC-SER-01"), {}),
                      (Selection.from_args(only="TC-SER-01", round_no=1, reuse_load=True), {1: ["os", "cs"]})):
        c = conductor.Conductor(plan, cat, fake.fake_env(), rd, sel)
        steps = build_steps(plan, sel)
        assert c.unloaded_rounds(c.init_state(steps), {s.key: s for s in steps}) == want


# ------------------------------------------------------------------ the campaign spec
def test_the_campaign_runs_both_tiers_on_the_p1_os39_stacks_and_data():
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39.yaml").read_text())
    d = s.doc
    for k in ("schema", "topology", "region", "pins", "placements", "dataset", "frozen"):
        assert d[k] == ref[k], k
    old = {j["stack"]: j for j in ref["jobs"]}
    js = {j.stack: j for j in s.jobs}
    assert set(js) == set(old) == {"SA", "MA"}
    assert d["name"] == "p1-os39-ser"
    assert (js["SA"].id, js["MA"].id) == ("p1-os39-ser-s", "p1-os39-ser-m")
    assert (js["SA"].plan, js["MA"].plan) == ("plans/p1-ser-S.yaml", "plans/p1-ser-M.yaml")
    assert js["SA"].params["data_from"] == {"campaign": "p1-os39-repeat-2", "job": "p1-os39-repeat-2-s"}
    assert js["MA"].params["data_from"] == {"campaign": "p1-os39-repeat-1", "job": "p1-os39-repeat-1-m"}
    for camp, job in (("p1-os39-repeat-2", "p1-os39-repeat-2-s"), ("p1-os39-repeat-1", "p1-os39-repeat-1-m")):
        assert job in [j.id for j in load_spec(str(ROOT / "campaigns" / (camp + ".yaml"))).jobs]
    for st, j in js.items():
        o = old[st]
        assert (j.kind, j.round, j.loader_from, j.params["tiers"]) == (o["kind"], o["round"], o["loader_from"],
                                                                        o["params"]["tiers"]), st
        assert "run_signal" not in j.params and not j.teardown and not j.needs and j.post_plan is None, st
        rid = "%s-%s" % ("p1eu1sa" if st == "SA" else "p1eu1ma", j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-294" in txt and "campaign-add.sh" in txt


# ------------------------------------------------------------------ the merged report
def test_the_merged_report_says_the_data_was_not_loaded_again(tmp_path):
    cat = catalog.load()
    plan, _ = cli.load_plan(PLANS["S"], cat)
    env = fake.fake_env()
    env["campaign"] = {"name": "p1-os39-ser", "job": "p1-os39-ser-s",
                       "data_from": {"campaign": "p1-os39-repeat-2", "job": "p1-os39-repeat-2-s"}}
    # every query test of the plan, without the qualification units (the fake qualification evidence has no
    # merged-report shape)
    sel = Selection.from_args(only="TC-CAL-01,TC-CAL-02,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,TC-SER-06,TC-SER-04,"
                                   "TC-AA-01")
    r = conductor.run(plan, cat, env, sel, str(tmp_path / "runs"), run_id="rr", report=True)
    assert r["state"] in ("archived", "reported")
    from obench.report.campaign import build_campaign
    out = tmp_path / "out"
    build_campaign([str(tmp_path / "runs" / "rr")], str(out), name="p1-os39-ser-S")
    doc = json.loads((out / "campaign-report.json").read_text())
    sc = doc["reused_data"]
    assert sc["data_from"] == [{"campaign": "p1-os39-repeat-2", "job": "p1-os39-repeat-2-s"}]
    assert sc["all_rounds"] and sc["data_check"] == {"rr": True}
    assert doc["runs"][0]["overall"]                       # the headline builds without TC-ING-01
    assert len(doc["merged"]["queries"]) > 30
    import re
    for page in ("index.html", "concise.html"):
        h = re.sub(r"<[^>]+>", "", (out / page).read_text())          # the full view links D-294
        assert 'id="rerun-scope"' in (out / page).read_text() and "Latency rerun on loaded data (D-294)" in h, page
        assert "job p1-os39-repeat-2-s of campaign p1-os39-repeat-2 loaded on the same stack" in h, page
        assert "Ingest and storage are not part of this campaign: they are reported by p1-os39-repeat-2" in h, page


def test_a_report_of_rounds_that_loaded_has_no_statement(tmp_path):
    from obench.report import reused
    (tmp_path / "r1-TC-ING-01-os").mkdir()
    assert reused.of_run(str(tmp_path)) is None
    assert reused.scope([{"run_id": "a"}]) is None and reused.html(None) == ""

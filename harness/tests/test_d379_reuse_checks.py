# SPDX-License-Identifier: Apache-2.0
"""D-379: a reused OS-OPT index is checked for an ingest pipeline its layout does not run, for its mapping, and on a
W2 run for the W2 index itself."""
import copy
import json
import os
from pathlib import Path

from obench import catalog, cli, conductor, oslayout, osspans, w2schema
from obench.backends import fake
from obench.loaders import os_bulk
from obench.ossettings import _flat
from obench.select import Selection, build_steps

REPO = Path(__file__).resolve().parents[2]
SMOKE = str(REPO / "plans" / "smoke-S.yaml")
BASE = {"os_attr_layout": "typed", "round": 1,
        "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                                "clickhouse_database": "obench_x"}}}
LOGS_NP = dict(BASE, os_logs_layout={"layout": "ch-exact-np", "name": "obench-logs-r1"})
SPANS_NP = dict(BASE, os_spans_layout={"layout": "improved-np", "name": "obench-spans-i1"})
W2 = dict(BASE, workload="w2")


class Http:
    """GET _settings and _mapping of fixed bodies {index: body}."""
    def __init__(self, bodies):
        self.bodies = bodies

    def json(self, m, p, b=None, **k):
        ix = p.strip("/").split("/")[0]
        if ix not in self.bodies:
            return 404, {}
        body = self.bodies[ix]
        if "_settings" in p:
            st = {("index." + k if not k.startswith("index.") else k): v for k, v in _flat(body["settings"]).items()}
            return 200, {ix: {"settings": st}}
        if "_mapping" in p:
            return 200, {ix: {"mappings": body["mappings"]}}
        raise AssertionError("unexpected request %s %s" % (m, p))


def test_a_ch_exact_index_reused_as_ch_exact_np_fails_on_its_pipeline():
    old = oslayout.chexact_body("obench-logs-r1", "ch-exact")        # created with the pipeline
    rec = os_bulk.settings_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": old}))
    assert not rec["ok"]
    d = rec["indices"]["obench-logs-r1"]["diff"]
    assert {"setting": "index.default_pipeline", "want": None, "live": "obench-logs-r1-attrs"} in d
    assert "index.default_pipeline is \"obench-logs-r1-attrs\", the schema file gives no value" in \
        os_bulk.settings_problem(rec)
    new = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    assert os_bulk.settings_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": new}))["ok"]


def test_an_improved_index_reused_as_improved_np_fails_on_its_pipeline():
    old = osspans.body("obench-spans-i1", "improved")
    rec = os_bulk.settings_check(SPANS_NP, {"spans": "obench-spans-i1"}, Http({"obench-spans-i1": old}))
    assert not rec["ok"] and rec["indices"]["obench-spans-i1"]["diff"][-1]["setting"] == "index.default_pipeline"
    new = osspans.body("obench-spans-i1", "improved-np")
    assert os_bulk.settings_check(SPANS_NP, {"spans": "obench-spans-i1"}, Http({"obench-spans-i1": new}))["ok"]


def test_a_ch_exact_mapping_fails_the_np_mapping_check():
    # same settings, the ch-exact mapping (service.name unindexed, session.id indexed)
    live = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    live["mappings"] = oslayout.chexact_body("obench-logs-r1", "ch-exact")["mappings"]
    g = os_bulk.mapping_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": live}))
    assert g["status"] == "fail" and "session.id" in g["detail"]


def test_run_targets():
    assert os_bulk.run_targets(BASE) == {"logs": "os_logs", "spans": "os_spans"}
    assert os_bulk.run_targets(W2) == {"w2": "os_w2"}


def test_a_pre_d376_w2_index_fails_both_checks():
    old_file = json.loads((REPO / "harness" / "tests" / "fixtures" / "w2-index-pre-d376.json").read_text())
    old = w2schema.os_body()
    old["settings"] = {k: v for k, v in old["settings"].items()
                       if not k.startswith("index.parquet.") and k != "index.composite.sorted_set_doc_values.enabled"}
    old["mappings"] = old_file["mappings"]
    ix = "obench-w2-r1"
    rec = os_bulk.settings_check(W2, {"w2": ix}, Http({ix: old}))
    keys = {x["setting"] for x in rec["indices"][ix]["diff"]}
    assert not rec["ok"] and {"index.parquet.compression_type", "index.composite.sorted_set_doc_values.enabled"} <= keys
    g = os_bulk.mapping_check(W2, {"w2": ix}, Http({ix: old}))
    assert g["status"] == "fail" and "message" in g["detail"]
    assert os_bulk.settings_check(W2, {"w2": ix}, Http({ix: w2schema.os_body()}))["ok"]


def _conductor(tmp_path, env_extra):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    from obench.rundir import RunDir
    rd = RunDir(str(tmp_path), "reuse")
    os.makedirs(rd.path, exist_ok=True)
    sel = Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True)
    c = conductor.Conductor(plan, cat, dict(fake.fake_env(), **env_extra), rd, sel)
    steps = build_steps(plan, sel)
    st = c.init_state(steps)
    return c, st, {s.key: s for s in steps}


def test_reuse_halts_on_a_mapping_that_differs(tmp_path, monkeypatch):
    c, st, by = _conductor(tmp_path, {})
    c.env["kind"] = "aws"
    monkeypatch.setattr(os_bulk, "settings_check", lambda env, indices, http=None: {
        "ok": True, "indices": {ix: {"target": t, "status": "same", "diff": []} for t, ix in indices.items()}})
    monkeypatch.setattr(os_bulk, "mapping_check", lambda env, indices, http=None: {
        "gate": "G-22", "status": "fail", "detail": "obench-logs-r1: attributes.session.id: index differs"})
    why = c.reuse_problem(st, by)
    assert why.startswith("a reused OS-OPT index's mapping does not follow its schema file (D-379, G-22)")
    rec = json.loads(Path(c.run.p("reuse-check.json")).read_text())
    assert rec["checks"][-1]["ok"] is False and rec["checks"][-1]["rounds"]["1"]["mapping"]["status"] == "fail"


def test_a_w2_run_checks_the_w2_index(tmp_path, monkeypatch):
    c, st, by = _conductor(tmp_path, {"workload": "w2"})
    c.env["kind"] = "aws"
    seen = []

    def settings(env, indices, http=None):
        seen.append(dict(indices))
        return {"ok": True, "indices": {ix: {"target": t, "status": "same", "diff": []} for t, ix in indices.items()}}
    monkeypatch.setattr(os_bulk, "settings_check", settings)
    monkeypatch.setattr(os_bulk, "mapping_check", lambda env, indices, http=None: {"status": "pass", "detail": ""})
    assert c.reuse_problem(st, by, rounds=[1]) is None
    assert seen and set(seen[0]) == {"w2"}


def test_d395_an_inherited_final_pipeline_fails_both_no_pipeline_layouts():
    for env, target, ix, body in (
            (LOGS_NP, "logs", "obench-logs-r1", oslayout.chexact_body("obench-logs-r1", "ch-exact-np")),
            (SPANS_NP, "spans", "obench-spans-i1", osspans.body("obench-spans-i1", "improved-np"))):
        live = copy.deepcopy(body)
        live["settings"]["index.final_pipeline"] = "old-attrs"            # from an index template
        rec = os_bulk.settings_check(env, {target: ix}, Http({ix: live}))
        assert not rec["ok"]
        assert {"setting": "index.final_pipeline", "want": None, "live": "old-attrs"} in rec["indices"][ix]["diff"]
        live["settings"]["index.final_pipeline"] = "_none"
        assert os_bulk.settings_check(env, {target: ix}, Http({ix: live}))["ok"]

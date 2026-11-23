# SPDX-License-Identifier: Apache-2.0
"""D-249: an OS-OPT index created from another schema body is never reused by a run that does not load it again
(`--reuse-load`, a resume past the load, a unit rerun)."""
import json
import os
from pathlib import Path

import pytest

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.loaders import os_bulk
from obench.select import Selection, build_steps

REPO = Path(__file__).resolve().parents[2]
SMOKE = str(REPO / "plans" / "smoke-S.yaml")

# the live settings an index created from another body reports (`GET /<index>/_settings`, nested form, as
# os-indices.json records them): the logs body with another sort
OTHER_LOGS = {"index": {"codec": "best_compression", "composite": {"primary_data_format": "parquet",
                                                                   "secondary_data_formats": ["lucene"]},
                        "number_of_replicas": "0", "number_of_shards": "6",
                        "pluggable": {"dataformat": "composite", "dataformat.enabled": "true"},
                        "sort": {"field": ["service_name", "@timestamp"], "order": ["asc", "desc"]},   # D-248
                        "remote_store": {"enabled": "true"}, "replication": {"type": "SEGMENT"},
                        "creation_date": "1795300000000", "uuid": "u", "provided_name": "obench-logs-r1"}}


def _live_of(body_settings):
    """The flat live settings an index created from this body reports (values as strings, server-added keys)."""
    live = {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v))
            for k, v in body_settings.items()}
    live.update({"index.creation_date": "1795300000000", "index.uuid": "u", "index.replication.type": "SEGMENT"})
    return live


def _body(target):
    return os_bulk.index_body({}, target, layout_="typed")["settings"]


def test_an_index_of_the_current_body_has_no_difference():
    for t in ("logs", "spans"):
        assert os_bulk.settings_diff(_body(t), _live_of(_body(t))) == []


def test_an_index_of_another_logs_body_differs_on_its_sort():
    d = {x["setting"]: x for x in os_bulk.settings_diff(_body("logs"), OTHER_LOGS)}
    assert d["index.sort.field"]["live"] == ["service_name", "@timestamp"]
    assert d["index.sort.field"]["want"] == ["@timestamp", "service_name"]          # D-273
    assert "index.number_of_shards" not in d and "index.codec" not in d


def test_a_sort_or_cache_setting_the_body_leaves_out_must_not_be_set():
    body = dict(_body("logs"))
    for k in ("index.sort.field", "index.sort.order", "index.queries.cache.enabled", "index.requests.cache.enable"):
        body.pop(k, None)
    live = _live_of(body)
    assert os_bulk.settings_diff(body, live) == []
    live.update({"index.sort.field": ["@timestamp"], "index.queries.cache.enabled": "false"})
    d = {x["setting"]: x for x in os_bulk.settings_diff(body, live)}
    assert set(d) == {"index.sort.field", "index.queries.cache.enabled"}
    assert d["index.sort.field"]["want"] is None and d["index.queries.cache.enabled"]["live"] == "false"


def test_a_setting_changed_after_creation_is_not_compared():
    live = _live_of(_body("logs"))
    live["index.number_of_replicas"] = "1"
    live["index.refresh_interval"] = "30s"
    assert os_bulk.settings_diff(_body("logs"), live) == []
    live["index.number_of_shards"] = "3"
    assert [x["setting"] for x in os_bulk.settings_diff(_body("logs"), live)] == ["index.number_of_shards"]


class _Http:
    def __init__(self, by_index):
        self.by, self.calls = by_index, []

    def json(self, method, path, body=None, timeout_s=None):
        self.calls.append((method, path))
        idx = path.split("/")[1]
        if idx not in self.by:
            return 404, {"error": "index_not_found_exception"}
        return 200, {idx: {"settings": self.by[idx]}}


def test_settings_check_names_the_index_and_the_setting():
    h = _Http({"obench-logs-r1": OTHER_LOGS, "obench-spans-r1": _live_of(_body("spans"))})
    env = {"os_attr_layout": "typed", "kind": "aws"}
    rec = os_bulk.settings_check(env, {"logs": "obench-logs-r1", "spans": "obench-spans-r1"}, http=h)
    assert not rec["ok"]
    assert rec["indices"]["obench-logs-r1"]["status"] == "differs"
    assert rec["indices"]["obench-spans-r1"]["status"] == "same"
    why = os_bulk.settings_problem(rec)
    assert "obench-logs-r1" in why and "index.sort.field" in why and "load the tier again" in why
    ok = os_bulk.settings_check(env, {"logs": "obench-logs-r1"}, http=_Http({"obench-logs-r1": _live_of(_body("logs"))}))
    assert ok["ok"] and os_bulk.settings_problem(ok) is None
    absent = os_bulk.settings_check(env, {"logs": "obench-logs-r9"}, http=_Http({}))
    assert absent["ok"] and absent["indices"]["obench-logs-r9"]["status"] == "absent"


def _conductor(tmp_path, sel):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    from obench.rundir import RunDir
    rd = RunDir(str(tmp_path), "reuse")
    os.makedirs(rd.path, exist_ok=True)
    c = conductor.Conductor(plan, cat, fake.fake_env(), rd, sel)
    steps = build_steps(plan, sel)
    st = c.init_state(steps)
    return c, st, {s.key: s for s in steps}


def test_a_reuse_load_run_checks_the_indexes_it_reads_and_a_fresh_run_does_not(tmp_path, monkeypatch):
    c, st, by = _conductor(tmp_path, Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True))
    assert c.reused_os_rounds(st, by) == [1]
    c.env["kind"] = "aws"
    seen = []

    def check(env, indices, http=None):
        seen.append(dict(indices))
        return {"ok": False, "indices": {indices["logs"]: {"target": "logs", "status": "differs", "diff": [
            {"setting": "index.sort.field", "want": ["@timestamp", "service_name"],
             "live": ["service_name", "@timestamp"]}]}}}
    monkeypatch.setattr(os_bulk, "settings_check", check)
    why = c.reuse_problem(st, by)
    assert why and "index.sort.field" in why and seen and set(seen[0]) == {"logs", "spans"}
    rec = json.loads(Path(c.run.p("reuse-check.json")).read_text())
    assert rec["checks"][-1]["ok"] is False
    c2, st2, by2 = _conductor(tmp_path / "b", Selection.from_args(only="TC-SER-01", query="Q7"))
    assert c2.reused_os_rounds(st2, by2) == []          # the run loads round 1 before it reads it


def test_a_run_whose_reused_index_differs_halts_before_any_unit(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(conductor.Conductor, "reuse_problem", lambda self, st, by, rounds=None: "sort differs")
    monkeypatch.setattr(conductor.Conductor, "run_unit", lambda self, *a: ran.append(a))
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    r = conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-SER-01", query="Q7",
                                                                       reuse_load=True), str(tmp_path),
                      run_id="halt", report=False)
    assert r["state"] == "preflight_failed" and r["halted"]["reason"] == "sort differs" and not ran


def test_a_unit_rerun_checks_the_indexes_first(tmp_path, monkeypatch):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    runs = str(tmp_path)
    conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True),
                  runs, run_id="rr", report=False)
    monkeypatch.setattr(conductor.Conductor, "reuse_problem", lambda self, st, by, rounds=None: "sort differs")
    with pytest.raises(RuntimeError, match="sort differs"):
        conductor.rerun(runs, "rr", "r1-TC-SER-01-os", env=fake.fake_env())


# ------------------------------------------------------------------ reports of runs created from the earlier file
# the live settings of an index created from the body before D-248 and D-251 (both sorts ascending, both caches off)
OLD_LOGS = {"index": dict(OTHER_LOGS["index"], queries={"cache": {"enabled": "false"}},
                          requests={"cache": {"enable": "false"}},
                          sort={"field": ["service_name", "@timestamp"], "order": ["asc", "asc"]})}


def _lock(h):
    return {"schema_files": {"opensearch/obench-logs-index.json": h}}


def test_a_report_says_an_index_came_from_another_version_of_its_file(tmp_path):
    import hashlib
    from obench.report import concise, envinfo, schemas
    here = hashlib.sha256((REPO / "schemas" / "opensearch" / "obench-logs-index.json").read_bytes()).hexdigest()
    live = {"settings": OLD_LOGS["index"], "mapping": {}}
    old = envinfo.template_diff("obench-logs-r1", live, str(REPO), "typed", _lock("ab" * 32))
    assert old["other_version"] == "ab" * 32
    assert "other_version" not in envinfo.template_diff("obench-logs-r1", live, str(REPO), "typed", _lock(here))
    rows, _ = envinfo._live_index_rows({"indices": {"obench-logs-r1": live}, "layout": "typed"}, str(REPO),
                                       lock=_lock("ab" * 32))
    assert "created from another version of obench-logs-index.json (sha256 abababababab recorded)" in rows[0][-1]
    assert schemas.other_os_files(_lock("ab" * 32), str(REPO)) == ["opensearch/obench-logs-index.json"]
    assert schemas.other_os_files(_lock(here), str(REPO)) == []
    run = tmp_path / "run"
    (run / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (run / "versions.lock.json").write_text(json.dumps(_lock("ab" * 32)))
    (run / "r1-TC-ING-01-os" / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": "done"}],
                                                                        "current": 1}))
    (run / "r1-TC-ING-01-os" / "a1" / "os-indices.json").write_text(json.dumps(
        {"domain": {}, "indices": {"obench-logs-r1": {"settings": OLD_LOGS["index"]}}}))
    osj = (REPO / "schemas" / "opensearch" / "obench-logs-index.json").read_text()
    ld = concise.loaded_from_other_file([str(run)], "logs", "obench-logs-index.json", osj)
    assert ld and ld["recorded"] == "ab" * 32 and ld["run"] == "run"
    # D-273: the file's sort is time first, so the earlier ascending sort differs in its fields, not its orders
    assert {x["setting"] for x in ld["diff"]} == {"index.sort.field", "index.queries.cache.enabled",
                                                 "index.requests.cache.enable"}
    html = concise._loaded_html({"os": "obench-logs", "loaded": ld})
    assert '<code>sort.field</code> [&quot;service_name&quot;, &quot;@timestamp&quot;] (this file: ' in html
    (run / "versions.lock.json").write_text(json.dumps(_lock(here)))
    assert concise.loaded_from_other_file([str(run)], "logs", "obench-logs-index.json", osj) is None

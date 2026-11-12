# SPDX-License-Identifier: Apache-2.0
"""T1 tuning by a fixed rule: candidates file, settings application, metrics, selection rule, engine tune job."""
import copy
import json
from pathlib import Path

import pytest
import yaml

from obench import tuning
from obench.loaders import ch_insert, os_bulk

from test_campaign import eng  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[2]
CANDS = ROOT / "plans" / "T1-candidates.yaml"


def cands():
    return tuning.load_candidates(str(CANDS))


EXTRA = {"os": {"id": "os-sort-kind", "kind": "layout", "reason": "test only: a second layout candidate",
                "doc": "index.sort.field / index.sort.order",
                "settings": {"index_settings": {"spans": {"index.sort.field": ["service_name", "span_kind", "timestamp"],
                                                          "index.sort.order": ["asc", "asc", "desc"]}}}},
         "ch": {"id": "ch-order-kind", "kind": "layout", "reason": "test only: a second layout candidate",
                "doc": "MergeTree ORDER BY",
                "settings": {"ddl": {"spans": {"order_by": "ServiceName, SpanKind, toDateTime(Timestamp)"}}}}}


def cands_two_layouts(tmp_path):
    """The repo candidates plus one more layout candidate per system at slot 2, so the selection rule can be tested
    between two layouts (storage limit, tie-break) beside the load candidate."""
    doc = yaml.safe_load(CANDS.read_text())
    for s in ("os", "ch"):
        doc["systems"][s].insert(2, EXTRA[s])
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / "two-layouts.yaml"
    p.write_text(yaml.safe_dump(doc))
    return tuning.load_candidates(str(p))


# ------------------------------------------------------------------ candidates file
def test_repo_candidates_load_with_equal_effort():
    c = cands()
    assert c["slots"] == len(c["systems"]["os"]) == len(c["systems"]["ch"]) >= 2
    assert [x["kind"] for x in c["systems"]["os"]][0] == "baseline"
    assert c["plan"] == "plans/T1-trial.yaml" and (ROOT / c["plan"]).exists()
    for s in ("os", "ch"):
        kinds = [x["kind"] for x in c["systems"][s]]
        assert kinds.count("layout") == [x["kind"] for x in c["systems"]["os"]].count("layout")


def _write(tmp_path, doc):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(doc))
    return str(p)


def test_candidates_validation(tmp_path):
    doc = yaml.safe_load(CANDS.read_text())
    bad = copy.deepcopy(doc)
    bad["systems"]["ch"].pop()
    with pytest.raises(ValueError, match="equal effort"):
        tuning.load_candidates(_write(tmp_path, bad))
    bad = copy.deepcopy(doc)
    bad["systems"]["os"][1]["settings"] = {"load_settings": {"index.refresh_interval": "-1"}}   # layout with load key
    with pytest.raises(ValueError, match="may set only"):
        tuning.load_candidates(_write(tmp_path, bad))
    bad = copy.deepcopy(doc)
    bad["systems"]["os"][0]["settings"] = {"index_settings": {"logs": {"x": 1}}}
    with pytest.raises(ValueError, match="baseline carries no settings"):
        tuning.load_candidates(_write(tmp_path, bad))
    bad = copy.deepcopy(doc)
    del bad["rule"]["min_gain"]
    with pytest.raises(ValueError, match="min_gain"):
        tuning.load_candidates(_write(tmp_path, bad))


# ------------------------------------------------------------------ settings application
def _env(tu=None):
    return {"os": {"count": 3, "replicas": 0}, **({"tuning": tu} if tu is not None else {})}


def test_t0_layout_unchanged_without_tuning():
    assert os_bulk.index_body(_env(), "logs") == os_bulk.index_body(_env({}), "logs")
    assert ch_insert.local_ddl("d", "logs") == ch_insert.local_ddl("d", "logs", _env({}))
    assert ch_insert.insert_settings(_env()) == ch_insert.INSERT_SETTINGS


def test_os_candidate_settings_applied():
    c = cands()
    sl = tuning.slot(c, [x["id"] for x in c["systems"]["os"]].index("os-sort"))
    b = os_bulk.index_body(_env({"os": sl["os"]}), "logs")
    assert b["settings"]["index.sort.field"] == ["service_name", "severity_number", "timestamp"]
    assert b["settings"]["index.number_of_shards"] == 3
    q = os_bulk.index_body(_env({"os": sl["os"]}), "qlogs")
    assert "index.sort.field" not in q["settings"]
    load = tuning.slot(c, [x["id"] for x in c["systems"]["os"]].index("os-refresh-off"))["os"]
    e = _env({"os": load})
    assert os_bulk.index_body(e, "spans")["settings"]["index.refresh_interval"] == "-1"

    class H:
        calls = []

        def json(self, m, path, body=None, **k):
            self.calls.append((m, path, body))
            return 200, {}
    h = H()
    assert tuning.os_after_load(e, "ix", h)["status"] == 200
    assert h.calls == [("PUT", "/ix/_settings", {"index.refresh_interval": None})]
    assert tuning.os_after_load(_env({}), "ix", h) is None


def test_ch_candidate_ddl_applied():
    c = cands()
    ids = [x["id"] for x in c["systems"]["ch"]]
    order = tuning.slot(c, ids.index("ch-order"))["ch"]
    sql = ch_insert.local_ddl("d", "logs", _env({"ch": order}))
    assert "ORDER BY (ServiceName, SeverityNumber, toDateTime(Timestamp), Timestamp)" in sql
    assert sql.count("ORDER BY") == 1 and "d.otel_logs_local" in sql
    add = {"ddl": {"spans": {"add_indexes": ["INDEX idx_http_route HttpRoute TYPE set(100) GRANULARITY 1"]}}}
    sp = ch_insert.local_ddl("d", "spans", _env({"ch": add}))
    assert "INDEX idx_duration Duration TYPE minmax GRANULARITY 1,\n    INDEX idx_http_route HttpRoute" in sp
    assert "INDEX idx_http_route HttpRoute TYPE set(100) GRANULARITY 1\n)\nENGINE" in sp
    ts = tuning.ch_apply_ddl(ch_insert.local_ddl("d", "logs"), {"tuning": {"ch": {"ddl": {"logs": {
        "table_settings": {"min_bytes_for_wide_part": 0}}}}}}, "logs")
    assert "SETTINGS index_granularity = 8192, min_bytes_for_wide_part = 0" in ts
    ins = tuning.slot(c, ids.index("ch-insert-blocks"))["ch"]
    st = ch_insert.insert_settings(_env({"ch": ins}))
    assert st["async_insert"] == 0 and st["min_insert_block_size_bytes"] == 1073741824


# ------------------------------------------------------------------ metrics from a run directory
def _unit(rd, unit, status, result):
    d = rd / unit
    (d / "a1").mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [{"attempt": 1,
                                                                                          "status": status}]}))
    (d / "a1" / "result.json").write_text(json.dumps(result))


def _run_dir(tmp_path, name, p50, rows_s=1000.0, sto=100, scored=("Q1", "Q2", "Q3"), status="done"):
    rd = tmp_path / name
    _unit(rd, "r1-TC-VAL-01-both", "done", {"scored": list(scored)})
    for s in ("os", "ch"):
        _unit(rd, "r1-TC-ING-01-" + s, status, {"rows_per_s": rows_s})
        _unit(rd, "r1-TC-STO-01-" + s, "done", {"targets": {"logs": {"bytes": sto}, "spans": {"bytes": sto}}})
        _unit(rd, "r1-TC-SER-01-" + s, "done", {"queries": {q: {"summary": {"p50": v, "n": 20}, "errors": 0}
                                                            for q, v in p50.items()}})
    return str(rd)


def test_metrics_reads_trial(tmp_path):
    m = tuning.metrics(_run_dir(tmp_path, "t0", {"Q1": 10, "Q2": 20, "Q3": 40}), "os")
    assert m["valid"] and m["ingest_rows_per_s"] == 1000 and m["storage_bytes"] == 200
    assert m["scored"] == ["Q1", "Q2", "Q3"] and m["hot"]["Q2"]["p50"] == 20
    bad = tuning.metrics(_run_dir(tmp_path, "t1", {"Q1": 1}, status="invalid"), "ch")
    assert not bad["valid"] and bad["units"]["TC-ING-01"] == "invalid"


# ------------------------------------------------------------------ the selection rule
def _trials(tmp_path, per_slot):
    c = cands_two_layouts(tmp_path)
    out = []
    for k, kw in enumerate(per_slot):
        sl = tuning.slot(c, k)
        rd = _run_dir(tmp_path, "s%d" % k, **kw)
        out.append({"slot": k, "ids": sl["ids"], "os": tuning.metrics(rd, "os"), "ch": tuning.metrics(rd, "ch")})
    return c, out


BASE = {"p50": {"Q1": 10, "Q2": 20, "Q3": 40}}


def test_no_candidate_beats_baseline_keeps_t0(tmp_path):
    c, tr = _trials(tmp_path, [BASE, {"p50": {"Q1": 10, "Q2": 19.5, "Q3": 40}}, BASE, BASE])
    sel = tuning.select(c, tr)
    for s in ("os", "ch"):
        assert sel["systems"][s]["layout"] is None and sel["systems"][s]["load"] is None
        assert "T0 settings are kept" in sel["systems"][s]["note"]
    assert sel["tuning"] == {"os": {}, "ch": {}}
    assert any("below the 5% minimum" in r for e in sel["systems"]["os"]["evaluations"] for r in e["reasons"])


def test_layout_and_load_selected_and_merged(tmp_path):
    fast = {"p50": {"Q1": 8, "Q2": 16, "Q3": 32}}                     # 20% better
    faster = {"p50": {"Q1": 7, "Q2": 14, "Q3": 28}, "sto": 130}       # 30% better, storage +30%: excluded
    load = {"p50": BASE["p50"], "rows_s": 1300.0}
    c, tr = _trials(tmp_path, [BASE, fast, faster, load])
    sel = tuning.select(c, tr)
    o = sel["systems"]["os"]
    assert o["layout"] == c["systems"]["os"][1]["id"] and o["load"] == c["systems"]["os"][3]["id"]
    ev2 = o["evaluations"][1]
    assert not ev2["eligible"] and any("storage" in r for r in ev2["reasons"])
    st = sel["tuning"]["os"]
    assert "index_settings" in st and st["load_settings"] == {"index.refresh_interval": "-1"}
    assert set(sel["tuning"]["ch"]) == {"ddl", "insert_settings"}


def test_answer_regression_and_tie_break(tmp_path):
    fast = {"p50": {"Q1": 8, "Q2": 16, "Q3": 32}}
    lost = {"p50": {"Q1": 5, "Q2": 10, "Q3": 20}, "scored": ("Q1", "Q2")}   # an answer check no longer passes
    c, tr = _trials(tmp_path, [BASE, fast, lost, BASE])
    sel = tuning.select(c, tr)
    ev = sel["systems"]["ch"]["evaluations"]
    assert not ev[1]["eligible"] and "answer checks" in ev[1]["reasons"][0]
    assert sel["systems"]["ch"]["layout"] == c["systems"]["ch"][1]["id"]
    tie = {"p50": {"Q1": 8, "Q2": 16, "Q3": 32.1}, "sto": 90}             # same gain within the band, smaller
    c, tr = _trials(tmp_path / "b", [BASE, fast, tie, BASE])
    assert tuning.select(c, tr)["systems"]["os"]["layout"] == c["systems"]["os"][2]["id"]


def test_invalid_baseline_and_refused_candidate(tmp_path):
    c, tr = _trials(tmp_path, [dict(BASE, status="invalid"), {"p50": {"Q1": 1, "Q2": 1, "Q3": 1}}, BASE, BASE])
    sel = tuning.select(c, tr)
    assert "baseline trial not valid" in sel["systems"]["os"]["note"] and sel["tuning"]["os"] == {}
    c, tr = _trials(tmp_path / "b", [BASE, {"p50": {"Q1": 1, "Q2": 1, "Q3": 1}}, BASE, BASE])
    rid = c["systems"]["os"][1]["id"]
    tr[1]["ids"]["os"] = c["systems"]["os"][0]["id"]                      # the slot ran the baseline instead
    sel = tuning.select(c, tr, {rid: {"ok": False, "error": "HTTP 400 x"}})
    assert sel["systems"]["os"]["layout"] is None
    assert "refused at preflight" in sel["systems"]["os"]["evaluations"][0]["reasons"][0]


# ------------------------------------------------------------------ the engine's tune job
def test_tune_job_runs_trials_and_freezes_selection(eng, tmp_path):  # noqa: F811
    c = cands()
    eng.state["jobs"]["rehearsal"]["phase"] = "done"
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    refused = c["systems"]["ch"][1]["id"]
    eng.remote = {"prep.done": "PREP=ok code abc",
                  "tune-preflight.json": json.dumps({refused: {"ok": False, "error": "Code: 36 bad index"},
                                                     c["systems"]["os"][1]["id"]: {"ok": True}})}
    eng.step(t)
    assert js["phase"] == "preparing"
    eng.step(t)
    assert js["phase"] == "preflight"
    eng.step(t)
    assert js["phase"] == "trials" and js["current_trial"]["conductor_run"] == "ra-tune-t0"
    upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x]
    assert '"os_procs": 144' in upd[-1] and '"tuning": {"os": {}, "ch": {}}' in upd[-1]
    assert '"round_targets": {"1": {"load": "tune"' in upd[-1]
    sh = (eng.home / "stacks" / "ra" / "run-tune-t0.sh").read_text()
    assert "plans/T1-trial.yaml" in sh and "--run-id ra-tune-t0" in sh
    eng.step(t)                                   # running (state file present, process alive)
    for k, kw in enumerate([BASE, {"p50": {"Q1": 8, "Q2": 16, "Q3": 32}}, BASE]):
        rd = _run_dir(tmp_path, "e%d" % k, **kw)
        met = json.dumps({s: tuning.metrics(rd, s) for s in ("os", "ch")})
        eng.remote = {"runs/ra-tune-t%d.done" % k: "EXIT=0\n---\n%s\n---\n" % json.dumps(
            {"state": "archived", "steps": []}), "tune-metrics-t%d.json" % k: met}
        eng.step(t)
        if k == 0:                                # slot 0 finished, slot 1 started
            upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x][-1]
            assert '"ch": {}' in upd and "severity_number" in upd            # refused CH slot runs the baseline
    assert js["phase"] == "archiving"
    sel = eng.state["tuned"]["tune"]
    assert sel["systems"]["os"]["layout"] == c["systems"]["os"][1]["id"]
    assert sel["systems"]["ch"]["layout"] is None                         # slot 1 ran the CH baseline
    assert (eng.home / "stacks" / "ra" / "record-tune-selection.json").exists()
    assert any(e["kind"] == "tuning_selected" for e in eng.state["events"])
    eng.step(t)
    eng.step(t)
    assert js["phase"] == "done" and eng.state["stacks"]["ra"].get("down")
    # a tuned round loads with the frozen selection and records it
    j = eng.spec.job("t1-r1")
    eng.cap = {"a": 300, "b": 300}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(6):
        eng.step(j)
    assert eng.state["jobs"]["t1-r1"]["phase"] == "running"
    upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x][-1]
    assert "severity_number" in upd
    rec = eng.state["jobs"]["t1-r1"]["record"]
    assert rec["tuning_selection"]["from"] == "tune" and rec["tuning"]["os"]


def test_tune_trial_failure_is_recorded_not_retried_forever(eng, tmp_path):  # noqa: F811
    eng.state["jobs"]["rehearsal"]["phase"] = "done"
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    eng.remote = {"prep.done": "PREP=ok code abc", "tune-preflight.json": "{}"}
    for _ in range(3):
        eng.step(t)
    halted = "EXIT=1\n---\n%s\n---\n" % json.dumps({"state": "halted", "halted": {"reason": "x"}, "steps": []})
    eng.remote = {"runs/ra-tune-t0.done": halted, "tune-metrics-t0.json": "{}"}
    eng.step(t)
    assert js["trial_resumes"] == 1 and js["current_trial"]["slot"] == 0
    assert any("--resume" in x and "run-tune-t0.sh" in x for x in eng.ssh_log)
    eng.step(t)                                   # second stop: recorded as failed, next slot starts
    assert js["trials"][0]["failed"] and js["current_trial"]["slot"] == 1

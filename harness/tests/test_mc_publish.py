# SPDX-License-Identifier: Apache-2.0
"""The Mission Control publisher: the documents of a campaign (jobs, units, schedule, history, reports), the truth
check against the engine, the size cap, recovery, explanations, the hub's final publish and its clean, and account ids
in the report side."""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import types
from pathlib import Path

import pytest
import yaml

from obench import mergefail
from obench.campaign import status as cs, status as S
from obench.mc import publish as P
from obench.report import envinfo, floor


def home(tmp_path):
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/r1/sweep"):
        (h / d).mkdir(parents=True)
    st = {"campaign": "c1", "created": "2026-01-01T00:00:00Z", "spec_hash": "s" * 64,
          "jobs": {"j1": {"kind": "round", "phase": "running", "run": "r1", "account": "a", "stack": "C",
                          "code_hash": "h" * 64, "conductor_run": "r1-j1",
                          "conductor": {"current": "r1-TC-SER-01", "rounds": {"1": [3, 10]}, "state": "running",
                                        "steps": 5, "steps_done": 2},
                          "guards": {"ok": True, "problems": [], "public_ip": "198.51.100.9"},
                          "history": [{"t": "2026-01-01T00:00:00Z", "from": "pending", "to": "running", "note": ""}]},
                   "j2": {"kind": "tune", "phase": "pending", "history": []}},
          "events": [{"id": 1, "t": "2026-01-01T00:00:00Z", "job": None, "kind": "x", "text": "t", "level": "info"}],
          "frozen": {"sweep": {"os": {"conc": 96}}}, "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": "2026-01-01T00:01:00Z", "spend_usd": 1.5,
              "jobs": [{"id": "j1", "phase": "running", "units": 10, "units_done": 3}],
              "stacks": [{"run": "r1", "down": None}], "alerts": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    env = {"run_id": "r1", "bucket": "b", "data_bucket": "b", "az_id": "usw2-az2", "topology": "smoke",
           "os": {"instance_type": "or2.xlarge.search", "domain": "obench-r1", "endpoint": "https://x"},
           "ch": {"instance_type": "r8g.xlarge", "tag": "v1", "hosts": ["10.0.0.1"], "secret_arn": "arn:x"},
           "client_spec": {"instance_type": "c7g.2xlarge"},
           "clients": [{"name": "cli-a", "public_ip": "198.51.100.1"}]}
    (h / "stacks" / "r1" / "env.json").write_text(json.dumps(env))
    (h / "stacks" / "r1" / "record-j1.json").write_text(json.dumps(
        {"job": "j1", "code_commit": "abc", "dataset": {"manifest_sha256": "m" * 64}, "az_id": "usw2-az2",
         "loader_setting": {"os": {"conc": 96}}}))
    (h / "stacks" / "r1" / "sweep" / "sweep-os.json").write_text(json.dumps(
        {"system": "os", "rule": {"errors": 0}, "steps": [{"step": "os-c24", "conc": 24, "rows_per_s": 10.0,
                                                          "rule_ok": True}]}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000", "profile": None}},
                                 "controller": {"account": "a"}, "stacks": {"C": {"run_id": "r1"}}}))
    return b, h


def test_explain_from_the_repository():
    from pathlib import Path
    from obench.mc import explain
    root = Path(__file__).resolve().parents[2]
    d = explain.build(str(root), ["plans/smoke-S.yaml"])
    t = d["tests"]["TC-SER-01"]
    assert t["code"]["path"] == "harness/obench/drivers/serial.py" and t["code"]["line"]
    assert t["plans"]["smoke-S"]["tier"] == "S"
    assert "TC-SCL-02" not in d["tests"]
    assert d["queries"]["Q7"]["clickhouse_sql"] and d["queries"]["Q7"]["ppl"]
    assert d["queries"]["Q7"]["level"] == 2 and d["queries"]["Q7"]["source"] == "S1"
    assert any(k.startswith("schemas/clickhouse/") for k in d["schemas"])


NOW = time.time()


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def campaign_home(tmp_path, cid, jobs, status_jobs, checked):
    h = tmp_path / cid
    (h / "state").mkdir(parents=True)
    (h / "www").mkdir()
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": cid, "jobs": jobs, "events": [], "frozen": {}, "stacks": {}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": checked, "jobs": status_jobs, "stacks": [], "alerts": []}))
    return h


def quick_home(tmp_path, strip_parts=False, strip_status_parts=True):
    """The real quick-v1 engine state and status (a live run of 4 partitions, two kept, account ids zeroed)."""
    fx = json.loads((Path(__file__).parent / "fixtures" / "quick-v1-state.json").read_text())
    st, status = fx["state"], fx["status"]
    if strip_status_parts:
        for j in status["jobs"]:
            j.pop("parts", None)
            j["units"] = j["units_status"] = j["progress"] = None
    if strip_parts:
        st["jobs"]["quick"].pop("parts", None)
    h = tmp_path / "quick-v1"
    (h / "state").mkdir(parents=True)
    (h / "www").mkdir()
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b, h, fx


def quick_publish(tmp_path, b):
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    mp.cycle()
    p = mp.pubs["quick-v1"]
    p.host_names = lambda *a: []
    p.poll_domain = lambda *a: None
    p.poll_results = lambda *a: None
    mp.cycle()
    return json.loads((tmp_path / "out" / "quick-v1" / "campaign.json").read_text())


def test_truth_check_compares_part_units_with_the_engine(tmp_path, monkeypatch):
    from obench.mc import truthcheck as T
    b, h, fx = quick_home(tmp_path)
    d = quick_publish(tmp_path, b)
    monkeypatch.setattr(T, "fetch", lambda url, u, p: d)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["quick-v1"]["ok"] is True, r
    d["jobs"][0]["parts"][0]["units_done"] = -1
    d["publisher"]["generated"] = iso(NOW - 600)          # past the publisher-lag grace
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth2"), pw="x" * 40)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth2"), pw="x" * 40)   # seen twice
    assert r["quick-v1"]["ok"] is False


class FakeS3R:
    def __init__(self, objs):
        self.objs, self.puts = objs, {}

    def list_objects_v2(self, Bucket, Prefix, **kw):
        return {"Contents": [{"Key": k, "Size": len(v)} for (b, k), v in self.objs.items()
                             if b == Bucket and k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": type("B", (), {"read": lambda s, *a: self.objs[(Bucket, Key)]})()}


def test_full_reports_kept_from_own_copy_when_source_is_unreadable(tmp_path):
    """A report published before stays published after a restart when its source bucket can no longer be read."""
    b, h, fx = quick_home(tmp_path, strip_status_parts=True)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    job = st["jobs"]["quick"]
    job["phase"], job["run_started"], job["previous_runs"] = "done", "2026-11-08T03:17:36Z", []
    for p in job["parts"].values():
        p["state"] = "ended"
        p["report_s3"] = "s3://obench-data-000000000000/runs/x/conductor/%s/report/index.html" % p["conductor_run"]
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    objs = {}
    for p in job["parts"].values():
        k = p["report_s3"][5:].partition("/")[2].rsplit("/", 1)[0] + "/"
        objs[("obench-data-000000000000", k + "index.html")] = b"<html>group report</html>"
        objs[("obench-data-000000000000", k + "report.json")] = b"{}"
    fake = FakeS3R(objs)
    first = P.Publisher(str(b), None, str(tmp_path / "out"))
    first.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    stt, status = first.engine_files()
    camp = {}
    assert not first.publish_full_reports(camp, stt, status)
    published = {r["run"] for r in camp["report_runs"]}
    groups = sum(len(t["groups"]) for t in camp["report_runs"][0]["tiers"].values())

    def gone(acct):
        raise PermissionError("AccessDenied: role can no longer be assumed")

    again = P.Publisher(str(b), None, str(tmp_path / "out"))      # a restart: no memory of what was published
    again.session = gone
    camp2 = {}
    errs = again.publish_full_reports(camp2, stt, status)
    assert not [e for e in errs if any(r in e for r in published)], errs   # only never-published runs may fail
    assert camp2["report_runs"][0]["run"] == camp["report_runs"][0]["run"]
    assert sum(len(t["groups"]) for t in camp2["report_runs"][0]["tiers"].values()) == groups
    assert (camp2.get("report_status") or {}).get("state") != "failed"

    (tmp_path / "out2").mkdir()
    fresh = P.Publisher(str(b), None, str(tmp_path / "out2"))     # nothing published before: still an error
    fresh.session = gone
    errs = fresh.publish_full_reports({}, stt, status)
    assert errs and all("PermissionError" in e for e in errs)


# ---------------------------------------------------------------- the headline view says what runs or fails now
def mcore_home(tmp_path):
    """headline-v1 at 2026-11-08 20:25Z, reduced: the halted rehearsal held under D-78 next to a live M-core round
    whose earlier attempt (and its 2026-11-07 dscopy failure) was superseded."""
    src = tmp_path / "src"
    (src / "campaigns").mkdir(parents=True)
    (src / "plans").mkdir()
    (src / "plans" / "m-core-q.yaml").write_text(
        "# SPDX-License-Identifier: Apache-2.0\n# M-core, suite Q (D-78): the reduced tier M round.\n"
        "schema: obench-plan/1\nextends: headline-T0.yaml\nname: m-core-q\nkeep_tests: [TC-ENV-02, TC-ING-01]\n"
        "tests:\n  - {id: TC-HOLD-01, type: hold}\n")
    (src / "campaigns" / "h.yaml").write_text(yaml.safe_dump({"name": "headline-v1", "jobs": [
        {"id": "rehearsal", "kind": "round", "plan": "plans/headline-T0.yaml", "estimate_h": 20},
        {"id": "t0-r1", "kind": "round", "plan": "plans/m-core-q.yaml", "estimate_h": 7}]}))
    held = {"reason": "M-core (D-78): only the 3 scored rounds run", "signal": "hold-rehearsal@mcore",
            "since": "2026-11-08T18:45:39Z"}
    jobs = {"rehearsal": {"kind": "round", "phase": "halted", "run": "hl1107a", "history": [], "held": held,
                          "conductor": {"state": "halted", "current": "r1-TC-STO-01", "units": 112, "units_done": 12,
                                        "halted": {"at": "2026-11-07T21:38:33Z", "reason": "2 failed units",
                                                   "step": "r1-TC-STO-01"}}},
            "t0-r1": {"kind": "round", "phase": "running", "run": "hv1c", "history": [], "attempt": 5,
                      "run_started": iso(NOW - 3600), "conductor_run": "hv1c-t0-r1-a5",
                      "conductor": {"current": "r1-TC-ING-01", "units": 25, "units_done": 8, "state": "running"},
                      "failures": [{"t": "2026-11-07T21:50:26Z", "why": "sample copy rc=1: SyntaxError: from __future__"}],
                      "aborted": [{"conductor_run": "hv1c-t0-r1", "ended": "2026-11-07T21:48:25Z", "from_phase": "halted",
                                   "conductor": {"state": "qual_failed",
                                                 "halted": {"reason": "TC-ENV-03 did not pass"}}}]}}
    sjobs = [{"id": "rehearsal", "phase": "held", "underlying_phase": "halted", "held": held},
             {"id": "t0-r1", "phase": "running", "observed_at": iso(NOW - 20), "current": "r1-TC-ING-01",
              "units": 25, "units_done": 8}]
    h = campaign_home(tmp_path, "headline-v1", jobs, sjobs, iso(NOW - 20))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "src": str(src), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b


def test_rehearsal_history_next_to_live_rounds(tmp_path):
    b = mcore_home(tmp_path)
    P.MultiPublisher(str(b), None, str(tmp_path / "out")).cycle()
    c = json.loads((tmp_path / "out" / "headline-v1" / "campaign.json").read_text())
    j = {x["id"]: x for x in c["jobs"]}
    r = j["rehearsal"]
    assert r["history_label"]["label"] == "halted" and r["history_label"]["at"] == "2026-11-07T21:38:33Z"
    assert r["hold_reason"].startswith("M-core (D-78)") and r["held_since"] == "2026-11-08T18:45:39Z"
    assert r["eta_utc"] is None and r["eta_basis"].startswith("halted")
    t = j["t0-r1"]
    assert t["history_label"] is None and t["plan_name"] == "m-core-q" and t["plan_decision"] == "D-78"
    assert t["plan_tests"] == ["TC-ENV-02", "TC-ING-01", "TC-HOLD-01"] and t["attempt"] == 5
    assert t["eta_utc"] and "run start" in t["eta_basis"]
    # the rehearsal's invalid load units are history: the header counts the current attempts only
    results = {"stacks": {"hl1107a": {"runs": {"hl1107a": {"job": "rehearsal", "unit_status": {
        "r1-TC-ING-01-os": {"status": "invalid"}, "r1-TC-ING-01-ch": {"status": "invalid"}}}}},
        "hv1c": {"runs": {"hv1c-t0-r1-a5": {"job": "t0-r1", "unit_status": {"r1-TC-ENV-02-os": {"status": "done"}}}}}}}
    assert P.Publisher.failed_current(c, results) == 0
    # a current round that halts stays current: its failure is the news
    assert P.Publisher.history_label({"phase": "halted", "conductor": {"halted": {"at": "x", "reason": "y"}}}, {}) is None


# A round in its post-plan: the main plan's run, a superseded earlier post-plan and the running one.
PP_NOW = time.time()
MAIN, OLD, TP2 = "sx-r2-a4", "sx-r2-a4-tp", "sx-r2-a4-tp2"
PP_TESTS = ["TC-CON-04", "TC-HOLD-01", "TC-PEAK-01"]


def _pp_units(t):
    return ["r2-%s-os" % t, "r2-%s-ch" % t]


def _pp_main_state():
    steps = [{"key": "r2-TC-SER-01", "test": "TC-SER-01", "round": 2, "type": "serial", "status": "done",
              "started": "2026-01-01T01:00:00Z", "ended": "2026-01-01T01:10:00Z", "units": _pp_units("TC-SER-01"),
              "units_result": [{"unit": u, "status": "done", "error": None} for u in _pp_units("TC-SER-01")]}]
    errs = {"TC-CON-04": "TimeoutExpired: Command 'x' timed out after 10.0 seconds",
            "TC-HOLD-01": "D-77 not saturated: hold TC-CON-04: no knee to hold (no TC-CON-04 result on ch)",
            "TC-PEAK-01": "D-77 not saturated: peak TC-CON-04: no TC-CON-04 result with a capacity estimate on ch"}
    for i, (t, typ) in enumerate(zip(PP_TESTS, ("sweep", "hold", "peak"))):
        steps.append({"key": "r2-" + t, "test": t, "round": 2, "type": typ, "status": "invalid",
                      "started": "2026-01-01T0%d:00:00Z" % (2 + i), "ended": "2026-01-01T0%d:30:00Z" % (2 + i),
                      "units": _pp_units(t),
                      "units_result": [{"unit": "r2-%s-os" % t, "status": "done", "error": None},
                                       {"unit": "r2-%s-ch" % t, "status": "failed", "error": errs[t]}]})
    ev = []
    for s in steps:
        for u in s["units"]:
            ev.append({"kind": "unit_start", "unit": u, "ts": s["started"]})
            ev.append({"kind": "unit_end", "unit": u, "ts": s["ended"], "gates_failed": [],
                       "status": "failed" if u.endswith("-ch") and s["test"] in PP_TESTS else "done"})
    return {"state": "reported", "steps": steps}, ev


def _pp_setup(tmp_path):
    global PP_NOW
    PP_NOW = time.time()      # the publisher reads the live clock: a module-level NOW ages with the suite's run time
    src = tmp_path / "src"
    (src / "plans").mkdir(parents=True)
    (src / "plans" / "q-d80.yaml").write_text("# post-plan (D-80)\nname: q-d80\nkeep_tests: %s\n" % json.dumps(PP_TESTS))
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/sx"):
        (h / d).mkdir(parents=True)
    job = {"kind": "round", "phase": "running", "run": "sx", "stack": "X", "account": "a", "attempt": 4,
           "conductor_run": TP2, "main_conductor_run": MAIN, "run_started": iso(PP_NOW - 7200),
           "post": {"after": MAIN, "plan": "plans/q-d80.yaml", "run": TP2, "started": iso(PP_NOW - 600)},
           "post_history": [{"after": MAIN, "plan": "plans/q-d79.yaml", "run": OLD, "state": "halted",
                             "superseded": "D-80", "started": iso(PP_NOW - 3600), "ended": iso(PP_NOW - 660)}],
           "conductor": {"current": "r2-TC-CON-04", "rounds": {"2": [0, 6]}, "state": "measuring", "steps": 3,
                         "steps_done": 0, "units": 6, "units_done": 0, "first_start": iso(PP_NOW - 590)}}
    st = {"campaign": "c1", "jobs": {"t0-r2": job}, "events": [], "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": iso(PP_NOW - 20), "jobs": [{"id": "t0-r2", "phase": "running",
                                                                    "observed_at": iso(PP_NOW - 20)}], "stacks": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    (h / "stacks" / "sx" / "env.json").write_text(json.dumps({"run_id": "sx", "bucket": "b", "data_bucket": "b"}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "src": str(src), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    ms, mev = _pp_main_state()
    runs = {cr: dict(extra, job="t0-r2", label=label) for cr, label, extra in P.Publisher.job_cruns("t0-r2", job, {})}
    pub.results["sx"] = {"at": PP_NOW, "units": {}, "etags": {}, "states": {MAIN: ms}, "events": {MAIN: mev},
                         "crun": {"t0-r2": [MAIN, TP2]}, "runs": runs}
    return pub, st, status



class FakeS3:
    """list_objects_v2 (with Delimiter) and get_object over {key: bytes} in one bucket."""

    def __init__(self, objs):
        self.objs = objs

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, **kw):
        ks = [k for k in self.objs if k.startswith(Prefix) and not (Delimiter and Delimiter in k[len(Prefix):])]
        return {"Contents": [{"Key": k, "Size": len(self.objs[k]), "ETag": str(hash(self.objs[k]))} for k in ks]}

    def get_object(self, Bucket, Key):
        if Key not in self.objs:
            raise KeyError(Key)
        return {"Body": type("B", (), {"read": lambda s, *a: self.objs[Key]})()}


SECRETISH = ("host ip-10-1-2-3.example compute ip-10-1-2-4.us-west-2.compute.internal file log_ip-10-9-9-9.parquet "
             "key AKIAABCDEFGHIJKLMNOP password=hunter2 arn:aws:iam::123456789012:role/x acct 123456789012 "
             "addr 10.1.2.3")


def unit_files(err_extra=""):
    pre = "runs/sx/conductor/%s/r2-TC-CON-04-ch/a1/" % MAIN
    gates = [{"gate": "G-01", "status": "pass", "title": "Versions as pinned"},
             {"gate": "G-06", "status": "warn", "title": "Client not saturated", "blocking": True,
              "detail": "lag over the limit only above the SLO step: ['25%', '40%']",
              "values": {"client_cpu_p95": 3.0, "lag_p99_ms": {"10%": 0.2, "25%": 900.0, "40%": 2500.0}}}]
    res = {"status": "error", "error": "TimeoutExpired: Command '['/v/python', '-m', 'obench.drivers.olproc', 'worker', "
                                       "'/r/olproc/spec-045-00.json']' timed out after 10.0 seconds" + err_extra,
           "traceback": "Traceback (most recent call last):\n  File \"/x/conductor.py\", line 1, in run_unit\n"
                        "subprocess.TimeoutExpired: timed out\n"}
    man = {"params": {"steps_pct": [10, 25, 40, 55], "lateness_ms": 5, "max_error_rate": 0.001}}
    log = "INFO fine\nWARNING slow step on %s\nERROR worker died\n" % SECRETISH
    return {pre + "gates.json": json.dumps(gates).encode(), pre + "result.json": json.dumps(res).encode(),
            pre + "manifest.json": json.dumps(man).encode(), pre + "remote.log": log.encode(),
            pre + "olproc/out-000.json": b"{}"}


def build(tmp_path, err_extra=""):
    pub, st, status = _pp_setup(tmp_path)
    fake = FakeS3(unit_files(err_extra))
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    results = pub.results_doc(st, status)
    stacks = {"sx": {"account": "a", "env": {"bucket": "b", "data_bucket": "b"}, "jobs": ["t0-r2"], "down": None}}
    return pub, st, results, stacks


def test_size_cap_drops_log_tails_first(tmp_path, monkeypatch):
    pub, st, results, stacks = build(tmp_path)
    full = pub.failures_doc(st, results, stacks)
    monkeypatch.setattr(P, "FAILURES_CAP", len(json.dumps(full)) - 10)
    doc = pub.failures_doc(st, results, stacks)
    assert any(r.get("log_tail_dropped") for r in doc["records"]) and len(doc["records"]) == len(full["records"])


CR = "sx-r1-a1"


class PagedS3(FakeS3):
    def list_objects_v2(self, **kw):
        r = super().list_objects_v2(**kw)
        for o in r["Contents"]:
            o["LastModified"] = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        return r

    def get_paginator(self, name):
        s3 = self

        class Pg:
            def paginate(self, Bucket, Prefix):
                return [s3.list_objects_v2(Bucket=Bucket, Prefix=Prefix)]
        return Pg()


STEPS = [{"key": "r1-TC-ING-01", "test": "TC-ING-01", "round": 1, "status": "done", "started": iso(NOW - 3000),
          "ended": iso(NOW - 2400), "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-cs"]},
         {"key": "r1-TC-VAL-01", "test": "TC-VAL-01", "round": 1, "status": "done", "started": iso(NOW - 2400),
          "ended": iso(NOW - 2000), "units": ["r1-TC-VAL-01-both"]},
         {"key": "r1-TC-SER-01", "test": "TC-SER-01", "round": 1, "status": "invalid", "started": iso(NOW - 2000),
          "ended": iso(NOW - 1000), "units": ["r1-TC-SER-01-os", "r1-TC-SER-01-cs"]}]


STATUS = {"r1-TC-ING-01-os": "done", "r1-TC-ING-01-cs": "done", "r1-TC-VAL-01-both": "done",
          "r1-TC-SER-01-os": "done", "r1-TC-SER-01-cs": "failed"}


def objects():
    pre = "runs/sx/conductor/%s/" % CR
    ev = []
    for s in STEPS:
        for u in s["units"]:
            ev += [{"kind": "unit_start", "unit": u, "ts": s["started"]},
                   {"kind": "unit_end", "unit": u, "ts": s["ended"], "status": STATUS[u], "gates_failed": []}]
    objs = {pre + "state.json": json.dumps({"state": "reported", "steps": STEPS}).encode(),
            pre + "events.jsonl": "\n".join(json.dumps(e) for e in ev).encode()}
    for u, st in STATUS.items():
        res = {"status": "error" if st == "failed" else "ok"}
        if st == "failed":
            res["error"] = "RuntimeError: the ClickStack backend refused the query"
        objs[pre + "%s/a1/result.json" % u] = json.dumps(res).encode()
    return objs


def setup(tmp_path):
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/sx"):
        (h / d).mkdir(parents=True)
    job = {"kind": "round", "phase": "running", "run": "sx", "stack": "X", "account": "a", "conductor_run": CR,
           "run_started": iso(NOW - 3000),
           "conductor": {"current": "r1-TC-SER-01", "rounds": {"1": [5, 5]}, "state": "reported"}}
    st = {"campaign": "c1", "jobs": {"t0-r1": job}, "events": [], "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": iso(NOW - 20), "jobs": [{"id": "t0-r1", "phase": "running",
                                                                    "observed_at": iso(NOW - 20)}], "stacks": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    (h / "stacks" / "sx" / "env.json").write_text(json.dumps({"run_id": "sx", "bucket": "b", "data_bucket": "b"}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {"X": {"run_id": "sx"}}}))
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    fake = PagedS3(objects())
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    pub.poll_results("sx", "a", {"bucket": "b", "data_bucket": "b"}, st)
    return pub, st, status


def test_part_units_and_schedule_rows_are_on_the_clickhouse_side(tmp_path):
    pub, st, status = setup(tmp_path)
    p = {"id": "p1", "tier": "XS", "stack": "X", "conductor_run": CR,
         "units": [{"unit": u, "status": s, "started": iso(NOW - 900), "ended": iso(NOW - 600)}
                   for u, s in STATUS.items()]}
    v = pub.part_view(p, NOW)["unit_status"]
    assert v["r1-TC-SER-01-cs"]["side"] == "ch" and v["r1-TC-SER-01-cs"]["test"] == "TC-SER-01"
    assert v["r1-TC-SER-01-cs"]["system"] == "cs" and v["r1-TC-VAL-01-both"]["test"] == "TC-VAL-01"
    # the schedule: a ClickStack unit draws on the CH side, its typical duration from the exporter units of the test
    view = S.job_view({"id": "t0-r1", "kind": "round", "estimate_h": 2, "post_plan": None})
    pub._mirror_at, pub._mirror_dur = time.time(), {("TC-SER-01", "os"): [300.0], ("TC-SER-01", "ch"): [60.0]}
    pub._eta_state = {"etas": {"t0-r1": (NOW + 1800, "x")}, "views": {"t0-r1": view}, "now": NOW,
                      "ms": {"t0-r1": {"os_end": NOW + 600, "load_end": NOW + 900, "load_basis": "rows left"}},
                      "jss": {"t0-r1": {"phase": "running", "run_started": iso(NOW - 3000), "conductor_run": CR}},
                      "spec": {"jobs": [{"id": "t0-r1", "kind": "round", "round": 1}]}}
    steps = [{"key": "r1-TC-ING-01", "test": "TC-ING-01", "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-cs"]},
             {"key": "r1-TC-SER-01", "test": "TC-SER-01", "units": ["r1-TC-SER-01-os", "r1-TC-SER-01-cs"]}]
    us = {"r1-TC-ING-01-os": {"status": "running", "started_at": iso(NOW - 600)},
          "r1-TC-ING-01-cs": {"status": "running", "started_at": iso(NOW - 600)}}
    camp = {"jobs": [{"id": "t0-r1"}]}
    pub.add_schedules(camp, {"stacks": {"sx": {"runs": {CR: {"steps": steps, "unit_status": us}}}}})
    by = {r["unit"]: r for r in camp["jobs"][0]["schedule"]}
    assert by["r1-TC-ING-01-cs"]["system"] == "ch" and by["r1-TC-ING-01-cs"]["unit_system"] == "cs"
    assert by["r1-TC-ING-01-cs"]["system_label"] == "ClickHouse (ClickStack)"
    # ClickHouse (either schema) loads after OpenSearch: the ClickStack load ends at the measured load end
    assert by["r1-TC-ING-01-cs"]["end"] == P.iso(NOW + 900) and by["r1-TC-ING-01-os"]["end"] == P.iso(NOW + 600)
    assert "tier M" in by["r1-TC-SER-01-cs"]["basis"]
    w = S.typical_of({("TC-SER-01", "ch"): (60.0, "m")}, "TC-SER-01", "r1-TC-SER-01-cs")
    assert w == (60.0, "m")


NOW_mc_instance_reports = "2026-01-01T00:00:00Z"


IID = re.compile(r"\bi-[0-9a-f]{8,17}\b")


def _home(h: Path, cid: str, stack: str) -> Path:
    for d in ("state", "www"):
        (h / d).mkdir(parents=True, exist_ok=True)
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": cid, "jobs": {}, "events": [], "frozen": {}, "stacks": {stack: {}}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": NOW_mc_instance_reports, "jobs": [], "stacks": [], "alerts": []}))
    return h


def _report(h: Path, name: str, stack: str, body: str):
    d = h / "www" / "reports" / name
    d.mkdir(parents=True)
    (d / "index.html").write_text(body)
    (d / "campaign-report.json").write_text(json.dumps({"runs": [
        {"stack": stack, "path": "/x/runs/%s/conductor/%s-r1" % (stack, stack)}]}))


def _setup(tmp_path, instance_home=True):
    root = _home(tmp_path / "ctl", "rc", "s-rc")
    inst = root / "instances" / "ic" / "home"
    _report(root, "rc", "s-rc", "<html><p>root report</p></html>")
    _report(root, "same-name", "s-rc", "<html><p>root same-name</p></html>")
    if instance_home:
        _home(inst, "ic", "s-ic")
        _report(inst, "ic", "s-ic", _page())          # the full merged report with its EC2 host table
        _report(inst, "same-name", "s-ic", "<html><p>instance same-name</p></html>")
    (root / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": "rc", "home": str(root), "active": True, "last_poll_at": NOW_mc_instance_reports},
        {"id": "ic", "home": str(inst), "state_path": str(inst / "state" / "campaign-state.json"),
         "status_path": str(inst / "www" / "campaign-status.json"), "active": True, "last_poll_at": NOW_mc_instance_reports}],
        "leases": []}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(root), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    for p in list(mp.pubs.values()):
        p.host_names = lambda *a: []
    return mp, tmp_path / "out"


def _camp(out, k):
    return json.loads((out / k / "campaign.json").read_text())


def test_the_instance_full_report_keeps_its_ec2_host_table(tmp_path):
    mp, out = _setup(tmp_path)
    mp.cycle()
    body = (out / "ic" / "reports" / "merged-ic.html").read_text()
    assert set(IID.findall(body)) == set(IDS) and P.EC2_OPEN in body
    assert not IID.search(json.dumps(_camp(out, "ic")))


class FakeS3_mc_hub_publish:
    """An in-memory bucket: put/get/delete objects, list with a prefix (also through the paginator)."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objs=None):
        self.objs = dict(objs or {})
        self.puts, self.deletes = [], []

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append(Key)
        self.objs[Key] = Body if isinstance(Body, bytes) else Body.encode()

    def get_object(self, Bucket, Key):
        if Key not in self.objs:
            raise self.exceptions.NoSuchKey("NoSuchKey")
        return {"Body": types.SimpleNamespace(read=lambda: self.objs[Key])}

    def delete_object(self, Bucket, Key):
        self.deletes.append(Key)
        self.objs.pop(Key, None)

    def delete_objects(self, Bucket, Delete, **kw):
        for o in Delete["Objects"]:
            self.delete_object(Bucket, o["Key"])

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, **kw):
        keys = sorted(k for k in self.objs if k.startswith(Prefix))
        if Delimiter:
            cps = sorted({Prefix + k[len(Prefix):].split(Delimiter)[0] + Delimiter for k in keys
                          if Delimiter in k[len(Prefix):]})
            return {"CommonPrefixes": [{"Prefix": c} for c in cps],
                    "Contents": [{"Key": k, "Size": len(self.objs[k])} for k in keys if Delimiter not in k[len(Prefix):]]}
        return {"Contents": [{"Key": k, "Size": len(self.objs[k])} for k in keys], "KeyCount": len(keys)}

    def get_paginator(self, name):
        return types.SimpleNamespace(paginate=lambda **kw: [self.list_objects_v2(**kw)])


def home_mc_hub_publish(tmp_path, cid="c1", commands_s3=None, phase="running"):
    h = tmp_path / "home"
    for d in ("state", "www"):
        (h / d).mkdir(parents=True, exist_ok=True)
    st = {"campaign": cid, "created": "2026-01-01T00:00:00Z", "stacks": {}, "signals": {}, "events": [],
          "jobs": {"j1": {"kind": "round", "phase": phase, "history": []}}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": "2026-01-01T00:01:00Z", "jobs": [{"id": "j1", "phase": phase}],
         "stacks": [], "alerts": []}))
    (h / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": cid, "home": str(h), "active": True, "started_at": "2026-01-01T00:00:00Z"}], "leases": [
        {"stack": "r1", "leased_to": cid, "since": "2026-01-01T00:00:00Z"}]}))
    b = tmp_path / "bindings.yaml"
    d = {"home": str(h), "accounts": {"a": {"account_id": "000000000000", "profile": None}},
         "controller": {"account": "a"}, "stacks": {}}
    if commands_s3:
        d["commands_s3"] = commands_s3
    b.write_text(yaml.safe_dump(d))
    return b, h


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3_mc_hub_publish()
    monkeypatch.setattr(P.Publisher, "home_s3", lambda self: fake)
    for m in ("host_names",):
        monkeypatch.setattr(P.Publisher, m, lambda self, *a: [])
    for m in ("poll_domain", "poll_results"):
        monkeypatch.setattr(P.Publisher, m, lambda self, *a: None)
    return fake


def test_final_publish_marks_ended_and_closes_controls(tmp_path, s3):
    b, h = home_mc_hub_publish(tmp_path, commands_s3="s3://hubb/commands/d1-c1/")
    P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1").cycle()
    assert "data/d1-c1/controls.json" in s3.objs
    assert P.main(["--bindings", str(b), "--bucket", "hubb", "--out", str(tmp_path / "out"), "--deployment", "d1",
                   "--final"]) == 0
    idx = json.loads(s3.objs["data/index/d1.json"])
    row = idx["campaigns"][0]
    assert idx["final"] is True and row["status"] == "ended" and row["ended_at"] and row["controls"] is False
    assert "data/d1-c1/controls.json" not in s3.objs
    camp = json.loads(s3.objs["data/d1-c1/campaign.json"])
    assert camp["ended_at"] == row["ended_at"]


def test_clean_only_deletes_this_deployments_prefixes_and_nothing_else(tmp_path, s3):
    s3.objs.update({k: b"{}" for k in (
        "data/d1-c1/campaign.json", "data/d1-c1/reports/r.html", "data/d1-old/campaign.json",
        "data/d1-c1x/campaign.json",          # another key that starts with the same characters
        "data/d10-c1/campaign.json", "data/d2-c1/campaign.json", "data/campaigns.json", "app/index.html",
        "commands/d1-c1/1-x.json")})
    s3.objs["data/index/d1.json"] = json.dumps({"campaigns": [{"id": "d1-old"}, {"id": "d2-c1"}]}).encode()
    s3.objs["data/index/d2.json"] = json.dumps({"campaigns": [{"id": "d2-c1"}]}).encode()
    b, h = home_mc_hub_publish(tmp_path)
    rc = P.main(["--bindings", str(b), "--bucket", "hubb", "--deployment", "d1", "--clean-only"])
    assert rc == 0
    gone = {"data/d1-c1/campaign.json", "data/d1-c1/reports/r.html", "data/d1-old/campaign.json", "data/index/d1.json"}
    assert gone.isdisjoint(s3.objs)
    for k in ("data/d1-c1x/campaign.json", "data/d10-c1/campaign.json", "data/d2-c1/campaign.json",
              "data/campaigns.json", "app/index.html", "commands/d1-c1/1-x.json", "data/index/d2.json"):
        assert k in s3.objs, k
    assert set(s3.deletes) == gone


def test_empty_explain_is_rebuilt_at_once_not_hourly(tmp_path, monkeypatch):
    """The 2026-11-09 case: explain.json cut to 0 bytes by a full disk stayed empty, because the next cycles found
    the content unchanged and the explanations are rebuilt only hourly."""
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    for n in ("host_names", "poll_domain", "poll_results"):
        monkeypatch.setattr(p, n, lambda *a: [] if n == "host_names" else None)
    built = []

    def explain_doc(spec):
        built.append(1)
        return {"tests": {"TC-X": {}}, "missing": [{"test": "TC-Y", "plan": "plans/p.yaml", "lacks": ["why"]}]}
    monkeypatch.setattr(p, "explain_doc", explain_doc)
    p.cycle()
    f = tmp_path / "out" / "explain.json"
    assert json.loads(f.read_text())["tests"] and len(built) == 1
    p.cycle()
    assert len(built) == 1                            # hourly while the file is good
    f.write_text("")
    p.cycle()
    assert len(built) == 2 and json.loads(f.read_text())["tests"]
    camp = json.loads((tmp_path / "out" / "campaign.json").read_text())
    assert camp["explain_missing"][0]["test"] == "TC-Y"
    f.write_text("")
    p.cycle()                                         # rebuilt and written again in the same cycle
    assert json.loads((tmp_path / "out" / "campaign.json").read_text())["explain_state"]["ok"] is True

    def broken(spec):
        raise RuntimeError("plan reader failed")
    monkeypatch.setattr(p, "explain_doc", broken)
    p._explain_at = 0.0
    r = p.cycle()
    assert any(e.startswith("explain:") for e in r["errors"]) and p._explain_at == 0.0   # retried next cycle


NOW_mc_recovery = 1_900_000_000.0


def _job(phase="halted", **kw):
    return dict({"phase": phase, "conductor": {"steps": 20, "steps_done": 16}}, **kw)


def _rec(**kw):
    return dict({"stack": "sa", "run": "sa-r1", "reason": "rerun after a client fault", "updated": iso(NOW_mc_recovery - 60),
                 "reachable": True, "last_seen": iso(NOW_mc_recovery - 60),
                 "units": [{"unit": "r1-TC-AA-01-os", "attempt": "a2", "state": "running",
                            "started_at": iso(NOW_mc_recovery - 600)},
                           {"unit": "r1-TC-AA-01-ch", "attempt": "a2", "state": "done",
                            "started_at": iso(NOW_mc_recovery - 600), "ended_at": iso(NOW_mc_recovery - 120)}],
                 "resume": None}, **kw)


def test_a_recovering_job_still_holds_its_stack_for_the_stack_wait():
    """A halted job that is recovering keeps its stack and releases it at its chained ETA: a queued job waits for
    it, not for a later one."""
    now = NOW_mc_recovery
    views = [{"id": "a", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0},
             {"id": "b", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0},
             {"id": "c", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0}]
    jss = {"a": {"phase": "running", "run_started": iso(now - 3600)}, "b": _job(), "c": {"phase": "queued"}}
    cs.add_recovery(views[1], jss["b"], cs.recovery_view(jss["b"], _rec(), now), now)
    etas, vs = cs.campaign_etas(views, jss, now, stacks={k: {"pool": "p", "teardown": True} for k in "abc"})
    assert vs[2]["slot_after"] == "b" and etas["b"][0] < etas["a"][0]


ACCT = "123456789012"


MASKED = "arn:aws:es:us-west-2:<account>:domain/obench-sx"


IID_d191_publisher = "i-%s" % "0123456789abcdef0"                                       # a placeholder instance id


def test_the_report_side_keeps_account_ids_and_fills_what_a_capture_masked():
    from obench import redact
    assert redact.scrub({"account": ACCT, ACCT: "arn:aws:iam::%s:role/x" % ACCT}, [ACCT]) == {
        "account": ACCT, ACCT: "arn:aws:iam::%s:role/x" % ACCT}
    env = {"account": ACCT, "region": "us-west-2", "bucket": "obench-data-sx-%s" % ACCT,
           "os": {"domain": "obench-sx"}, "ch": {"hosts": [{"instance_id": IID_d191_publisher}]},
           "role": "arn:aws:iam::%s:role/obench-sx" % ACCT}
    f = redact.fills(env)
    old = ("domain %s in s3://obench-data-sx-<account>/runs, host arn:aws:ec2:us-west-2:<account>:instance/"
           + IID_d191_publisher + ", role arn:aws:iam::<account>:role/obench-sx; other arn:aws:iam::<account>:role/else; "
           "account <account>") % MASKED
    got = redact.scrub_str(old, f)
    assert ("arn:aws:es:us-west-2:%s:domain/obench-sx" % ACCT) in got and ("obench-data-sx-%s/" % ACCT) in got
    assert ("arn:aws:ec2:us-west-2:%s:instance/%s" % (ACCT, IID_d191_publisher)) in got
    assert ("arn:aws:iam::%s:role/obench-sx" % ACCT) in got
    assert got.endswith("other arn:aws:iam::<account>:role/else; account <account>")     # no recorded source: kept
    assert redact.scrub_str(old, [ACCT]) == old                                # an id alone fills nothing
    assert redact.fills({"account": ACCT, "region": "us-west-2", "os": {"domain": "ext", "external": True}}) == {}


# fake ids: the zero-padded shape of an instance id, never a real one
IDS = ["i-00000000000000c0%d" % k for k in (1, 2, 3)] + ["i-00000000000000c1a", "i-00000000000000c1b"]


def _hosts_env(ids=IDS):
    return {"region": "us-west-2", "az": "us-west-2a", "az_id": "usw2-az1",
            "ch": {"count": 3, "instance_type": "r8g.4xlarge",
                   "hosts": [{"name": "ch-%d" % (k + 1), "instance_id": i, "instance_type": "r8g.4xlarge",
                              "private_ip": "10.0.0.%d" % (k + 1), "private_dns": "ip-10-0-0-%d.x.internal" % (k + 1)}
                             for k, i in enumerate(ids[:3])]},
            "clients": [{"name": "cli-%s" % c, "instance_id": i, "instance_type": "c7g.8xlarge",
                         "private_ip": "10.0.1.%d" % k} for k, (c, i) in enumerate(zip("ab", ids[3:]))],
            "client_spec": {"count": 2, "instance_type": "c7g.8xlarge", "root_gb": 400},
            "resources": {"instances": list(ids)}}


def _page(extra_in="", extra_out="", env=None):
    rows = envinfo.ec2_rows("r1", envinfo.ec2_hosts(env or _hosts_env()))
    t = envinfo.ec2_html(rows).replace("</table>", extra_in + "</table>")
    return "<html><body><h2>Systems</h2><p>%s</p>%s<p>after</p></body></html>" % (extra_out, t)


ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ D-192: the installed publisher
STUB_BOTO3 = r'''
"""A local stand-in for boto3 in the installed-publisher test: S3 reads from FAKE_S3/<bucket>/<key>, writes there."""
import datetime as _dt
import hashlib as _h
import os as _os

_ROOT = _os.environ["FAKE_S3"]


class _Body:
    def __init__(self, b):
        self.b = b

    def read(self, *a):
        return self.b


class _S3:
    def _objs(self, bucket, prefix):
        base = _os.path.join(_ROOT, bucket)
        for d, _, fs in _os.walk(base):
            for f in fs:
                k = _os.path.relpath(_os.path.join(d, f), base)
                if k.startswith(prefix):
                    p = _os.path.join(base, k)
                    b = open(p, "rb").read()
                    yield {"Key": k, "Size": len(b), "ETag": _h.md5(b).hexdigest(),
                           "LastModified": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)}

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, **kw):
        return {"Contents": [o for o in self._objs(Bucket, Prefix)
                             if not (Delimiter and Delimiter in o["Key"][len(Prefix):])]}

    def get_paginator(self, name):
        s3 = self
        return type("P", (), {"paginate": lambda self, **kw: [s3.list_objects_v2(**kw)]})()

    def get_object(self, Bucket, Key, **kw):
        p = _os.path.join(_ROOT, Bucket, Key)
        if not _os.path.isfile(p):
            raise KeyError(Key)
        return {"Body": _Body(open(p, "rb").read())}

    def head_object(self, Bucket, Key, **kw):
        return {"ContentLength": len(self.get_object(Bucket, Key)["Body"].read())}

    def put_object(self, Bucket, Key, Body=b"", **kw):
        p = _os.path.join(_ROOT, Bucket, Key)
        _os.makedirs(_os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(Body if isinstance(Body, bytes) else Body.encode())
        return {}

    def delete_object(self, Bucket, Key, **kw):
        return {}


class Session:
    def __init__(self, profile_name=None, region_name=None):
        pass

    def client(self, name, **kw):
        if name == "s3":
            return _S3()
        raise RuntimeError("no %s in this test" % name)
'''


# publisher-install.sh's commands: the file ones write under a temporary root instead of /opt/obench-mc and read the
# staged files instead of /tmp/obench-mc-*; the system ones (sudo tee of a unit, systemctl, aws) are recorded only
WRAP = """#!/bin/bash
a=(); for x in "$@"; do x=${x//\\/opt\\/obench-mc/$ROOT_D}; a+=("${x//\\/tmp\\/obench-mc-/$STAGE/obench-mc-}"); done
exec %s "${a[@]}"
"""


SUDO = """#!/bin/bash
echo "sudo $*" >> "$LOG"
if [ "$1" = tee ]; then echo "TEE $2" >> "$LOG"; cat >> "$LOG"; exit 0; fi
if [ "$1" = mkdir ]; then shift; exec "$BIN/mkdir" "$@"; fi
exit 0
"""


NOOP = """#!/bin/bash
echo "$(basename "$0") $*" >> "$LOG"
[ "$(basename "$0")" = id ] && echo ubuntu
[ "$(basename "$0")" = systemctl ] && [ "$1" = is-active ] && echo active
exit 0
"""


def _staged(stage: Path, tmp: Path):
    """The files deploy/mc-up.sh copies to /tmp/obench-mc-* on the controller, made as mc-up.sh makes them."""
    lines = re.findall(r'^"\$\{SCP\[@\]\}" (\S+) "\$HOST":/tmp/(obench-mc-\S+)$', (ROOT / "deploy" / "mc-up.sh")
                       .read_text(), re.M)
    assert lines
    for src, name in lines:
        if src == '"$APP"':
            (tmp / "app").mkdir()
            (tmp / "app" / "index.html").write_text("<html></html>")
            with tarfile.open(stage / name, "w:gz") as t:
                t.add(tmp / "app" / "index.html", "index.html")
        elif src == '"$T/explain-static.json"':
            (stage / name).write_text("{}")
        elif src == '"$T/obench-mc-lib.tgz"':
            subprocess.run([sys.executable, str(ROOT / "tools" / "mc_publisher_lib.py"), str(stage / name)],
                           check=True, capture_output=True)
        else:
            assert src.startswith("harness/"), src
            shutil.copy(ROOT / src, stage / name)
    return [n for _, n in lines]


def _campaign(tmp: Path, s3: Path) -> Path:
    """A campaign whose stack is down and whose archived round has a TC-CAL-02 result and a TC-ING-01 unit that
    failed with failed merges recorded (D-179)."""
    h = tmp / "home"
    for d in ("state", "www", "stacks/sx"):
        (h / d).mkdir(parents=True)
    job = {"kind": "round", "phase": "done", "run": "sx", "stack": "X", "account": "a", "conductor_run": "sx-r1",
           "conductor": {"rounds": {"1": [1, 2]}, "state": "reported", "steps": 2, "steps_done": 2}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": "c1", "jobs": {"j1": job}, "events": [], "stacks": {}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": "c1", "checked": "2026-01-01T02:00:00Z", "jobs": [{"id": "j1", "phase": "done"}],
         "stacks": [{"run": "sx", "down": "2026-01-01T02:00:00Z"}]}))
    (h / "stacks" / "sx" / "env.json").write_text(json.dumps({"run_id": "sx", "bucket": "b", "data_bucket": "b"}))
    steps = [{"key": "r1-TC-ING-01", "test": "TC-ING-01", "round": 1, "type": "ingest", "status": "failed",
              "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:30:00Z", "units": ["r1-TC-ING-01-os"],
              "units_result": [{"unit": "r1-TC-ING-01-os", "status": "failed", "error": "load failed"}]},
             {"key": "r1-TC-CAL-02", "test": "TC-CAL-02", "round": 1, "type": "serial", "status": "done",
              "started": "2026-01-01T00:31:00Z", "ended": "2026-01-01T00:40:00Z", "units": ["r1-TC-CAL-02-os"],
              "units_result": [{"unit": "r1-TC-CAL-02-os", "status": "done", "error": None}]}]
    pre = s3 / "b" / "runs" / "sx" / "conductor" / "sx-r1"
    (pre / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (pre / "r1-TC-CAL-02-os" / "a1").mkdir(parents=True)
    (pre / "state.json").write_text(json.dumps({"state": "reported", "steps": steps}))
    (pre / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"kind": "unit_start", "unit": "r1-TC-ING-01-os", "ts": "2026-01-01T00:00:00Z"},
        {"kind": "unit_end", "unit": "r1-TC-ING-01-os", "ts": "2026-01-01T00:30:00Z", "status": "failed"},
        {"kind": "unit_start", "unit": "r1-TC-CAL-02-os", "ts": "2026-01-01T00:31:00Z"},
        {"kind": "unit_end", "unit": "r1-TC-CAL-02-os", "ts": "2026-01-01T00:40:00Z", "status": "done"})))
    mf = {"obench-logs-r1": {"failed": 3, "total": 10811, "share_pct": 0.0277, "segments": 138}}
    (pre / "r1-TC-ING-01-os" / "a1" / "result.json").write_text(json.dumps(
        {"status": "failed", "error": "load failed", "merge_failures": mf, "rows": 10, "targets": {}}))
    cal = {"kinds": {"frontend": {"p50": 1.5, "n": 10, "errors": 0}, "engine": {"p50": 2.0, "n": 10},
                     "pull_unique": {"p50": 4.0, "n": 10}},
           "differences": {"engine_minus_frontend_p50_ms": 0.5, "pull_unique_minus_engine_p50_ms": 2.0},
           "status": "done"}
    (pre / "r1-TC-CAL-02-os" / "a1" / "result.json").write_text(json.dumps(cal))
    b = tmp / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b, mf, cal


def test_the_installed_publisher_runs_as_its_unit_runs_it(tmp_path):
    """publisher-install.sh, with its file commands writing into a temporary root, then one cycle of the publisher
    exactly as the systemd unit starts it (plus --once): the TC-CAL-02 line and the failed merges are published, and
    no cycle error (before D-191: ImportError, attempted relative import with no known parent package)."""
    root, stage, bin_ = (tmp_path / x for x in ("opt", "stage", "bin"))
    for d in (root, stage, bin_):
        d.mkdir()
    names = _staged(stage, tmp_path)
    for n in ("install", "tar", "mkdir", "mv", "rm", "find"):
        assert shutil.which(n), n
        (bin_ / n).write_text(WRAP % shutil.which(n))
    (bin_ / "sudo").write_text(SUDO)
    for n in ("systemctl", "aws", "sleep", "id", "venv-python"):    # venv-python: the unit's $PY (not run here)
        (bin_ / n).write_text(NOOP)
    for f in bin_.iterdir():
        f.chmod(0o755)
    py = bin_ / "venv-python"
    log = tmp_path / "install.log"
    env = dict(os.environ, PATH="%s:%s" % (bin_, os.environ["PATH"]), LOG=str(log), ROOT_D=str(root / "obench-mc"),
               STAGE=str(stage), BIN=str(bin_))
    b, mf, cal = _campaign(tmp_path, tmp_path / "s3")
    r = subprocess.run(["bash", str(ROOT / "infra" / "mission-control" / "publisher-install.sh"), "mcb", str(b),
                        str(py)], env=env, capture_output=True, text=True, cwd=str(tmp_path))
    assert r.returncode == 0 and "PUBLISHER=ok" in r.stdout, r.stdout + r.stderr
    d = root / "obench-mc"
    assert sorted(p.name for p in stage.iterdir() if p.name in names) == []     # every staged file was consumed
    assert (d / "obench_mc_lib" / "report" / "floor.py").is_file() and (d / "obench_mc_lib" / "mergefail.py").is_file()
    unit = log.read_text().split("TEE /etc/systemd/system/obench-mc-publisher.service")[1]
    cmd = re.search(r"^ExecStart=(.+)$", unit, re.M).group(1).replace("/opt/obench-mc", str(d)).split()
    assert cmd[0] == str(py)
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "boto3.py").write_text(STUB_BOTO3)
    # the unit's environment: no PYTHONPATH but the boto3 stand-in, working directory /
    penv = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(stub), "FAKE_S3": str(tmp_path / "s3")}
    r = subprocess.run([sys.executable] + cmd[1:] + ["--once"], env=penv, capture_output=True, text=True, cwd="/",
                       timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    camp = json.loads((d / "out" / "c1" / "campaign.json").read_text())
    assert camp["publisher"]["errors"] == [], camp["publisher"]["errors"]
    res = json.dumps(json.loads((d / "out" / "c1" / "results.json").read_text()))
    assert json.dumps(floor.line(cal))[1:-1] in res                       # D-181: the floor line, from obench_mc_lib
    assert json.dumps(P.redact_text(mergefail.mc_line(mf)))[1:-1] in res  # D-179: in the TC-ING-01 unit's line
    fails = json.loads((d / "out" / "c1" / "failures.json").read_text())
    rec = [x for x in fails["records"] if x["unit"] == "r1-TC-ING-01-os"]
    assert rec and P.redact_text(mergefail.mc_line(mf)) in rec[0]["cause"]
    assert "ImportError" not in r.stdout

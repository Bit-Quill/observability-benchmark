# SPDX-License-Identifier: Apache-2.0
"""Mission Control has two sides, OpenSearch and ClickHouse. A ClickStack unit (-cs, the ClickStack schema on the
ClickHouse cluster) is on the ClickHouse side wherever the publisher derives a test, a system or a side: the archived
units, the unit status of a run and of a part, the failure records and the per-unit schedule. Synthetic values only."""
import datetime
import json
import time

import yaml

from obench.campaign import status as S
from obench.mc import publish as P

from test_mc_failures import FakeS3

NOW = time.time()
CR = "sx-r1-a1"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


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


def test_unit_ids_map_clickstack_to_the_clickhouse_side():
    assert P.unit_parts("runs/r/conductor/c/r1-TC-SER-01-cs/a1/result.json") == ("r1", "TC-SER-01", "ch", "a1")
    assert P.unit_key_parts("runs/r/conductor/c/r1-TC-SER-01-cs/a1/result.json") == ("r1", "TC-SER-01", "cs", "a1")
    assert P.unit_parts("runs/r/conductor/c/r1-TC-VAL-01-both/a1/result.json")[2] == "both"
    assert S.unit_side("r1-TC-ING-01-cs") == "ch" and S.unit_side("r1-TC-ING-01-os") == "os"
    assert S.unit_system("r1-TC-ING-01-cs") == "cs"
    assert S.SYSTEM_LABEL["cs"] == "ClickHouse (ClickStack)"


def test_published_documents_put_every_clickstack_unit_on_the_clickhouse_side(tmp_path):
    pub, st, status = setup(tmp_path)
    res = pub.results_doc(st, status)
    sx = res["stacks"]["sx"]
    units = {"r%s-%s-%s" % (str(u["round"]).lstrip("r"), u["test"], u["system"]): u for u in sx["units"]}
    assert set(units) == set(STATUS)
    for k, u in units.items():
        assert u["side"] == {"os": "os", "cs": "ch", "both": "both"}[k.rsplit("-", 1)[1]], k
    assert units["r1-TC-SER-01-cs"]["system_label"] == "ClickHouse (ClickStack)"
    us = sx["runs"][CR]["unit_status"]
    assert all(v["side"] == "ch" for k, v in us.items() if k.endswith("-cs"))
    assert us["r1-TC-VAL-01-both"]["side"] == "both"
    # the archived error of the ClickStack unit reaches its unit status (archive keyed by the unit's own suffix)
    assert us["r1-TC-SER-01-cs"]["status"] == "failed" and "ClickStack backend" in us["r1-TC-SER-01-cs"]["reason"]
    stacks = {"sx": {"account": "a", "env": {"bucket": "b", "data_bucket": "b"}, "jobs": ["t0-r1"], "down": None}}
    fd = pub.failures_doc(st, res, stacks)
    rec = [r for r in fd["records"] if r["unit"] == "r1-TC-SER-01-cs"]
    assert len(rec) == 1 and rec[0]["side"] == "ch" and rec[0]["system"] == "cs" and rec[0]["test"] == "TC-SER-01"
    assert rec[0]["system_label"] == "ClickHouse (ClickStack)"
    assert not any(r["side"] not in ("os", "ch", "both") for r in fd["records"])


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

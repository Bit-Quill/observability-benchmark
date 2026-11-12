# SPDX-License-Identifier: Apache-2.0
"""failures.json: one record per attempt that did not end done, current and superseded, with the error, the gates not
passed, the sweep step reached, a filtered log tail and the run that superseded it; every text scrubbed. Synthetic
values only (no run figures, stack names or account ids)."""
import json

from obench.mc import failures as F
from obench.mc import publish as P

import test_mc_postplan as PP

MAIN, OLD, TP2 = PP.MAIN, PP.OLD, PP.TP2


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
    pub, st, status = PP.setup(tmp_path)
    fake = FakeS3(unit_files(err_extra))
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    results = pub.results_doc(st, status)
    stacks = {"sx": {"account": "a", "env": {"bucket": "b", "data_bucket": "b"}, "jobs": ["t0-r2"], "down": None}}
    return pub, st, results, stacks


def test_main_run_error_superseded_by_running_postplan(tmp_path):
    pub, st, results, stacks = build(tmp_path)
    doc = pub.failures_doc(st, results, stacks)
    recs = [r for r in doc["records"] if r["unit"] == "r2-TC-CON-04-ch" and r["conductor_run"] == MAIN]
    assert len(recs) == 1
    r = recs[0]
    assert r["status"] == "failed" and r["counts"] is False and r["run_kind"] == "main"
    assert r["superseded_by"]["conductor_run"] == TP2 and r["superseded_by"]["decision"] == "D-80"
    assert r["superseded_by"]["running"] is True
    # the conductor's own error (state.json units_result) wins over result.json's
    assert r["error_class"] == "TimeoutExpired" and r["error"] == "TimeoutExpired: Command 'x' timed out after 10.0 seconds"
    g = r["gates_failed"]
    assert [x["id"] for x in g] == ["G-06"] and g[0]["measured"] == 2500.0 and g[0]["limit"] == 5
    assert g[0]["measured_at"] == "40%" and g[0]["unit"] == "ms"
    assert r["sweep"]["last_step"]["label"] == "40%" and r["sweep"]["running_step"] == "55%"
    assert r["cause"] == "failed: TimeoutExpired: Command 'x' timed out after 10.0 seconds"
    real = ("TimeoutExpired: Command '['/v/python', '-m', 'obench.drivers.olproc', 'worker', '/r/olproc/spec-045-00.json']' "
            "timed out after 844.0 seconds")
    assert P.short_cause("failed", real, [], r["sweep"]) == "failed: driver worker timed out after 844 s at step 55%"
    assert any("Traceback" in x for x in r["log_tail"]) and not any("INFO fine" in x for x in r["log_tail"])
    assert r["evidence"] == "runs/sx/conductor/%s/r2-TC-CON-04-ch/a1/" % MAIN
    # hold and peak on CH failed because CON-04 had no result: their own reason, superseded too
    hold = next(x for x in doc["records"] if x["unit"] == "r2-TC-HOLD-01-ch")
    assert "no knee to hold" in hold["error"] and hold["error_class"] == "D-77" and not hold["counts"]
    # nothing counts: the running post-plan has no failure, every main-run failure is superseded
    assert doc["counts"]["current"] == 0 and doc["counts"]["superseded"] == 3
    kinds = {x["conductor_run"]: x["kind"] for x in doc["runs"]}
    assert kinds == {OLD: "post_superseded", MAIN: "main", TP2: "current"}


def test_every_text_is_scrubbed_and_the_document_passes_the_denylist(tmp_path):
    pub, st, results, stacks = build(tmp_path, err_extra=" on " + SECRETISH)
    doc = pub.failures_doc(st, results, stacks)
    body = json.dumps(doc)
    for bad in ("ip-10-1-2-3", "ip-10-1-2-4", "ip-10-9-9-9", "compute.internal", "AKIAABCDEFGHIJKLMNOP", "hunter2",
                "arn:aws", "123456789012", "10.1.2.3"):
        assert bad not in body, bad
    assert not P.denied(body)
    pub.put("failures", doc)               # the publisher's own write path accepts it
    assert (pub.out / "failures.json").exists()


def test_denylist_catches_host_names_inside_file_names():
    assert P.denied('{"x":"ch_merges_ip-10-0-0-1.parquet"}')
    assert P.deny_scrub({"x": "ch_merges_ip-10-0-0-1.parquet"})["x"] == P.REDACTED


def test_size_cap_drops_log_tails_first(tmp_path, monkeypatch):
    pub, st, results, stacks = build(tmp_path)
    full = pub.failures_doc(st, results, stacks)
    monkeypatch.setattr(F, "FAILURES_CAP", len(json.dumps(full)) - 10)
    doc = pub.failures_doc(st, results, stacks)
    assert any(r.get("log_tail_dropped") for r in doc["records"]) and len(doc["records"]) == len(full["records"])


def test_error_text_is_capped():
    assert len(P.redact_text("x" * 10000)[:P.ERROR_CAP]) == 4096
    assert P.error_class("D-77 not saturated: x") == "D-77" and P.error_class(None) is None


def test_serial_summary_publishes_the_percentiles_the_result_has():
    # shape of a TC-SER-01 result.json: summary p50/p90/p99, n measured samples, no p95 (synthetic values)
    hot = [10.0 + i / 10 for i in range(20)]
    res = {"status": "ok", "queries": {"QA1": {"errors": 0, "hot": hot, "warmup": [9.0] * 5,
                                               "summary": {"n": 20, "p50": 11.0, "p90": 11.8, "p99": 11.9,
                                                           "median": 11.0, "max": 11.9, "min": 10.0, "mean": 11.0}}}}
    q = P.serial_summary(res)["QA1"]
    assert q == {"p50": 11.0, "p90": 11.8, "p99": 11.9, "max": 11.9, "n": 20, "errors": 0}
    assert "p95" not in q                     # the panel shows only the percentiles the result has


def test_retried_unit_without_an_end_is_stopped_not_the_first_attempts_outcome():
    # attempt a1 failed, attempt a2 started and the run ended (aborted or halted) before a2 ended
    ev = [{"kind": "unit_start", "unit": "r1-TC-X-01-os", "ts": "2026-01-01T00:00:00Z", "attempt_dir": "u/a1"},
          {"kind": "unit_end", "unit": "r1-TC-X-01-os", "status": "failed", "ts": "2026-01-01T00:10:00Z",
           "gates_failed": ["G-07"]},
          {"kind": "unit_start", "unit": "r1-TC-X-01-os", "ts": "2026-01-01T00:20:00Z", "attempt_dir": "u/a2"}]
    st = {"steps": [{"key": "r1-TC-X-01", "type": "serial", "units": ["r1-TC-X-01-os"],
                     "units_result": [{"unit": "r1-TC-X-01-os", "status": "failed", "error": "a1 error"}]}]}
    r = P.unit_status_from_archive(st, ev)["r1-TC-X-01-os"]
    assert r["status"] == "stopped" and r["attempt"] == "a2" and r["started_at"] == "2026-01-01T00:20:00Z"
    assert "ended_at" not in r and "error" not in r and not r.get("gates_failed")
    assert r["step"] == "r1-TC-X-01"
    # the second attempt ended: its own outcome
    ev.append({"kind": "unit_end", "unit": "r1-TC-X-01-os", "status": "done", "ts": "2026-01-01T00:30:00Z"})
    r = P.unit_status_from_archive(st, ev)["r1-TC-X-01-os"]
    assert r["status"] == "done" and r["ended_at"] == "2026-01-01T00:30:00Z"

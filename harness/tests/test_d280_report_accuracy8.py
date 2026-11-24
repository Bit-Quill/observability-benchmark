# SPDX-License-Identifier: Apache-2.0
"""D-280..D-284: the eighth round of report accuracy fixes. The comparison's cluster settings say which settings the
benchmark set per campaign and count a value known for one campaign apart (D-280); the domain configuration never
prints n/a for an engine mode or use case G-01's reading lacks (D-281); a stopped load's cause names bulks that got
no HTTP answer as such, ends its window at the last recorded error, and calls a client stopped by another client's
abort aborted (D-282); the comparison's load line names every load error (D-283); the campaign labels say which domain
each is (D-284). Made-up values only."""
import json
import pathlib

import pytest

from obench.campaign import campreport
from obench.qualify import osinfo
from obench.report import clustersettings as cs, compare as C, osident

ROOT = pathlib.Path(__file__).resolve().parents[2]
PIN = "9203d5d71691f3bbb7a5bdae3fa821cf4328c451f9718246edeabef2b6572896"


# ------------------------------------------------------------------ D-280 cluster settings on the comparison

def _doc(rid, sf=None, rec=None):
    return {"runs": [{"run_id": rid, "rounds": [1]}], "systems": dict(
        {"os_identity": {rid: {"os_version": "3.9.0"}}},
        **({"schemas": {"schema_files": sf}} if sf is not None else {}),
        **({"os_cluster_settings": {rid: rec}} if rec is not None else {}))}


def _run(rid, sf=None, rec=None):
    d = _doc(rid, sf, rec)
    return {"cluster_settings": C.cluster_settings(d), "benchmark_settings": C.benchmark_settings(d)}


NEW = {"recorded_by": cs.NEW, "settings": {"search.concurrent.max_slice_count": {"value": "16", "source": "persistent"},
                                           "analytics.query.distributed_engine": {"value": "true",
                                                                                  "source": "persistent"}}}


def test_which_settings_the_benchmark_set_comes_from_the_recorded_schema_files():
    # D-286: a tree without the file names none only where the G-14 record's form shows such a tree
    assert C.benchmark_settings(_doc("r", {"opensearch/x.json": "ab"}, NEW))["set"] == {}
    assert "none" in C.benchmark_settings(_doc("r", {"opensearch/x.json": "ab"}, NEW))["text"]
    assert C.benchmark_settings(_doc("r", {"opensearch/x.json": "ab"}))["set"] is None
    b = C.benchmark_settings(_doc("r", {C.PIN_FILE: PIN}))
    assert b["set"] == {"search.concurrent.max_slice_count": {"value": 8, "source": "persistent"}}
    assert b["text"].startswith("search.concurrent.max_slice_count: 8 (persistent) at prepare, checked by G-14")
    u = C.benchmark_settings(_doc("r", {C.PIN_FILE: "f" * 64}))
    assert u["set"] is None and "not known to this code" in u["text"]
    assert C.benchmark_settings(_doc("r"))["recorded"] is False
    # the pinned content is the one the repository held (git log -- schemas/opensearch/cluster-settings.json)
    assert json.loads('{"persistent": {"search.concurrent.max_slice_count": 8}}') == C.PIN_FILES[PIN]


def test_differs_only_where_two_campaigns_have_a_value():
    runs = [_run("p", {"opensearch/x.json": "ab"}, NEW)] + [_run("f%d" % i, {C.PIN_FILE: PIN}) for i in range(3)]
    rows = {x["key"]: x for x in C.cluster_settings_diff(runs)}
    ms = rows["search.concurrent.max_slice_count"]
    assert ms["values"] == ["16 (persistent)"] + ["8 (persistent, set by the benchmark, D-133)"] * 3
    assert ms["differs"] and ms["known"] == 4 and not ms["one_only"]
    de = rows["analytics.query.distributed_engine"]
    assert de["values"] == ["true (persistent)"] + ["not recorded"] * 3 and de["one_only"] and not de["differs"]
    # the same value, set by the benchmark on one and read by G-14 on the other: not a difference
    same = C.cluster_settings_diff([_run("a", {C.PIN_FILE: PIN}), _run("b", {}, {"recorded_by": cs.NEW, "settings": {
        "search.concurrent.max_slice_count": {"value": 8, "source": "persistent"}}})])
    assert not same[0]["differs"] and same[0]["known"] == 2


def test_the_view_states_the_settings_per_campaign_and_the_limits_name_the_difference():
    js = (ROOT / "mission-control" / "src" / "compare-view.js").read_text()
    assert "The benchmark sets none of these settings (D-270)" not in js
    assert "Settings the benchmark itself set, per campaign" in js and "one campaign only" in js
    assert "The cluster setting ${x.key} differs" in js and "not set by the benchmark" in js
    ts = (ROOT / "mission-control" / "src" / "compare.ts").read_text()
    assert PIN in ts and "benchmarkSettings" in ts and "one_only" in ts


def test_a_merged_page_with_a_run_before_d271_does_not_say_none_was_set():
    old = {"recorded_by": cs.OLD,
           "settings": {"search.concurrent.max_slice_count": {"value": 8, "source": "persistent"}}}
    h = cs.html({"run-old": old})
    assert "The benchmark sets none" not in h and "a run before it can have set one" in h
    assert "The benchmark sets none of these settings (D-270)" in cs.html({"run-new": NEW})


# ------------------------------------------------------------------ D-281 engine mode and use case

def test_engine_mode_and_use_case_from_the_deploy_when_g01_lacks_them(tmp_path):
    ds = {"ARN": "arn:aws:es:eu-west-1:123456789012:domain/d1", "EngineVersion": "OpenSearch_3.9",
          "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3}}
    g = osinfo.domain_config(ds)                       # an SDK that does not know the fields: both None
    dep = dict(g, engine_mode="OPTIMIZED", use_case="OBSERVABILITY")
    run = tmp_path / "run"
    (run / "compat").mkdir(parents=True)
    (run / "compat" / "g01.json").write_text(json.dumps({"os_identity": {"config": g}}))
    i = osident.identity(str(run), {"os": {"domain": "d1", "domain_config": dep}})
    assert "engine mode OPTIMIZED, use case OBSERVABILITY" in i["domain_config"]
    assert i["domain_config_source"] == ("%s; engine mode and use case from %s: G-01's answer lacks them" % (
        osident.SRC_CFG_G01, osident.SRC_CFG_DEPLOY))
    i = osident.identity(str(run), {"os": {"domain": "d1"}})
    assert "engine mode not recorded, use case not recorded" in i["domain_config"] and "n/a, use" not in \
        i["domain_config"] and i["domain_config_source"] == osident.SRC_CFG_G01


# ------------------------------------------------------------------ D-282 the cause of a stopped load

NOANS = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


def _ls(worker_a, worker_b, groups, acked_a=None, acked_b=None):
    le = {"targets": {"obench-logs-r1": {"groups": groups, "requests": [
        {"started_utc": "2026-01-01T00:10:02.108Z"}, {"started_utc": "2026-01-01T00:10:04.648Z"}]}}}
    return campreport.load_summary({"cli-a": {"worker": worker_a, "acked": acked_a},
                                    "cli-b": {"worker": worker_b, "acked": acked_b}}, le)


WA = {"files": 4, "t1": 1767226209.6, "per_file": [
    {"target": "logs", "file": "p1", "bulk": 154, "docs": 7231, "status": 0, "reason": NOANS,
     "error": "AmbiguousBulkError: obench-logs-r1: bulk of 7231 documents answered 0; its outcome cannot be checked "
              "without a row id (unresolved)"},
    {"target": "logs", "file": "p2", "bulk": 150, "docs": 7200, "status": 0, "reason": NOANS,
     "error": "AmbiguousBulkError: obench-logs-r1: bulk of 7200 documents answered 0; (unresolved)"},
    {"target": "logs", "file": "p3", "bulk": 12, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another file of this client could not be resolved exactly"},
    {"target": "logs", "file": "p4", "bulk": 0, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another file of this client could not be resolved exactly"}]}
WB = {"files": 2, "t1": 1767226209.9, "per_file": [
    {"target": "spans", "file": "s1", "bulk": 154, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another client of this load could not be resolved exactly (client "
              "cli-a: p1)"},
    {"target": "spans", "file": "s2", "bulk": 0, "aborted": True, "error": "AmbiguousBulkError: load aborted: another "
     "client of this load could not be resolved exactly (client cli-a: p1)"}]}
NOANS_GROUP = [{"kind": "bulk", "status": "no response", "type": "RemoteDisconnected", "count": 2, "unresolved": 2,
                "first": "2026-01-01T00:10:02.108Z", "last": "2026-01-01T00:10:04.648Z"}]


def test_bulks_without_an_answer_and_a_client_aborted_by_the_other():
    ls = _ls(WA, WB, NOANS_GROUP, {"rows": 300, "files": 3}, {"rows": 150, "files": 1})
    t = campreport.load_text("r1-TC-ING-01-os", "2026-01-01T00:10:40Z", ls)
    assert t == ("r1-TC-ING-01-os: the load stopped: between 2026-01-01T00:10:02Z and 2026-01-01T00:10:04Z, bulk "
                 "requests of client cli-a (logs) got no response (connection closed) in 2 of its 4 logs files; the "
                 "client then stopped its other 2 files: 1 partly loaded and 1 never sent, with 300 logs rows "
                 "acknowledged across 3 files; client cli-b's loader (spans, 2 files) was aborted because another "
                 "client of this load could not be resolved exactly (D-195): 2 files stopped, 1 partly loaded and 1 "
                 "never sent, with 150 spans rows acknowledged across 1 files; it ended at 2026-01-01T00:10:09Z; the "
                 "unit ended failed at 2026-01-01T00:10:40Z")
    for bad in ("HTTP 0", "items inside them", "status ()", " and ?", "finished at"):
        assert bad not in t


def test_the_d278_wording_and_a_whole_bulk_502():
    d278 = dict(WA, per_file=[dict(x, error="AmbiguousBulkError: obench-logs-r1: bulk of 7231 documents answered no "
                                   "response (connection closed); its outcome cannot be checked without a row id "
                                   "(unresolved after 3 re-sends)", reason="")
                              if x.get("status") == 0 else x for x in WA["per_file"]])
    t = campreport.load_text("u", None, _ls(d278, WB, NOANS_GROUP))
    assert "cli-a (logs) got no response (connection closed) in 2 of its 4" in t
    f502 = dict(WA, per_file=[dict(x, status=502, reason="<html>502 Bad Gateway</html>") if x.get("status") == 0 else x
                              for x in WA["per_file"]])
    g502 = [{"kind": "bulk", "status": "502", "type": "-", "count": 2, "unresolved": 2,
             "first": "2026-01-01T00:10:02.108Z", "last": "2026-01-01T00:10:03.000Z"}]
    t = campreport.load_text("u", None, _ls(f502, WB, g502))
    assert "bulk requests of client cli-a (logs) answered HTTP 502 in 2 of its 4 logs files" in t
    assert "and 2026-01-01T00:10:03Z" in t and "items inside them" not in t


# ------------------------------------------------------------------ D-283 load errors on the comparison

def test_every_load_error_in_one_line():
    le = {"targets": {"obench-spans-r1": {"groups": [{"kind": "bulk", "status": "502", "type": "-", "count": 1,
                                                       "resent": 1, "accepted_after_resend": 1}]}}}
    assert C.load_errors_text(le) == "spans: 1 bulk re-sent after HTTP 502, accepted"
    le = {"targets": {"obench-logs-r1": {"groups": [
        {"kind": "item", "status": "429", "type": "es_rejected_execution_exception", "count": 1200, "resent": 1200,
         "accepted_after_resend": 1200},
        {"kind": "bulk", "status": "429", "type": "-", "count": 3, "resent": 3, "accepted_after_resend": None},
        {"kind": "bulk", "status": "no response (connection closed)", "type": "-", "count": 2, "resent": 2,
         "accepted_after_resend": 2},
        {"kind": "bulk", "status": "no response", "type": "RemoteDisconnected", "count": 18, "unresolved": 18}]}}}
    assert C.load_errors_text(le) == (
        "logs: 1,200 items at status 429 es_rejected_execution_exception: 1,200 re-sent (1,200 accepted after the "
        "re-send); 3 bulks answered HTTP 429: 3 re-sent; 2 bulks re-sent after no response (connection closed), all "
        "accepted; 18 bulks got no response: 18 unresolved")
    assert C.load_errors_text({"targets": {}}) is None and C.load_errors_text(None) is None
    doc = {"tests": {"per_test": {"TC-ING-01": {"os": {"rounds": {"1": {"rows": 10}}, "load_errors": {"1": {
        "targets": {"obench-spans-r1": {"groups": [{"kind": "bulk", "status": "502", "count": 1, "resent": 1,
                                                    "accepted_after_resend": 1}]}}}}}}}}}
    assert C.ingest(doc)[0]["os"]["load_errors"] == "spans: 1 bulk re-sent after HTTP 502, accepted"
    js = (ROOT / "mission-control" / "src" / "compare-view.js").read_text()
    assert "load errors: ${esc(loadErr(r, P))}" in js and "Load errors of the scored attempt (every one its clients recorded, D-283" in js


# ------------------------------------------------------------------ D-284 labels

def _lr(name, ext, mgr, kind, build=None, ver="3.9.0"):
    return {"name": name, "flavour": {"os_version": ver, "external": ext, "dedicated_managers": mgr,
                                      "region": "eu-west-1", "az_ids": ["euw1-az2"]},
            "setup": {"endpoint_kind": kind}, "identity": [{"os_build_date": build}]}


PROD = "the service's production endpoint"
STG = "a staging environment of the service, not its public production endpoint"


@pytest.mark.parametrize("runs,want", [
    ([_lr("p1", False, True, PROD, "2026-11-19T00:50:06Z"), _lr("o37", False, True, PROD, None, "3.7.0"),
      _lr("nm", True, False, STG), _lr("mg", True, True, STG)],
     [("OS 3.9 own domain, build 2026-11-19", "3.9 own"), ("OS 3.7 own domain", "3.7 own"),
      ("OS 3.9 staging, no dedicated managers", "3.9 stg"), ("OS 3.9 staging, dedicated managers", "3.9 stg mgr")]),
    ([_lr("a", True, False, None), _lr("b", True, True, None)],
     [("OS 3.9 external domain, no dedicated managers", "3.9 ext"),
      ("OS 3.9 external domain, dedicated managers", "3.9 ext mgr")]),
    ([_lr("a", False, True, PROD, "2026-11-19T00:50:06Z"), _lr("b", False, True, STG, "2026-11-19T00:50:06Z")],
     [("OS 3.9 own domain", "3.9 own"), ("OS 3.9 own domain, staging", "3.9 own stg")]),
])
def test_labels_say_which_domain(runs, want):
    assert C.run_labels(runs) == want

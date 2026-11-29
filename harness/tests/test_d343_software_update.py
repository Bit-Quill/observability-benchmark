# SPDX-License-Identifier: Apache-2.0
"""D-343, D-344: the guarded service-software update of a kept stack (obench.swupdate, `obench env software-update`,
deploy/os-update.sh): every refusal, the comparison, the record and env.json, the dry run, the reports' note, the
next-round specs' pin and G-01, and the wrapper end to end on a fake controller."""
import argparse
import copy
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

from obench import swupdate as su

ROOT = Path(__file__).resolve().parents[2]
P1, P2 = "OpenSearch_3_9_R20261119-P1", "OpenSearch_3_9_R20261119-P2"
RUN = "p1eu1sa"


# ------------------------------------------------------------------------------------------ fakes
def domain(cur=P1, new=P2, avail=True, status="ELIGIBLE", processing=False):
    return {"DomainName": "obench-" + RUN, "ARN": "arn:aws:es:eu-west-1:000000000000:domain/obench-" + RUN,
            "EngineVersion": "OpenSearch_3.9", "EngineMode": "OPTIMIZED", "UseCase": "OBSERVABILITY",
            "Processing": processing, "DomainProcessingStatus": "Active",
            "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                              "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3},
            "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
            "EncryptionAtRestOptions": {"Enabled": True}, "NodeToNodeEncryptionOptions": {"Enabled": True},
            "DomainEndpointOptions": {"EnforceHTTPS": True, "TLSSecurityPolicy": "Policy-Min-TLS-1-2-2019-07"},
            "SoftwareUpdateOptions": {"AutoSoftwareUpdateEnabled": False, "UseLatestServiceSoftwareForBlueGreen": True},
            "ServiceSoftwareOptions": {"CurrentVersion": cur, "NewVersion": new if avail else "",
                                       "UpdateAvailable": avail, "UpdateStatus": status, "Cancellable": False,
                                       "OptionalDeployment": True, "AutomatedUpdateDate": "1970-01-01T00:00:00+00:00",
                                       "Description": ""}}


class FakeAws:
    """describe-domain answers from a sequence after start-service-software-update (the last one repeats)."""

    def __init__(self, first, after=()):
        self.first, self.after, self.calls, self.started = first, list(after), [], False

    def must(self, *a):
        self.calls.append(a)
        assert a[:2] == ("opensearch", "describe-domain")
        if not self.started:
            return {"DomainStatus": copy.deepcopy(self.first)}
        d = self.after.pop(0) if len(self.after) > 1 else self.after[0]
        return {"DomainStatus": copy.deepcopy(d)}

    def __call__(self, *a, check=True, parse=True):
        self.calls.append(a)
        if a[:2] == ("opensearch", "start-service-software-update"):
            assert a[2:] == ("--domain-name", "obench-" + RUN, "--schedule-at", "NOW")
            self.started = True
            return {"ServiceSoftwareOptions": {"UpdateStatus": "PENDING_UPDATE", "CurrentVersion": P1}}
        if a[:2] == ("s3", "cp"):
            return ""
        raise AssertionError(a)


def capture(docs=100, mapping_type="keyword", store=1000, segments=10, uneven=False, extra=None):
    cat = [{"index": "obench-logs-r1", "health": "green", "status": "open", "pri": "6", "rep": "0",
            "docs.count": str(docs), "docs.deleted": "0", "store.size": str(store), "pri.store.size": str(store),
            "segments.count": str(segments)},
           {"index": ".opensearch-sap-log-types-config", "health": "green", "status": "open", "pri": "1", "rep": "2",
            "docs.count": "455", "docs.deleted": "0", "store.size": "391110", "pri.store.size": "130370",
            "segments.count": "10"}]
    nodes = [{"name": "n%d" % i, "node.role": "dir"} for i in range(3)] + \
        [{"name": "m%d" % i, "node.role": "m"} for i in range(3)]
    shards = [{"index": "obench-logs-r1", "shard": str(i), "prirep": "p", "state": "STARTED", "docs": str(docs // 6),
               "store": "1", "node": "n%d" % (0 if uneven and i < 3 else i % 3)} for i in range(6)]
    shards += [{"index": ".opensearch-sap-log-types-config", "shard": "0", "prirep": pr, "state": "STARTED",
                "docs": "455", "store": "1", "node": "n%d" % k} for k, pr in enumerate("prr")]
    answers = {
        "/_cat/indices": cat, "/_cat/aliases": [], "/_index_template": {"index_templates": []},
        "/_ingest/pipeline": (404, {}),
        "/_cluster/settings": {"persistent": {"cluster.routing.allocation.awareness.balance": "true"},
                               "transient": {}, "defaults": {"a.b": "1"}},
        "/_all/_settings": {"obench-logs-r1": {"settings": {"index.number_of_shards": "6",
                                                            "index.sort.field": ["@timestamp"]}},
                            ".opensearch-sap-log-types-config": {"settings": {"index.number_of_shards": "1"}}},
        "/_all/_mapping": {"obench-logs-r1": {"mappings": {"properties": {"body": {"type": mapping_type}}}},
                           ".opensearch-sap-log-types-config": {"mappings": {}}},
        "/_cat/shards": shards, "/_cat/nodes": nodes,
        "/_cluster/health": {"status": "green", "number_of_nodes": 6, "number_of_data_nodes": 3,
                             "relocating_shards": 0, "initializing_shards": 0, "unassigned_shards": 0,
                             "active_shards": 9, "active_primary_shards": 7}}
    answers.update(extra or {})

    class H:
        paths = []

        def json(self, method, path, body=None, timeout_s=120):
            assert method == "GET"
            H.paths.append(path)
            a = answers[path.split("?")[0]]
            return a if isinstance(a, tuple) else (200, copy.deepcopy(a))
    return su.capture_http(H()), H


OK_CHECKS = {"datacheck": {"ok": True, "problem": None}, "settings": {"ok": True, "problem": None}}


def client_seq(*caps, checks=None):
    seen = []

    def client(env, env_path, settle_s):
        seen.append(settle_s)
        c = caps[min(len(seen) - 1, len(caps) - 1)]
        return {"settle": {"settled": True} if settle_s else None, "capture": c,
                "checks": copy.deepcopy(checks or OK_CHECKS)}
    client.seen = seen
    return client


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    d = h / "stacks" / RUN
    d.mkdir(parents=True)
    env = {"run_id": RUN, "region": "eu-west-1", "account": "000000000000", "bucket": "b-run",
           "os": {"domain": "obench-" + RUN, "service_software": {"CurrentVersion": P1}},
           "ssh": {"key_file": str(tmp_path / "k.pem")}, "clients": [{"public_ip": "198.51.100.7"}]}
    (d / "env.json").write_text(json.dumps(env))
    os.chmod(d / "env.json", 0o600)
    (h / "campaigns.json").write_text(json.dumps({"campaigns": [], "leases": []}))
    return h


def make(home, aws, client, dry_run=False, confirm=RUN, timeout_s=3600, sh=None, target=P2):
    t = [1_000_000.0]

    def sleep(s):
        t[0] += s
    out = []
    u = su.Update(home / "stacks" / RUN / "env.json", aws, target, home=home, dry_run=dry_run, confirm=confirm,
                  timeout_s=timeout_s, poll_s=60, settle_s=10, client=client,
                  sh=sh or (lambda argv: types.SimpleNamespace(stdout="inactive\n")), sleep=sleep,
                  clock=lambda: t[0], out=out.append)
    u.lines = out
    return u


def progress(final=None):
    return [domain(status="PENDING_UPDATE"), domain(status="IN_PROGRESS", processing=True),
            domain(status="IN_PROGRESS", processing=True), final or domain(cur=P2, avail=False, status="COMPLETED")]


# --------------------------------------------------------------------------------------- the update
def test_success_updates_records_and_rewrites_env_json(home):
    c, _ = capture()
    c2, _ = capture(store=900, segments=7, extra={"/_cluster/settings": {
        "persistent": {"cluster.routing.allocation.awareness.balance": "true"}, "transient": {},
        "defaults": {"a.b": "2"}}})
    aws, cl = FakeAws(domain(), progress()), client_seq(c, c2)
    u = make(home, aws, cl)
    assert u.run() == 0
    rec_p = sorted((home / "stacks" / RUN).glob("software-update-*.json"))
    assert len(rec_p) == 1 and stat.S_IMODE(rec_p[0].stat().st_mode) == 0o600
    rec = json.loads(rec_p[0].read_text())
    assert rec["result"].startswith("on %s; no difference" % P2) and rec["from"] == P1 and rec["rc"] == 0
    steps = [s["step"] for s in rec["steps"]]
    assert steps[:4] == ["refusal checks", "lease", "before capture", "start-service-software-update"]
    assert steps[-4:] == ["compare", "env.json", "end", "lease released"]
    assert [s["UpdateStatus"] for s in rec["status_changes"]] == ["PENDING_UPDATE", "IN_PROGRESS", "COMPLETED"]
    assert all("at" in s for s in rec["status_changes"])
    allowed = {a["what"] for a in rec["compare"]["allowed"]}
    assert {"index obench-logs-r1: store_bytes", "index obench-logs-r1: segments", "cluster setting defaults"} <= allowed
    assert rec["compare"]["differences"] == [] and cl.seen == [0, 10]
    env = json.loads((home / "stacks" / RUN / "env.json").read_text())
    assert env["os"]["service_software"]["CurrentVersion"] == P2
    assert env["os"]["domain_config"]["service_software"] == P2 and env["os"]["domain_config"]["recorded_at"]
    up = env["os"]["service_software_updates"]
    assert len(up) == 1 and up[0]["from"] == P1 and up[0]["to"] == P2 and up[0]["compare_ok"]
    assert up[0]["record"] == rec_p[0].name
    bak = list((home / "stacks" / RUN).glob("env.json.bak-*"))
    assert len(bak) == 1 and json.loads(bak[0].read_text())["os"]["service_software"]["CurrentVersion"] == P1
    assert stat.S_IMODE((home / "stacks" / RUN / "env.json").stat().st_mode) == 0o600
    assert ("s3", "cp", str(home / "stacks" / RUN / "env.json"), "s3://b-run/runs/%s/env.json" % RUN) in aws.calls
    reg = json.loads((home / "campaigns.json").read_text())
    assert reg["leases"] == []                       # released at the end
    assert any("lease" == s["step"] for s in rec["steps"])


def test_the_lease_is_held_during_the_update(home):
    c, _ = capture()
    seen = []

    class A(FakeAws):
        def must(self, *a):
            if self.started:
                seen.append(json.loads((home / "campaigns.json").read_text())["leases"])
            return super().must(*a)
    assert make(home, A(domain(), progress()), client_seq(c, c)).run() == 0
    assert seen and all(x and x[0]["stack"] == RUN and x[0]["leased_to"] == "os-software-update" for x in seen)


def test_a_document_count_change_fails(home):
    c, _ = capture(docs=600)
    c2, _ = capture(docs=594)
    u = make(home, FakeAws(domain(), progress()), client_seq(c, c2))
    assert u.run() == 4
    d = {x["what"] for x in u.rec["compare"]["differences"]}
    assert "index obench-logs-r1: docs" in d and "index obench-logs-r1: docs per shard copy" in d
    env = json.loads((home / "stacks" / RUN / "env.json").read_text())
    assert env["os"]["service_software_updates"][-1]["compare_ok"] is False     # recorded either way


def test_a_mapping_change_fails(home):
    c, _ = capture()
    c2, _ = capture(mapping_type="text")
    u = make(home, FakeAws(domain(), progress()), client_seq(c, c2))
    assert u.run() == 4
    assert [x["what"] for x in u.rec["compare"]["differences"]] == ["index obench-logs-r1: mapping"]


def test_timeout_stops_with_rc_5_and_cancels_nothing(home):
    c, _ = capture()
    aws = FakeAws(domain(), [domain(status="IN_PROGRESS", processing=True)])
    u = make(home, aws, client_seq(c), timeout_s=600)
    assert u.run() == 5 and u.rec["result"].startswith("timeout after")
    assert not [a for a in aws.calls if "cancel-service-software-update" in a]
    assert json.loads((home / "campaigns.json").read_text())["leases"] == []
    assert "service_software_updates" not in json.loads((home / "stacks" / RUN / "env.json").read_text())["os"]


def test_an_update_that_ends_without_the_target_fails(home):
    c, _ = capture()
    aws = FakeAws(domain(), [domain(status="IN_PROGRESS", processing=True), domain(status="FAILED")])
    assert make(home, aws, client_seq(c)).run() == 5


def test_already_on_the_target_exits_0_and_does_nothing(home):
    aws = FakeAws(domain(cur=P2, avail=False, status="COMPLETED"))
    cl = client_seq()
    u = make(home, aws, cl)
    assert u.run() == 0 and "already on %s" % P2 in u.lines and cl.seen == []
    assert [a[:2] for a in aws.calls] == [("opensearch", "describe-domain")]


# --------------------------------------------------------------------------------------- refusals
@pytest.mark.parametrize("ds,why", [
    (domain(processing=True), "domain not Processing"),
    (domain(status="PENDING_UPDATE"), "no update pending or in progress"),
    (domain(new="OpenSearch_3_9_R20261119-P3"), "target is NewVersion"),
    (domain(avail=False, status="COMPLETED"), "target is NewVersion"),
])
def test_refusals_of_the_domain(home, ds, why):
    aws, cl = FakeAws(ds), client_seq()
    u = make(home, aws, cl)
    assert u.run() == 3 and any(r.startswith(why) for r in u.rec["reasons"]) and cl.seen == []
    assert not [a for a in aws.calls if "start-service-software-update" in a]


def test_refused_when_the_stack_is_leased(home):
    (home / "campaigns.json").write_text(json.dumps({"campaigns": [], "leases": [
        {"stack": RUN, "leased_to": "p1-os39-nr1", "since": "2026-11-25T00:00:00Z"}]}))
    u = make(home, FakeAws(domain()), client_seq())
    assert u.run() == 3 and "leased to p1-os39-nr1" in u.rec["reasons"][0]


def test_a_stale_lease_of_an_ended_update_does_not_refuse():
    reg = {"leases": [{"stack": RUN, "leased_to": su.LEASE_HOLDER, "pid": 2 ** 22 + 12345}], "campaigns": []}
    assert su.claims(reg, RUN) == []
    reg["leases"][0]["pid"] = os.getpid()                           # a live process holds it
    assert su.claims(reg, RUN, own_pid=None)


def test_refused_while_an_active_campaign_has_a_job_on_the_stack(home, tmp_path):
    st = tmp_path / "state.json"
    st.write_text(json.dumps({"jobs": {"cur-s": {"run": RUN, "phase": "running"},
                                       "other": {"run": "p1eu1mb", "phase": "running"}}}))
    (home / "campaigns.json").write_text(json.dumps({"leases": [], "campaigns": [
        {"id": "p1-os39-nr1", "engine_unit": "obench-campaign@p1-os39-nr1.service", "state_path": str(st)}]}))
    active = lambda argv: types.SimpleNamespace(stdout="active\n")      # noqa: E731
    u = make(home, FakeAws(domain()), client_seq(), sh=active)
    assert u.run() == 3 and "job cur-s of campaign p1-os39-nr1" in u.rec["reasons"][0]
    st.write_text(json.dumps({"jobs": {"cur-s": {"run": RUN, "phase": "done"}}}))       # ended: no refusal
    assert make(home, FakeAws(domain()), client_seq(capture()[0]), dry_run=True, sh=active).run() == 0
    st.write_text(json.dumps({"jobs": {"cur-s": {"run": RUN, "phase": "running"}}}))
    inactive = lambda argv: types.SimpleNamespace(stdout="inactive\n")  # noqa: E731
    assert make(home, FakeAws(domain()), client_seq(capture()[0]), dry_run=True, sh=inactive).run() == 0


def test_refused_when_the_checks_before_fail(home):
    c, _ = capture()
    bad = {"datacheck": {"ok": False, "problem": "os logs: rows 99, the dataset 100"}, "settings": {"ok": True}}
    aws = FakeAws(domain())
    u = make(home, aws, client_seq(c, checks=bad))
    assert u.run() == 3 and "rows 99" in u.rec["reasons"][0]
    assert not [a for a in aws.calls if "start-service-software-update" in a]
    assert json.loads((home / "campaigns.json").read_text())["leases"] == []


def test_refused_without_confirm_an_external_domain_or_a_bad_build(home):
    with pytest.raises(SystemExit, match="--confirm %s" % RUN):
        make(home, FakeAws(domain()), client_seq(), confirm=None).run()
    with pytest.raises(SystemExit, match="--to"):
        make(home, FakeAws(domain()), client_seq(), target="P2; rm").run()
    p = home / "stacks" / RUN / "env.json"
    e = json.loads(p.read_text())
    e["os"] = {"external": True}
    p.write_text(json.dumps(e))
    u = make(home, FakeAws(domain()), client_seq())
    assert u.run() == 3 and "external" in u.rec["reasons"][0]


def test_dry_run_writes_nothing_and_says_what_it_would_do(home):
    before = {p.name: p.read_bytes() for p in (home / "stacks" / RUN).iterdir()}
    reg = (home / "campaigns.json").read_bytes()
    aws = FakeAws(domain())
    u = make(home, aws, client_seq(capture()[0]), dry_run=True, confirm=None)
    assert u.run() == 0 and u.rec["result"].startswith("dry run: eligible, %s -> %s" % (P1, P2))
    assert {p.name: p.read_bytes() for p in (home / "stacks" / RUN).iterdir()} == before
    assert (home / "campaigns.json").read_bytes() == reg
    assert [a[:2] for a in aws.calls] == [("opensearch", "describe-domain")]
    txt = "\n".join(u.lines)
    assert "start-service-software-update --domain-name obench-%s --schedule-at NOW" % RUN in txt
    assert '"verdict": "eligible"' in txt and "would" in txt


# --------------------------------------------------------------------------------------- compare
def test_capture_reads_every_object_and_records_no_node_name():
    c, h = capture()
    assert c["errors"] == [] and c["ingest_pipelines"] == {}        # 404: no pipeline
    assert any("expand_wildcards=all" in p for p in h.paths if p.startswith("/_cat/indices"))
    assert any("include_defaults=true" in p and "flat_settings=true" in p for p in h.paths)
    assert c["placement"]["data_nodes"] == 3 and c["placement"]["indices"]["obench-logs-r1"]["even"]
    assert c["placement"]["indices"]["obench-logs-r1"]["per_node"] == {"data node 1": 2, "data node 2": 2,
                                                                      "data node 3": 2}
    assert '"n0"' not in json.dumps(c["placement"]) and len(c["hashes"]["obench-logs-r1"]["mapping"]) == 64


@pytest.mark.parametrize("change,what", [
    ({"/_cat/aliases": [{"alias": "x", "index": "obench-logs-r1"}]}, "aliases"),
    ({"/_index_template": {"index_templates": [{"name": "t"}]}}, "index_templates"),
    ({"/_ingest/pipeline": {"p": {}}}, "ingest_pipelines"),
    ({"/_all/_settings": {"obench-logs-r1": {"settings": {"index.number_of_shards": "6"}}}},
     "index obench-logs-r1: settings"),
    ({"/_cluster/settings": {"persistent": {}, "transient": {}, "defaults": {}}}, "cluster setting (persistent)"),
])
def test_every_capture_must_be_equal(change, what):
    a, _ = capture()
    b, _ = capture(extra=change)
    r = su.compare(a, b)
    assert not r["ok"] and what in {d["what"] for d in r["differences"]}


def test_allowed_differences_and_service_owned_indexes():
    a, _ = capture()
    b, _ = capture(store=5, segments=3, extra={
        "/_cluster/settings": {"persistent": {"cluster.routing.allocation.awareness.balance": "true",
                                              "cluster.routing.allocation.exclude._name": "n9"},
                               "transient": {}, "defaults": {"a.b": "9", "c": "1"}},
        "/_all/_mapping": {"obench-logs-r1": {"mappings": {"properties": {"body": {"type": "keyword"}}}},
                           ".opensearch-sap-log-types-config": {"mappings": {"properties": {"n": {}}}}}})
    r = su.compare(a, b)
    assert r["ok"], r["differences"]
    w = {d["what"]: d for d in r["allowed"]}
    assert w["index obench-logs-r1: store_bytes"]["change_pct"] == -99.5
    assert w["cluster setting defaults"]["count"] == 2
    assert "cluster setting (persistent)" in w and w["index .opensearch-sap-log-types-config: mapping"][
        "service_owned"]


def test_uneven_placement_health_and_domain_config_fail():
    a, _ = capture()
    b, _ = capture(uneven=True, extra={"/_cluster/health": {"status": "yellow", "number_of_nodes": 6,
                                                            "number_of_data_nodes": 3, "unassigned_shards": 1}})
    r = su.compare(a, b)
    w = {d["what"] for d in r["differences"]}
    assert "index obench-logs-r1: shard placement not even" in w and "cluster health" in w
    from obench.qualify.osinfo import domain_config
    d1, d2 = domain(), domain(cur=P2)
    assert su.compare(a, a, domain_config(d1), domain_config(d2))["ok"]        # only the service software
    d2["NodeToNodeEncryptionOptions"]["Enabled"] = False
    r = su.compare(a, a, domain_config(d1), domain_config(d2))
    assert not r["ok"] and r["differences"][0]["key"] == "node_to_node_encryption"


def test_evaluate_lists_every_check_in_order():
    v, checks = su.evaluate(domain(), P2, [])
    assert v == "eligible" and all(c["ok"] for c in checks) and len(checks) == 5
    assert su.evaluate(domain(), P2, ["leased"])[0] == "refused"
    assert su.evaluate(domain(cur=P2), P2, ["leased"])[0] == "already"


def test_client_part_runs_standalone_and_names_its_subcommand(tmp_path):
    # run as on client A: a copy named obench-swupdate.py, PYTHONPATH at harness/. Run from harness/obench/ instead,
    # its select.py would shadow the standard select module wherever that module is not built into the interpreter.
    copy = tmp_path / "obench-swupdate.py"
    copy.write_text((ROOT / "harness" / "obench" / "swupdate.py").read_text())
    r = subprocess.run([sys.executable, str(copy)], capture_output=True, text=True, cwd=str(ROOT / "harness"),
                       env=dict(os.environ, PYTHONPATH="."))
    assert r.returncode == 1 and "client --env" in r.stderr


def test_cli_routes_obench_env_software_update(monkeypatch):
    from obench import cli, env
    got = {}
    monkeypatch.setattr(su, "cli", lambda a, aws: got.update(a=a, aws=aws) or 0)
    assert cli.main(["env", "software-update", "--env", "/nonexistent/env.json", "--to", P2, "--dry-run",
                     "--region", "eu-west-1"]) == 0
    assert got["a"].dry_run and got["a"].to == P2 and isinstance(got["aws"], env.Aws) and not got["aws"].dry_run


# --------------------------------------------------------------------------------------- reports (D-344)
def test_report_note_and_both_views():
    o = {"service_software_updates": [{"from": P1, "to": P2, "completed_at": "2026-11-26T01:02:03Z",
                                       "compare_ok": True}], "engine_mode": "OPTIMIZED"}
    assert su.report_note(o, P2) == " (updated from %s on 2026-11-26)" % P1
    assert su.report_note(o, P1) == "" and su.report_note({}, P2) == ""
    assert "lists differences" in su.report_note({"service_software_updates": [dict(
        o["service_software_updates"][0], compare_ok=False)]}, P2)
    from obench.report import concise, envinfo
    rows = envinfo.versions_rows({"versions": {"os_service_software": P2}, "env": {"os": o, "ch": {}}})
    assert "service software <b>%s</b> (updated from %s on 2026-11-26)" % (P2, P1) in rows[0][1]
    html = concise.systems_html({"runs": [{"run_id": "r1", "rounds": [1]}], "systems": {
        "versions": {"r1": {"os_service_software": P2}}, "hardware": {"r1": {"os": o}}}})
    assert "service software %s (updated from %s on 2026-11-26)" % (P2, P1) in html
    plain = envinfo.versions_rows({"versions": {"os_service_software": P2}, "env": {"os": {}, "ch": {}}})
    assert "updated from" not in plain[0][1]


# --------------------------------------------------------------------------------------- the specs' pin (D-343)
@pytest.mark.parametrize("name", ["p1-os39-np2"])
def test_next_round_specs_pin_p2_and_g01_refuses_p1(name):
    from obench.campaign.engine import Engine
    from obench.campaign.spec import load_spec
    s = load_spec(str(ROOT / "campaigns" / ("%s.yaml" % name)))
    assert s.doc["pins"]["os_service_software"] == P2
    assert {j.stack for j in s.jobs} >= {"SA", "MA"}

    def guards(cur):
        class A:
            def must(self, *a):
                if a[0] == "ec2":
                    return {"Reservations": [{"Instances": [
                        {"InstanceId": "i-1", "Placement": {"AvailabilityZone": "eu-west-1b"},
                         "InstanceType": "r8g.4xlarge", "State": {"Name": "running"}}]}]}
                return {"DomainStatus": dict(domain(cur=cur, avail=cur != P2),
                                             VPCOptions={"AvailabilityZones": ["eu-west-1b"]})}
        eng = types.SimpleNamespace(spec=s, stack_az=lambda r: "euw1-az2", aws=lambda k: A(),
                                    az_ids=lambda k: {"eu-west-1b": "euw1-az2"})
        env = {"run_id": RUN, "os": {"domain": "obench-" + RUN}, "resources": {"instances": ["i-1"]},
               "ch": {"hosts": [{"instance_id": "i-1", "instance_type": "r8g.4xlarge"}], "instance_type": "r8g.4xlarge",
                      "tag": s.doc["pins"]["ch_tag"]}, "clients": [], "client_spec": {"instance_type": "c7g.8xlarge"}}
        return Engine.guards(eng, "a", env, None)
    g = guards(P1)
    assert not g["ok"] and "G-01: ServiceSoftwareVersion %s, not %s" % (P1, P2) in g["problems"]
    g = guards(P2)
    assert g["ok"], g["problems"]


# --------------------------------------------------------------------------------------- the wrapper end to end
@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_d343", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_d343"] = m
    spec.loader.exec_module(m)
    return m


FAKE_AWS = r'''#!%(py)s
# a fake aws CLI: describe-domain from domain.json; start-service-software-update begins a scripted progression
import json, os, sys
d = os.environ["SWU_FAKE"]
a = [x for x in sys.argv[1:]]
while a and a[0] in ("--profile", "--region", "--output"):
    a = a[2:]
open(os.path.join(d, "aws-calls.log"), "a").write(" ".join(a) + "\n")
st = json.load(open(os.path.join(d, "state.json")))
if a[:2] == ["opensearch", "describe-domain"]:
    seq = json.load(open(os.path.join(d, "seq.json")))
    if st.get("started"):
        st["n"] = min(st.get("n", 0) + 1, len(seq) - 1)
        json.dump(st, open(os.path.join(d, "state.json"), "w"))
        print(json.dumps({"DomainStatus": seq[st["n"]]}))
    else:
        print(json.dumps({"DomainStatus": json.load(open(os.path.join(d, "domain.json")))}))
elif a[:2] == ["opensearch", "start-service-software-update"]:
    st["started"] = True
    json.dump(st, open(os.path.join(d, "state.json"), "w"))
    print(json.dumps({"ServiceSoftwareOptions": {"UpdateStatus": "PENDING_UPDATE"}}))
elif a[:2] == ["s3", "cp"]:
    pass
else:
    sys.exit("fake aws: %%s" %% a)
'''

FAKE_SSH = r'''#!%(py)s
# a fake ssh: the controller runs the command locally (bash); client A answers the capture from captures/<n>.json
import json, os, subprocess, sys
d = os.environ["SWU_FAKE"]
a = sys.argv[1:]
while a and a[0].startswith("-"):
    a = a[2:] if a[0] in ("-F", "-i", "-o", "-W") else a[1:]
host, cmd = a[0], " ".join(a[1:])
open(os.path.join(d, "ssh.log"), "a").write("%%s %%s\n" %% (host, cmd))
if host == "ubuntu@203.0.113.5":
    sys.exit(subprocess.run(["bash", "-c", cmd], stdin=sys.stdin).returncode)
if " client --env " in cmd:
    n = len([x for x in open(os.path.join(d, "ssh.log")) if " client --env " in x])
    c = os.path.join(d, "captures", "%%d.json" %% min(n, 2))
    print(open(c).read().strip())
sys.exit(0)
'''


def _fake_controller(oc, tmp_path, monkeypatch):
    fk = tmp_path / "fake"
    (fk / "bin").mkdir(parents=True)
    (fk / "captures").mkdir()
    home = tmp_path / "opt"
    d = home / "stacks" / RUN
    d.mkdir(parents=True)
    (home / "venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, home / "venv" / "bin" / "python")
    env = {"run_id": RUN, "region": "eu-west-1", "account": "000000000000", "bucket": "b-run",
           "os": {"domain": "obench-" + RUN}, "ssh": {"key_file": str(tmp_path / "k.pem")},
           "clients": [{"public_ip": "198.51.100.7"}]}
    (d / "env.json").write_text(json.dumps(env))
    (home / "campaigns.json").write_text(json.dumps({"campaigns": [], "leases": []}))
    (fk / "domain.json").write_text(json.dumps(domain()))
    (fk / "seq.json").write_text(json.dumps(progress()))
    (fk / "state.json").write_text("{}")
    c1, _ = capture()
    c2, _ = capture(store=800)
    for n, c in ((1, c1), (2, c2)):
        (fk / "captures" / ("%d.json" % n)).write_text(json.dumps({"settle": None, "capture": c,
                                                                   "checks": OK_CHECKS}))
    for name, body in (("aws", FAKE_AWS), ("ssh", FAKE_SSH), ("scp", "#!/bin/sh\nexit 0\n")):
        p = fk / "bin" / name
        p.write_text(body % {"py": sys.executable} if "%(py)s" in body else body)
        p.chmod(0o755)
    monkeypatch.setenv("SWU_FAKE", str(fk))
    monkeypatch.setenv("PATH", "%s:%s" % (fk / "bin", os.environ["PATH"]))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "harness"))
    monkeypatch.setattr(oc, "HOME", str(home))
    tools = tmp_path / "tools-tree"
    os.symlink(ROOT, tools)
    e = object.__new__(oc.Env)
    e.a = argparse.Namespace(campaign_id="p1eu1", profile=None, region="eu-west-1")
    e.cid, e.region, e.account, e.state = "p1eu1", "eu-west-1", "000000000000", tmp_path
    e.bpath = tmp_path / "bindings.yaml"
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "p1eu1", "controller": {"eip": "203.0.113.5"}}))
    e.key = tmp_path / "k.pem"
    e.uploads = []
    e.tools_upload = lambda ip, commit: e.uploads.append(commit) or str(tools)
    return e, home, fk


def test_wrapper_end_to_end_on_a_fake_controller(oc, tmp_path, monkeypatch, capsys):
    e, home, fk = _fake_controller(oc, tmp_path, monkeypatch)
    assert e.os_update([RUN], P2, "HEAD", dry_run=True) == 0
    out = capsys.readouterr()
    assert "SOFTWARE_UPDATE=ok rc=0 %s: dry run: eligible, %s -> %s" % (RUN, P1, P2) in out.out
    assert "OS_UPDATE=dry-run ok: nothing was started" in out.out
    assert "start-service-software-update" not in (fk / "aws-calls.log").read_text()
    assert not list((home / "stacks" / RUN).glob("software-update-*"))
    # the update: started detached, one after the other; poll every 1 s
    assert e.os_update([RUN], P2, "HEAD", poll_s=1) == 0
    out = capsys.readouterr()
    assert "OS_UPDATE=started" in out.out and "--status" in out.out and "one after the other" in out.out
    t_end = time.time() + 120
    rec = None
    while time.time() < t_end:
        js = sorted((home / "stacks" / RUN).glob("software-update-*.json"))
        if js:
            rec = json.loads(js[-1].read_text())
            if rec.get("result") and any(s["step"] == "lease released" for s in rec["steps"]):
                break
        time.sleep(0.5)
    assert rec and rec["rc"] == 0, (rec, [p.read_text() for p in (home / "stacks" / RUN).glob("*.log")])
    assert "start-service-software-update --domain-name obench-%s --schedule-at NOW" % RUN in (
        fk / "aws-calls.log").read_text()
    assert json.loads((home / "stacks" / RUN / "env.json").read_text())["os"]["service_software"][
        "CurrentVersion"] == P2
    log = next((home / "stacks" / RUN).glob("software-update-*.log")).read_text()
    assert "SOFTWARE_UPDATE=ok rc=0" in log
    # --status: read-only, the latest record and the log's end
    assert e.os_update([RUN], None, None, status=True) == 0
    st = capsys.readouterr().out
    assert "== %s" % RUN in st and "result: on %s" % P2 in st and "COMPLETED %s" % P2 in st
    # a second run: already on the target, skipped, nothing started
    (fk / "domain.json").write_text(json.dumps(domain(cur=P2, avail=False, status="COMPLETED")))
    assert e.os_update([RUN], P2, "HEAD") == 0
    assert "already on %s, skipped" % P2 in capsys.readouterr().out


def test_wrapper_refuses_before_anything_starts(oc, tmp_path, monkeypatch, capsys):
    e, home, fk = _fake_controller(oc, tmp_path, monkeypatch)
    (fk / "domain.json").write_text(json.dumps(domain(processing=True)))
    assert e.os_update([RUN], P2, "HEAD") == 3
    err = capsys.readouterr()
    assert "refused: domain not Processing" in err.out and "nothing was started" in err.out
    assert "start-service-software-update" not in (fk / "aws-calls.log").read_text()
    for args, msg in ((([RUN, RUN], P2, "HEAD"), "each once"), (([RUN], "P2", "HEAD"), "--to"),
                      (([RUN], P2, None), "--tree"), ((["Bad"], P2, "HEAD"), "--stacks")):
        with pytest.raises(SystemExit, match=msg):
            e.os_update(*args)


def test_wrapper_options_and_main(oc, monkeypatch):
    got = {}
    monkeypatch.setattr(oc, "Env", lambda a: types.SimpleNamespace(os_update=lambda *x, **k: got.update(x=x, k=k)
                                                                    or 0))
    assert oc.main(["os-update", "--campaign-id", "p1eu1", "--stacks", "p1eu1sa,p1eu1ma", "--to", P2, "--tree",
                    "abc", "--parallel", "--timeout-h", "3", "--poll-s", "30"]) == 0
    assert got["x"] == (["p1eu1sa", "p1eu1ma"], P2, "abc")
    assert got["k"] == {"dry_run": False, "parallel": True, "status": False, "timeout_h": 3.0, "poll_s": 30.0}
    sh = (ROOT / "deploy" / "os-update.sh").read_text()
    assert "oneclick.py os-update" in sh and os.access(ROOT / "deploy" / "os-update.sh", os.X_OK)

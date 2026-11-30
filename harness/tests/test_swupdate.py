# SPDX-License-Identifier: Apache-2.0
"""obench env software-update: a mapping change fails, the report notes the update in both views, and an update is
refused while an active campaign has a job on the stack."""
import copy
import json
import os
import types

import pytest

from obench import swupdate as su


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


def test_a_mapping_change_fails(home):
    c, _ = capture()
    c2, _ = capture(mapping_type="text")
    u = make(home, FakeAws(domain(), progress()), client_seq(c, c2))
    assert u.run() == 4
    assert [x["what"] for x in u.rec["compare"]["differences"]] == ["index obench-logs-r1: mapping"]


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

# SPDX-License-Identifier: Apache-2.0
"""D-171: an external OpenSearch target (`os.external`), with fakes only.

New path: HTTP Basic from a mode-600 file (a wider mode is refused), only the harness's own indexes may change, the
auth reaches every worker process, a topology without a domain deploys none and every lifecycle step leaves the
domain alone, G-01 reads `GET /`, the checks that need the AWS domain API are n/a, the reports name the target by its
label. Unchanged path: SigV4 signing, the headline-v2 deploy plan (AWS calls and env.json) and the engine's deploy
command are byte-for-byte those of the code before D-171 (tests/fixtures/d171-*.json, written by that code).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import types
from pathlib import Path

import pytest

from obench import env as E
from obench.backends import ppl
from obench.backends.ppl import OsHttp, external_allowed, os_http

FIX = Path(__file__).resolve().parent / "fixtures"
MARKER = "pw-MARKER-d171-7f3a9c"          # a marker password: it must appear in no written file


def auth_file(tmp_path, mode=0o600, **kw):
    p = tmp_path / "os-basic-auth.json"
    p.write_text(json.dumps(dict({"user": "bench-user", "password": MARKER}, **kw)))
    os.chmod(p, mode)
    return str(p)


def ext_env(tmp_path, **o):
    return {"region": "eu-west-1", "run_id": "t1", "account": "000000000000",
            "os": dict({"external": True, "auth": "basic", "basic_auth_file": auth_file(tmp_path),
                        "endpoint": "https://search-x.example.test", "domain": None, "count": 3}, **o),
            "ch": {"hosts": []}, "clients": []}


# ------------------------------------------------------------------ basic auth and the default SigV4
def test_basic_auth_header_and_no_sigv4(tmp_path):
    h = OsHttp("https://search-x.example.test", "eu-west-1", basic_auth_file=auth_file(tmp_path))
    req = h.prepare("POST", "/_plugins/_ppl", {"query": "source=obench-logs-r1 | head 1"})
    assert req.headers["Authorization"].startswith("Basic ")
    assert "X-Amz-Date" not in req.headers and "AWS4-HMAC-SHA256" not in req.headers["Authorization"]
    assert h.auth_opts() == {"basic_auth_file": h.basic_auth_file}
    assert MARKER not in repr(h.__dict__.get("basic_auth_file"))


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_auth_file_wider_than_600_is_refused(tmp_path, mode):
    with pytest.raises(PermissionError):
        OsHttp("https://x.example.test", "eu-west-1", basic_auth_file=auth_file(tmp_path, mode))


def test_auth_file_needs_user_and_password(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"user": "u"}))
    os.chmod(p, 0o600)
    with pytest.raises(ValueError):
        OsHttp("https://x.example.test", "eu-west-1", basic_auth_file=str(p))


def test_sigv4_default_unchanged():
    """No auth file: the request is SigV4-signed (service es) exactly as before."""
    from botocore.credentials import Credentials
    h = OsHttp("https://search-y.example.test", "us-west-2",
               credentials=Credentials("AKIDEXAMPLE", "secret"))
    req = h.prepare("GET", "/_cat/indices?h=index,docs.count")
    a = req.headers["Authorization"]
    assert a.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/") and "/us-west-2/es/aws4_request" in a
    assert "X-Amz-Date" in req.headers and h.auth_opts() == {} and h.basic_auth_file is None
    seen = []
    h2 = OsHttp("https://e.example.test", "us-west-2", signer=lambda m, u, b, hd: seen.append(u) or dict(hd, S="1"))
    assert h2.prepare("GET", "/").headers["S"] == "1" and seen      # the test hook is still the SigV4 seam


def test_os_http_picks_the_mode_from_external_and_auth_only(tmp_path, monkeypatch):
    e = ext_env(tmp_path)
    h = os_http(e)
    assert h.basic_auth_file == e["os"]["basic_auth_file"] and h.endpoint == "https://search-x.example.test"
    calls = []
    monkeypatch.setattr(ppl, "OsHttp", lambda ep, region, **kw: calls.append((ep, region, kw)) or "sig")
    assert os_http({"region": "us-west-2", "os": {"endpoint": "https://d.example.test", "domain": "obench-x"}}) == "sig"
    assert calls == [("https://d.example.test", "us-west-2", {})]          # no new keyword on the SigV4 path
    with pytest.raises(ValueError):
        os_http({"region": "r", "os": {"external": True, "auth": "sigv4", "endpoint": "https://x"}})
    with pytest.raises(ValueError):
        os_http({"region": "r", "os": {"external": True, "auth": "basic", "basic_auth_file": "/x"}})


# ------------------------------------------------------------------ what may change on an external domain
@pytest.mark.parametrize("method,path,ok", [
    ("GET", "/", True), ("GET", "/_cat/indices?format=json", True), ("HEAD", "/their-index", True),
    ("POST", "/_plugins/_ppl", True), ("POST", "/_plugins/_ppl/_explain", True), ("POST", "/_bulk", True),
    ("PUT", "/_cluster/settings", True), ("PUT", "/obench-logs-r1", True), ("DELETE", "/obench-spans-r1", True),
    ("POST", "/obench-logs-r1/_bulk?filter_path=errors", True), ("POST", "/obench-logs-r1/_refresh", True),
    ("PUT", "/otel-logs-g15-1763640000", True), ("DELETE", "/otel-traces-g15-1763640000", True),
    ("POST", "/obench-logs-r1,obench-spans-r1/_refresh", True),
    ("PUT", "/_index_template/otel-logs-optimized", False), ("DELETE", "/_index_template/x", False),
    ("DELETE", "/their-index", False), ("DELETE", "/obench-*", False), ("DELETE", "/_all", False),
    ("PUT", "/_snapshot/repo", False), ("POST", "/_aliases", False), ("PUT", "/_plugins/_security/api/x", False),
    ("POST", "/obench-logs-r1,their-index/_refresh", False), ("POST", "/obench-logs-r1/_delete_by_query", False),
    ("DELETE", "/_cluster/settings", False), ("POST", "/_cluster/reroute", False),
])
def test_external_allowed(method, path, ok):
    assert external_allowed(method, path) is ok


def test_external_client_refuses_before_sending(tmp_path):
    h = os_http(ext_env(tmp_path))
    with pytest.raises(PermissionError):
        h.prepare("PUT", "/_index_template/otel-logs-optimized", {})
    with pytest.raises(PermissionError):
        h.prepare_late("DELETE", "/their-index")


def test_fresh_noop_keeps_basic_auth(tmp_path, monkeypatch):
    b = ppl.PplBackend(ext_env(tmp_path))
    sent = []

    def fake_send(self, prep, timeout_s=60.0):
        sent.append(prep.headers.get("Authorization", ""))
        return 200, b"{}", 0, 1, None
    monkeypatch.setattr(OsHttp, "send_prepared", fake_send)
    b.fresh_noop()
    assert sent and sent[0].startswith("Basic ")


def test_bulk_workers_get_the_auth_file(tmp_path, monkeypatch):
    from obench.loaders import os_bulk
    built = []

    class Stop(Exception):
        pass

    def fake(ep, region, **kw):
        built.append(kw)
        raise Stop
    monkeypatch.setattr(os_bulk, "OsHttp", fake)
    af = auth_file(tmp_path)
    with pytest.raises(Stop):
        os_bulk._bulk_file(("f.parquet", "otel-logs", "obench-logs-r1", "https://x", "eu-west-1",
                            {"layout": "typed", "basic_auth_file": af}))
    with pytest.raises(Stop):
        os_bulk._bulk_file(("f.parquet", "otel-logs", "obench-logs-r1", "https://x", "us-west-2", {"layout": "typed"}))
    assert built == [{"basic_auth_file": af}, {}]           # no new keyword on the SigV4 path


def test_bulkfloor_worker_tuple_unchanged_without_auth(monkeypatch):
    from obench.experiments import bulkfloor
    built = []

    class Stop(Exception):
        pass
    monkeypatch.setattr(ppl, "OsHttp", lambda ep, region, **kw: built.append(kw) or (_ for _ in ()).throw(Stop()))
    with pytest.raises(Stop):
        bulkfloor._worker(("https://x", "us-west-2", "exp-a", [], 0, 0, "/dev/null", 0))
    with pytest.raises(Stop):
        bulkfloor._worker(("https://x", "eu-west-1", "exp-a", [], 0, 0, "/dev/null", 0, {"basic_auth_file": "/f"}))
    assert built == [{}, {"basic_auth_file": "/f"}]


# ------------------------------------------------------------------ deploy: the unchanged headline-v2 plan
def _deploy(tmp_path, topology, os_external=None, run="t1"):
    a = argparse.Namespace(topology=topology, run_id=run, env=str(tmp_path / "env.json"), profile=None,
                           region="us-west-2" if not os_external else "eu-west-1", bucket="b", subnet="subnet-1",
                           ssh_cidr=["203.0.113.7/32"], ttl="2026-11-08T18:00Z", key_dir="/keys", owner="op",
                           ch_version="26.10.5.57", ch_channel="stable", os_version="OpenSearch_3.7",
                           no_schedules=False, dry_run=True)
    if os_external:
        a.os_external = os_external
    aws = E.Aws(None, a.region, dry_run=True)
    orig = E.Aws
    E.Aws = lambda *x, **k: aws
    try:
        env = E.deploy(a)
    finally:
        E.Aws = orig
    return aws.calls, env


def normalize(calls, env):
    """Temporary paths out of the dry-run calls, the creation time and the intra-run public key out of env (they
    differ on every call)."""
    txt = re.sub(r"/[^ \"']*obench-deploy-[a-z0-9_]+", "<tmp>", json.dumps(calls))
    env = {k: v for k, v in env.items() if k != "created"}
    env["intra_key"] = {k: v for k, v in env["intra_key"].items() if k != "pub"}     # a new key on every call
    return json.loads(txt), json.loads(json.dumps(env, sort_keys=True))


def test_headline_v2_deploy_plan_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    calls, env = normalize(*_deploy(tmp_path, "headline-v2"))
    want = json.loads((FIX / "d171-headline-v2-deploy-plan.json").read_text())
    assert calls == want["calls"]
    assert env == want["env"]


def test_engine_deploy_cmd_unchanged_for_us_west_2():
    from obench.campaign.engine import Engine
    want = json.loads((FIX / "d171-headline-v2-deploy-plan.json").read_text())["deploy_cmd"]
    assert Engine.deploy_cmd(_stub("headline-v2", "us-west-2", {}), "a", "p0x1a1", "/h/stacks/p0x1a1/env.json") == want


def _stub(topology, region, bind_os, pins=None):
    s = types.SimpleNamespace()
    s.spec = types.SimpleNamespace(doc={"topology": topology, "region": region,
                                        "pins": pins or {"ch_tag": "v26.10.5.57-stable"}})
    s.bind = {"ttl": "2027-01-20T00:00:00Z", "ssh_cidrs": ["198.51.100.9/32"], "key_dir": "/h/keys",
              **({"os": bind_os} if bind_os else {})}
    s.acct = lambda k: {"bucket": "b1", "data_bucket": "d1", "profile": None}
    s.py = lambda: "/h/venv/bin/python"
    s.stack_subnet = lambda k, r: "subnet-1"
    from obench.campaign.engine import Engine
    s.os_external = lambda: Engine.os_external(s)
    return s


# ------------------------------------------------------------------ deploy: the external topology
def ext_file(tmp_path, **kw):
    p = tmp_path / "os-external.json"
    p.write_text(json.dumps(dict({"endpoint": "https://search-x.example.test", "auth": "basic",
                                  "basic_auth_file": "/home/ubuntu/.obench/os-basic-auth.json", "version_pin": "3.9",
                                  "label": "OS 3.9 (external)",
                                  "declared": {"version": "OpenSearch 3.9", "data_nodes": "3 x or2.4xlarge.search",
                                               "masters": "3 x m7g.large.search",
                                               "storage": "gp3 1000 GiB / 9000 IOPS / 1000 MiB/s per node"}}, **kw)))
    return str(p)


def test_external_topology_deploys_no_domain(tmp_path, monkeypatch):
    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    calls, env = _deploy(tmp_path, "headline-v2-extos", ext_file(tmp_path))
    flat = [" ".join(c) for c in calls]
    assert not any(c.startswith("opensearch") or "service-linked-role" in c for c in flat)
    assert not any("obench-t1-domain" in c for c in flat)                      # no domain security group
    assert [c for c in flat if c.startswith("scheduler create-schedule")] and \
        not any("delete-domain" in c or "deleteDomain" in c for c in flat)      # the host stop schedule only
    pol = [c for c in calls if c[:2] == ["iam", "put-role-policy"]]
    assert pol and not any("es:" in " ".join(c) for c in pol)                  # no OpenSearch permission at all
    o = env["os"]
    assert o["external"] and o["auth"] == "basic" and o["domain"] is None and o["endpoint"].startswith("https://")
    assert (o["count"], o["instance_type"], o["masters"], o["ebs"]) == (
        3, "or2.4xlarge.search", {"count": 3, "instance_type": "m7g.large.search"},
        {"gb": 1000, "iops": 9000, "throughput": 1000})
    assert o["version_pin"] == "3.9" and o["label"] == "OS 3.9 (external)"
    assert env["region"] == "eu-west-1" and env["ch"]["instance_type"] == "r8g.4xlarge"
    assert env["client_spec"]["instance_type"] == "c7g.8xlarge" and env["client_spec"]["count"] == 2
    assert sum(c[:2] == ["ec2", "run-instances"] for c in calls) == 2


def test_topology_and_os_external_must_agree(tmp_path):
    with pytest.raises(SystemExit):
        _deploy(tmp_path, "headline-v2-extos")
    with pytest.raises(SystemExit):
        _deploy(tmp_path / "x", "headline-v2", ext_file(tmp_path))


def test_os_external_file_must_not_hold_credentials(tmp_path):
    with pytest.raises(SystemExit):
        E.external_os(ext_file(tmp_path, password=MARKER))
    with pytest.raises(SystemExit):
        E.external_os(ext_file(tmp_path, endpoint="http://plain.example.test"))


class _Rec(E.Aws):
    def __init__(self):
        super().__init__(None, "eu-west-1", dry_run=True)


def test_lifecycle_leaves_the_external_domain_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    _, env = _deploy(tmp_path, "headline-v2-extos", ext_file(tmp_path))
    p = tmp_path / "env.json"
    E.save_env(env, p)
    aws = _Rec()
    st = E.status(env, aws)
    # the dry run launched no client host; the external domain's declared price is not in our spend
    assert st["domain"]["external"] and st["spend_estimate"]["usd_per_h"] == round(3 * 1.0547, 3)
    v = E.verify_empty(env, aws)
    assert v["domain"] is False
    E.extend(str(p), aws, "2027-01-20T00:00:00Z")
    assert not any(c[0] == "opensearch" for c in aws.calls)
    assert E.sched_policy(env)["Statement"][-1]["Action"] == ["ec2:StopInstances"]


def test_env_commands_take_the_env_region(tmp_path, monkeypatch):
    p = tmp_path / "env.json"
    E.save_env({"region": "eu-west-1", "run_id": "t1", "os": {"external": True}, "resources": {}}, p)
    seen = []
    monkeypatch.setattr(E, "Aws", lambda prof, region, dry=False: seen.append(region) or None)
    monkeypatch.setattr(E, "verify_empty", lambda env, aws: {"empty": True})
    E.main(["verify", "--env", str(p)])
    E.main(["verify", "--env", str(p), "--region", "us-west-2"])
    assert seen == ["eu-west-1", "us-west-2"]


# ------------------------------------------------------------------ engine
def test_engine_deploy_cmd_external_and_region(tmp_path):
    from obench.campaign.engine import EXTERNAL_AUTH_CLIENT, Engine
    bos = {"external": True, "endpoint": "https://search-x.example.test", "auth": "basic",
           "basic_auth_file": "/opt/obench-campaign/keys/os-basic-auth.json", "declared": {"version": "OpenSearch 3.9"}}
    s = _stub("headline-v2-extos", "eu-west-1", bos, {"ch_tag": "v26.10.5.57-stable", "os_version": "3.9",
                                                      "os_label": "OS 3.9 (external)"})
    envp = tmp_path / "stacks" / "p0eu1ea1" / "env.json"
    cmd = Engine.deploy_cmd(s, "a", "p0eu1ea1", str(envp))
    assert "--topology headline-v2-extos" in cmd and "--region eu-west-1" in cmd
    assert "--os-external %s" % (envp.parent / "os-external.json") in cmd
    j = json.loads((envp.parent / "os-external.json").read_text())
    assert j == {"endpoint": bos["endpoint"], "auth": "basic", "basic_auth_file": EXTERNAL_AUTH_CLIENT,
                 "declared": bos["declared"], "version_pin": "3.9", "label": "OS 3.9 (external)"}
    with pytest.raises(RuntimeError):            # an external topology without the bindings' os
        Engine.deploy_cmd(_stub("headline-v2-extos", "eu-west-1", {}), "a", "r", str(envp))
    with pytest.raises(RuntimeError):            # bindings with an external os and a topology with a domain
        Engine.deploy_cmd(_stub("headline-v2", "us-west-2", bos), "a", "r", str(envp))


def test_engine_guards_skip_the_external_domain():
    from obench.campaign.engine import Engine
    calls = []

    class A:
        def must(self, *a):
            calls.append(a)
            return {"Reservations": [{"Instances": [
                {"InstanceId": "i-1", "Placement": {"AvailabilityZone": "eu-west-1a"}, "InstanceType": "r8g.4xlarge",
                 "State": {"Name": "running"}}]}]}
    s = types.SimpleNamespace(spec=types.SimpleNamespace(doc={"pins": {"az_id": "euw1-az1"}}),
                              stack_az=lambda r: "euw1-az1", aws=lambda k: A(), az_ids=lambda k: {"eu-west-1a": "euw1-az1"})
    env = {"run_id": "r", "os": {"external": True, "domain": None}, "resources": {"instances": ["i-1"]},
           "ch": {"hosts": [{"instance_id": "i-1", "instance_type": "r8g.4xlarge"}], "instance_type": "r8g.4xlarge",
                  "tag": "v1"}, "clients": [], "client_spec": {"instance_type": "c7g.8xlarge"}}
    g = Engine.guards(s, "a", env, None)
    assert g["ok"] and g["os_external"] and all(c[0] != "opensearch" for c in calls)


def test_auth_copy_never_reads_the_file(tmp_path):
    from obench.campaign.engine import EXTERNAL_AUTH_CLIENT, Engine
    af = auth_file(tmp_path)
    cmds, copies = [], []
    ok = types.SimpleNamespace(returncode=0, stderr="")
    s = types.SimpleNamespace(bind={"os": {"basic_auth_file": af}},
                              ssh=lambda env, c, **k: cmds.append(c) or ok,
                              scp_to=lambda env, l, r, **k: copies.append((l, r)) or ok)
    Engine.copy_external_auth(s, {}, "ip-b.internal")
    assert copies == [(af, EXTERNAL_AUTH_CLIENT)]
    assert not any(MARKER in c for c in cmds) and "/run/" not in EXTERNAL_AUTH_CLIENT
    assert any("ip-b.internal" in c for c in cmds)
    os.chmod(af, 0o644)
    with pytest.raises(RuntimeError):
        Engine.copy_external_auth(s, {}, "")


# ------------------------------------------------------------------ checks that used the AWS domain API
def test_g01_external_reads_get_root(tmp_path, monkeypatch):
    from obench.qualify import compat
    e = ext_env(tmp_path, version_pin="3.9")
    e["ch"] = {"version": "26.10.5.57", "hosts": []}

    class H:
        def json(self, m, p, *a, **k):
            return 200, {"version": {"number": "3.9.0", "build_hash": "abc123", "distribution": "opensearch"}}
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: H())
    monkeypatch.setattr("obench.backends.chhttp.ChHttp", lambda env: types.SimpleNamespace(hosts=[]))
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("no AWS client for an external domain"))
    r = compat.g01(e, str(tmp_path))
    assert r["current"]["os_version_number"] == "3.9.0" and r["current"]["os_build_hash"] == "abc123"
    assert [p for p in r["problems"] if "OpenSearch" in p] == []
    e["os"]["version_pin"] = "3.7"
    assert any("not the pinned 3.7" in p for p in compat.g01(e, str(tmp_path))["problems"])
    # the version number alone is checked: a build hash the domain reports as "unknown" is recorded, not a problem
    e["os"]["version_pin"] = "3.9.0"
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: types.SimpleNamespace(
        json=lambda m, p, *a, **k: (200, {"version": {"number": "3.9.0", "build_hash": "unknown"}})))
    r = compat.g01(e, str(tmp_path))
    assert [p for p in r["problems"] if "OpenSearch" in p or "GET /" in p] == []      # (no CH hosts in this fake)
    assert r["current"]["os_build_hash"] == "unknown" and r["current"]["os_version_number"] == "3.9.0"


def test_cold_and_cloudwatch_are_na(tmp_path):
    from obench import cold
    from obench.telemetry.collect import pull_cloudwatch
    e = ext_env(tmp_path)
    r = cold.os_cycle(e)
    assert r["na"] and "n/a" in r["reason"] and r["g16_pass"] is False
    assert "n/a" in pull_cloudwatch(e, 0, 1, str(tmp_path))["na"]


def test_osinfo_external_records_declared(tmp_path, monkeypatch):
    from obench.qualify import osinfo

    class H:
        def json(self, m, p, *a, **k):
            return 200, ([] if "_cat" in p else {})
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: H())
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("no AWS client for an external domain"))
    e = ext_env(tmp_path, declared={"data_nodes": "3 x or2.4xlarge.search"}, instance_type="or2.4xlarge.search")
    rec = osinfo.capture(e, ["obench-logs-r1"], str(tmp_path / "os-indices.json"))
    assert rec["domain"]["external"] and "not verified" in rec["domain"]["note"]


def test_g14_refused_setting_on_external_is_recorded(tmp_path, monkeypatch):
    from obench.qualify import hooks

    class H:
        def json(self, m, p, *a, **k):
            return 200, {"defaults": {"analytics.shard_bucket_oversampling_factor": "1",
                                      "search.concurrent.max_slice_count": "0"}}
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: H())
    out = tmp_path / "runs" / "r" / "u" / "a1"
    out.mkdir(parents=True)
    e = ext_env(tmp_path)
    e["os_cluster_settings"] = {"status": 403, "ok": False, "refused_on_external": True}
    r = hooks.g14(e, str(out))
    assert r["status"] == "pass" and r["not_applied_external"]
    e2 = {k: v for k, v in e.items() if k != "os_cluster_settings"}
    e2["os"] = dict(e["os"], external=False)
    assert hooks.g14(e2, str(out))["status"] == "fail"           # unchanged for a domain of our own


# ------------------------------------------------------------------ reports
def test_report_relabels_only_external_runs(tmp_path):
    from obench.report import extos
    html = "<header>OS-OPT (Amazon OpenSearch Service, Optimized engine) vs CH</header><p>OS-OPT data nodes</p>"
    assert extos.relabel(html, None) == html
    e = ext_env(tmp_path, label="OS 3.9 (external)", declared={"data_nodes": "3 x or2.4xlarge.search"})
    lab = extos.label(e)
    out = extos.relabel(html, lab)
    assert "OS-OPT" not in out and "OS 3.9 (external) data nodes" in out and extos.DECLARED in out
    assert extos.label({"os": {"domain": "obench-x"}}) is None
    assert "not verified" in extos.note_html(e)
    from obench.report import envinfo
    rows = envinfo.hardware_rows(e, {})
    assert "not verified" in rows[0][4]
    assert "not verified" not in envinfo.hardware_rows({"os": {"count": 3, "instance_type": "or2.4xlarge.search"}},
                                                       {})[0][4]


def test_marker_password_is_written_nowhere(tmp_path, monkeypatch, capsys):
    """env.json and the run env name only the credentials file; a report built from them, the logs of a deploy
    and the result upload of a run directory hold no password."""
    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    _, env = _deploy(tmp_path, "headline-v2-extos", ext_file(tmp_path))
    env["os"]["basic_auth_file"] = auth_file(tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    E.save_env(env, run / "env.json")
    h = os_http(env)
    h.prepare("GET", "/")                                         # the header exists only in memory
    from obench.report import extos
    (run / "report.html").write_text(extos.relabel("OS-OPT", extos.label(env)) + extos.note_html(env))
    for f in [p for p in tmp_path.rglob("*") if p.is_file() and p.name != "os-basic-auth.json"]:
        assert MARKER not in f.read_text(errors="replace"), f
    assert MARKER not in json.dumps(env) and MARKER not in repr(h.__dict__.get("endpoint"))
    out = capsys.readouterr()
    assert MARKER not in out.out and MARKER not in out.err                      # the deploy's log lines
    from obench.campaign.engine import EXTERNAL_AUTH_CLIENT
    assert not EXTERNAL_AUTH_CLIENT.startswith("/home/ubuntu/run/")             # never in the archived run dir


# ------------------------------------------------------------------ the AZ probe
def test_az_probe_recommends_the_closest_az_that_offers_every_type():
    import importlib.util
    spec = importlib.util.spec_from_file_location("azprobe", Path(__file__).resolve().parents[2] / "deploy" /
                                                  "azprobe.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    need = ["c7g.8xlarge", "r8g.4xlarge"]

    def az(p50, p90=None, err=0, offered=True):
        return {"offered": {t: offered for t in need},
                "result": {"get_health": {"p50": p50, "p90": p90 or p50 + 1, "errors": err}}}
    azs = {"euw1-az1": az(2.0), "euw1-az2": az(0.5, offered=False), "euw1-az3": az(1.0), "euw1-az4": az(0.1, err=3)}
    r = m.recommend(azs, need)
    assert r["az_id"] == "euw1-az3" and "2 AZ IDs" in r["why"]
    assert m.recommend({"x": {"offered": {}, "error": "no SSH"}}, need)["az_id"] is None
    assert "warning" not in r
    azs["euw1-az3"]["result"]["get_health"]["http_status"] = {"401": 300}
    assert "credentials were rejected" in m.recommend(azs, need)["warning"]
    assert m.topology_types("headline-v2-extos") == ["c7g.8xlarge", "c7g.large", "r8g.4xlarge"]


# ------------------------------------------------------------------ D-173 failed executions on an external target
def test_failed_execution_rows_render_on_an_external_target_without_aws(tmp_path, monkeypatch):
    """D-173 reads failed executions from the client's requests.parquet only, so a round on an external domain lists
    them (G-07 rows) in the full and concise reports, relabelled, with no AWS call at all."""
    import subprocess

    import boto3
    import test_failed_executions as TF
    import test_report_viz as V
    from test_report_concise import _build
    orig_main = V.main_run

    def main_run(tmp, rid, rnd, k):
        out = orig_main(tmp, rid, rnd, k)
        p = tmp / "runs" / rid / "env.redacted.json"
        e = json.loads(p.read_text())
        e["os"] = {"external": True, "label": "OS 3.9 (external)", "count": 3, "instance_type": "or2.4xlarge.search",
                   "declared": {"data_nodes": "3 x or2.4xlarge.search"}}
        p.write_text(json.dumps(e))
        return out
    monkeypatch.setattr(V, "main_run", main_run)
    import test_report_concise
    monkeypatch.setattr(test_report_concise, "main_run", main_run, raising=False)
    TF._with_failure(monkeypatch)
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("AWS client %s" % (a,)))
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: pytest.fail("AWS session"))
    real_run = subprocess.run

    def no_aws(cmd, *a, **k):
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("aws"):
            pytest.fail("aws CLI call %s" % (cmd[:3],))
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", no_aws)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    for html in (full, page):
        i = html.index('id="failed-executions"')
        sec = html[i:html.index("</table>", i)]
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert cells[:5] == ["Q38", "hot", "15", "cli-b", "2026-11-20T14:01:18.147Z"] and "RemoteDisconnected" in cells
        assert "OS 3.9 (external)" in sec and "OS-OPT" not in sec
    assert "not verified" in full


# ------------------------------------------------------------------ the Phase B path: proxy and hub attach
REPO = Path(__file__).resolve().parents[2]


def _oneclick():
    import importlib.util
    import sys
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_d171", REPO / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_d171"] = m
    spec.loader.exec_module(m)
    return m


def test_every_operator_ssh_of_the_up_path_honours_the_proxy(tmp_path, monkeypatch):
    """The devdesk may not reach new public addresses: every SSH and SCP that `up` makes from the operator machine
    (oneclick to the controller; mc-hub.sh, mc-up.sh, mc-allow.sh's verify.sh to the controller; the dashboard build
    host) takes OBENCH_SSH_PROXY, and only when it is set. The stack itself is reached from the controller."""
    oc = _oneclick()
    e = object.__new__(oc.Env)
    e.key, e.state = tmp_path / "k.pem", tmp_path
    monkeypatch.delenv("OBENCH_SSH_PROXY", raising=False)
    assert not any("ProxyCommand" in x for x in e.ssh_base("192.0.2.1"))
    monkeypatch.setenv("OBENCH_SSH_PROXY", "ssh -W %h:%p ubuntu@192.0.2.9")
    assert "ProxyCommand=ssh -W %h:%p ubuntu@192.0.2.9" in e.ssh_base("192.0.2.1")
    for f in ("deploy/mc-hub.sh", "deploy/mc-up.sh", "mission-control/verify.sh"):
        src = (REPO / f).read_text()
        for line in [ln for ln in src.splitlines() if re.match(r"^\s*(SSH|SCP)=\((ssh|scp) ", ln)]:
            assert '${OBENCH_SSH_PROXY:+-o "ProxyCommand=$OBENCH_SSH_PROXY"}' in line, (f, line)
    assert "OBENCH_SSH_PROXY" in (REPO / "deploy" / "oneclick.py").read_text().split("def build_app", 1)[1][:2500]


def test_an_eu_west_1_controller_attaches_to_the_us_west_2_hub_in_its_region(tmp_path, monkeypatch):
    oc = _oneclick()
    e = object.__new__(oc.Env)
    e.a = argparse.Namespace(mc="hub", app=None, controls="false", allow_cidr=[], profile="p",
                             spec="campaigns/eu-xs-dry-run-01.yaml")
    e.cid, e.region, e._hub_reg = "p0eu1", "eu-west-1", "us-west-2"
    e.key, e.state = tmp_path / "k.pem", tmp_path
    e.hub_exists = lambda: True
    e.hub_outputs = lambda: {"Url": "https://mc.example/mc/"}
    ran = []
    monkeypatch.setattr(oc, "run", lambda cmd, **k: ran.append(cmd))
    url = e.mc_hub_attach("subnet-1", ["192.0.2.0/24"], "192.0.2.5", "i-0")
    [cmd] = ran
    assert cmd[cmd.index("--region") + 1] == "us-west-2" and "--app" not in cmd and "--controls" not in cmd
    assert "--ttl" not in cmd and "--allow-cidr" not in cmd           # the hub keeps its own TTL, controls and app
    assert url.startswith("https://mc.example/mc/#c=p0eu1-eu-xs-dry-run-01")


def test_hub_attach_adds_only_the_controller_and_keeps_the_hub_parameters(tmp_path):
    """mc-hub.sh attach for the new controller: mc-up gets the hub's own TTL and ControlsEnabled, its old entries
    (the other controllers held during the proof, the operator entry re-added after it) plus the controller's /32, and
    no app or controls change."""
    import test_mc_hub_deploy as H
    t, b, log = H.tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    old = ("%s/32 # controller d0\n198.51.100.20/32 # controller d2\n198.51.100.21/32 # controller d3\n"
           "198.51.100.0/24 # operator\n" % H.OTHER)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(old)
    (log / "s3" / "hubb" / "app").mkdir(parents=True)
    (log / "s3" / "hubb" / "app" / "index.html").write_text("<html>")
    r = H.hub(tmp_path, t, b, log, "attach", "--deployment", "p0eu1", "--region", "us-west-2", *H.CTL_ARGS,
              OBENCH_SSH_PROXY="ssh -W %h:%p ubuntu@192.0.2.9")
    assert r.returncode == 0, r.stdout + r.stderr
    call = (log / "mcup.log").read_text()
    assert "--ttl 2030-01-01T00:00:00Z" in call and "--controls false" in call and "--region us-west-2" in call
    for c in (H.OTHER, "198.51.100.20", "198.51.100.21"):
        assert "--keep-cidr %s/32" % c in call
    before = {ln.split()[0] for ln in old.splitlines()}
    assert set((log / "mcup-cidrs.txt").read_text().split()) == before | {H.CTL + "/32"}
    assert {ln.split()[0] for ln in H.kept(log).splitlines()} == before | {H.CTL + "/32"}
    aws = (log / "aws.log").read_text()
    assert "update-stack" not in aws and "create-stack" not in aws    # the stack changes only inside mc-up.sh

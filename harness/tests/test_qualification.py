# SPDX-License-Identifier: Apache-2.0
"""Qualification and setup: cluster settings are read and never set, expected settings halt a run, external
OpenSearch domains are read only with basic auth and never changed, schema and setup captures, index reuse and
key material."""
import argparse
import copy
import json
import os
import re
import shutil
import stat
import subprocess
import types
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from obench import archive, catalog, cli, conductor, env as E, env as env_mod, oslayout, setupcap
from obench.backends import fake
from obench.backends.ppl import OsHttp, os_http
from obench.catalog import REPO_ROOT
from obench.drivers import ingest
from obench.loaders import ch_insert, os_bulk
from obench.qualify import cal, chinfo, hooks, osinfo, template_retest
from obench.redact import scrub
from obench.report import clustersettings as cs, envinfo, model, schemas, setup
from obench.select import Selection, build_steps


ROOT = Path(__file__).resolve().parents[2]
FX = json.loads((Path(__file__).parent / "fixtures" / "d271-cluster-settings.json").read_text())


class Http:
    def __init__(self, answer, status=200):
        self.answer, self.status, self.calls = answer, status, []

    def json(self, m, p, *a, **k):
        self.calls.append((m, p))
        return self.status, self.answer


def _env(tmp_path, rnd=1):
    # D-403: these tests are about what G-14 records, so they drop the default slice-count expectation
    # (test_d403_default_expected checks it)
    return {"round": rnd, "os": {"external": True, "endpoint": "https://search.example"},
            "os_expect_cluster_settings": {"search.concurrent.max_slice_count": None}}


def _unit(tmp_path, name):
    d = tmp_path / "runs" / "run1" / name / "a1"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ D-270: nothing is set
def test_prepare_sends_no_put(tmp_path, monkeypatch):
    from obench import prepare
    from obench.backends import ppl
    h = Http({})
    monkeypatch.setattr(ppl, "os_http", lambda env: h)
    envp = tmp_path / "env.json"
    envp.write_text(json.dumps({"run_id": "stack1", "region": "us-west-2", "data_bucket": "b",
                                "os": {"count": 3, "external": True, "endpoint": "https://search.example"},
                                "ch": {"count": 3}}))
    out = prepare.prepare(str(envp), str(tmp_path / "out" / "env-run.json"), str(tmp_path / "data"), {}, archive=False)
    assert h.calls == [("GET", "/")] and "os_cluster_settings" not in out


def test_no_cluster_settings_file_and_no_put_allowed():
    from obench.backends.ppl import external_allowed
    assert not (ROOT / "schemas" / "opensearch" / "cluster-settings.json").exists()
    assert external_allowed("PUT", "/_cluster/settings") is False
    for f in ("harness/obench/prepare.py", "harness/obench/loaders/os_bulk.py", "harness/obench/qualify/hooks.py"):
        assert "cluster-settings.json" not in (ROOT / f).read_text()
        assert '"PUT", "/_cluster/settings"' not in (ROOT / f).read_text()


def test_values_that_may_name_a_secret_or_an_address_are_withheld():
    r = hooks.tracked_settings({"defaults": {
        "plugins.query.datasources.encryption.masterkey": "abc", "plugins.query.slowlog.warn": "5s",
        "plugins.query.executionengine.spark.config": "{}", "plugins.sql.x": "arn:aws:iam::123456789012:role/x",
        "analytics.y": "https://h.example/", "analytics.z": "10.0.0.1"}})["tracked"]
    w = {k for k, v in r.items() if v["value"] == hooks.G14_WITHHELD}
    assert w == {"plugins.query.datasources.encryption.masterkey", "plugins.query.executionengine.spark.config",
                 "plugins.sql.x", "analytics.y", "analytics.z"}
    assert r["plugins.query.slowlog.warn"]["value"] == "5s" and all(v["source"] == "default" for v in r.values())


# ------------------------------------------------------------------ D-271: the reports
def _record(tmp_path, monkeypatch, dom, units=("r1-COMPAT-os", "r1-TC-SER-01-os")):
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: Http(FX[dom]["settings"]))
    for u in units:
        r = hooks.g14(_env(tmp_path), str(_unit(tmp_path, u)))
        (_unit(tmp_path, u) / "compat").mkdir(exist_ok=True)
        (_unit(tmp_path, u) / "compat" / "g14.json").write_text(json.dumps(r))
    return tmp_path / "runs" / "run1"


def _capture(run, test, point, dom):
    d = run / ("r1-%s-os" % test) / "a1"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"point": point, "system": "os", "os": {"cluster": dict({"status": 200},
                                                                  **hooks.tracked_settings(FX[dom]["settings"]))}}
    (d / ("setup-capture-%s.json" % point)).write_text(json.dumps(rec))


def test_timed_pass_readings(tmp_path, monkeypatch):
    run = _record(tmp_path, monkeypatch, "A")
    assert cs.run_record(run)["timed"] is None                                   # a run before D-271
    _capture(run, "TC-SER-02", "start", "A")
    _capture(run, "TC-SER-01", "end", "A")
    rec = cs.run_record(run)
    assert rec["timed"]["start"] == rec["timed"]["end"] == {k: v for k, v in rec["settings"].items()}
    h = cs.html({"run1": rec})
    assert "timed pass start" not in h and "setup-capture-start.json" in h      # equal: only the note
    _capture(run, "TC-SER-01", "end", "B")
    h = cs.html({"run1": cs.run_record(run)})
    assert "8 (persistent); timed pass start: 8 (persistent), end: 16 (persistent)" in h


ANSWER = {"defaults": {"search.concurrent.max_slice_count": "2", "analytics.shard_bucket_oversampling_factor": "1.5"}}


class FakeHttp:
    def __init__(self, answer):
        self.answer = answer

    def json(self, m, p, b=None, **k):
        assert m == "GET" and p.startswith("/_cluster/settings"), (m, p)     # D-270: G-14 never sets anything
        return 200, self.answer


class FakeRun:
    def __init__(self, root):
        self.root, self.events = root, []

    def p(self, *parts):
        import os
        return os.path.join(str(self.root), *parts)

    def event(self, kind, **k):
        self.events.append((kind, k))


def _conductor(tmp_path, monkeypatch, answer, expect):
    from types import SimpleNamespace
    from obench import conductor
    from obench.backends import ppl
    calls = []

    class Http(FakeHttp):
        def json(self, m, p, b=None, **k):
            calls.append((m, p))
            return super().json(m, p, b, **k)
    monkeypatch.setattr(ppl, "os_http", lambda env: Http(answer))
    env = {"kind": "real"}
    if expect is not None:
        env["os_expect_cluster_settings"] = expect
    c = SimpleNamespace(env=env, run=FakeRun(tmp_path), lane_env=lambda s, r: dict(env, round=r, system=s))
    steps = [SimpleNamespace(round=1, systems=["os", "ch"]), SimpleNamespace(round=1, systems=["os"]),
             SimpleNamespace(round=2, systems=["ch"])]
    return conductor.Conductor.settings_problem(c, steps), calls, c


def test_the_run_halts_before_any_unit_on_a_differing_setting(tmp_path, monkeypatch):
    import json
    why, calls, c = _conductor(tmp_path, monkeypatch, ANSWER, {"search.concurrent.max_slice_count": "16"})
    assert why == "round 1: search.concurrent.max_slice_count is 2 (default); the job expects 16 (D-378): set it on " \
                  "the domain before the run"
    assert calls == [("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")]   # once, round 1 only
    rec = json.loads((tmp_path / "cluster-settings-check.json").read_text())
    assert rec["ok"] is False and rec["rounds"][0]["got"]["search.concurrent.max_slice_count"]["value"] == "2"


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


def test_external_client_refuses_before_sending(tmp_path):
    h = os_http(ext_env(tmp_path))
    with pytest.raises(PermissionError):
        h.prepare("PUT", "/_index_template/otel-logs-optimized", {})
    with pytest.raises(PermissionError):
        h.prepare_late("DELETE", "/their-index")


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


CTL = "203.0.113.5"
OTHER = "203.0.113.77"
FAKE_AWS = r"""#!/usr/bin/env python3
import hashlib, os, pathlib, shutil, sys
log = pathlib.Path(os.environ["LOG"])
a, i = [], 1
while i < len(sys.argv):                       # drop --region R and --profile P
    if sys.argv[i] in ("--region", "--profile"):
        i += 2
        continue
    a.append(sys.argv[i]); i += 1
with open(log / "aws.log", "a") as f:
    f.write(" ".join(a) + "\n")
s3 = log / "s3"
def opt(n):
    return a[a.index(n) + 1] if n in a else None
def etag(f):
    return '"%s"' % hashlib.md5(f.read_bytes()).hexdigest()
if a[:2] == ["s3api", "get-object"]:            # s3api get-object --bucket B --key K OUTFILE [--query ETag ...]
    f = s3 / opt("--bucket") / opt("--key")
    rest, j = a[2:], 0
    while rest[j].startswith("--"):
        j += 2
    if not f.exists():
        sys.stderr.write("An error occurred (NoSuchKey) when calling the GetObject operation\n")
        sys.exit(254)
    shutil.copy(f, rest[j])
    print(etag(f))
    if os.environ.get("CHANGE_AFTER_READ") and f.name == "allowlist.txt":    # a writer that holds no lock
        with open(f, "a") as w:
            w.write("198.51.100.99/32 # operator\n")
    sys.exit(0)
if a[:2] == ["s3api", "put-object"]:
    if os.environ.get("OLD_CLI") and "--if-none-match" in a:
        sys.stderr.write("Unknown options: --if-none-match, *\n")
        sys.exit(252)
    f = s3 / opt("--bucket") / opt("--key")
    if (opt("--if-none-match") == "*" and f.exists()) or (opt("--if-match") and (not f.exists() or
                                                                                  etag(f) != opt("--if-match"))):
        sys.stderr.write("An error occurred (PreconditionFailed) when calling the PutObject operation\n")
        sys.exit(254)
    f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(opt("--body"), f)
    print(etag(f))
    sys.exit(0)
if a[:2] == ["s3api", "delete-object"]:
    f = s3 / opt("--bucket") / opt("--key")
    if f.exists():
        f.unlink()
    sys.exit(0)
if "describe-stacks" in a:
    if os.environ.get("NO_STACK"):
        sys.exit(255)
    q = a[a.index("--query") + 1] if "--query" in a else ""
    vals = {"Bucket": "hubb", "Url": "https://mc.example/mc/", "SecretId": "obench-mc-hub-basic", "ApiId": "api1",
            "PasswordCommand": "aws secretsmanager get-secret-value --secret-id obench-mc-hub-basic",
            "AllowedCidrs": os.environ.get("STACK_CIDRS", ""), "Ttl": "2030-01-01T00:00:00Z",
            "ControlsEnabled": os.environ.get("STACK_CONTROLS", "false")}
    for k, v in vals.items():
        if "'%s'" % k in q:
            print(v)
    sys.exit(0)
if a[:2] == ["s3", "cp"]:
    src, dst = a[2], a[3]
    if src.startswith("s3://"):
        f = s3 / src[5:]
        if not f.exists():
            sys.exit(1)
        if dst == "-":
            sys.stdout.write(f.read_text())
        else:
            shutil.copy(f, dst)
    else:
        f = s3 / dst[5:]
        f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, f)
    sys.exit(0)
if a[:2] == ["s3", "sync"] and a[2].startswith("s3://"):
    srcd = s3 / a[2][5:]
    for f in (srcd.rglob("*") if srcd.is_dir() else []):    # no copytree(dirs_exist_ok): any python3 runs this
        if f.is_file():
            d = pathlib.Path(a[3]) / f.relative_to(srcd)
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(f, d)
    sys.exit(0)
if "update-stack" in a and os.environ.get("UPDATE_ERR"):
    sys.stderr.write(os.environ["UPDATE_ERR"] + "\n")
    sys.exit(254)
sys.exit(0)
"""


FAKE_VERIFY = """#!/bin/sh
echo "$1" >> "$LOG/verify.log"
n=$(grep -c "^$1$" "$LOG/verify.log")
eval "f=\\${FAIL_$1:-0}"
[ "$n" -gt "$f" ] && { echo "VERIFY $1=ok"; exit 0; }
echo "VERIFY $1=fail"; exit 1
"""


FAKE_MCUP = """#!/bin/bash
echo "$*" >> "$LOG/mcup.log"
while [ $# -gt 0 ]; do [ "$1" = --cidrs-file ] && cp "$2" "$LOG/mcup-cidrs.txt"; shift; done
exit ${MCUP_RC:-0}
"""


FAKE_SSH = """#!/bin/bash
echo "ssh $*" >> "$LOG/ssh.log"
case "$*" in *"mktemp -d"*) echo /tmp/obench-x1; exit 0;; esac
case "$*" in *"bash -s"*) cat >> "$LOG/ssh-stdin.log"; exit ${PUBLISH_RC:-0};; esac
exit 0
"""


FAKE_SCP = """#!/bin/bash
echo "scp $*" >> "$LOG/scp.log"
"""


def _exe(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def tree(tmp_path, real_mc_up=False):
    t = tmp_path / "tree"
    for f in ("mc-hub.sh", "mc-allow.sh", "allowlist.py") + (("mc-up.sh",) if real_mc_up else ()):
        (t / "deploy").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "deploy" / f, t / "deploy" / f)
    if not real_mc_up:
        _exe(t / "deploy" / "mc-up.sh", FAKE_MCUP)
    _exe(t / "mission-control" / "verify.sh", FAKE_VERIFY)
    _exe(t / "tools" / "workloads_appendix.py",
         "import sys\nopen(sys.argv[sys.argv.index('--json') + 1], 'w').write('{}')\n")
    _exe(t / "tools" / "mc_publisher_lib.py", "import sys\nopen(sys.argv[1], 'w').write('')\n")
    for f in ("harness/obench/mc/publish.py", "harness/obench/mc/explain.py", "harness/obench/mc/truthcheck.py",
              "harness/obench/campaign/status.py"):
        (t / f).parent.mkdir(parents=True, exist_ok=True)
        (t / f).write_text("")
    b = tmp_path / "bin"
    _exe(b / "aws", FAKE_AWS)
    _exe(b / "ssh", FAKE_SSH)
    _exe(b / "scp", FAKE_SCP)
    log = tmp_path / "log"
    (log / "s3").mkdir(parents=True)
    for n in ("verify.log", "aws.log", "mcup.log", "ssh.log", "ssh-stdin.log"):
        (log / n).write_text("")
    return t, b, log


def hub(tmp_path, t, b, log, *args, **env):
    e = dict(os.environ, PATH="%s%s%s" % (b, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             MC_GATE_POLL_S="0", OBENCH_PROBE_IP="198.51.100.200", **env)
    return subprocess.run(["bash", str(t / "deploy" / "mc-hub.sh"), *args], capture_output=True, text=True, env=e,
                          timeout=60)


CTL_ARGS = ["--ssh-key", "k", "--ssh-host", "ubuntu@" + CTL, "--known-hosts", "kh", "--bindings-remote",
            "/opt/c/bindings.yaml", "--python-remote", "/opt/c/venv/bin/python"]


def kept(log):
    f = log / "s3" / "hubb" / "admin" / "allowlist.txt"
    return f.read_text() if f.exists() else None


class _S3:
    def __init__(self):
        self.up = []

    def upload_file(self, p, b, k):
        self.up.append(k)

    def get_paginator(self, _name):
        s = self

        class P:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k, "Size": os.path.getsize(s.local[k[len(Prefix):]])} for k in s.up]}]
        return P()


def test_archive_never_uploads_key_material(tmp_path, monkeypatch):
    rd = tmp_path / "run"
    files = {"r1-X-os/a1/result.json": "{}", "env/qualified-audit.json": "{}", "keys/intra": "PRIVATE",
             "state.lock": "",                                     # the conductor's lock file: not archived either
             "tls/server.key": "PRIVATE", "r1-X-os/a1/ca.pem": "CERT", "r1-X-os/a1/my_key.txt": "k"}
    for rel, txt in files.items():
        (rd / rel).parent.mkdir(parents=True, exist_ok=True)
        (rd / rel).write_text(txt)
    fake = _S3()
    fake.local = {rel: str(rd / rel) for rel in files}
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake)
    r = archive.archive(str(rd), "s3://b/runs/x/")
    assert r["ok"] and sorted(k[len("runs/x/"):] for k in fake.up) == ["env/qualified-audit.json",
                                                                       "r1-X-os/a1/result.json"]
    assert set(r["excluded_key_material"]) == {"keys/intra", "tls/server.key", "r1-X-os/a1/ca.pem",
                                               "r1-X-os/a1/my_key.txt"}


class _Aws:
    def __init__(self, versions):
        self.versions, self.calls = versions, []

    def __call__(self, *args, **k):
        self.calls.append(args)
        if args[:2] == ("s3api", "list-object-versions"):
            p = args[args.index("--prefix") + 1]
            return {"Versions": [v for v in self.versions if v["Key"].startswith(p)],
                    "DeleteMarkers": [{"Key": p + "intra", "VersionId": "dm"}]}
        return {}


def test_bootstrap_key_prefixes_purged_with_every_version():
    env = {"bucket": "b", "resources": {"s3_sensitive": ["runs/r/tls/", "runs/r/keys/"]}}
    vers = [{"Key": "runs/r/tls/server.key", "VersionId": "1"}, {"Key": "runs/r/tls/server.key", "VersionId": "2"},
            {"Key": "runs/r/keys/intra", "VersionId": "3"}, {"Key": "runs/r/code.tgz", "VersionId": "4"}]
    aws = _Aws(vers)
    out = env_mod.purge_sensitive(env, aws)
    assert out == {"runs/r/tls/": 3, "runs/r/keys/": 2}
    dels = [json.loads(c[c.index("--delete") + 1]) for c in aws.calls if c[1] == "delete-objects"]
    keys = {(o["Key"], o["VersionId"]) for d in dels for o in d["Objects"]}
    assert ("runs/r/code.tgz", "4") not in keys and ("runs/r/tls/server.key", "2") in keys


DB = "obench_r1"


def _live_local(db, target, mutate=None):
    """What SHOW CREATE TABLE returns for the loader's _local table: the repo statement in the server's format
    (backticks, no IF NOT EXISTS, every index with the GRANULARITY the server writes out)."""
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    cols = dict(p["columns"])
    if mutate:
        mutate(cols)
    lines = ["    `%s` %s" % (c, cols[c]) for c in p["column_order"]]
    lines += ["    INDEX %s %s GRANULARITY 1" % (k, v) for k, v in p["indices"].items()]
    t = ch_insert.table("ch", target)
    cl = p["clauses"]
    return ("CREATE TABLE %s.%s_local\n(\n%s\n)\nENGINE = %s\nPARTITION BY %s\nORDER BY %s\nSETTINGS %s" % (
        db, t, ",\n".join(lines), cl["ENGINE"], cl["PARTITION BY"], cl["ORDER BY"],
        ", ".join("%s = %s" % kv for kv in p["settings"].items())))


def _live_dist(db, target, key=None):
    from obench.chschema import SHARD_KEY
    key = key or (SHARD_KEY[target] if isinstance(SHARD_KEY, dict) else SHARD_KEY)
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    t = ch_insert.table("ch", target)
    return "CREATE TABLE %s.%s\n(\n%s\n)\nENGINE = Distributed('obench', '%s', '%s_local', %s)" % (
        db, t, ",\n".join("    `%s` %s" % (c, p["columns"][c]) for c in p["column_order"]), db, t, key)


def _cols(db, target, name):
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    out = []
    for c in p["column_order"]:
        typ = re.sub(r"\s*COMMENT\s*'[^']*'", "", re.sub(r"\s*CODEC\(.*$", "", p["columns"][c]))
        codec = (re.search(r"(CODEC\(.*\))$", p["columns"][c]) or [None, ""])[1]
        kind, expr = "", ""
        m = re.match(r"(.*?)(MATERIALIZED|ALIAS|DEFAULT)\s*(.*)$", typ)
        if m:                               # system.columns: type, default_kind, default_expression apart
            typ, kind, expr = m.group(1).strip(), m.group(2), m.group(3).strip()
        out.append([db, name, c, typ, kind, expr, codec])
    return out


def _raw_node(db=DB, mutate=None, version="26.10.5.57", server=None):
    tables, cols, create = [], [], {}
    for target in ("logs", "spans"):
        t = ch_insert.table("ch", target)
        tables.append([db, t, "Distributed", "", "", "", None, None])
        tables.append([db, t + "_local", "MergeTree", "toDate(Timestamp)", "ServiceName", "ServiceName",
                       "3336480", "123456789"])
        cols += _cols(db, target, t) + _cols(db, target, t + "_local")
        create["%s.%s" % (db, t)] = _live_dist(db, target)
        create["%s.%s_local" % (db, t)] = _live_local(db, target, mutate)
    return {"ident": [[version, "Etc/UTC"]], "tables": tables, "columns": cols,
            "indices": (["database", "table", "name", "type", "expr", "granularity", "type_full"],
                        [[db, "otel_logs_local", "idx_lower_body", "text", "lower(Body)", "1",
                          "text(tokenizer = 'splitByNonAlpha')"]]),
            "clusters": [["obench", "1", "1"], ["obench", "2", "1"], ["obench", "3", "1"]],
            "settings": (["name", "value", "tier"], [["default_format", "JSONCompact", "Production"]]),
            "merge_tree_settings": (["name", "value", "tier"], [["max_bytes_to_merge_at_max_space_in_pool",
                                                                  "161061273600", "Production"]]),
            "server_settings": (["name", "value"], server if server is not None else [["listen_host", "0.0.0.0"]]),
            "create": create}


def _pq():
    """The canonical schema as the loader expects it (every column it reads)."""
    sig = {}
    for k, v in schemas.loader_columns().items():
        sig[k] = {"files": 11 if k == "logs" else 10, "same_in_all_files": True, "differs": [],
                  "columns": [[s, "string", True] for s, _c, _t in v]}
    return {"tier": "S", "signals": sig}


def _rec(db=DB, nodes=3, **kw):
    from obench.redact import scrub_addresses
    pods = {"%s.otel_logs" % db: 2491, "%s.otel_spans" % db: 2803}
    return scrub_addresses(chinfo.build([_raw_node(db, **kw) for _ in range(nodes)], pods, _pq()),
                           keep_keys=("version",))


class FakeCh:
    hosts = ["ip-10-0-0-31.us-west-2.compute.internal", "ip-10-0-0-32.us-west-2.compute.internal"]

    def __init__(self):
        self.raw = _raw_node(server=[["listen_host", "0.0.0.0"],
                                     ["interserver_http_host", "ip-10-0-0-31.us-west-2.compute.internal"],
                                     ["ldap_bind_password", "s3cret"], ["cluster_note", "acct 123456789012"]])
        self.sql = []

    def query(self, sql, host=None, timeout_s=None, database=None):
        self.sql.append(sql)
        r = self.raw
        if sql == chinfo.HAVE_SQL:
            return {"columns": ["table", "name"], "rows": [["settings", "tier"], ["merge_tree_settings", "tier"],
                                                           ["data_skipping_indices", "type_full"]]}
        if sql.startswith("SHOW CREATE TABLE"):
            k = sql.split()[-1].replace("`", "")
            return {"columns": ["statement"], "rows": [[r["create"][k]]]}
        if "uniqExact(`__otel_materialized_k8s.pod.name`)" in sql:
            return {"columns": ["n"], "rows": [[2491 if "otel_logs" in sql else 2803]]}
        for k in ("ident", "tables", "columns", "clusters"):
            if sql == chinfo.node_queries({"settings": {"tier"}})[k]:
                return {"columns": [], "rows": r[k]}
        for k in ("indices", "settings", "merge_tree_settings", "server_settings"):
            if sql in (chinfo.node_queries({"settings": {"tier"}, "merge_tree_settings": {"tier"},
                                            "data_skipping_indices": {"type_full"}})[k],
                       chinfo.node_queries({})[k]):
                return {"columns": r[k][0], "rows": r[k][1]}
        raise AssertionError(sql)


def test_capture_is_read_only_and_records_no_hosts_addresses_or_accounts(tmp_path):
    f = FakeCh()
    env = {"account": "123456789012", "ch": {"hosts": [{"private_dns": h, "private_ip": "10.0.0.31"}
                                                       for h in f.hosts]}}
    out = tmp_path / "a1" / "ch-tables.json"
    rec = chinfo.capture(env, str(out), note="backfill", http=f)
    assert all(re.match(r"(SELECT|SHOW CREATE TABLE)\b", s) for s in f.sql)          # read-only
    txt = out.read_text()
    assert "compute.internal" not in txt and "ip-10-" not in txt and "123456789012" in txt      # D-191: kept
    assert not re.search(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])", txt.replace("26.10.5.57", ""))
    assert "s3cret" not in txt and "<hidden>" in txt
    assert rec["nodes"][0]["version"] == "26.10.5.57" and rec["nodes_count"] == 2 and rec["note"] == "backfill"
    assert rec["pods"] == {"obench_r1.otel_logs": 2491}      # the exporter's spans table has no pod column
    assert "error" in rec["parquet"]                       # this env names no dataset: recorded, not raised


def _with_capture(tmp_path, name="r1", db=DB, **kw):
    r = _run(tmp_path, name)
    _checks(r, "ch", V)
    _checks(r, "os", V)
    lc = json.load(open(os.path.join(r, "r1-TC-ING-01-ch", "a1", "load-check.json")))
    for t in lc["targets"].values():
        t["engine"]["database"] = db
    _w(os.path.join(r, "r1-TC-ING-01-ch", "a1", "load-check.json"), lc)
    _w(os.path.join(r, "r1-TC-ING-01-ch", "a1", "ch-tables.json"), _rec(db, **kw))
    return r


def test_merged_report_says_whether_rounds_match(tmp_path):
    pytest.importorskip("pyarrow")
    a = _with_capture(tmp_path, "r1", "obench_r1")
    b = _with_capture(tmp_path, "r2", "obench_r2")
    h, doc = schemas.campaign_section([a, b], REPO_ROOT)
    assert "identical live ClickHouse schemas in every captured round: <b>yes" in h
    assert doc["ch_identical_across_rounds"] is True and "Differences between rounds" not in h
    # another database created later on one kept stack is listed for that round, not counted as a difference
    cap = json.load(open(os.path.join(b, "r1-TC-ING-01-ch", "a1", "ch-tables.json")))
    cap["tables"]["obench_r2_cs.otel_logs_local"] = dict(cap["tables"]["obench_r2.otel_logs_local"], database="obench_r2_cs")
    _w(os.path.join(b, "r1-TC-ING-01-ch", "a1", "ch-tables.json"), cap)
    h, doc = schemas.campaign_section([a, b], REPO_ROOT)
    assert doc["ch_identical_across_rounds"] is True and "obench_r2_cs" in h
    c = _with_capture(tmp_path, "r3", "obench_r3", mutate=lambda x: x.update(Body="String CODEC(LZ4)"))
    h, doc = schemas.campaign_section([a, b, c], REPO_ROOT)
    assert doc["ch_identical_across_rounds"] is False and "Differences between rounds" in h
    assert "obench_r3" not in [r for r in re.findall(r"<code>(<db>[^<]*)</code>", h)]
    e, _ = envinfo.campaign_section([a, b], REPO_ROOT)
    assert "logs 2,491, spans 2,803 (the same in every round with a capture)" in e


def _w(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(d, f)


def _run(tmp_path, name="r1", ch="26.10.5.57", manifest=True):
    r = tmp_path / name
    _w(str(r / "compat" / "g01-baseline.json"), {"os_engine_version": "OpenSearch_3.7",
                                                 "os_service_software": "OpenSearch_3_7_R20261023-P2",
                                                 "ch_versions": [ch], "ch_git_hashes": ["25ea79f784e12db6d2d1"]})
    _w(str(r / "r1-COMPAT-os" / "a1" / "compat" / "g01.json"), {"current": {"os_version_number": "3.7.0"}})
    _w(str(r / "r1-COMPAT-ch" / "a1" / "compat" / "g01.json"),
       {"ch_nodes": {"a": {}, "b": {}, "c": {}}, "current": {"ch_versions": [ch]}})
    _w(str(r / "r1-TC-ENV-01-ch" / "a1" / "result.json"), {"evidence": {"audits": {
        "ch-1": {"instance_type": "r8g.4xlarge", "nproc": 16, "mem_total_kb": 129538220, "vendor": "ARM",
                 "cpu_model": "Neoverse-V2", "threads_per_core": "1", "numa_nodes": "1", "os": "Ubuntu 24.04.5 LTS",
                 "kernel": "7.0.0-1014-aws"}}}})
    data = tmp_path / ("data-" + name) / "S"
    env = {"region": "us-west-2", "az_id": "usw2-az1", "topology": "headline-v2", "ami": "ami-0123",
           "prices": {"os": 5.226, "ch": 2.8275, "client": 1.156},
           "os": {"count": 3, "instance_type": "or2.4xlarge.search", "engine_mode": "OPTIMIZED", "replicas": 0,
                  "ebs": {"gb": 1000, "iops": 9000, "throughput": 1000},
                  "masters": {"count": 3, "instance_type": "m7g.large.search"}},
           "ch": {"count": 3, "instance_type": "r8g.4xlarge", "version": ch, "tag": "v%s-stable" % ch,
                  "data": {"gb": 1000, "iops": 9000, "throughput": 1000}, "root_gb": 30},
           "clients": [{"instance_type": "c7g.8xlarge"}] * 2, "client_spec": {"root_gb": 400},
           "data_bucket": "obench-data-x-<account>",
           "datasets": {"S": {"manifest": str(data / "manifest.json"), "s3": "datasets/v3/S/42"}}}
    _w(str(r / "env.redacted.json"), env)
    _w(str(r / "versions.lock.json"), {"datasets": {"S": {"sha256": "9fd4e3"}},
                                       "ch_schema": {"files": {"otel_logs.sql": "7ebc69dad236aa"}}})
    if manifest:
        _w(str(data / "manifest.json"), {
            "generator": "obgen", "version": "0.3.0", "seed": 42,
            "tier": {"name": "S", "days": 7, "users": 200000, "nodes": 24, "replicas": 8, "rows_per_file": 1000000},
            "window": {"end": "2026-01-08T00:00:00Z"}, "rows": {"logs": 10, "spans": 8, "trace_instances": 3},
            "files": [{"signal": "logs", "bytes": 640, "rows": 10}, {"signal": "spans", "bytes": 432, "rows": 8}],
            "formats": {"share": {"plain": 0.5, "access": 0.5}}})
        _w(str(data / "check.json"), {"ok": True, "cluster_region": {"us-west-2": 18}})
    return str(r)


def _checks(run, system, vals, equal=True):
    tg = {t: {"equal": equal if t == "logs" else True, "engine": vals[t], "expected": V[t]} for t in ("logs", "spans")}
    _w(os.path.join(run, "r1-TC-ING-01-" + system, "a1", "load-check.json"), {"tier": "S", "targets": tg})


# row check readings (obench.rowcheck): group counts and totals of each signal
V = {"logs": {"groups": {"cart|2026-01-07|17": 6, "ad|2026-01-07|9": 4},
              "totals": {"rows": 10, "trace_ids": 4, "ts_min_ms": 1, "ts_max_ms": 9, "logtype": 2, "http_status": 2,
                         "user_id": 0}},
     "spans": {"groups": {"cart|2026-01-07|Ok": 8},
               "totals": {"rows": 8, "trace_ids": 3, "ts_min_ms": 1, "ts_max_ms": 9, "duration_mod_p": 123,
                          "http_route": 2}}}


T0 = 1_800_000_000.0
HOSTS = ["h1.example.test", "h2.example.test", "h3.example.test"]


def _w_d267_setup_appendix(p, doc):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(doc, f)


def _unit_d267_setup_appendix(run, name, test, system, t0, t1, params=None, client=None):
    ad = os.path.join(run, name, "a1")
    _w_d267_setup_appendix(os.path.join(ad, "manifest.json"), {"unit": name, "test": test, "system": system, "params": params or {},
                                           "client": client, "wall_start_ns": int(t0 * 1e9),
                                           "wall_end_ns": int(t1 * 1e9)})
    return ad


def _pq_d267_setup_appendix(p, rows, schema=None):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), p)


QL = pa.schema([("type", pa.string()), ("is_initial_query", pa.uint8()), ("user", pa.string()),
                ("query_kind", pa.string()), ("query", pa.string()),
                ("Settings", pa.map_(pa.string(), pa.string())), ("ProfileEvents", pa.map_(pa.string(), pa.uint64())),
                ("query_cache_usage", pa.binary())])


def _ql(ad, node, n, extra=None, hits=0, misses=3, optimize=0):
    rows = []
    for i in range(n):
        st = {"max_execution_time": "60", "database": "db_cs", **(extra or {})}
        rows.append({"type": "QueryStart", "is_initial_query": 1, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()), "ProfileEvents": [], "query_cache_usage": b"None"})
        rows.append({"type": "QueryFinish", "is_initial_query": 1, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()),
                     "ProfileEvents": [("QueryConditionCacheHits", hits), ("QueryConditionCacheMisses", misses)],
                     "query_cache_usage": b"None"})
        rows.append({"type": "QueryFinish", "is_initial_query": 0, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()), "ProfileEvents": [("QueryConditionCacheHits", 9)],
                     "query_cache_usage": b"None"})
    for _ in range(optimize):
        rows.append({"type": "QueryFinish", "is_initial_query": 1, "user": "default", "query_kind": "Optimize",
                     "query": "OPTIMIZE TABLE x FINAL", "Settings": [], "ProfileEvents": [], "query_cache_usage": b"None"})
    _pq_d267_setup_appendix(os.path.join(ad, "telemetry", "ch_query_log_%s.parquet" % node), rows, QL)


def _osstats(ad, t0, seg=(60, 45, 55), docs=(50_000_000, 83_333_333, 66_666_667), fm=((0, 0), (0, 0), (0, 0)),
             seg_end=None):
    rows = []
    for i, nid in enumerate(("nA", "nB", "nC")):
        for j, t in enumerate((t0 + 1, t0 + 2)):
            rows += [{"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.docs.count", "value": float(docs[i])},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.segments.count",
                      "value": float((seg_end or seg)[i] if j else seg[i])},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.merges.current", "value": 0.0},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "thread_pool.force_merge.completed",
                      "value": float(fm[i][j])}]
    rows += [{"t": t0 + 1, "node_id": "mgr", "node": "m", "metric": "indices.docs.count", "value": 0.0},
             {"t": t0 + 1, "node_id": "mgr", "node": "m", "metric": "thread_pool.force_merge.completed", "value": 0.0}]
    _pq_d267_setup_appendix(os.path.join(ad, "telemetry", "os_nodes_stats.parquet"), rows)


def _create(local):
    if local:
        return "CREATE TABLE db_cs.t_local (`a` String CODEC(ZSTD(3))) ENGINE = MergeTree ORDER BY a"
    return "CREATE TABLE db_cs.t (`a` String) ENGINE = Distributed('obench', 'db_cs', 't_local', if(a = '', rand(), cityHash64(a)))"


def _run_d267_setup_appendix(tmp_path, capture=False):
    run = str(tmp_path / "run-x")
    _w_d267_setup_appendix(os.path.join(run, "run.json"), {"id": "run-x"})
    _w_d267_setup_appendix(os.path.join(run, "env.redacted.json"), {
        "ch": {"count": 3, "instance_type": "r8g.4xlarge", "cluster": "obench", "user": "bench",
               "data": {"gb": 100, "iops": 3000, "throughput": 125},
               "hosts": [{"name": "ch-%d" % i, "private_dns": h} for i, h in enumerate(HOSTS, 1)]}})
    _w_d267_setup_appendix(os.path.join(run, "env", "qualified-audit.json"), {"ch-%d" % i: {"os": "Linux X", "kernel": "1.0"} for i in (1, 2, 3)})
    srv = [{"name": "openSSL.server.cacheSessions", "value": "1"}, {"name": "logger.level", "value": "trace"},
           {"name": "listen_host", "value": "192.0.2.10"}]
    nodes = [{"node": i, "version": "26.1.2", "clusters": {"obench": {"shards": 3, "replicas_per_shard": [1]}},
              "server_settings_changed": srv + [{"name": "max_server_memory_usage", "value": str(100 + i)}],
              "merge_tree_settings_changed": [], "settings_changed": [{"name": "default_format", "value": "JSONCompact",
                                                                     "set_by": "capture request"}]} for i in (1, 2, 3)]
    tables = {"db_cs.otel_logs_local": {"engine": "MergeTree", "partition_key": "toDate(ts)", "sorting_key": "a",
                                "columns": [{"name": "a", "codec": "CODEC(ZSTD(3))"}, {"name": "b", "codec": ""}],
                                "indices": [{"name": "ix", "expr": "a", "type": "bloom_filter"}],
                                "create": _create(True)},
              "db_cs.otel_logs": {"engine": "Distributed", "columns": [], "indices": [], "create": _create(False)},
              "other.otel_logs_local": {"engine": "MergeTree", "columns": [], "indices": [], "create": ""}}
    ing = _unit_d267_setup_appendix(run, "r1-TC-ING-01-cs", "TC-ING-01", "cs", T0 + 100, T0 + 360)
    _w_d267_setup_appendix(os.path.join(ing, "ch-tables.json"), {"nodes": nodes, "tables": tables})
    _w_d267_setup_appendix(os.path.join(ing, "settle.json"), {"targets": {"logs": {"segments": 30, "settled": True, "time_to_settled_s": 5.0}}})
    _w_d267_setup_appendix(os.path.join(ing, "health-before.json"), {"status": "pass", "waited_s": 0.1, "nodes": {
        h: {"merges": 0, "mutations": 0} for h in HOSTS}})
    oi = _unit_d267_setup_appendix(run, "r1-TC-ING-01-os", "TC-ING-01", "os", T0, T0 + 90)
    _w_d267_setup_appendix(os.path.join(oi, "os-indices.json"), {"captured_at": "x", "indices": {
        "logs-r1": {"docs": 120_000_000, "primaries": 6, "settings": {"sort": {"field": ["svc", "@ts"],
                                                                                "order": ["asc", "desc"]}}},
        "spans-r1": {"docs": 80_000_000, "primaries": 6, "settings": {"sort": {"field": ["svc"], "order": ["asc"]}}}}})
    _w_d267_setup_appendix(os.path.join(oi, "merge-final.json"), {"reading": "after the settle watch", "indices": {
        "logs-r1": {"segments": 12, "segments_per_shard": [2, 2, 2, 2, 2, 2]}}})
    _w_d267_setup_appendix(os.path.join(oi, "result.json"), {"targets": {"logs": {"last_ack_wall": T0 + 60}, "spans": {"last_ack_wall": T0 + 80}}})
    _osstats(oi, T0, fm=((0, 0), (0, 2), (0, 0)))
    _unit_d267_setup_appendix(run, "r1-TC-VAL-01-both", "TC-VAL-01", "both", T0 + 400, T0 + 500, {"literal_sets": 3})
    s2o = _unit_d267_setup_appendix(run, "r1-TC-SER-02-os", "TC-SER-02", "os", T0 + 680, T0 + 700, client="cli-a")
    s2c = _unit_d267_setup_appendix(run, "r1-TC-SER-02-cs", "TC-SER-02", "cs", T0 + 680, T0 + 690, client="cli-b")
    _osstats(s2o, T0 + 680)
    p = {"warmup": 10, "min_iter": 5, "max_iter": 20, "max_s": 120, "timeout_s": 60, "shuffle": True}
    s1o = _unit_d267_setup_appendix(run, "r1-TC-SER-01-os", "TC-SER-01", "os", T0 + 700, T0 + 1000, p, "cli-a")
    s1c = _unit_d267_setup_appendix(run, "r1-TC-SER-01-cs", "TC-SER-01", "cs", T0 + 700, T0 + 800, p, "cli-b")
    s4c = _unit_d267_setup_appendix(run, "r1-TC-SER-04-cs", "TC-SER-04", "cs", T0 + 1100, T0 + 1200,
                dict(p, ch_settings={"use_query_condition_cache": 0}), "cli-b")
    _osstats(s1o, T0 + 700, seg_end=(60, 44, 55))
    for ad in (s2c, s1c, s4c):
        _w_d267_setup_appendix(os.path.join(ad, "health-before.json"), {"status": "pass", "waited_s": 0.2, "nodes": {
            h: {"merges": 0, "mutations": 0} for h in HOSTS}})
    for i, node in enumerate(("n1", "n2", "n3")):
        _ql(s1c, node, 4 + i, hits=1, misses=5, optimize=1 if node == "n1" else 0)
        _ql(s4c, node, 2, extra={"use_query_condition_cache": "0"}, misses=0)
        _ql(s2c, node, 1)
    _pq_d267_setup_appendix(os.path.join(s1c, "telemetry", "ch_merges_n1.parquet"), [{"database": "system", "table": "query_log"}])
    _pq_d267_setup_appendix(os.path.join(s1c, "telemetry", "ch_merges_n2.parquet"), [], pa.schema([("database", pa.string()),
                                                                              ("table", pa.string())]))
    for ad, n in ((s1o, 10), (s1c, 20)):
        _w_d267_setup_appendix(os.path.join(ad, "result.json"), {"queries": {"Q0": {"hot": [1.0] * n}, "Q1": {"hot": [1.0] * (n - 5)}}})
        _pq_d267_setup_appendix(os.path.join(ad, "requests.parquet"),
            [{"qid": q, "purpose": pu, "literal_key": "k%d" % i, "status": "ok"} for q in ("Q0", "Q1")
             for pu, m in (("warmup", 2), ("hot", 3)) for i in range(m)])
    if capture:
        cap = {"point": "end", "os": {"indices": {"logs-r1": {"status": 200, "settings": {},
                                                               "defaults": {"index.auto_force_merge.enabled": "true"}},
                                                  "spans-r1": {"status": 403}},
                                      "cluster": {"status": 200, "defaults": {"cluster.auto_force_merge.enabled": "true"}},
                                      "shards": {"status": 200, "rows": [
                                          {"index": "logs-r1", "prirep": "p", "node": nm} for nm in
                                          ("x0", "x1", "x1", "x2", "x2", "x2")]}}}
        _w_d267_setup_appendix(os.path.join(s1o, "setup-capture-end.json"), cap)
    return run


def _rows(doc, sid):
    return {r[0]: r for s in doc["sections"] if s["id"] == sid for r in s["rows"]}


def test_appendix_reads_the_new_capture_when_present(tmp_path):
    run = _run_d267_setup_appendix(tmp_path, capture=True)
    with model.ch_schema("cs"):
        doc = setup.collect(run, catalog.REPO_ROOT)
    o = doc["values"]["os"]
    assert o["afm"]["end"]["logs-r1"] == {"index.auto_force_merge.enabled": "true"}
    assert o["afm_cluster"]["end"] == {"cluster.auto_force_merge.enabled": "true"}
    assert o["primaries"] == {"source": "capture", "per_node": [1, 2, 3]}
    rows = _rows(doc, "os")
    assert "(default)" in rows["auto force merge settings of logs-r1 (end of timing)"][1]
    assert rows["auto force merge settings of spans-r1 (end of timing)"][1] == "request refused: HTTP 403"
    assert rows["auto force merge settings (start of timing)"][1].startswith(setup.NR)


class _Http:
    def __init__(self):
        self.paths = []

    def json(self, method, path, timeout_s=0):
        self.paths.append(path)
        if path.startswith("/spans/"):
            return 403, {"error": "denied"}
        if path.startswith("/logs/_settings"):
            return 200, {"logs": {"settings": {"index.merge.policy": "tiered", "index.number_of_shards": "6"},
                                  "defaults": {"index.auto_force_merge.enabled": "true", "index.refresh_interval": "10s"}}}
        if path.startswith("/_cluster"):
            return 200, {"persistent": {}, "transient": {}, "defaults": {"cluster.auto_force_merge.enabled": "true",
                                                                         "node.auto_force_merge.segment.count": "1",
                                                                         "search.max_buckets": "1"}}
        if path.startswith("/_cat/shards"):
            return 200, [{"index": "logs", "shard": "0", "prirep": "p", "state": "STARTED", "docs": "5", "node": "a",
                          "segments.count": "3", "extra": 1}]
        if path == "/_nodes/stats/thread_pool":
            return 200, {"nodes": {"id1": {"name": "a", "thread_pool": {"force_merge": {"completed": 0, "queue": 0},
                                                                        "search": {"completed": 9}}}}}
        raise RuntimeError("unreachable")


class _Ch:
    def query(self, sql, host=None, timeout_s=0):
        if host == "h2":
            raise RuntimeError("ClickHouse %s HTTP 500: down" % host)
        assert "database = 'db'" in sql and "active" in sql
        return {"columns": ["table", "partition", "active_parts", "rows"], "rows": [["t", "2026-01-01", 4, 10]]}


def test_setup_capture_records_os_and_ch_readings_and_failures(tmp_path):
    env = {"targets": {"os_logs": "logs", "os_spans": "spans", "clickstack_database": "db"},
           "ch": {"hosts": [{"private_dns": "h1"}, {"private_dns": "h2"}]}}
    h = _Http()
    p = setupcap.take(env, "os", str(tmp_path), "start", os_client=h)
    rec = json.load(open(p))
    o = rec["os"]
    assert o["indices"]["logs"]["settings"] == {"index.merge.policy": "tiered"}
    assert o["indices"]["logs"]["defaults"] == {"index.auto_force_merge.enabled": "true"}
    assert o["indices"]["spans"]["status"] == 403 and "settings" not in o["indices"]["spans"]
    assert o["cluster"]["defaults"] == {"cluster.auto_force_merge.enabled": "true",
                                        "node.auto_force_merge.segment.count": "1"}
    assert o["shards"]["rows"][0] == {"index": "logs", "shard": "0", "prirep": "p", "state": "STARTED", "docs": "5",
                                      "node": "a", "segments.count": "3"}
    assert o["force_merge"]["nodes"]["id1"]["force_merge"] == {"completed": 0, "queue": 0}
    assert any("include_defaults=true&flat_settings=true" in x for x in h.paths)
    rec = json.load(open(setupcap.take(env, "cs", str(tmp_path), "end", ch_client=_Ch())))
    assert rec["ch"]["nodes"][0] == {"node": 1, "rows": [{"table": "t", "partition": "2026-01-01", "active_parts": 4,
                                                          "rows": 10}]}
    assert "HTTP 500" in rec["ch"]["nodes"][1]["error"] and "h2" not in json.dumps(rec["ch"]["nodes"][1])
    assert setupcap.take({"kind": "fake"}, "os", str(tmp_path), "start") is None


def test_both_views_state_the_value_and_what_the_setting_does(tmp_path):
    from obench.report import logslayout
    run = tmp_path / "r"
    (run / "r1-TC-SER-01-os" / "a1").mkdir(parents=True)
    (run / "env.redacted.json").write_text(json.dumps(ENV))
    o = FakeOs()
    rec = oslayout.prefilter_enter(ENV, o)
    (run / oslayout.RECORD).write_text(json.dumps({"enter": [rec]}))
    man = {"os_query_settings": oslayout.unit_record(rec, oslayout.in_effect(ENV, o))}
    (run / "r1-TC-SER-01-os" / "a1" / "manifest.json").write_text(json.dumps(man))
    r = logslayout.run_record(str(run))
    assert r["pre_filter_in_effect"][0]["value"] == "128" and r["pre_filter_in_effect"][0]["units"] == ["r1-TC-SER-01-os"]
    for concise in (False, True):
        h = logslayout.html({"r": r}, concise=concise)
        assert "Pre-filter threshold in effect 128 (engine default)" in h and "(D-345)" in h
        assert "The next-round document recommends 1 for the daily layout" in h
        assert "docs.opensearch.org/latest/api-reference/search-apis/search/" in h and "not a documented fact" in h
        assert "requested" not in h and "not measured" not in h


ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


class FakeOs:
    """Enough of the REST API for the daily layout: pipelines, templates, indices, aliases, cluster settings."""

    def __init__(self, refuse_settings=False):
        self.pipelines, self.templates, self.indices, self.calls = {}, {}, {}, []
        self.persistent, self.refuse = {}, refuse_settings

    def _flat(self, st):
        from obench.ossettings import _flat
        return {k if k.startswith("index.") else "index." + k: v for k, v in _flat(st).items()}

    def create(self, name, body=None):
        st, al = {}, {}
        for t in self.templates.values():
            pat = t["index_patterns"][0].rstrip("*")
            if name.startswith(pat):
                st.update(self._flat(t["template"]["settings"]))
                al.update(copy.deepcopy(t["template"].get("aliases") or {}))
        st.update(self._flat((body or {}).get("settings") or {}))
        al.update(copy.deepcopy((body or {}).get("aliases") or {}))
        self.indices[name] = {"settings": {k: (json.dumps(v) if isinstance(v, bool) else v) for k, v in st.items()},
                              "aliases": al, "docs": 0}

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        self.calls.append((method, path))
        p = path.split("?")[0]
        if p == "/_cluster/settings":
            if method == "PUT":
                if self.refuse:
                    return 401, {"Message": "Your request: '/_cluster/settings' payload is not allowed."}
                for k, v in body["persistent"].items():
                    if v is None:
                        self.persistent.pop(k, None)
                    else:
                        self.persistent[k] = str(v)
                return 200, {"acknowledged": True}
            return 200, {"persistent": dict(self.persistent), "transient": {},
                         "defaults": {oslayout.PREFILTER: "128"}}
        if p.startswith("/_ingest/pipeline/"):
            n = p.rsplit("/", 1)[1]
            if method == "PUT":
                self.pipelines[n] = body
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.pipelines.pop(n, None) else (404, {})
            return (200, {n: self.pipelines[n]}) if n in self.pipelines else (404, {})
        if p.startswith("/_index_template/"):
            n = p.rsplit("/", 1)[1]
            if method == "PUT":
                self.templates[n] = body
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.templates.pop(n, None) else (404, {})
            return (200, {"index_templates": [{"name": n, "index_template": self.templates[n]}]}) \
                if n in self.templates else (404, {})
        if p.startswith("/_alias/"):
            a = p.rsplit("/", 1)[1]
            got = {i: {"aliases": {a: v["aliases"][a]}} for i, v in self.indices.items() if a in v["aliases"]}
            return (200, got) if got else (404, {})
        if p.startswith("/_cat/indices/"):
            i = p.rsplit("/", 1)[1]
            return 200, [{"docs.count": str(self.indices[i]["docs"])}]
        parts = p.strip("/").split("/")
        i = parts[0]
        if len(parts) == 1:
            if method == "HEAD":
                return (200, {}) if i in self.indices else (404, {})
            if method == "PUT":
                self.create(i, body)
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.indices.pop(i, None) else (404, {})
        if parts[1:] == ["_mapping"]:
            if method == "GET":
                names = [x for x, v in self.indices.items() if i in v["aliases"]] or [i]
                return 200, {x: {"mappings": {"properties": self.indices[x].setdefault("props", {})}} for x in names}
            from obench.oslayout import _leaves, _tree
            cur = _leaves(self.indices[i].setdefault("props", {}))
            cur.update(_leaves(body["properties"]))
            self.indices[i]["props"] = _tree(cur)
            return 200, {"acknowledged": True}
        if parts[1:] == ["_settings"]:
            return (200, {i: {"settings": self.indices[i]["settings"]}}) if i in self.indices else (404, {})
        raise AssertionError("unexpected %s %s" % (method, path))


# ------------------------------------------------------------------------------------------------ D-51
class _Loader:
    def __init__(self, man):
        self.man = man

    def drop(self, env, t):
        return t

    def row_check(self, env, t, expected=None):
        return dict(expected or {})


def _ingest_ctx(tmp_path, monkeypatch, targets_os, scored, kind="eks"):
    man = {"checksums": {"logs": {"count": 100}, "spans": {"count": 50}}, "files": []}
    env = {"kind": kind, "loader": {"concurrent_targets": True}, "datasets": {"M": {"manifest_doc": man}}}
    monkeypatch.setattr(ingest.backends, "make_loader", lambda env, system: _Loader(man))
    calls = []

    def conc(env, system, ds, targets, out_dir, ls):
        calls.append((list(targets), out_dir))
        per = {t: {"rows": 100 if ingest.SIGNAL[t] == "logs" else 50, "seconds": 10.0 * len(calls),
                   "last_ack_wall": 1.0} for t in targets}
        per["_wall_s"] = 10.0 * len(calls)
        return per
    monkeypatch.setattr(ingest, "_load_concurrent", conc)
    params = {"targets": {"os": targets_os}, "tier": "M"}
    if scored is not None:
        params["scored_targets"] = scored
    ctx = SimpleNamespace(env=env, system="os", ad=str(tmp_path), params=params, plan=SimpleNamespace(tier="M"),
                          step=SimpleNamespace(prereq=None), live=None)
    return ctx, calls


def test_default_scored_targets_and_a_single_group(tmp_path, monkeypatch):
    ctx, calls = _ingest_ctx(tmp_path, monkeypatch, ["logs", "spans"], None)
    r = ingest.run_ingest(ctx)
    assert [c[0] for c in calls] == [["logs", "spans"]]          # no empty second group
    assert [g["scored"] for g in r["groups"]] == [True]
    assert ingest.load_groups(["qlogs"], ["logs"]) == [(["qlogs"], False)]


def _fake_run(seen):
    def run(cmd, **k):
        cfg = Path(cmd[cmd.index("-K") + 1])
        seen["mode"] = oct(cfg.stat().st_mode & 0o777)
        seen["cfg"] = cfg.read_text()
        seen["dir"] = cfg.parent
        return types.SimpleNamespace(stdout="200 0.002\n" * seen["cfg"].count("url = "), stderr="", returncode=0)
    return run


def test_curl_cross_check_keeps_sigv4_for_a_domain_of_the_stack(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", _fake_run(seen))
    frozen = types.SimpleNamespace(access_key="AKIDEXAMPLE", secret_key="s", token=None)
    creds = types.SimpleNamespace(get_frozen_credentials=lambda: frozen)
    import boto3
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: types.SimpleNamespace(get_credentials=lambda: creds))
    http = OsHttp("https://d.example.test", "us-west-2", signer=lambda *a: {})
    cal.curl_os({"region": "us-west-2"}, http, "/_plugins/_ppl", [b'{"query": "a"}'])
    assert 'aws-sigv4 = "aws:amz:us-west-2:es"' in seen["cfg"] and "\nbasic\n" not in seen["cfg"]


def _recording(d):
    calls = []
    orig = d.os.json

    def json_(method, path, body=None, **k):
        calls.append((method, path))
        return orig(method, path, body, **k)
    d.os.json = json_
    return calls


def test_g15_success_path_makes_the_same_calls_plus_a_recorded_delete(tmp_path, monkeypatch, domain):  # noqa: F811
    """No measured unit changes: on success the requests are those of before (create, load, flush, read, delete
    index, delete template, per template, in that order); the record gains `deleted`."""
    from obench.loaders import dataset
    from obench.qualify import template_retest
    man = _sample(domain.root, True)
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, dest: {"manifest": man})
    real = dataset.files_for
    monkeypatch.setattr(dataset, "files_for", lambda dd, m, sig: real(str(domain.root), m, sig))
    calls = _recording(domain)
    out = template_retest.retest({"region": "us-west-2", "os": {"count": 3}}, str(tmp_path), SAMPLE)
    kinds = [(m, p.split("?")[0].split("/")[1] if p.count("/") else p) for m, p in calls]
    for sig in ("logs", "traces"):
        seq = [m for (m, p) in calls if sig in p and "_bulk" not in p and "_cat" not in p and "_cluster" not in p]
        assert seq == ["PUT", "PUT", "POST", "DELETE", "DELETE"], (sig, seq)
    assert kinds and all(r["deleted"] == 200 for r in out["indices"].values()) and out["templates_ok"]


# ------------------------------------------------------------------ D-174 failed loads on an external target
def test_failed_load_rows_need_no_aws_on_an_external_target(tmp_path, monkeypatch):
    import boto3
    from obench import failedexec
    from obench.report import campaign_tests, concise, extos
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("AWS client"))
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: pytest.fail("AWS session"))
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda c, *a, **k: pytest.fail("aws CLI") if str(c[0]).endswith("aws")
                        else real(c, *a, **k))
    fl = failedexec.load_failures(_attempt(tmp_path))
    assert fl["failed_total"] == 2
    u = {"round": 1, "test": "TC-ING-01", "system": "os", "run": "p0eu1ea1-eu-xs-dry-run-02-a", "status": "failed",
         "gates_failed": ["G-03"], "failed_loads": fl}
    env = {"os": {"external": True, "label": "OS 3.9 (external)"}}
    full = extos.relabel(campaign_tests.fl_html([u]), extos.label(env))
    short = extos.relabel(concise.failed_html([u]), extos.label(env))
    assert "bulk 41" in full and "bulk 41" in short and "OS-OPT" not in full + short


# ------------------------------------------------------------------ Mission Control's request explanation
def test_mission_control_names_basic_auth_for_an_external_domain(tmp_path):
    from obench.mc import explain
    from obench.mc import publish as P
    b, _ = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p.bind["src"] = str(ROOT)
    spec = {"jobs": [{"id": "j", "plan": "plans/p0-XS.yaml"}]}
    assert p.explain_doc(spec)["request"]["os"]["auth"] == "SigV4 (stripped)"          # as before
    p.bind["os"] = {"external": True}
    assert "HTTP Basic" in p.explain_doc(spec)["request"]["os"]["auth"]
    assert explain.REQUEST["os"]["auth"] == "SigV4 (stripped)"                       # the module text is unchanged


def _attempt(tmp_path, with_text=True):
    ad = tmp_path / "r2-TC-ING-01-os" / "a1"
    a, b = ad / "load" / "client-cli-a", ad / "load" / "client-cli-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    rec = {"t": 1795189183.5, "lat": 0.072, "index": "obench-logs-r2", "docs": 7272, "bytes": 0, "code": 502,
           "items_429": 0, "items_err": 0}
    if with_text:
        rec.update(file="part-000003.parquet", bulk=41, error="<html>502 Bad Gateway from 10.1.2.3</html>")
    ok = {"t": 1795189180.0, "lat": 0.5, "index": "obench-logs-r2", "docs": 7000, "code": 200, "items_429": 0,
          "items_err": 0}
    (a / "bulks-11.jsonl").write_text(json.dumps(ok) + "\n" + json.dumps(rec) + "\n")
    (a / "worker.json").write_text(json.dumps({"per_file": [{"error": "AmbiguousBulkError: obench-logs-r2: bulk of "
                                                                      "7272 documents answered 502; its outcome ..."}]}))
    ins = [{"t0": 1795189170.0, "t": 1795189171.0, "lat": 1.0, "target": "spans", "file": "part-000001.parquet",
            "slice": 3, "rows": 1000000, "status": 200},
           {"t0": 1795189172.0, "t": 1795189174.25, "lat": 2.25, "target": "spans", "file": "part-000001.parquet",
            "slice": 4, "rows": 1000000, "status": 500, "error": "Code: 241. DB::Exception: memory limit exceeded",
            "ambiguous": [{"status": 500, "outcome": "unresolved"}]}]
    (b / "inserts.jsonl").write_text("".join(json.dumps(x) + "\n" for x in ins))
    return str(ad)


MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")
SAMPLE = "samples/v3/XS-sortbug-repro"
HEXV = "abc001deadbeef00"            # a remapped identifier value of a seed v3 sample: a hex string


def _logs(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("INFO"), "severity_number": pa.array([9] * n, pa.uint8()), "service_name": s("checkout"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "body": s("order placed"), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "log_attributes": pa.array([[("demo.order.amount", HEXV)]] * n, MAPT)})


def _spans(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t,
        "duration_ns": pa.array([1000] * n, pa.int64()), "trace_id": s("ab" * 16), "span_id": s("cd" * 8),
        "parent_span_id": s(""), "trace_state": s(""), "span_name": s("GET /"), "span_kind": s("SERVER"),
        "service_name": s("checkout"), "service_version": s("1"), "host_name": s("h"), "status_code": s("OK"),
        "status_message": s(""), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "span_attributes": pa.array([[("http.route", "/")]] * n, MAPT)})


ROWS = {"logs": 3, "spans": 2}


def _sample(root, typed: bool) -> dict:
    """A small sample on disk (one Parquet file per signal) and its manifest; `typed` adds `attribute_types`."""
    files = []
    for sig, mk in (("logs", _logs), ("spans", _spans)):
        p = root / sig / "part-000000.parquet"
        p.parent.mkdir(parents=True)
        pq.write_table(mk(ROWS[sig]), p)
        files.append({"path": "%s/part-000000.parquet" % sig, "signal": sig})
    man = {"files": files, "checksums": {s: {"count": n} for s, n in ROWS.items()}}
    if typed:
        man["attribute_types"] = {"types": {"log_attributes": {"demo.order.amount": "double"}}}
    return man


class _Os:
    """The OS-OPT domain: index templates, index creation, `_bulk` bodies and the PPL count per index."""

    def __init__(self):
        self.templates, self.created, self.docs = {}, [], {}
        self.endpoint = "https://os.test"

    def json(self, method, path, body=None, **k):
        if method == "PUT" and path.startswith("/_index_template/"):
            self.templates[path.rsplit("/", 1)[1]] = body
            return 200, {"acknowledged": True}
        if method == "PUT":
            self.created.append(path.strip("/"))
            return 200, {"acknowledged": True}
        if method == "POST" and path.startswith("/_bulk"):
            lines = body.decode().splitlines()
            for act, doc in zip(lines[0::2], lines[1::2]):
                self.docs.setdefault(json.loads(act)["index"]["_index"], []).append(json.loads(doc))
            return 200, {"errors": False}
        if method == "GET" and path.startswith("/_cat/shards/"):
            return 200, [{"shard": "0", "prirep": "p", "state": "STARTED"}]
        return 200, {}


@pytest.fixture
def domain(monkeypatch, tmp_path):
    os_ = _Os()
    jobs = []

    class _Http:
        def __init__(self, endpoint, region):
            pass

        def json(self, *a, **k):
            return os_.json(*a, **k)

    class _Ppl:
        def __init__(self, env, http):
            pass

        def execute(self, text, **k):
            idx = text.split()[0].split("=", 1)[1]
            return SimpleNamespace(status="ok", rows=[[len(os_.docs.get(idx, []))]], error=None)

    real_bulk = os_bulk._bulk_file

    def bulk(job):
        jobs.append(job)
        return real_bulk(job)

    monkeypatch.setattr(template_retest, "os_http", lambda env: os_)
    monkeypatch.setattr(template_retest, "PplBackend", _Ppl)
    monkeypatch.setattr(template_retest.time, "sleep", lambda s: None)
    monkeypatch.setattr(os_bulk, "OsHttp", _Http)
    monkeypatch.setattr(os_bulk, "_bulk_file", bulk)
    return SimpleNamespace(os=os_, jobs=jobs, root=tmp_path / "data")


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


DS = {"ARN": "arn:aws:es:us-west-2:123456789012:domain/obench-x1", "DomainName": "obench-x1",
      "EngineVersion": "OpenSearch_3.7", "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_7_R20261023-P2"},
      "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                        "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3},
      "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
      "EncryptionAtRestOptions": {"Enabled": True, "KmsKeyId": "arn:aws:kms:us-west-2:123456789012:key/k"},
      "DomainEndpointOptions": {"EnforceHTTPS": True, "TLSSecurityPolicy": "Policy-Min-TLS-1-2-PFS-2023-10"},
      "SoftwareUpdateOptions": {"AutoSoftwareUpdateEnabled": False}, "VPCOptions": {"AvailabilityZones": ["us-west-2b"]}}


def _tpl(name, layout="typed"):
    sub = ("legacy",) if layout == "legacy" else ()
    with open(os.path.join(REPO_ROOT, "schemas", "opensearch", *sub, name + "-index.json")) as f:
        return json.load(f)


def _live(name, mutate=None, rnd=1, layout="typed"):
    t = _tpl(name, layout)
    st = {"index": {"uuid": "u", "creation_date": "1", "provided_name": "p", "version": {"created": "1"},
                    "number_of_shards": "6", "number_of_replicas": "0", "replication": {"type": "SEGMENT"}}}
    for k, v in (t.get("settings") or {}).items():
        node = st["index"]
        parts = k.replace("index.", "", 1).split(".")
        for i, p in enumerate(parts[:-1]):
            if isinstance(node.get(p), str):     # a.b set and a.b.c too: the domain keeps "b.c" beside "b"
                parts = parts[:i] + [".".join(parts[i:])]
                break
            node = node.setdefault(p, {})
        node[parts[-1]] = [str(x) for x in v] if isinstance(v, list) else str(v)
    mp = json.loads(json.dumps(t["mappings"]))
    if mutate:
        mutate(st, mp)
    ix = "%s-r%d" % (name, rnd)
    return ix, {ix: {"settings": st}}, {ix: {"mappings": mp}}, [{"index": ix, "docs.count": "10", "pri": "6",
                                                                "rep": "0", "store.size": "2048"}]


def _rec_d120_os_live(name="obench-logs", mutate=None, rnd=1, layout="typed"):
    ix, st, mp, cat = _live(name, mutate, rnd, layout)
    ds = dict(DS, ARN=DS["ARN"].replace("x1", "x%d" % rnd))
    return dict(scrub(osinfo.build(ds, cat, st, mp, [ix]), ["123456789012"]), layout=layout)


def test_run_section_shows_domain_and_indices(tmp_path):
    a = tmp_path / "run" / "r1-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps(_rec_d120_os_live()))
    html = envinfo.os_live_html(envinfo.os_live(str(tmp_path / "run")), REPO_ROOT)
    assert "arn:aws:es:us-west-2:123456789012:domain/obench-x1" in html
    assert "OpenSearch_3_7_R20261023-P2" in html and "9000 IOPS" in html and "obench-logs-r1" in html
    assert "dynamic" in html and "&quot;traceId&quot;" in html          # the full mapping is embedded
    rec = dict(_rec_d120_os_live(), note="after the round, from the kept stack")
    assert "after the round, from the kept stack" in envinfo.os_live_html(rec, REPO_ROOT)


REPO = Path(__file__).resolve().parents[2]
SMOKE = str(REPO / "plans" / "smoke-S.yaml")


def _conductor_d249_reuse(tmp_path, sel):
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
    c, st, by = _conductor_d249_reuse(tmp_path, Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True))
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
    c2, st2, by2 = _conductor_d249_reuse(tmp_path / "b", Selection.from_args(only="TC-SER-01", query="Q7"))
    assert c2.reused_os_rounds(st2, by2) == []          # the run loads round 1 before it reads it


# ------------------------------------------------------------------ D-421: a change the service makes on its own
def _settings(dot=None, slices="16"):
    j = {"defaults": {"search.concurrent.max_slice_count": "2", "cluster.ignore_dot_indexes": "false",
                      "plugins.query.size_limit": "10000"}, "persistent": {"search.concurrent.max_slice_count": slices}}
    if dot is not None:
        j["persistent"]["cluster.ignore_dot_indexes"] = dot
    return j


def test_d421_the_service_setting_ignore_dot_indexes_is_accepted_and_reported(tmp_path, monkeypatch):
    seq = [_settings(), _settings("true"), _settings("true")]
    units = ("r1-COMPAT-os", "r1-TC-ING-01-os", "r1-TC-SER-01-os")
    for u, ans in zip(units, seq):
        monkeypatch.setattr("obench.backends.ppl.os_http", lambda env, a=ans: Http(a))
        r = hooks.g14(_env(tmp_path), str(_unit(tmp_path, u)))
        (_unit(tmp_path, u) / "compat").mkdir(exist_ok=True)
        (_unit(tmp_path, u) / "compat" / "g14.json").write_text(json.dumps(r))
        if u == units[0]:
            assert r["status"] == "pass" and "accepted" not in r
        else:
            assert r["status"] == "pass", r["detail"]
            assert r["accepted"] == ["cluster.ignore_dot_indexes changed false (default) -> true (persistent) "
                                     "during round 1"] and "D-421" in r["detail"]
    rec = cs.run_record(tmp_path / "runs" / "run1")
    assert rec["changed"] == rec["accepted"] == ["cluster.ignore_dot_indexes"]
    h = cs.html({"run1": rec})
    assert "set it from false (default) to true (persistent)" in h and "G-14 failed those units" not in h


def test_d421_any_other_change_still_fails(tmp_path, monkeypatch):
    for ans, u in ((_settings(), "r1-COMPAT-os"), (_settings("false"), "r1-TC-ING-01-os")):
        monkeypatch.setattr("obench.backends.ppl.os_http", lambda env, a=ans: Http(a))
        r = hooks.g14(_env(tmp_path), str(_unit(tmp_path, u)))
    assert r["status"] == "fail" and "accepted" not in r        # the source changed (default -> persistent), not the service's
    for ans, u in ((_settings("true"), "r1-COMPAT-os"), (_settings(), "r1-TC-ING-01-os")):
        monkeypatch.setattr("obench.backends.ppl.os_http", lambda env, a=ans: Http(a))
        r = hooks.g14(_env(tmp_path, rnd=2), str(_unit(tmp_path, u)))
    assert r["status"] == "fail"                                # true -> false is not accepted
    for ans, u in ((_settings(), "r1-COMPAT-os"), (_settings(slices="8"), "r1-TC-SER-01-os")):
        monkeypatch.setattr("obench.backends.ppl.os_http", lambda env, a=ans: Http(a))
        r = hooks.g14(_env(tmp_path, rnd=3), str(_unit(tmp_path, u)))
    assert r["status"] == "fail" and "max_slice_count changed" in r["detail"]
    assert set(hooks.G14_SERVICE_SET) == {"cluster.ignore_dot_indexes"}

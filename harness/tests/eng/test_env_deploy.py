# SPDX-License-Identifier: Apache-2.0
import argparse
import importlib.util
import json

import pytest

from obench import env as E


def test_topologies_complete():
    t = E.load_topologies()
    assert set(t) >= {"dev", "smoke", "headline"}
    for name, x in t.items():
        assert x["os"]["count"] == x["ch"]["count"] == 3, name
        assert x["os"]["ebs"] == x["ch"]["data"], name             # same per-node gp3 on both sides
        assert x["os"]["instance_type"].startswith(("or1", "or2", "om2")), name
    assert t["dev"]["os"]["replicas"] == 1 and t["dev"]["os"]["masters"] is None
    assert t["headline"]["os"]["masters"]["count"] == 3


def test_names_and_ttl():
    n = E.names({"load": "r2"})
    assert n == {"load": "r2", "os_logs": "obench-logs-r2", "os_spans": "obench-spans-r2", "ch_database": "obench_r2",
                 "cs_database": "obench_r2_cs"}
    with pytest.raises(ValueError):
        E.names({"load": "R-2"})
    assert E._iso(E.parse_ttl("2026-11-08T18:00Z")) == "2026-11-08T18:00:00Z"
    assert E._iso(E.parse_ttl("2026-11-08T18:00:00Z")) == "2026-11-08T18:00:00Z"


def test_policies_scoped(env):
    p = json.dumps(E.host_policy(env))
    assert "runs/sample1/*" in p and "domain/obench-sample1" in p and '"Resource": "*"' in p
    assert "aws:ResourceTag/Run" in json.dumps(E.sched_policy(env))
    ud = E.user_data(env, "ch")
    assert "runs/sample1/code.tgz" in ud and "bootstrap.sh ch" in ud


def test_deploy_dry_run(tmp_path):
    a = argparse.Namespace(topology="dev", run_id="t1", env=str(tmp_path / "env.json"), profile=None,
                           region="us-west-2", bucket="b", subnet="subnet-1", ssh_cidr=["203.0.113.7/32"],
                           ttl="2026-11-08T18:00Z", key_dir=str(tmp_path), owner="op", ch_version="26.10.2.103",
                           ch_channel="stable", os_version="OpenSearch_3.7", no_schedules=False, dry_run=True)
    aws = E.Aws(None, "us-west-2", dry_run=True)
    orig = E.Aws
    E.Aws = lambda *x, **k: aws
    try:
        E.deploy(a)
    finally:
        E.Aws = orig
    flat = [" ".join(c) for c in aws.calls]
    assert any(c.startswith("opensearch create-domain") and "OPTIMIZED" in c and "OBSERVABILITY" in c and
               "AutoSoftwareUpdateEnabled=false" in c for c in flat)
    assert not any("0.0.0.0/0" in c or "::/0" in c for c in flat)
    creates = [c for c in aws.calls if c[1].startswith(("create-", "run-instances"))
               and c[0] in ("ec2", "opensearch", "iam", "secretsmanager")]
    for c in creates:
        if c[1] in ("create-tags", "create-service-linked-role"):     # neither takes tags
            continue
        assert "Project" in " ".join(c) and "TTL" in " ".join(c), c[:2]
    assert sum(c[:2] == ["ec2", "run-instances"] for c in aws.calls) == 2
    slr = [i for i, c in enumerate(aws.calls) if c[:2] == ["iam", "create-service-linked-role"]]
    dom = [i for i, c in enumerate(aws.calls) if c[:2] == ["opensearch", "create-domain"]]
    assert len(slr) == 1 and slr[0] < dom[0]
    assert sum(c[:2] == ["scheduler", "create-schedule"] for c in aws.calls) == 2


def test_ch_config_render(env):
    spec = importlib.util.spec_from_file_location("ch_config", E.REPO / "infra" / "deploy" / "host" / "ch_config.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    cfg, users = m.render(env, "ch-2", "s3cret")
    assert "<listen_host>10.0.0.12</listen_host>" in cfg and "<https_port>8443</https_port>" in cfg
    assert cfg.count("<shard><replica>") == 3 and "<macros><shard>ch-2</shard></macros>" in cfg
    assert "s3cret" not in users and "password_sha256_hex" in users


def test_ch_config_override_keys_are_what_render_writes(env):
    """D-268: OVERRIDE_KEYS covers every element render() writes into config.d, and each key is written."""
    import xml.etree.ElementTree as ET
    spec = importlib.util.spec_from_file_location("ch_config", E.REPO / "infra" / "deploy" / "host" / "ch_config.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    cfg, _ = m.render(env, "ch-2", "s3cret")
    leaves = []

    def walk(el, pre):
        kids = list(el)
        if not kids:
            leaves.append(pre)
        for k in kids:
            walk(k, (pre + "." if pre else "") + k.tag)
    walk(ET.fromstring(cfg), "")
    assert leaves and all(m.from_override(p) for p in leaves)
    assert all(any(p == k or p.startswith(k + ".") for p in leaves) for k in m.OVERRIDE_KEYS)
    assert m.from_override("openSSL.server.certificateFile") and not m.from_override("openSSL.client.cacheSessions")
    assert not m.from_override("listen_hosts") and not m.from_override("logger.level")


class _RawAws:
    def __init__(self, rc, err=""):
        self.rc, self.err, self.calls = rc, err, []

    def _raw(self, args):
        self.calls.append(args)
        return self.rc, "", self.err


def test_os_service_linked_role_is_created_idempotently():
    msgs = []
    assert E.ensure_os_service_linked_role(_RawAws(0), msgs.append) == "created" and msgs
    taken = "An error occurred (InvalidInput): Service role name AWSServiceRoleForAmazonOpenSearchService has been taken"
    assert E.ensure_os_service_linked_role(_RawAws(254, taken)) == "exists"
    msgs = []
    assert E.ensure_os_service_linked_role(_RawAws(254, "AccessDenied"), msgs.append) == "unknown"
    assert "AccessDenied" in msgs[0]
    r = _RawAws(0)
    E.ensure_os_service_linked_role(r)
    assert r.calls == [["iam", "create-service-linked-role", "--aws-service-name", "opensearchservice.amazonaws.com"]]

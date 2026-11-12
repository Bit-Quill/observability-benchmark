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
    assert n == {"load": "r2", "os_logs": "obench-logs-r2", "os_spans": "obench-spans-r2",
                 "os_qlogs": "obench-qlogs-r2", "os_qlogs_tpl": "obench-qlogs-tpl-r2", "ch_database": "obench_r2"}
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
        if c[1] in ("create-tags",):
            continue
        assert "Project" in " ".join(c) and "TTL" in " ".join(c), c[:2]
    assert sum(c[:2] == ["ec2", "run-instances"] for c in aws.calls) == 2
    assert sum(c[:2] == ["scheduler", "create-schedule"] for c in aws.calls) == 2


def test_ch_config_render(env):
    spec = importlib.util.spec_from_file_location("ch_config", E.REPO / "infra" / "deploy" / "host" / "ch_config.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    cfg, users = m.render(env, "ch-2", "s3cret")
    assert "<listen_host>10.0.0.12</listen_host>" in cfg and "<https_port>8443</https_port>" in cfg
    assert cfg.count("<shard><replica>") == 3 and "<macros><shard>ch-2</shard></macros>" in cfg
    assert "s3cret" not in users and "password_sha256_hex" in users


def test_one_load_env_for_every_reader(tmp_path):
    """Every module reads env files through env.load_env: `_path` is set (the loaders and remote units need it), a
    fake env file gets the fake defaults, and save_env never writes `_path` back."""
    from obench import cli
    from obench.loaders import streamprobe
    from obench.qualify import __main__ as qmain
    assert cli.load_env is E.load_env and streamprobe.load_env is E.load_env and qmain.load_env is E.load_env
    p = tmp_path / "env.json"
    p.write_text(json.dumps({"kind": "fake", "region": "eu-west-1"}))
    env = E.load_env(str(p))
    assert env["_path"] == str(p) and env["region"] == "eu-west-1" and env["clients"] and env["datasets"]
    assert E.load_env("fake")["kind"] == "fake" and "_path" not in E.load_env(None)
    q = tmp_path / "aws.json"
    q.write_text(json.dumps({"run_id": "r1", "kind": "aws"}))
    env = E.load_env(str(q))
    assert env == {"run_id": "r1", "kind": "aws", "_path": str(q)}
    E.save_env(dict(env, ttl="x"), str(q))
    assert json.loads(q.read_text()) == {"run_id": "r1", "kind": "aws", "ttl": "x"}


def test_names_and_targets_for_agree_on_every_source():
    from obench.context import targets_for
    rt = E.round_targets()
    a, b = E.names({"round": 2, "round_targets": rt}), targets_for({"round_targets": rt}, 2)
    keys = ("os_logs", "os_spans", "os_qlogs", "os_qlogs_tpl")
    assert {k: a[k] for k in keys} == {k: b[k] for k in keys} and a["ch_database"] == b["clickhouse_database"]
    old = {"3": {"os_logs": "a", "os_spans": "b", "os_qlogs": "obench-qlogs-c", "clickhouse_database": "d"}}
    assert E.names({"round": 3, "round_targets": old})["os_qlogs_tpl"] == \
        targets_for({"round_targets": old}, 3)["os_qlogs_tpl"] == "obench-qlogs-tpl-c"
    t = targets_for({}, 1, None, "run1")
    n = E.names({"targets": t, "round": 1, "_targets_key": "k"})
    assert n["load"] == "k" and n["os_qlogs_tpl"] == t["os_qlogs_tpl"] and n["ch_database"] == t["clickhouse_database"]

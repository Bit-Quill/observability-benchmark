# SPDX-License-Identifier: Apache-2.0
"""deploy/start.sh -> oneclick start (D-168): the stopped controller is found by its Name tag, started and waited for
(running, status checks ok, its Elastic IP, SSH), then `obench env start` runs on it for the listed stacks only.
Idempotent; a missing controller or a changed address is refused."""
import argparse
import importlib.util
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_start", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_start"] = m
    spec.loader.exec_module(m)
    return m


class FakeEc2:
    def __init__(self, state="stopped", ip="203.0.113.5", n=1):
        self.state, self.ip, self.n, self.calls, self.age = state, ip, n, [], 0

    def describe_instances(self, Filters):
        self.calls.append(("describe", Filters[0]["Values"]))
        if self.state == "pending":
            self.age += 1
            if self.age >= 2:
                self.state = "running"
        inst = [{"InstanceId": "i-ctl%d" % k, "State": {"Name": self.state},
                 "PublicIpAddress": self.ip if self.state == "running" else None} for k in range(self.n)]
        return {"Reservations": [{"Instances": inst}]}

    def start_instances(self, InstanceIds):
        self.calls.append(("start", InstanceIds))
        assert self.state == "stopped"
        self.state = "pending"

    def describe_instance_status(self, InstanceIds, IncludeAllInstances):
        self.calls.append(("status", InstanceIds))
        ok = "ok" if self.state == "running" else "initializing"
        return {"InstanceStatuses": [{"InstanceId": InstanceIds[0], "InstanceStatus": {"Status": ok},
                                      "SystemStatus": {"Status": ok}}]}


def _env(oc, tmp_path, ec2, eip="203.0.113.5"):
    a = argparse.Namespace(campaign_id="d1", profile=None, region="us-west-2")
    e = object.__new__(oc.Env)
    e.a, e.cid, e.region, e.account = a, "d1", "us-west-2", "000000000000"
    e.state = tmp_path
    e.bpath = tmp_path / "bindings.yaml"
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "d1", "controller": {"eip": eip}}))
    e.key = tmp_path / "k.pem"
    e.sess = types.SimpleNamespace(client=lambda n: ec2)
    e.ssh_cmds, e.waited = [], []
    e.wait_ssh = lambda ip: e.waited.append(ip)
    e.ssh = lambda ip, cmd, **k: e.ssh_cmds.append((ip, cmd))
    return e


def test_start_starts_the_controller_then_only_the_listed_stacks(oc, tmp_path):
    ec2 = FakeEc2()
    e = _env(oc, tmp_path, ec2)
    r = e.start(["s1a", "s1b"], poll_s=0)
    assert r == {"controller": "i-ctl0", "started": True, "ip": "203.0.113.5", "stacks": ["s1a", "s1b"]}
    assert ec2.calls[0] == ("describe", ["obench-d1-ctl"])           # found by its Name tag
    assert [c for c in ec2.calls if c[0] == "start"] == [("start", ["i-ctl0"])]
    assert any(c[0] == "status" for c in ec2.calls) and e.waited == ["203.0.113.5"]
    assert len(e.ssh_cmds) == 2
    for (ip, cmd), run in zip(e.ssh_cmds, ("s1a", "s1b")):
        env = "/opt/obench-campaign/stacks/%s/env.json" % run
        assert ip == "203.0.113.5" and "-m obench.env start --env %s" % env in cmd and "test -f %s" % env in cmd


def test_start_is_idempotent_and_starts_no_stack_unless_listed(oc, tmp_path):
    ec2 = FakeEc2(state="running")
    e = _env(oc, tmp_path, ec2)
    r = e.start([], poll_s=0)
    assert r["started"] is False and not [c for c in ec2.calls if c[0] == "start"] and e.ssh_cmds == []


@pytest.mark.parametrize("ec2,msg", [(FakeEc2(n=0), "0 live instances"), (FakeEc2(n=2), "2 live instances"),
                                     (FakeEc2(ip="198.51.100.9"), "not its Elastic IP")])
def test_start_refuses_a_missing_controller_or_a_changed_address(oc, tmp_path, ec2, msg):
    e = _env(oc, tmp_path, ec2)
    with pytest.raises(SystemExit, match=msg):
        e.start(["s1a"], poll_s=0)
    assert e.ssh_cmds == []


def test_start_refuses_a_bad_stack_name_before_any_call(oc, tmp_path):
    ec2 = FakeEc2()
    e = _env(oc, tmp_path, ec2)
    with pytest.raises(SystemExit, match="not a stack run id"):
        e.start(["s1a; reboot"], poll_s=0)
    assert ec2.calls == []


def test_the_address_comes_from_the_state_directory_or_the_base_stack(oc, tmp_path):
    e = _env(oc, tmp_path, FakeEc2(), eip=None)
    e.stack_outputs = lambda name: {"ControllerIp": "192.0.2.4"} if name == "obench-d1-base" else {}
    assert e.controller_address() == "192.0.2.4"
    e.bpath.write_text(yaml.safe_dump({"controller": {"eip": "203.0.113.5"}}))
    assert e.controller_address() == "203.0.113.5"

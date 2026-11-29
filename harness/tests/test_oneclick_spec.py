# SPDX-License-Identifier: Apache-2.0
"""deploy/oneclick.py reads the stacks and dataset pins from the campaign spec (round and quick jobs)."""
import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick"] = m
    spec.loader.exec_module(m)
    return m


def test_round_job_stacks(oc):
    s = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2.yaml"))
    assert oc.spec_stacks(s) == ["MA", "MB", "SA", "SB", "XA"]


def test_quick_job_own_stacks_only(oc):
    # with params.deploy a quick job deploys its own stacks; without it, it leases the stacks of another campaign
    # and deploys none of them
    own = {"jobs": [{"id": "quick", "kind": "quick", "stack": "Q1", "params": {"deploy": True, "stacks": ["Q1", "Q2"]}}]}
    leased = {"jobs": [{"id": "quick", "kind": "quick", "stack": "A", "params": {"stacks": ["A", "C", "D", "E"]}}]}
    assert oc.spec_stacks(own) == ["Q1", "Q2"]
    assert oc.spec_stacks(leased) == ["A"]


def test_every_pinned_tier_is_copied_against_its_pin(oc):
    ds = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2.yaml"))["dataset"]
    for t in ds["tiers"]:
        assert oc.tier_pin(ds, t) == ds["pins"][t]
    one = {"tier": "S", "manifest_sha256": "m", "tiers": {"S": "x", "XS": "y"}}
    assert oc.tier_pin(one, "S") == "m"
    assert oc.tier_pin(one, "XS") == ""


def test_vcpu_in_use_leaves_out_this_deployments_own_hosts(oc):
    # a rerun of `up` finds its own controller (and a build host left by a failed [5/7]) running; VCPU_EXTRA already
    # counts both, so counting them as in use as well would need 2 to 6 vCPU more than the first run
    def inst(name, cores):
        return {"CpuOptions": {"CoreCount": cores, "ThreadsPerCore": 1}, "Tags": [{"Key": "Name", "Value": name}]}
    own = {"obench-c1-ctl", "obench-c1-mcbuild"}
    instances = [inst("obench-c1-ctl", 2), inst("obench-c1-mcbuild", 4), inst("obench-c2-ctl", 2),
                 {"CpuOptions": {"CoreCount": 8}}]                       # untagged, ThreadsPerCore absent
    assert oc.vcpu_in_use(instances, own) == (10, 2, [("obench-c1-ctl", 2), ("obench-c1-mcbuild", 4)])
    topos = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))
    used, n, _ = oc.vcpu_in_use([inst("obench-c1-ctl", 2)], own)
    assert oc.vcpu_check(topos["smoke"], 1, 36, used, n)["ok"]         # the documented minimum, on a rerun


def test_vcpu_preflight_formula_and_breakdown(oc):
    topos = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))
    # smoke: ClickHouse 3 x r8g.xlarge + clients 2 x c7g.2xlarge = 28 per stack; one stack needs 36
    v = oc.vcpu_check(topos["smoke"], 1, 32, 18, 3)
    assert (v["per_stack"], v["need"], v["free"], v["ok"]) == (28, 36, 14, False)
    assert v["lines"][0] == "vCPU per stack 28 = ClickHouse 3 x r8g.xlarge (12) + clients 2 x c7g.2xlarge (16)"
    assert "in use by 3 pending or running instance(s)" in v["lines"][2]
    assert "L-1216C47A" in v["error"] and "--desired-value 54" in v["error"]
    assert oc.vcpu_check(topos["smoke"], 1, 128, 18, 3)["ok"]
    assert not oc.vcpu_check(topos["smoke"], 1, 128, 18, 3, keep_free=80)["ok"]
    # headline: ClickHouse 3 x r8g.4xlarge + clients 2 x c7g.8xlarge = 112 per stack
    assert oc.vcpu_check(topos["headline"], 1, 1000, 0, 0)["need"] == 120


def test_vcpu_need_counts_the_stacks_that_can_be_up_at_once(oc):
    """A job with `needs` deploys only after those jobs are done, so the preflight counts the largest set of
    mutually independent jobs' stacks, not every stack in the spec."""
    s = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2-w2.yaml"))
    assert oc.spec_stacks(s) == oc.concurrent_stacks(s) == ["WM", "WS", "WX"]   # run_needs only: all three up at once
    chain = {"jobs": [{"id": "a", "stack": "A"}, {"id": "b", "stack": "B", "needs": ["a"]},
                      {"id": "c", "stack": "C", "needs": ["b"]}, {"id": "d", "stack": "D", "run_needs": ["a"]}]}
    up = oc.concurrent_stacks(chain)
    assert len(up) == 2 and "D" in up                              # run_needs do not keep a stack down
    shared = {"jobs": [{"id": "a", "stack": "A"}, {"id": "b", "stack": "A"}, {"id": "c", "stack": "C", "needs": ["a"]}]}
    assert oc.concurrent_stacks(shared) == ["A", "C"]               # b runs beside c; A counts once
    quick = {"jobs": [{"id": "q", "kind": "quick", "stack": "Q1", "params": {"deploy": True, "stacks": ["Q1", "Q2"]}},
                      {"id": "r", "stack": "R", "needs": ["q"]}]}
    assert oc.concurrent_stacks(quick) == ["Q1", "Q2"]
    topos = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))
    v = oc.vcpu_check(topos["smoke"], 3, 128, 24, 4, of_total=4)
    assert (v["need"], v["ok"]) == (3 * 28 + 8, True)
    assert "3 stack(s) up at once (of 4 in the spec" in v["lines"][1]
    assert "up at once" not in oc.vcpu_check(topos["smoke"], 1, 128, 0, 0, of_total=1)["lines"][1]


def test_eip_preflight_formula(oc):
    want = [("controller", "obench-c1-ctl"), ("dashboard build host", "obench-c1-mcbuild")]
    v = oc.eip_check(5, 4, want, {"other"})
    assert (v["need"], v["free"], v["ok"]) == (2, 1, False)
    assert v["lines"] == ["Elastic IPs need 2 = controller 1 + dashboard build host 1",
                          "Elastic IPs free 1 = quota L-0263D0A3 5 - 4 allocated in the region"]
    assert "L-0263D0A3" in v["error"] and "--desired-value 6" in v["error"]
    # a rerun of `up`: the controller's address exists and is reused, only the build host's is new
    v = oc.eip_check(5, 4, want, {"obench-c1-ctl"})
    assert (v["need"], v["ok"]) == (1, True) and v["lines"][0].endswith("; reused: controller")


class _Fake:
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __getattr__(self, name):
        def call(**kw):
            self.calls.append((name, kw))
            return self.answers[name]
        return call


def _env(oc, app=None, mc="hub", hub=True, quota=5.0, addrs=()):
    e = oc.Env.__new__(oc.Env)
    e.a = type("A", (), {"app": app, "mc": mc})()
    e.cid = "c1"
    sq = _Fake(get_service_quota={"Quota": {"Value": quota}})
    e.sess = type("S", (), {"client": lambda self, n: {"service-quotas": sq}[n]})()
    e.stack_exists = lambda name: hub and name == oc.HUB
    ec2 = _Fake(describe_addresses={"Addresses": [
        {"AllocationId": "eipalloc-%d" % k, "Tags": [{"Key": "Name", "Value": n}]} for k, n in enumerate(addrs)]})
    return e, ec2, sq


def test_eip_preflight_counts_the_addresses_up_allocates(oc):
    # the hub exists: no dashboard build, only the controller's address
    e, ec2, sq = _env(oc, addrs=("a", "b", "c", "d"))
    assert e.eip_preflight(ec2)["need"] == 1
    assert sq.calls == [("get_service_quota", {"ServiceCode": "ec2", "QuotaCode": "L-0263D0A3"})]
    # a new hub (or --mc own) builds the dashboard: two addresses at once, one free -> refused before anything is made
    e, ec2, _ = _env(oc, hub=False, addrs=("a", "b", "c", "d"))
    with pytest.raises(SystemExit, match="not enough Elastic IPs: need 2, have 1"):
        e.eip_preflight(ec2)
    e, ec2, _ = _env(oc, mc="own", app="app.tgz", addrs=("a", "b", "c", "d"))    # a pre-built app: no build host
    assert e.eip_preflight(ec2)["need"] == 1
    # a rerun: the controller's address is already allocated
    e, ec2, _ = _env(oc, hub=False, addrs=("a", "b", "c", "obench-c1-ctl"))
    assert e.eip_preflight(ec2)["need"] == 1

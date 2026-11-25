# SPDX-License-Identifier: Apache-2.0
"""D-115 placements: a spec places each logical stack in an AZ ID, the bindings give each AZ ID a subnet, the deploy
uses the stack's subnet and the guards check the stack's own AZ ID. D-116 headline-v2 topology. Job `params.tiers`."""
import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

from obench.campaign.spec import load_spec, placement_of
from obench import catalog, cli, plan

from test_campaign import FakeEngine, eng, fake_env  # noqa: F401  (eng is a fixture)

ROOT = Path(__file__).resolve().parents[2]


def _doc(**kw):
    d = {"schema": "obench-campaign/1", "name": "t", "jobs": [
        {"id": "r1", "kind": "round", "stack": "A1", "plan": "plans/p0-S.yaml", "round": 1},
        {"id": "r2", "kind": "round", "stack": "B1", "plan": "plans/p0-S.yaml", "round": 2},
        {"id": "q", "kind": "quick", "stack": "QA", "params": {"deploy": True, "stacks": ["QA", "QB"]}}]}
    d.update(kw)
    return d


def test_placement_of_maps_every_stack():
    pl = placement_of(_doc(placements={"usw2-az2": ["A1", "QA"], "usw2-az1": ["B1", "QB"]}))
    assert pl == {"A1": "usw2-az2", "QA": "usw2-az2", "B1": "usw2-az1", "QB": "usw2-az1"}
    assert placement_of(_doc()) == {}


def test_placement_of_rejects_missing_and_double_placements():
    with pytest.raises(ValueError, match="without a placement: QB"):
        placement_of(_doc(placements={"usw2-az2": ["A1", "QA"], "usw2-az1": ["B1"]}))
    with pytest.raises(ValueError, match="placed in"):
        placement_of(_doc(placements={"usw2-az2": ["A1", "B1", "QA"], "usw2-az1": ["B1", "QB"]}))


def test_p0_specs_load_and_place_two_rounds_at_once():
    sp = load_spec(str(ROOT / "campaigns" / "p0-sm-v1.yaml"))
    pl = placement_of(sp.doc)
    by = {j.id: j for j in sp.jobs}
    assert set(pl.values()) == {"usw2-az2", "usw2-az1"} and sp.doc["topology"] == "headline-v2"
    # one stack at a time per placement: each job needs the previous job of its placement
    first = [j for j in sp.jobs if j.kind == "round" and not j.params.get("report_group")]
    chains = {}
    for j in first:
        chains.setdefault(pl[j.stack], []).append(j)
    for jobs in chains.values():
        assert not jobs[0].needs and all(b.needs == [a.id] for a, b in zip(jobs, jobs[1:]))
    assert sorted((j.plan, j.round) for j in first) == sorted(
        [("plans/p0-S.yaml", r) for r in (1, 2, 3)] + [("plans/p0-M.yaml", r) for r in (1, 2, 3)])
    assert by["s-r1"].params["tiers"] == ["S", "XS"] and by["m-r1"].params["tiers"] == ["M", "XS"]
    # the repeated tier S rounds: the same plan and rounds on their own stacks, kept, reported apart
    again = [j for j in sp.jobs if j.kind == "round" and j.params.get("report_group") == "S-rerun"]
    assert sorted((j.plan, j.round) for j in again) == [("plans/p0-S.yaml", r) for r in (1, 2, 3)]
    assert not any(j.teardown for j in again) and {pl[j.stack] for j in again} == {"usw2-az2", "usw2-az1"}
    q = load_spec(str(ROOT / "campaigns" / "p0-quick.yaml"))
    assert set(placement_of(q.doc).values()) == {"usw2-az2", "usw2-az1"}


P0 = {"TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-CAL-01", "TC-CAL-02", "COMPAT", "TC-ING-01",
      "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04", "TC-AA-01", "TC-CAP-01",   # D-181: TC-CAL-02
      "TC-SER-06"}                                                                                 # D-185


@pytest.mark.parametrize("name,tier", [("p0-M", "M"), ("p0-S", "S"), ("p0-quick", "XS")])
def test_p0_plans_hold_the_p0_tests_only(name, tier):
    p = plan.load(str(ROOT / "plans" / (name + ".yaml")), catalog.load(), cli.executor_types())
    assert {t.id for t in p.tests} == P0 and p.tier == tier


def test_headline_v2_has_the_test_plan_gp3_on_both_systems():
    t = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))
    v2, v1 = t["headline-v2"], t["headline"]
    want = {"gb": 1000, "iops": 9000, "throughput": 1000}
    assert v2["os"]["ebs"] == want and v2["ch"]["data"] == want
    for k in ("instance_type", "count", "masters"):
        assert v2["os"][k] == v1["os"][k]
    assert v2["ch"]["instance_type"] == v1["ch"]["instance_type"] and v2["clients"] == v1["clients"]


def _placed(eng):
    eng.bind["accounts"]["a"]["subnets"] = {"usw2-az2": "s-az2", "usw2-az1": "s-az1"}
    eng.bind["stacks"]["A"]["az_id"] = "usw2-az1"


def test_deploy_uses_the_subnet_of_the_stacks_placement(eng):
    assert "--subnet s1 " in eng.deploy_cmd("a", "ra", "/x/env.json")       # no subnets: the account's one
    _placed(eng)
    assert "--subnet s-az1 " in eng.deploy_cmd("a", "ra", "/x/env.json")     # stack A placed in usw2-az1
    assert eng.stack_az("ra") == "usw2-az1"
    assert eng.stack_az("rb") == (eng.spec.doc.get("pins") or {}).get("az_id")
    eng.bind["stacks"]["B"]["az_id"] = "usw2-az4"
    with pytest.raises(ValueError, match="no subnet for AZ ID usw2-az4"):
        eng.deploy_cmd("a", "rb", "/x/env.json")


def test_guards_check_the_stacks_own_az(eng):
    env = fake_env("ra")                       # the fake hosts and domain are in usw2-az2
    assert not [p for p in eng.guards("a", env, None)["problems"] if "usw2-az" in p]
    _placed(eng)                               # stack A must be in usw2-az1
    probs = eng.guards("a", env, None)["problems"]
    assert any("not usw2-az1" in p for p in probs) and any(p.startswith("domain AZ") for p in probs)


def test_job_tiers_limit_the_installed_tiers(eng, tmp_path):
    job = eng.spec.jobs[0]
    ds = eng.spec.doc["dataset"]
    ds.setdefault("tiers", {}).update({"S": "datasets/v3/S/42", "M": "datasets/v3/M/42"})
    ds["pins"] = {"S": "1" * 64, "M": "2" * 64}
    job.params["tiers"] = ["S"]
    eng.code_tarball = lambda: (tmp_path / "c.tgz", "h", 1)
    eng.state["jobs"].setdefault(job.id, {})["account"] = "a"
    js = dict(eng.state["jobs"][job.id], account="a")
    try:
        eng.start_prepare(job, js, fake_env("ra"))
    except Exception:  # noqa: BLE001  the fake ssh cannot run the script; the script file is what is checked
        pass
    script = (eng.home / "stacks" / "ra" / "prep.sh").read_text()
    assert "--tier S=datasets/v3/S/42" in script and "datasets/v3/M/42" not in script and "2" * 64 not in script


def _oneclick():
    spec = importlib.util.spec_from_file_location("oneclick", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick"] = m
    spec.loader.exec_module(m)
    return m


class _Ec2:
    def __init__(self, subnets):
        self.subnets = subnets          # id -> AZ ID

    def describe_subnets(self, SubnetIds=None, Filters=None):
        if SubnetIds:
            return {"Subnets": [{"SubnetId": s, "AvailabilityZoneId": self.subnets[s]} for s in SubnetIds]}
        az = next(f["Values"][0] for f in Filters if f["Name"] == "availability-zone-id")
        return {"Subnets": [{"SubnetId": s} for s, z in self.subnets.items() if z == az and s.startswith("def-")]}


def test_up_maps_each_placement_to_a_subnet_in_its_az(tmp_path):
    pytest.importorskip("boto3")
    oc = _oneclick()
    e = oc.Env.__new__(oc.Env)
    e.region = "us-west-2"
    e.a = type("A", (), {"spec": "campaigns/p0-sm-v1.yaml", "az_id": "usw2-az2", "placement_subnet": []})()
    az = {"usw2-az1": "us-west-2b", "usw2-az2": "us-west-2a"}
    ec2 = _Ec2({"ctl": "usw2-az2", "def-b": "usw2-az1", "p-b": "usw2-az1", "p-a": "usw2-az2"})
    assert e.placement_subnets(ec2, az, "ctl") == {"usw2-az2": "ctl", "usw2-az1": "def-b"}
    e.a.placement_subnet = ["usw2-az1=p-b", "usw2-az2=p-a"]
    assert e.placement_subnets(ec2, az, "ctl") == {"usw2-az2": "p-a", "usw2-az1": "p-b"}
    e.a.placement_subnet = ["usw2-az1=p-a"]
    with pytest.raises(SystemExit, match="is in usw2-az2, not usw2-az1"):
        e.placement_subnets(ec2, az, "ctl")
    e.a.placement_subnet = ["usw2-az4=p-a"]
    with pytest.raises(SystemExit, match="does not place"):
        e.placement_subnets(ec2, az, "ctl")


class _Keys:
    def __init__(self, keys):
        self.keys = set(keys)

    def exists(self, *args, **kw):
        return args[args.index("--key") + 1] in self.keys


@pytest.mark.parametrize("marker,present,ready", [
    ("_VERIFIED", {"_READY"}, True),        # up's copy writes _READY after the same per-file check
    ("_VERIFIED", {"_VERIFIED"}, True),
    ("_READY", {"_VERIFIED"}, False),       # _VERIFIED alone is not marked ready
    (None, {"_READY"}, True),
    ("_VERIFIED", set(), False)])
def test_dataset_marker_accepts_ready_for_verified(eng, marker, present, ready):
    ds = eng.spec.doc["dataset"]
    ds["tiers"] = {"S": "datasets/v3/S/42"}
    ds.pop("samples", None)
    if marker:
        ds["ready_marker"] = marker
    else:
        ds.pop("ready_marker", None)
    eng.aws = lambda ak: _Keys({"datasets/v3/S/42/" + m for m in present})
    js = {"account": "a"}
    assert eng.datasets_ready(eng.spec.jobs[0], js) is ready
    if not ready:
        assert "(%s" % (marker or "_READY") in js["note"]     # the note names the marker it waits for


def test_p0_specs_use_the_marker_up_writes():
    for n in ("p0-quick", "p0-sm-v1"):
        assert "ready_marker" not in load_spec(str(ROOT / "campaigns" / (n + ".yaml"))).doc["dataset"]


class _Objs:
    """head-object answers: key -> description (a dict, possibly with ChecksumSHA256), absent -> None."""
    def __init__(self, objs):
        self.objs = objs

    def exists(self, *args, **kw):
        d = self.objs.get(args[args.index("--key") + 1])
        return None if d is None else dict(d, ContentLength=1)       # head-object describes what exists


def _pb_spec(eng, pin="ab" * 32):
    ds = eng.spec.doc["dataset"]
    ds["tiers"] = {"M": "datasets/v3/M/42"}
    ds.pop("samples", None)
    ds.pop("ready_marker", None)
    ds["prebuilt"] = {"M": {"prefix": "datasets/v3/M/42/os-bulk", "manifest_sha256": pin}}
    eng.spec.jobs[0].params = {"tiers": ["M"]}


def _b64(hexs):
    import base64
    return base64.b64encode(bytes.fromhex(hexs)).decode()


@pytest.mark.parametrize("objs,ready,why", [
    ({"_READY": {}, "os-bulk/_READY": {}, "os-bulk/manifest.json": {"ChecksumSHA256": _b64("ab" * 32)}}, True, None),
    ({"_READY": {}}, False, "no ready marker"),                                 # D-118: bodies never copied
    ({"_READY": {}, "os-bulk/_VERIFIED": {}}, False, "no datasets/v3/M/42/os-bulk/manifest.json"),
    ({"_READY": {}, "os-bulk/_READY": {}, "os-bulk/manifest.json": {"ChecksumSHA256": _b64("cd" * 32)}}, False,
     "is not the pin"),                                                         # D-118: the spec kept an old pin
    ({"_READY": {}, "os-bulk/_READY": {}, "os-bulk/manifest.json": {}}, True, None)])   # no checksum: marker decides
def test_prebuilt_bodies_are_checked_before_the_round(eng, objs, ready, why):
    _pb_spec(eng)
    eng.aws = lambda ak: _Objs({"datasets/v3/M/42/" + k: v for k, v in objs.items()})
    js = {"account": "a"}
    assert eng.datasets_ready(eng.spec.jobs[0], js) is ready
    if why:
        assert why in js["note"]


def test_prebuilt_of_another_tier_is_not_needed(eng):
    _pb_spec(eng)
    eng.spec.doc["dataset"]["tiers"] = {"S": "datasets/v3/S/42"}
    eng.spec.jobs[0].params = {"tiers": ["S"]}
    eng.aws = lambda ak: _Objs({"datasets/v3/S/42/_READY": {}})
    assert eng.datasets_ready(eng.spec.jobs[0], {"account": "a"}) is True


def test_a_data_wait_alerts_once_after_15_minutes(eng, monkeypatch):
    from obench.campaign import engine as E
    ds = eng.spec.doc["dataset"]
    ds["tiers"] = {"S": "datasets/v3/S/42"}
    ds.pop("samples", None)
    ds.pop("prebuilt", None)
    eng.aws = lambda ak: _Objs({})
    js = {"account": "a", "run": "r1"}
    t = [1_000_000.0]
    monkeypatch.setattr(E, "now", lambda: t[0])
    job = eng.spec.jobs[0]
    assert eng.datasets_ready(job, js) is False
    t[0] += 14 * 60
    eng.datasets_ready(job, js)
    assert not [e for e in eng.state["events"] if e["kind"] == "data_wait"]
    t[0] += 2 * 60
    eng.datasets_ready(job, js)
    t[0] += 60 * 60
    eng.datasets_ready(job, js)
    ev = [e for e in eng.state["events"] if e["kind"] == "data_wait"]
    assert len(ev) == 1 and ev[0]["level"] == "alert" and "waiting for dataset S" in ev[0]["text"]
    eng.aws = lambda ak: _Objs({"datasets/v3/S/42/_READY": {}})
    assert eng.datasets_ready(job, js) is True and "data_wait_since" not in js


def test_kept_stacks_are_reminded(eng, monkeypatch):
    from obench.campaign import engine as E
    t = [1_000_000.0]
    monkeypatch.setattr(E, "now", lambda: t[0])
    monkeypatch.setattr(E, "iso", lambda x=None: E.dt.datetime.fromtimestamp(t[0] if x is None else x,
                                                                          E.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    job = eng.spec.jobs[0]
    job.teardown = False
    eng.state["jobs"][job.id].update(phase="done", run="ckept")
    eng.remind_kept_stacks()
    t[0] += 11 * 3600
    eng.remind_kept_stacks()
    assert not [e for e in eng.state["events"] if e["kind"] == "stack_kept"]
    t[0] += 2 * 3600
    eng.remind_kept_stacks()
    ev = [e for e in eng.state["events"] if e["kind"] == "stack_kept"]
    assert len(ev) == 1 and ev[0]["level"] == "warn" and "ckept" in ev[0]["text"]
    eng.state["stacks"]["ckept"] = {"down": "x"}
    t[0] += 13 * 3600
    eng.remind_kept_stacks()
    assert len([e for e in eng.state["events"] if e["kind"] == "stack_kept"]) == 1


def test_a_w2_job_installs_its_w2_tiers_only(eng, tmp_path):
    """D-311: a job with params.workload w2 fetches its W2 tiers (--w2-tier) with their pins and no W1 tier."""
    job = eng.spec.jobs[0]
    ds = eng.spec.doc["dataset"]
    ds.setdefault("tiers", {}).update({"S": "datasets/v3/S/42", "M": "datasets/v3/M/42"})
    ds["pins"] = {"S": "1" * 64, "M": "2" * 64}
    ds["w2_tiers"] = {"S": "datasets/w2/v1/S/42", "M": "datasets/w2/v1/M/42"}
    ds["w2_pins"] = {"S": "3" * 64, "M": "4" * 64}
    job.params.update(tiers=["S"], workload="w2")
    eng.code_tarball = lambda: (tmp_path / "c.tgz", "h", 1)
    eng.state["jobs"].setdefault(job.id, {})["account"] = "a"
    js = dict(eng.state["jobs"][job.id], account="a")
    try:
        eng.start_prepare(job, js, fake_env("ra"))
    except Exception:  # noqa: BLE001
        pass
    script = (eng.home / "stacks" / "ra" / "prep.sh").read_text()
    assert "--w2-tier S=datasets/w2/v1/S/42" in script and "--tier S=" not in script
    assert "w2/S=" + "3" * 64 in script and "4" * 64 not in script and "1" * 64 not in script

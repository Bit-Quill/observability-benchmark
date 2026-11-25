# SPDX-License-Identifier: Apache-2.0
"""D-340 to D-342: a campaign added to a running controller deploys new stacks (`--new-stack`), which become kept
stacks of the controller (its stacks/ directory and its bindings), bindable by a later `--stack`, torn down by
deploy/down.sh and started by deploy/start.sh; the `provision` job kind deploys, checks and prepares a stack and ends
done with it kept; campaigns/p1-os39-pool2.yaml pre-creates SB and MB that way; a campaign on four kept stacks runs
its four jobs side by side. With the fake AWS and SSH of test_campaign and the fake systemctl of test_campaign_add."""
import argparse
import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

from obench.campaign import instance, registry
from obench.campaign import engine as eng_mod
from obench.campaign.spec import load_spec
from test_campaign import FakeEngine, fake_env

ROOT = Path(__file__).resolve().parents[2]
POOL2 = "campaigns/p1-os39-pool2.yaml"
PINS = {"ch_tag": "v26.10.5.57-stable", "os": "OpenSearch_3.9"}


def eu_env(run):
    """fake_env as the headline-v2-euw1 deploy writes it: eu-west-1, AZ ID euw1-az2, the spec's ClickHouse tag."""
    e = fake_env(run)
    e["az_id"] = "euw1-az2"
    e["ch"]["tag"] = PINS["ch_tag"]
    e["region"] = "eu-west-1"
    return e


class EuEngine(FakeEngine):
    """FakeEngine in eu-west-1: describe calls answer euw1-az2 and the pinned engine version."""

    def bg(self, name, cmd, cwd=None):
        rec = super().bg(name, cmd, cwd)
        if "obench.env deploy" in cmd:
            run = name.split("-")[1]
            self.stack_env_path(run).write_text(json.dumps(eu_env(run)))
            self.deploys = getattr(self, "deploys", []) + [(run, cmd)]
        return rec

    def aws(self, acct_key):
        base = super().aws(acct_key)

        def call(*args, check=True, parse=True):
            if args[:2] == ("ec2", "describe-instances"):
                r = base(*args)
                for i in r["Reservations"][0]["Instances"]:
                    i["Placement"]["AvailabilityZone"] = "eu-west-1a"
                return r
            if args[:2] == ("ec2", "describe-availability-zones"):
                return {"AvailabilityZones": [{"ZoneName": "eu-west-1a", "ZoneId": "euw1-az2"}]}
            if args[:2] == ("opensearch", "describe-domain"):
                return {"DomainStatus": {"ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_9_R1"},
                                         "EngineVersion": PINS["os"],
                                         "ClusterConfig": {"InstanceType": "or2.4xlarge.search"},
                                         "VPCOptions": {"AvailabilityZones": ["eu-west-1a"]}}}
            return base(*args)
        call.must = call
        call.exists = call
        return call


def _engine(home, cid, cls=EuEngine):
    inst = home / "instances" / cid
    env = dict(l.split("=", 1) for l in (inst / "instance.env").read_text().split())
    e = cls(env["SPEC"], env["BINDINGS"], log=lambda m: None)
    e.remote = {"prep.done": "PREP=ok code abc"}
    return e


class Sh:
    """systemctl and sudo, faked. `enable --now` runs the instance engine's first poll (one step per job, then its
    status and registry entry) as the unit's first poll does."""

    def __init__(self, home, active=()):
        self.home, self.active, self.calls = home, set(active), []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:3] == ["sudo", "install", "-m"] or argv[:4] == ["sudo", "install", "-D", "-m"]:
            Path(argv[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
        if argv[:3] == ["sudo", "rm", "-f"]:
            Path(argv[3]).unlink(missing_ok=True)
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 0, "active\n" if argv[2] in self.active else "inactive\n", "")
        if argv[:4] == ["sudo", "systemctl", "enable", "--now"]:
            cid = argv[4][len("obench-campaign@"):-len(".service")]
            e = _engine(self.home, cid)
            for j in e.spec.jobs:
                e.step(j)
            e.save()
            registry.upsert(e)
            self.active.add(argv[4])
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    """A controller home shaped like p1eu1's (read on the controller): deployment p1eu1 in eu-west-1, account a with
    a subnet for euw1-az2, kept stacks SA=p1eu1sa and MA=p1eu1ma with env.json and known_hosts, the Mission Control
    hub, and its own campaign p1-os39 registered with both jobs done."""
    home = tmp_path / "opt"
    b = {"campaign_id": "p1eu1", "region": "eu-west-1", "home": str(home), "src": str(ROOT),
         "key_dir": str(home / "keys"), "mirror": "s3://d-data/runs/p1eu1/",
         "status_s3": "s3://d-data/runs/p1eu1/status/", "ttl": "2027-01-20T00:00:00Z", "ssh_cidrs": ["198.51.100.9/32"],
         "registry": str(home / "campaigns.json"), "mc_hub": True,
         "controller": {"account": "a", "instance_type": "c7g.large"},
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "d-data", "data_bucket": "d-data",
                            "subnet": "subnet-a", "reserve_vcpu": 4, "subnets": {"euw1-az2": "subnet-a"}}},
         "stacks": {"MA": {"run_id": "p1eu1ma", "prefer": ["a"], "az_id": "euw1-az2"},
                    "SA": {"run_id": "p1eu1sa", "prefer": ["a"], "az_id": "euw1-az2"}}}
    home.mkdir()
    (home / "bindings.yaml").write_text(yaml.safe_dump(b, sort_keys=False))
    (home / "bindings.yaml").chmod(0o600)
    for r in ("p1eu1sa", "p1eu1ma"):
        d = home / "stacks" / r
        d.mkdir(parents=True)
        (d / "env.json").write_text(json.dumps(eu_env(r)))
        (d / "known_hosts").write_text("198.51.100.1 ssh-ed25519 AAAA %s\n" % r)
    (home / "state").mkdir()
    own = {"campaign": "p1-os39", "jobs": {"p1-os39-s": {"run": "p1eu1sa", "phase": "done"},
                                           "p1-os39-m": {"run": "p1eu1ma", "phase": "done"}},
           "stacks": {"p1eu1sa": {"account": "a"}, "p1eu1ma": {"account": "a"}}}
    (home / "state" / "campaign-state.json").write_text(json.dumps(own))
    (home / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": "p1-os39", "home": str(home), "engine_unit": "obench-campaign.service",
         "state_path": str(home / "state" / "campaign-state.json")}], "leases": []}))
    monkeypatch.setattr(instance, "UNIT_FILE", str(tmp_path / "etc" / "obench-campaign@.service"))
    monkeypatch.setattr(instance, "DROPIN_DIR", str(tmp_path / "etc" / "obench-campaign@%s.service.d"))
    return home


def _add(home, sh, spec=POOL2, stacks=(), new=("SB", "MB"), **k):
    lines = []
    rc = instance.add(str(home / "bindings.yaml"), spec, list(stacks), sh=sh, sleep=lambda s: None,
                      out=lines.append, new_items=list(new), **k)
    return rc, lines


FOUR = """schema: obench-campaign/1
name: p1-os39-four
topology: headline-v2-euw1
region: eu-west-1
pins: {az_id: euw1-az2, os_engine_version: OpenSearch_3.9, ch_tag: v26.10.5.57-stable,
       types: {os: or2.4xlarge.search, ch: r8g.4xlarge, client: c7g.8xlarge}}
placements: {euw1-az2: [STACKS]}
dataset:
  tier: S
  tiers: {S: datasets/v5/S/42}
  pins: {S: e369b49fe3567918f878dbafc9937f843b9f8cab8be3263aeca67379a1e6affd}
  manifest_sha256: e369b49fe3567918f878dbafc9937f843b9f8cab8be3263aeca67379a1e6affd
frozen:
  sweep:
    evidence: test
    os: {conc: 96, bulk_mb: 10, step: os-c96-b10}
    ch: {conc: 12, bulk_mb: 10, step: ch-c12-b10}
jobs:
%s
"""


def _four_tree(home, name="p1-os39-four", jobs=None):
    """A code tree (as deploy/campaign-add.sh --tree unpacks it) whose spec runs one round on each of SA, MA, SB and
    MB, with no `needs` between them."""
    import shutil
    st = home / ("stage-" + name)
    for d in ("plans", "infra"):
        shutil.copytree(ROOT / d, st / d)
    (st / "campaigns").mkdir(parents=True)
    (st / "harness" / "obench" / "campaign").mkdir(parents=True)
    (st / "harness" / "obench" / "campaign" / "engine.py").write_text("# the tree's engine\n")
    jobs = jobs or [("SA", "s"), ("MA", "m"), ("SB", "sb"), ("MB", "mb")]
    rows = "\n".join("  - {id: %s-%s, kind: round, stack: %s, plan: plans/p0-S.yaml, round: 1, loader_from: [sweep], "
                     "teardown: false, params: {tiers: [S]}}" % (name, x, lg) for lg, x in jobs)
    (st / "campaigns" / (name + ".yaml")).write_text((FOUR % rows).replace("p1-os39-four", name).replace(
        "STACKS", ", ".join(lg for lg, _ in jobs)))
    return st


# ------------------------------------------------------------------ end to end
def test_new_stacks_are_deployed_prepared_provisioned_kept_then_bound_by_a_four_stack_campaign(ctl):
    sh = Sh(ctl)
    rc, out = _add(ctl, sh)
    assert rc == 0 and out[-1] == "ADD=ok p1-os39-pool2", out
    inst = ctl / "instances" / "p1-os39-pool2"
    # the instance bindings: SB and MB as new stacks of the controller's account, no env_from, not existing
    ib = yaml.safe_load((inst / "bindings.yaml").read_text())
    assert ib["stacks"] == {"SB": {"run_id": "p1eu1sb", "prefer": ["a"], "az_id": "euw1-az2", "account": "a"},
                            "MB": {"run_id": "p1eu1mb", "prefer": ["a"], "az_id": "euw1-az2", "account": "a"}}
    assert ib["ttl"] == "2027-01-20T00:00:00Z" and ib["key_dir"] == str(ctl / "keys")
    assert ib["accounts"]["a"]["data_bucket"] == "d-data"
    # the controller's bindings: the new entries, written atomically after a backup of the previous file
    cb = yaml.safe_load((ctl / "bindings.yaml").read_text())
    assert cb["stacks"] == {"MA": {"run_id": "p1eu1ma", "prefer": ["a"], "az_id": "euw1-az2"},
                            "SA": {"run_id": "p1eu1sa", "prefer": ["a"], "az_id": "euw1-az2"},
                            "SB": {"run_id": "p1eu1sb", "prefer": ["a"], "az_id": "euw1-az2"},
                            "MB": {"run_id": "p1eu1mb", "prefer": ["a"], "az_id": "euw1-az2"}}
    baks = sorted(ctl.glob("bindings.yaml.bak-*"))
    assert len(baks) == 1 and set(yaml.safe_load(baks[0].read_text())["stacks"]) == {"SA", "MA"}
    assert stat.S_IMODE((ctl / "bindings.yaml").stat().st_mode) == 0o600 == stat.S_IMODE(baks[0].stat().st_mode)
    assert not list(ctl.glob(".bindings.yaml.tmp-*"))
    # the stacks' files are in the controller's stacks/, linked from the instance home
    for r in ("p1eu1sb", "p1eu1mb"):
        assert (inst / "home" / "stacks" / r).is_symlink()
        assert os.readlink(inst / "home" / "stacks" / r) == str(ctl / "stacks" / r)
    # first poll: both jobs deploying (the engine's own deploy command: topology, run id, account a's buckets, the
    # subnet of euw1-az2, the instance's TTL, the controller's key directory, the pins)
    st = json.loads((inst / "home" / "state" / "campaign-state.json").read_text())
    for jid in ("p1-os39-pool2-sb", "p1-os39-pool2-mb"):
        assert st["jobs"][jid]["phase"] == "deploying" and st["jobs"][jid]["history"][0]["to"] == "deploying"
    assert any("job p1-os39-pool2-sb: deploying (account a) on p1eu1sb (new stack)" == x for x in out), out
    assert not [c for c in sh.calls if c[:3] == ["sudo", "systemctl", "stop"]]
    assert any("publishes this campaign as p1eu1-p1-os39-pool2" in x for x in out)
    for r in ("p1eu1sb", "p1eu1mb"):
        envp = ctl / "stacks" / r / "env.json"          # written by the deploy through the link
        assert json.loads(envp.read_text())["run_id"] == r
    cmd = next(c for c in sorted((inst / "home" / "bg").iterdir()) if c.name.startswith("deploy-p1eu1sb"))
    e = _engine(ctl, "p1-os39-pool2")
    dcmd = e.deploy_cmd("a", "p1eu1sb", str(e.stack_env_path("p1eu1sb")))
    for part in ("--topology headline-v2-euw1", "--run-id p1eu1sb", "--bucket d-data", "--data-bucket d-data",
                 "--subnet subnet-a", "--ttl 2027-01-20T00:00:00Z", "--key-dir %s" % (ctl / "keys"),
                 "--ch-version 26.10.5.57 --ch-channel stable", "--region eu-west-1", "--os-version OpenSearch_3.9"):
        assert part in dcmd, part
    assert cmd.exists()
    # later polls: checking (guards, data) -> preparing -> ready -> done, nothing loaded, the stack kept
    for _ in range(5):
        for j in e.spec.jobs:
            e.step(j)
    e.save()
    for j in e.spec.jobs:
        js = e.state["jobs"][j.id]
        assert js["phase"] == "done", (j.id, js["phase"], js.get("note"), js.get("last_error"))
        assert [h["to"] for h in js["history"]] == ["deploying", "checking", "preparing", "ready", "done"]
        assert js["history"][-1]["note"].startswith("provisioned")
        assert "conductor_run" not in js and "record" not in js
    assert not [c for c in e.ssh_log if "run-p1-os39" in c or "obench.conductor" in c or "obench run" in c]
    assert any("prep.sh" in c for c in e.ssh_log)
    for r in ("p1eu1sb", "p1eu1mb"):
        assert (ctl / "stacks" / r / "prep.sh").exists()   # every stack file under the controller's stacks/
        assert not (e.state["stacks"][r].get("down"))
    assert e.finished()                                   # the engine may exit: provisioned, nothing pending
    from obench.campaign.status import build as build_status
    build_status(e)
    cs = json.loads((inst / "home" / "www" / "campaign-status.json").read_text())
    assert {s["run"] for s in cs["stacks"]} == {"p1eu1sb", "p1eu1mb"} and all(s["usd_per_h"] for s in cs["stacks"])
    registry.upsert(e)
    sh.active.discard("obench-campaign@p1-os39-pool2.service")      # the engine exited

    # a later campaign binds all four kept stacks as existing stacks, exactly like SA and MA
    tree = _four_tree(ctl)
    sh2 = Sh(ctl)
    rc, out = _add(ctl, sh2, spec="campaigns/p1-os39-four.yaml", new=(), tree_from=str(tree),
                   tree_commit="0" * 40, stacks=["SA=p1eu1sa", "MA=p1eu1ma", "SB=p1eu1sb", "MB=p1eu1mb"])
    assert rc == 0 and out[-1] == "ADD=ok p1-os39-four", out
    fb = yaml.safe_load((ctl / "instances" / "p1-os39-four" / "bindings.yaml").read_text())
    for lg, r in (("SA", "p1eu1sa"), ("MA", "p1eu1ma"), ("SB", "p1eu1sb"), ("MB", "p1eu1mb")):
        assert fb["stacks"][lg]["existing"] is True and fb["stacks"][lg]["env_from"] == str(ctl / "stacks" / r /
                                                                                            "env.json")
    four = _engine(ctl, "p1-os39-four")
    st4 = four.state["jobs"]
    assert {j: v["phase"] for j, v in st4.items()} == {"p1-os39-four-%s" % x: "checking" for x in
                                                       ("s", "m", "sb", "mb")}
    assert not getattr(four, "deploys", None)
    for _ in range(4):
        for j in four.spec.jobs:
            four.step(j)
    assert {j: v["phase"] for j, v in four.state["jobs"].items()} == {
        "p1-os39-four-%s" % x: "running" for x in ("s", "m", "sb", "mb")}        # four jobs side by side
    assert {v["run"] for v in four.state["jobs"].values()} == {"p1eu1sa", "p1eu1ma", "p1eu1sb", "p1eu1mb"}
    four.save()
    registry.upsert(four)

    # another campaign that needs any of the four is refused while the four-stack campaign is active
    for stk in ("SB=p1eu1sb", "SA=p1eu1sa"):
        tree2 = _four_tree(ctl, "p1-os39-other", jobs=[(stk.split("=")[0], "x")])
        with pytest.raises(instance.Refused, match="job p1-os39-four-.* of campaign p1-os39-four .* is running"):
            _add(ctl, Sh(ctl, active={"obench-campaign@p1-os39-four.service"}), spec="campaigns/p1-os39-other.yaml",
                 new=(), stacks=[stk], tree_from=str(tree2), tree_commit="1" * 40)
        import shutil
        shutil.rmtree(tree2)
    # and the new stacks cannot be deployed a second time
    with pytest.raises(instance.Refused, match="exists, so stack p1eu1sb was deployed: bind it with --stack"):
        _add(ctl, Sh(ctl), replace=True)


def test_the_publisher_keys_the_added_campaign_under_the_controller(ctl):
    from obench.mc.publish import MultiPublisher, Publisher, campaign_key
    assert _add(ctl, Sh(ctl))[0] == 0
    entry = next(c for c in json.loads((ctl / "campaigns.json").read_text())["campaigns"] if c["id"] == "p1-os39-pool2")
    m = object.__new__(MultiPublisher)
    m.deployment = "p1eu1"
    assert m.key("p1-os39-pool2") == campaign_key("p1eu1", "p1-os39-pool2") == "p1eu1-p1-os39-pool2"
    p = Publisher(str(ctl / "bindings.yaml"), None, str(ctl / "mcout"), entry=entry)
    assert set(p.bind["stacks"]) == {"SB", "MB"} and p.bind["home"] == str(ctl / "instances" / "p1-os39-pool2" / "home")


# ------------------------------------------------------------------ the checks of a new stack
@pytest.mark.parametrize("new,stacks,msg", [
    (("SB",), (), "the spec's jobs use stacks"),
    (("SB", "MB", "SC"), (), "the spec's jobs use stacks"),
    (("SB", "MB"), ("SB=p1eu1sa",), "given with --stack and --new-stack"),
    (("SB", "SB"), (), "given twice"),
    (("S-B",), (), "give a stack name"),
])
def test_bad_new_stack_lists_are_refused_before_anything_is_written(ctl, new, stacks, msg):
    sh = Sh(ctl)
    with pytest.raises(instance.Refused, match=msg):
        _add(ctl, sh, new=new, stacks=stacks)
    assert not (ctl / "instances").exists() and sh.calls == [] and not list(ctl.glob("bindings.yaml.bak-*"))


def _edit(ctl, fn):
    b = yaml.safe_load((ctl / "bindings.yaml").read_text())
    fn(b)
    (ctl / "bindings.yaml").write_text(yaml.safe_dump(b))


@pytest.mark.parametrize("edit,msg", [
    (lambda b: b["stacks"].update(SB={"run_id": "p1eu1zz", "prefer": ["a"]}), "name stack SB as run p1eu1zz"),
    (lambda b: b["stacks"].update(X={"run_id": "p1eu1sb", "prefer": ["b"]}), "have run p1eu1sb as"),
    (lambda b: b["accounts"]["a"].update(subnets={"euw1-az1": "subnet-b"}), "no subnet for AZ ID euw1-az2"),
    (lambda b: b.update(region="us-west-2"), "is not the controller's"),
    (lambda b: b.update(os={"external": True}), "disagree on an external OpenSearch target"),
    (lambda b: (b.pop("campaign_id"), b.update(mc_hub=False)), "no campaign_id"),
    (lambda b: b.update(campaign_id="p1eu1abcdef"), "is not a stack run id"),
])
def test_a_new_stack_the_bindings_or_the_account_cannot_take_is_refused(ctl, edit, msg):
    _edit(ctl, edit)
    sh = Sh(ctl)
    with pytest.raises(instance.Refused, match=msg):
        _add(ctl, sh)
    assert not (ctl / "instances").exists() and sh.calls == []


def test_a_new_stack_that_was_deployed_or_is_recorded_up_is_refused(ctl):
    d = ctl / "stacks" / "p1eu1mb"
    d.mkdir()
    (d / "env.json").write_text(json.dumps(eu_env("p1eu1mb")))
    with pytest.raises(instance.Refused, match="p1eu1mb/env.json exists"):
        _add(ctl, Sh(ctl))
    (d / "env.json").unlink()                      # an empty directory from an attempt that deployed nothing: allowed
    st = json.loads((ctl / "state" / "campaign-state.json").read_text())
    st["stacks"]["p1eu1sb"] = {"account": "a"}
    (ctl / "state" / "campaign-state.json").write_text(json.dumps(st))
    with pytest.raises(instance.Refused, match="campaign p1-os39 records stack p1eu1sb as up"):
        _add(ctl, Sh(ctl))
    st["stacks"]["p1eu1sb"]["down"] = "2026-11-25T00:00:00Z"
    (ctl / "state" / "campaign-state.json").write_text(json.dumps(st))
    assert _add(ctl, Sh(ctl))[0] == 0


def test_a_rerun_with_the_same_entries_does_not_write_the_bindings_again(ctl):
    _edit(ctl, lambda b: b["stacks"].update(SB={"run_id": "p1eu1sb", "prefer": ["a"], "az_id": "euw1-az2"},
                                            MB={"run_id": "p1eu1mb", "prefer": ["a"], "az_id": "euw1-az2"}))
    rc, out = _add(ctl, Sh(ctl))
    assert rc == 0 and "controller bindings already list MB, SB" in out and not list(ctl.glob("bindings.yaml.bak-*"))


def test_the_existing_stack_checks_are_unchanged_next_to_new_stacks(ctl):
    tree = _four_tree(ctl, "p1-os39-mix", jobs=[("SA", "s"), ("SC", "c")])
    rc, out = _add(ctl, Sh(ctl), spec="campaigns/p1-os39-mix.yaml", stacks=["SA=p1eu1sa"], new=("SC",),
                   tree_from=str(tree), tree_commit="2" * 40)
    assert rc == 0, out
    st = json.loads((ctl / "instances" / "p1-os39-mix" / "home" / "state" / "campaign-state.json").read_text())
    assert st["jobs"]["p1-os39-mix-s"]["history"][0] == dict(st["jobs"]["p1-os39-mix-s"]["history"][0], to="checking",
                                                             note="existing stack p1eu1sa")
    assert st["jobs"]["p1-os39-mix-c"]["phase"] == "deploying"
    ib = yaml.safe_load((ctl / "instances" / "p1-os39-mix" / "bindings.yaml").read_text())
    assert ib["stacks"]["SA"]["existing"] is True and "existing" not in ib["stacks"]["SC"]


# ------------------------------------------------------------------ first poll
def _c(tmp_path, jobs, new):
    st = {"jobs": {jid: v for jid, v in jobs.items()}}
    (tmp_path / "home" / "state").mkdir(parents=True)
    (tmp_path / "home" / "state" / "campaign-state.json").write_text(json.dumps(st))
    J = [types.SimpleNamespace(id=jid, stack=v["stack"], needs=v.get("needs", [])) for jid, v in jobs.items()]
    return {"inst": tmp_path, "jobs": J, "new": {lg: {"run_id": "r" + lg.lower()} for lg in new}}


def _h(*to, note=""):
    return [{"from": "pending", "to": t, "note": note} for t in to]


@pytest.mark.parametrize("jobs,ok,deployed", [
    ({"a": {"stack": "SB", "phase": "deploying", "history": _h("deploying")}}, True, False),
    ({"a": {"stack": "SB", "phase": "queued", "history": _h("queued")}}, True, False),
    ({"a": {"stack": "SB", "phase": "pending", "history": []}}, False, False),
    ({"a": {"stack": "SB", "phase": "halted", "history": _h("halted")}}, False, False),
    ({"a": {"stack": "SB", "phase": "pending", "history": [], "needs": ["x"]}}, True, False),
    ({"a": {"stack": "SA", "phase": "checking", "history": _h("checking", note="existing stack ra")},
      "b": {"stack": "SB", "phase": "deploying", "history": _h("deploying")}}, True, False),
    ({"a": {"stack": "SA", "phase": "deploying", "history": _h("deploying")},
      "b": {"stack": "SB", "phase": "deploying", "history": _h("deploying")}}, False, True),
])
def test_first_poll_accepts_deploying_for_exactly_the_new_stacks(tmp_path, jobs, ok, deployed):
    c = _c(tmp_path, jobs, new=("SB",))
    got_ok, lines, got_dep = instance.first_poll(c, {"SA": "ra"}, {"id": "x"})
    assert (got_ok, got_dep) == (ok, deployed), lines


def test_write_bindings_is_atomic_and_keeps_the_previous_file(tmp_path):
    p = tmp_path / "bindings.yaml"
    p.write_text("a: 1\n")
    p.chmod(0o600)
    bak = instance.write_bindings(p, {"a": 2}, "20261125T000000Z")
    assert bak.name == "bindings.yaml.bak-20261125T000000Z" and bak.read_text() == "a: 1\n"
    assert yaml.safe_load(p.read_text()) == {"a": 2} and stat.S_IMODE(p.stat().st_mode) == 0o600
    assert sorted(x.name for x in tmp_path.iterdir()) == ["bindings.yaml", "bindings.yaml.bak-20261125T000000Z"]


def test_new_stack_entry_and_run_id_follow_up():
    doc = {"placements": {"euw1-az2": ["SB"]}, "jobs": [{"id": "x", "kind": "provision", "stack": "SB",
                                                          "teardown": False}]}
    assert instance.new_run_id("p1eu1", "SB") == "p1eu1sb"
    assert instance.new_stack_entry({"campaign_id": "p1eu1"}, doc, "SB") == {
        "run_id": "p1eu1sb", "prefer": ["a"], "az_id": "euw1-az2"}
    assert instance.new_stack_entry({"campaign_id": "d1", "controller": {"account": "b"}}, {"jobs": []}, "MB") == {
        "run_id": "d1mb", "prefer": ["b"]}


# ------------------------------------------------------------------ provision kind and the pool2 spec
def _spec(tmp_path, job):
    doc = {"schema": "obench-campaign/1", "name": "x", "jobs": [job]}
    p = tmp_path / "x.yaml"
    p.write_text(yaml.safe_dump(doc))
    return str(p)


@pytest.mark.parametrize("extra,msg", [
    ({}, "needs teardown: false"),
    ({"teardown": True}, "needs teardown: false"),
    ({"teardown": False, "plan": "plans/p0-S.yaml"}, "plan is not allowed"),
    ({"teardown": False, "round": 1}, "round is not allowed"),
    ({"teardown": False, "loader_from": ["sweep"]}, "loader_from is not allowed"),
    ({"teardown": False, "post_plan": "plans/x.yaml"}, "post_plan is not allowed"),
    ({"teardown": False, "params": {"run_signal": "go"}}, "run_signal is not allowed"),
])
def test_a_provision_job_keeps_its_stack_and_names_nothing_that_loads(tmp_path, extra, msg):
    with pytest.raises(ValueError, match=msg):
        load_spec(_spec(tmp_path, dict({"id": "p", "kind": "provision", "stack": "A"}, **extra)))


def test_a_provision_job_gets_no_post_plan_and_no_addendum(tmp_path):
    doc = {"schema": "obench-campaign/1", "name": "x", "post_plan": {"plan": "plans/x.yaml", "kinds": ["provision"]},
           "jobs": [{"id": "p", "kind": "provision", "stack": "A", "teardown": False},
                    {"id": "a", "kind": "addendum", "stack": "A", "after": "p", "plan": "plans/p0-S.yaml", "round": 1}]}
    p = tmp_path / "x.yaml"
    p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="addendum a: `after` must name a stack job that loads its stack"):
        load_spec(str(p))
    doc["jobs"].pop()
    p.write_text(yaml.safe_dump(doc))
    assert load_spec(str(p)).job("p").post_plan is None


def test_the_pool2_spec_pre_creates_sb_and_mb_as_p1_os39_pins_them():
    s = load_spec(str(ROOT / POOL2))
    ref = load_spec(str(ROOT / "campaigns" / "p1-os39.yaml")).doc
    d = s.doc
    assert d["name"] == "p1-os39-pool2" and d["topology"] == "headline-v2-euw1" and d["region"] == "eu-west-1"
    assert d["pins"] == dict(ref["pins"], az_choice=d["pins"]["az_choice"])
    assert d["placements"] == {"euw1-az2": ["SB", "MB"]} and d["dataset"] == ref["dataset"]
    assert [(j.id, j.kind, j.stack, j.teardown, j.params, j.plan, j.post_plan, j.needs) for j in s.jobs] == [
        ("p1-os39-pool2-sb", "provision", "SB", False, {"tiers": ["S"]}, None, None, []),
        ("p1-os39-pool2-mb", "provision", "MB", False, {"tiers": ["M"]}, None, None, [])]
    assert instance.new_run_id("p1eu1", "SB") == "p1eu1sb" and instance.new_run_id("p1eu1", "MB") == "p1eu1mb"
    txt = (ROOT / POOL2).read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]


def test_the_engine_ends_a_provision_job_at_ready_on_an_existing_stack_too(ctl):
    tree = _four_tree(ctl, "p1-os39-prov", jobs=[])
    (tree / "campaigns" / "p1-os39-prov.yaml").write_text((FOUR % "  - {id: p1-os39-prov-s, kind: provision, "
                                                          "stack: SA, teardown: false, params: {tiers: [S]}}")
                                                         .replace("p1-os39-four", "p1-os39-prov")
                                                         .replace("STACKS", "SA"))
    rc, out = _add(ctl, Sh(ctl), spec="campaigns/p1-os39-prov.yaml", stacks=["SA=p1eu1sa"], new=(),
                   tree_from=str(tree), tree_commit="3" * 40)
    assert rc == 0, out
    e = _engine(ctl, "p1-os39-prov")
    for _ in range(4):
        e.step(e.spec.jobs[0])
    js = e.state["jobs"]["p1-os39-prov-s"]
    assert [h["to"] for h in js["history"]] == ["checking", "preparing", "ready", "done"] and e.finished()
    assert any(ev["kind"] == "job_finished" and "nothing loaded" in ev["text"] for ev in e.state["events"])


# ------------------------------------------------------------------ deploy/campaign-add.sh -> oneclick
@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_d340", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_d340"] = m
    spec.loader.exec_module(m)
    return m


class Pager:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, Filters):
        st = next(f["Values"] for f in Filters if f["Name"] == "instance-state-name")
        return [{"Reservations": [{"Instances": [i for i in self.pages if i["State"] in st]}]}]


def _inst(state, cores, run=""):
    return {"State": state, "CpuOptions": {"CoreCount": cores, "ThreadsPerCore": 1},
            "Tags": [{"Key": "Run", "Value": run}, {"Key": "Name", "Value": "n-" + run}]}


class Clients:
    def __init__(self, vcpu_quota=512, insts=None, eips=3, eip_quota=5, s3_ok=True):
        self.vq, self.eq, self.insts, self.eips, self.s3_ok = vcpu_quota, eip_quota, insts, eips, s3_ok

    def __call__(self, name):
        me = self
        if name == "ec2":
            class E:
                def get_paginator(self, n):
                    return Pager([{**i, "State": i["State"]} for i in me.insts])

                def describe_addresses(self):
                    return {"Addresses": [{"Tags": [{"Key": "Name", "Value": "x%d" % k}]} for k in range(me.eips)]}
            return E()
        if name == "service-quotas":
            return types.SimpleNamespace(get_service_quota=lambda ServiceCode, QuotaCode: {"Quota": {
                "Value": me.vq if QuotaCode == "L-1216C47A" else me.eq}})
        return types.SimpleNamespace(name=name)


def _oenv(oc, tmp_path, clients, remote_sha):
    e = object.__new__(oc.Env)
    e.a = argparse.Namespace(campaign_id="p1eu1", profile=None, region="eu-west-1")
    e.cid, e.region, e.account, e.state = "p1eu1", "eu-west-1", "000000000000", tmp_path
    e.bpath = tmp_path / "bindings.yaml"
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "p1eu1", "controller": {"eip": "203.0.113.5", "account": "a"},
                                       "accounts": {"a": {"data_bucket": "d-data", "reserve_vcpu": 4}},
                                       "stacks": {"SA": {"run_id": "p1eu1sa", "prefer": ["a"], "az_id": "euw1-az2"}}}))
    e.bpath.chmod(0o600)
    e.key = tmp_path / "k.pem"
    e.sess = types.SimpleNamespace(client=clients)
    e.cmds = []

    def ssh_out(ip, cmd, timeout=120):
        e.cmds.append(("out", ip, cmd))
        return subprocess.CompletedProcess([], 0, "%s  x\n" % remote_sha, "")
    e.ssh_out = ssh_out
    e.ssh = lambda ip, cmd, **k: e.cmds.append(("run", ip, cmd)) or subprocess.CompletedProcess([], 0, None, None)
    return e


def _dsok(oc, monkeypatch, ok=True, calls=None):
    def fake(spec_path, root, s3=None, region=None, profile=None, doc=None):
        if calls is not None:
            calls.append((spec_path, root, doc["name"]))
        return {"ok": ok, "unbuilt": [], "datasets": [{"name": "S", "ok": ok, "manifest_sha256": "e369b49fe356" + "0" * 52,
                                                       "files": 201, "problems": [] if ok else ["no _READY"]}]}
    monkeypatch.setattr(oc, "dataset_check", fake)


def test_oneclick_preflight_prints_the_arithmetic_then_runs_the_add_and_registers_the_stacks(oc, tmp_path,
                                                                                              monkeypatch, capsys):
    calls = []
    _dsok(oc, monkeypatch, calls=calls)
    insts = [_inst("running", 1, "p1eu1"), _inst("running", 56, "p1eu1sa"), _inst("running", 56, "p1eu1ma"),
             _inst("running", 8, "other"), _inst("stopped", 56, "p1eu1xx")]
    e = _oenv(oc, tmp_path, Clients(vcpu_quota=512, insts=insts), hashlib.sha256((ROOT / POOL2).read_bytes()).hexdigest())
    assert e.campaign_add(POOL2, [], new=["SB", "MB"]) == 0
    log = capsys.readouterr().out
    for line in ("preflight: new stacks SB, MB, topology headline-v2-euw1",
                 "preflight: vCPU per stack 112 = ClickHouse 3 x r8g.4xlarge (48) + clients 2 x c7g.8xlarge (64)",
                 "preflight: vCPU need 228 = 112 x 2 stack(s) + 4 (reserve_vcpu of account a in the bindings, which "
                 "the engine keeps free)",
                 "preflight: vCPU free 391 = quota L-1216C47A 512 - 121 in use by 4 pending or running instance(s) in "
                 "the account",
                 "preflight: not counted: 1 stopped instance(s) of this deployment, 56 vCPU",
                 "preflight: Elastic IPs need 0 = none new (a benchmark stack allocates no Elastic IP)",
                 "preflight: Elastic IPs free 2 = quota L-0263D0A3 5 - 3 allocated in the region",
                 "preflight: datasets in the controller's data bucket: S e369b49fe356... (201 files)"):
        assert line in log, line
    assert calls == [(POOL2, "s3://d-data/", "p1-os39-pool2")]
    run = [c for c in e.cmds if c[0] == "run"][0][2]
    assert run.endswith("--spec %s  --wait-s 600 --new-stack SB --new-stack MB" % POOL2), run
    b = yaml.safe_load(e.bpath.read_text())
    assert b["stacks"]["SB"] == {"run_id": "p1eu1sb", "prefer": ["a"], "az_id": "euw1-az2"}
    assert b["stacks"]["MB"] == {"run_id": "p1eu1mb", "prefer": ["a"], "az_id": "euw1-az2"}
    assert len(list(tmp_path.glob("bindings.yaml.bak-*"))) == 1 and stat.S_IMODE(e.bpath.stat().st_mode) == 0o600


@pytest.mark.parametrize("clients,ds_ok,msg", [
    (Clients(vcpu_quota=300, insts=[_inst("running", 100, "x")]), True, "not enough on-demand vCPU: need 228"),
    (Clients(vcpu_quota=512, insts=[], eips=5, eip_quota=5), True, None),
    (Clients(vcpu_quota=512, insts=[]), False, "dataset preflight failed in the controller's data bucket: S: no _READY"),
])
def test_oneclick_refuses_before_anything_runs_on_the_controller(oc, tmp_path, monkeypatch, clients, ds_ok, msg):
    _dsok(oc, monkeypatch, ok=ds_ok)
    e = _oenv(oc, tmp_path, clients, hashlib.sha256((ROOT / POOL2).read_bytes()).hexdigest())
    if msg is None:                                  # no Elastic IP is needed, so a full EIP quota does not refuse
        assert e.campaign_add(POOL2, [], new=["SB", "MB"]) == 0
        return
    with pytest.raises(SystemExit, match=msg):
        e.campaign_add(POOL2, [], new=["SB", "MB"])
    assert e.cmds == [] and not list(tmp_path.glob("bindings.yaml.bak-*"))


@pytest.mark.parametrize("args,msg", [(([], ["S;B"]), "--new-stack"), (([], ["SB", "SB"]), "each stack once"),
                                      ((["SB=p1eu1sa"], ["SB"]), "not also with --stack"),
                                      (([], ["ABCDEFGH"]), "at most 12"), (([], []), "at least one --stack")])
def test_oneclick_refuses_bad_new_stacks_before_any_call(oc, tmp_path, args, msg):
    e = _oenv(oc, tmp_path, Clients(insts=[]), "x")
    with pytest.raises(SystemExit, match=msg):
        e.campaign_add(POOL2, args[0], new=args[1])
    assert e.cmds == []


def test_oneclick_main_passes_new_stack_and_keep_free(oc, monkeypatch, tmp_path):
    got = {}
    monkeypatch.setattr(oc.Env, "__init__", lambda self, a: None)
    monkeypatch.setattr(oc.Env, "campaign_add", lambda self, spec, stacks, **k: got.update(k, spec=spec) or 0)
    assert oc.main(["campaign-add", "--campaign-id", "p1eu1", "--spec", POOL2, "--new-stack", "SB", "--new-stack",
                    "MB", "--keep-free-vcpu", "16", "--state", str(tmp_path)]) == 0
    assert got["new"] == ["SB", "MB"] and got["keep_free"] == 16 and got["spec"] == POOL2


# ------------------------------------------------------------------ down and start see the new stacks
def _home_with_four(tmp_path):
    h = tmp_path / "h"
    for r in ("p1eu1sa", "p1eu1ma"):
        (h / "stacks" / r).mkdir(parents=True)
        (h / "stacks" / r / "env.json").write_text(json.dumps({"run_id": r}))
    inst = h / "instances" / "p1-os39-pool2" / "home" / "stacks"
    inst.mkdir(parents=True)
    for r in ("p1eu1sb", "p1eu1mb"):           # as campaign add makes them: in stacks/, linked from the instance
        (h / "stacks" / r).mkdir()
        (inst / r).symlink_to(h / "stacks" / r, target_is_directory=True)
        (inst / r / "env.json").write_text(json.dumps({"run_id": r}))
    (h / "stacks" / "p1eu1old").mkdir()
    (h / "stacks" / "p1eu1old" / "env.json").write_text(json.dumps({"run_id": "p1eu1old", "state": "torn_down"}))
    (h / "stacks" / "p1eu1nul").mkdir()          # a directory with no env.json: nothing to do
    return h


def test_down_tears_down_and_start_all_starts_the_new_stacks(oc, tmp_path):
    h = _home_with_four(tmp_path)
    envs = str(h / "stacks" / "*" / "env.json")
    r = subprocess.run(["bash", "-c", oc.stacks_loop("echo $r $e;", envs)], capture_output=True, text=True)
    assert r.returncode == 0
    assert r.stdout.split("\n")[:-1] == ["%s %s" % (x, h / "stacks" / x / "env.json") for x in
                                         ("p1eu1ma", "p1eu1mb", "p1eu1old", "p1eu1sa", "p1eu1sb")]
    r = subprocess.run(["bash", "-c", oc.stacks_list_cmd(envs)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.split() == ["p1eu1ma", "p1eu1mb", "p1eu1sa", "p1eu1sb"], r.stderr
    assert oc.STACK_ENVS == "/opt/obench-campaign/stacks/*/env.json"


def test_down_runs_teardown_and_verify_for_every_stack_of_the_controller(oc, tmp_path):
    e = object.__new__(oc.Env)
    e.a = argparse.Namespace(campaign_id="p1eu1", profile=None, region="eu-west-1", account_profile=[])
    e.cid, e.region, e.state = "p1eu1", "eu-west-1", tmp_path
    e.bpath, e.key = tmp_path / "none.yaml", tmp_path / "k.pem"
    e.key.write_text("k")
    cmds = []
    e.stack_outputs = lambda n: {"ControllerIp": "203.0.113.5"}
    e.hub_attached = lambda b, ip: False
    e.ssh = lambda ip, cmd, check=True, timeout=0: cmds.append(cmd) or subprocess.CompletedProcess([], 0)
    e.builder_down = lambda: None
    e.delete_stack = lambda n: None
    e.empty_bucket = lambda n, s3=None: None
    e.verify_empty = lambda *a: 0
    e.sess = types.SimpleNamespace(client=lambda n: types.SimpleNamespace(
        delete_secret=lambda **k: None, exceptions=types.SimpleNamespace(ResourceNotFoundException=KeyError)))
    assert e.down() == 0
    td = [c for c in cmds if "obench.env teardown" in c]
    assert len(td) == 1 and oc.stacks_loop("") .split(" do ")[0] in td[0]
    assert "for e in /opt/obench-campaign/stacks/*/env.json; do" in td[0]
    assert "-m obench.env teardown --env $e --force --confirm $r;" in td[0] and "verify --env $e || rc=4;" in td[0]
    assert td[0].endswith("done; exit $rc")


def test_start_all_lists_the_controllers_stacks_then_starts_each(oc, tmp_path):
    from test_oneclick_start import FakeEc2, _env
    e = _env(oc, tmp_path, FakeEc2())
    listed = []

    def ssh_out(ip, cmd, timeout=120):
        listed.append(cmd)
        return subprocess.CompletedProcess([], 0, "p1eu1ma\np1eu1mb\np1eu1sa\np1eu1sb\n", "")
    e.ssh_out = ssh_out
    r = e.start(["all"], poll_s=0)
    assert r["stacks"] == ["p1eu1ma", "p1eu1mb", "p1eu1sa", "p1eu1sb"] and listed == [oc.stacks_list_cmd()]
    assert [c for _, c in e.ssh_cmds if "obench.env start --env /opt/obench-campaign/stacks/p1eu1sb/env.json" in c]
    assert len(e.ssh_cmds) == 4
    e2 = _env(oc, tmp_path, FakeEc2())
    e2.ssh_out = lambda ip, cmd, timeout=120: subprocess.CompletedProcess([], 0, "p1eu1sa\nbad;x\n", "")
    with pytest.raises(SystemExit, match="not run ids"):
        e2.start(["all"], poll_s=0)
    assert e2.ssh_cmds == []


def test_oneclick_refuses_a_spec_that_is_not_in_the_checkout_before_the_preflight(oc, tmp_path):
    e = _oenv(oc, tmp_path, Clients(insts=[]), "x")
    with pytest.raises(SystemExit, match="campaigns/none-such.yaml: not in this checkout"):
        e.campaign_add("campaigns/none-such.yaml", [], new=["SB"])
    assert e.cmds == []

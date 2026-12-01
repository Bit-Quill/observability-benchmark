# SPDX-License-Identifier: Apache-2.0
"""The campaign engine on a fake AWS and fake SSH: the life cycle of jobs (add, deploy, prepare, run, halt, resume,
rerun, post-plan, archive, teardown), new and kept stacks, capacity, memory kills, gates between rounds, and the
operator commands."""
import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.campaign import commands, engine as eng_mod, instance, quick, registry, rerun as rr
from obench.campaign.cli import main as campaign_main
from obench.qualify import hooks
from obench.select import Selection


ROOT = Path(__file__).resolve().parents[2]


FIXTURES = Path(__file__).resolve().parent / "fixtures"


SPEC_LIVE = FIXTURES / "campaigns" / "headline-v1.yaml"   # the engine tests' spec: every job kind


def _full_scope_spec() -> Path:
    """The fixture spec with the T0 rounds at their full scope (headline-T0 plus the post-plan): the engine tests
    exercise every phase; SPEC_LIVE itself has the reduced M-core rounds with their own post-plans."""
    import re
    import tempfile
    txt = SPEC_LIVE.read_text()
    for r, est in (("1", 20), ("2", 17), ("3", 20)):
        txt = re.sub(r"(id: t0-r%s, kind: round, stack: [CDE], )plan: plans/m-core-q.yaml(, round: %s, loader_from: "
                     r"\[sweep, sweep-pb\],)\n\s+estimate_h: 7, post_plan: plans/m-core-q-d80.yaml, teardown: false,"
                     r"\n\s+params: \{[^}]*\}\}" % (r, r),
                     r"\1plan: plans/headline-T0.yaml\2 estimate_h: %d}" % est, txt)
    assert "plan: plans/m-core-q" not in txt
    d = Path(tempfile.mkdtemp(prefix="obench-spec-")) / "campaigns"
    d.mkdir()
    (d / "headline-v1.yaml").write_text(txt)
    return d / "headline-v1.yaml"


SPEC = _full_scope_spec()


# ------------------------------------------------------------------ engine with fakes
class FakeEngine(eng_mod.Engine):
    def __init__(self, *a, **k):
        self.cap = {"a": 300, "b": 0}
        self.remote = {}
        self.ssh_log = []
        self.sso = "OpenSearch_3_7_R20261023-P2"
        self.update = {}
        super().__init__(*a, **k)

    def capacity(self, acct_key):
        return {"quota": 512, "used": 0, "free": self.cap.get(acct_key, 0)}

    def bg(self, name, cmd, cwd=None):
        d = self.home / "bg" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "rc").write_text("0")
        if "obench.env deploy" in cmd:
            run = name.split("-")[1]
            p = self.stack_env_path(run)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(fake_env(run)))
        return {"name": name, "pid": os.getpid(), "dir": str(d), "started": eng_mod.iso(), "cmd": cmd}

    def aws(self, acct_key):
        eng = self

        def call(*args, check=True, parse=True):
            if args[:2] == ("s3api", "head-object"):
                return {"ok": True}
            if args[:2] == ("ec2", "describe-instances"):
                ids = args[3:]
                return {"Reservations": [{"Instances": [
                    {"InstanceId": i, "InstanceType": "r8g.4xlarge" if i.startswith("ich") else "c7g.8xlarge",
                     "Placement": {"AvailabilityZone": "us-west-2a"}, "State": {"Name": "running"}} for i in ids]}]}
            if args[:2] == ("ec2", "describe-availability-zones"):
                return {"AvailabilityZones": [{"ZoneName": "us-west-2a", "ZoneId": "usw2-az2"}]}
            if args[:2] == ("opensearch", "describe-domain"):
                return {"DomainStatus": {"ServiceSoftwareOptions": {"CurrentVersion": eng.sso, **eng.update},
                                         "ClusterConfig": {"InstanceType": "or2.4xlarge.search"},
                                         "VPCOptions": {"AvailabilityZones": ["us-west-2a"]}}}
            return {}
        call.must = call
        call.exists = call
        return call

    def ssh(self, env, cmd, timeout=120):
        self.ssh_log.append(cmd)
        out = ""
        for k, v in self.remote.items():
            if k in cmd:
                out = v
                break
        return subprocess.CompletedProcess([], 0, out, "")

    def scp_to(self, env, local, remote, timeout=600):
        return subprocess.CompletedProcess([], 0, "", "")

    def scp_from(self, env, remote, local, timeout=600):
        name = os.path.basename(remote)
        if name in self.remote:
            Path(local).write_text(self.remote[name])
            return subprocess.CompletedProcess([], 0, "", "")
        return subprocess.CompletedProcess([], 1, "", "missing")

    def publish(self):
        pass


def fake_env(run):
    return {"run_id": run, "created": eng_mod.iso(), "az_id": "usw2-az2",
            "prices": {"os_node": 1.602, "os_master": 0.14, "ch_node": 0.9425, "client": 1.156},
            "os": {"domain": "obench-" + run, "count": 3, "masters": {"count": 3}, "instance_type": "or2.4xlarge.search"},
            "ch": {"count": 3, "instance_type": "r8g.4xlarge", "tag": "v26.10.2.103-stable",
                   "hosts": [{"instance_id": "ich%d" % i, "instance_type": "r8g.4xlarge"} for i in range(3)]},
            "client_spec": {"instance_type": "c7g.8xlarge"},
            "clients": [{"name": "cli-a", "instance_id": "icl0", "public_ip": "198.51.100.1", "private_dns": "a",
                         "instance_type": "c7g.8xlarge"},
                        {"name": "cli-b", "instance_id": "icl1", "public_ip": "198.51.100.2", "private_dns": "b",
                         "instance_type": "c7g.8xlarge"}],
            "resources": {"instances": ["ich0", "ich1", "ich2", "icl0", "icl1"]},
            "ssh": {"user": "ubuntu", "key_file": "x"}}


@pytest.fixture
def eng(tmp_path):
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a"}, "B": {"run_id": "rb", "account": "a", "existing": True},
                    "C": {"run_id": "rc", "prefer": ["b", "a"]}, "D": {"run_id": "rd", "prefer": ["b", "a"]},
                    "E": {"run_id": "re", "prefer": ["b", "a"]}, "R": {"run_id": "rr"},
                    "T1a": {"run_id": "rt1"}, "T1b": {"run_id": "rt2"}}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    for r in ("ra", "rb"):
        p = home / "stacks" / r / "env.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(fake_env(r)))
    e = FakeEngine(str(SPEC), str(bp), log=lambda m: None)
    e._bp = str(bp)
    return e


def _to_running(eng, jid):
    j = eng.spec.job(jid)
    eng.cap = {"a": 300, "b": 300}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 24}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    for _ in range(6):
        eng.step(j)
    assert eng.state["jobs"][jid]["phase"] == "running"
    return j


def test_capacity_failure_requeues_without_spending_the_retry(eng):
    j = eng.spec.job("t0-r3")
    eng.cap = {"a": 0, "b": 200}
    eng.step(j)
    js = eng.state["jobs"]["t0-r3"]
    assert js["phase"] == "deploying"
    (Path(js["deploy"]["dir"]) / "rc").write_text("254")
    (Path(js["deploy"]["dir"]) / "log").write_text("An error occurred (VcpuLimitExceeded) when calling RunInstances")
    eng.step(j)
    assert js["phase"] == "recovering" and js["retries"] == 0
    eng.cap = {"a": 0, "b": 0}
    eng.step(j)
    assert js["phase"] == "queued" and js["account"] is None
    eng.cap = {"a": 200, "b": 0}
    eng.step(j)
    assert js["phase"] == "deploying" and js["account"] == "a"


def test_teardown_unverified_then_verified(eng):
    j = _to_running(eng, "t0-r1")
    j.post_plan = None                               # the post-plan path is tested in test_finished_run_...
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)                                  # -> archiving (fake archive rc 0)
    real_bg = eng.bg
    rcs = {"teardown": "4", "verify": "4"}

    def bg(name, cmd, cwd=None):
        rec = real_bg(name, cmd, cwd)
        kind = "teardown" if name.startswith("teardown") else ("verify" if name.startswith("verify") else None)
        if kind:
            (Path(rec["dir"]) / "rc").write_text(rcs[kind])
            (Path(rec["dir"]) / "log").write_text("ExpiredToken: the security token included in the request is expired")
        return rec
    eng.bg = bg
    eng.step(j)                                  # archiving done -> tearing_down
    eng.step(j)                                  # teardown + verify rc 4
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "teardown_unverified"
    assert "rc" not in eng.state["stacks"] or not eng.state["stacks"]["rc"].get("down")
    assert any(e["kind"] == "teardown_unverified" and e["level"] == "alert" for e in eng.state["events"])
    eng.bind["reverify_s"] = 0
    eng.step(j)                                  # starts a re-verify (rc 4 again)
    eng.step(j)
    assert js["phase"] == "teardown_unverified" and js["verify_attempts"] == 1
    rcs["verify"] = "0"
    eng.step(j)                                  # new re-verify, rc 0
    eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


def eng_fixture_bindings(tmp_path):
    p = tmp_path / "b.yaml"
    if p.exists():
        return str(p)
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a"}, "B": {"run_id": "rb", "account": "a", "existing": True},
                    "C": {"run_id": "rc", "prefer": ["b", "a"]}, "D": {"run_id": "rd", "prefer": ["b", "a"]},
                    "E": {"run_id": "re", "prefer": ["b", "a"]}, "R": {"run_id": "rr"},
                    "T1a": {"run_id": "rt1"}, "T1b": {"run_id": "rt2"}}}
    p.write_text(yaml.safe_dump(b))
    for r in ("ra", "rb"):
        q = home / "stacks" / r / "env.json"
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(json.dumps(fake_env(r)))
    return str(p)


def test_a_new_post_plan_stops_the_running_one_after_its_unit_then_runs(tmp_path):
    e = FakeEngine(str(SPEC_LIVE), eng_fixture_bindings(tmp_path), log=lambda m: None)
    j = _to_running(e, "t0-r1")
    js = e.state["jobs"]["t0-r1"]
    main = js["conductor_run"]
    # an earlier post-plan (the 2 s rerun) is running
    js.update(post={"plan": "plans/m-core-q-d79.yaml", "run": main + "-tp", "after": main, "started": "x"},
              main_conductor_run=main, conductor_run=main + "-tp")
    running = json.dumps({"state": "measuring", "steps": []})
    e.remote = {"cat ~/runs/": "---\n%s\n---\nALIVE\n---\n" % running}
    e.state["signals"]["repost-t0-r1@d80"] = eng_mod.iso()
    e.step(j)
    assert js["repost"]["from_run"] == main + "-tp" and any("touch ~/runs/%s-tp/STOP" % main in c for c in e.ssh_log)
    e.step(j)
    assert js["repost"] and not js["repost"].get("stopped")     # its unit still runs: nothing else happens
    halted = json.dumps({"state": "halted", "halted": {"reason": "STOP file"}, "steps": []})
    e.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n---\n" % halted}
    e.step(j)
    assert js["repost"]["stopped"] and js["post"] is None and js["post_history"][0]["superseded"] == "D-80"
    assert any("SUPERSEDED.json" in c and "superseded (D-80)" in c for c in e.ssh_log)
    assert js["resumes"] == 0 and js["phase"] == "running" and "d80-go-t0-r1" in js["note"]
    e.state["signals"]["d80-go-t0-r1@x"] = eng_mod.iso()
    e.step(j)
    e.remote = {"code-": "CODE=ok code x", "cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % halted}
    e.step(j)
    assert js["post"]["plan"] == "plans/m-core-q-d80.yaml" and js["post"]["run"] == main + "-tp2"
    assert js["conductor_run"] == main + "-tp2" and "repost" not in js
    sh = (e.home / "stacks" / js["run"] / "run-t0-r1.sh").read_text()
    assert "--plan ../plans/m-core-q-d80.yaml --round-index 1 --reuse-load --results-from %s " % main in sh


POOL2 = "campaigns/p1-os39-pool2.yaml"     # in the ctl fixture's code tree (from fixtures/campaigns/)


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
    src = code_tree(tmp_path / "src", "p1-os39-pool2.yaml")
    b = {"campaign_id": "p1eu1", "region": "eu-west-1", "home": str(home), "src": str(src),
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
    rows = "\n".join("  - {id: %s-%s, kind: round, stack: %s, plan: plans/p0-M.yaml, round: 1, loader_from: [sweep], "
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


def _halt(eng, j, units_failed=2):
    st = json.dumps({"state": "halted", "halted": {"reason": "%d failed units" % units_failed}, "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j)                                  # a failed-units halt is not resumed: halted at once
    eng.step(j)                                  # a halted job stays halted until an operator signal
    return eng.state["jobs"][j.id]


def _signal(eng, job, units, reason="client fault in these units", tag="t1"):
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    (d / ("rerun-%s@%s" % (job, tag))).write_text(json.dumps({"units": units, "reason": reason}))
    eng.state["signals"]["rerun-%s@%s" % (job, tag)] = "2026-01-01T00:00:00Z"


def _probe(answers):
    def f(eng, env, run, units, n, idle=False):
        a = answers[0] if len(answers) == 1 else answers.pop(0)
        return json.loads(json.dumps(a))
    return f


UNITS = ["r1-TC-AA-01-os", "r1-TC-AA-01-ch"]


IDLE = {"cpu_a": 1.0, "cpu_b": 0.5, "busy": False, "done": None,
        "units": {u: {"attempt": 1, "status": "invalid"} for u in UNITS}}


def test_two_halts_reruns_resume_post_plan_lease_archive_and_teardown(eng, monkeypatch, tmp_path):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    assert js["phase"] == "halted" and js["resumes"] == 0
    _signal(eng, "t0-r1", UNITS)
    running = {"done": None, "units": {u: {"attempt": 2, "status": "running", "started": "2026-01-01T00:01:00Z"}
                                       for u in UNITS}}
    passed = {"done": "%s rc=0\n%s rc=0\nEND\n" % tuple(UNITS),
              "units": {u: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                            "ended": "2026-01-01T00:20:00Z",
                            "history": [{"attempt": 1, "status": "invalid", "reason": "client fault"},
                                        {"attempt": 2, "status": "done"}]} for u in UNITS}}
    monkeypatch.setattr(rr, "_probe", _probe([IDLE, running, passed]))
    eng.step(j)
    assert js["phase"] == "rerunning" and [u["unit"] for u in js["rerun"]["units"]] == UNITS
    sh = (eng.home / "stacks" / js["run"] / "rerun-t0-r1-1.sh").read_text()
    assert all("obench.cli rerun %s %s" % (js["conductor_run"], u) in sh for u in UNITS) and "--reason" in sh
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["units"][0]["state"] == "running"
    eng.step(j)
    assert js["phase"] == "running" and js["resumes"] == 0 and js["rerun"]["resume"]["result"] == "yes"
    assert any("RESUME=--resume" in c for c in eng.ssh_log)
    assert js["attempt_history"][UNITS[0]][0]["status"] == "invalid"
    assert any(e["kind"] == "rerun_resumed" for e in eng.state["events"])
    # the round ends: post-plan, a lease (secondary post-plan), archive and teardown as designed
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)
    assert js["phase"] == "running" and js["post"]["run"].endswith("-tp")
    regp = tmp_path / "reg.json"
    regp.write_text(json.dumps({"campaigns": [], "leases": []}))
    eng.bind["registry"] = str(regp)
    from types import SimpleNamespace as NS
    other = NS(bind={"registry": str(regp)}, spec=NS(name="t-secondary"))
    registry.lease(other, js["run"], "a")
    eng.step(j)
    assert js["phase"] == "running" and not js["post"].get("ended")
    registry.unlease(other, js["run"])
    for _ in range(4):
        eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


FIXTURES_quick = Path(__file__).resolve().parent / "fixtures" / "campaigns"


QSPEC = FIXTURES_quick / "quick-v1.yaml"


# ------------------------------------------------------------------ the quick job
@pytest.fixture
def qeng(tmp_path):
    home = tmp_path / "qhome"
    src_env = tmp_path / "hl" / "env.json"
    src_env.parent.mkdir(parents=True)
    src_env.write_text(json.dumps(fake_env("ra")))
    (src_env.parent / "known_hosts").write_text("")
    b = {"campaign_id": "q", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/q/", "ssh_cidrs": ["198.51.100.9/32"], "registry": str(tmp_path / "campaigns.json"),
         "persistent": True,
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a", "lease": "always", "env_from": str(src_env)},
                    "C": {"run_id": "rc", "account": "b", "lease": "signal", "env_from": str(src_env)}}}
    bp = tmp_path / "qb.yaml"
    bp.write_text(yaml.safe_dump(b))
    e = FakeEngine(str(QSPEC), str(bp), log=lambda m: None)
    e.launched = []
    e.launch_report = lambda cmd, cwd, log: (e.launched.append(cmd), os.getpid())[1]
    return e


def _done_summary(cr, tests, status="done"):
    units = [{"unit": "r1-%s-os" % t, "test": t, "system": "os", "status": status, "duration_s": 3.0,
              "gates_failed": [], "error": None} for t in tests]
    return json.dumps({"run": cr, "done": "EXIT=0", "state": "archived", "units": units, "observed_at": "x",
                       "units_status": {u["unit"]: {"status": status} for u in units}, "report": None})


# ------------------------------------------------------------------ commands
def _cmd(action, target, params=None, nonce=None, **kw):
    c = {"action": action, "target": target, "params": params or {}, "nonce": nonce or ("n%013d" % time.time_ns()),
         "requested_at": eng_mod.iso(), "requested_by_ip": "198.51.100.9"}
    c.update(kw)
    return json.dumps(c).encode()


def test_commands_validate_apply_and_audit(qeng):
    j = qeng.spec.job("quick")
    qeng.remote = {"prep.done": "PREP=ok code abc"}
    qeng.step(j)
    assert commands.handle(qeng, _cmd("hold", "quick", {"reason": "x"}), "local") == "applied"
    assert any(k.startswith("hold-quick@cmd-") for k in qeng.state["signals"])
    n = "nonce-0000000001"
    assert commands.handle(qeng, _cmd("lease", "C", nonce=n), "s3") == "applied"
    assert commands.handle(qeng, _cmd("lease", "C", nonce=n), "s3") == "rejected"          # nonce reuse
    assert commands.handle(qeng, _cmd("rm", "quick"), "s3") == "rejected"                   # not allowlisted
    assert commands.handle(qeng, b'{"action": "hold", "target": "quick", "x": 1}', "s3") == "rejected"
    assert commands.handle(qeng, b"not json", "s3") == "rejected"
    assert commands.handle(qeng, _cmd("hold", "nosuchjob"), "s3") == "rejected"
    assert commands.handle(qeng, _cmd("teardown", "quick", {"confirm": "quick"}), "s3") == "rejected"
    old = _cmd("hold", "quick", requested_at="2020-01-01T00:00:00Z")
    assert commands.handle(qeng, old, "s3") == "rejected"
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "XS", "only": ["TC-MIX-01"]}), "s3") == \
        "applied"
    part = qeng.state["jobs"]["quick"]["queue"][0]
    assert {"TC-MIX-01", "TC-ING-01", "TC-CON-01"} <= set(part["tests"])    # CON-01 at a fixed capacity
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "M", "only": ["TC-MIX-01"]}), "s3") == \
        "rejected"
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "XS", "only": ["$(id)"]}), "s3") == "rejected"
    lines = (qeng.home / "state" / "audit.jsonl").read_text().splitlines()
    assert len(lines) == 12 and json.loads(lines[1])["result"] == "applied"
    assert json.loads((qeng.home / "www" / "audit.json").read_text())[-1]["result"] == "rejected"
    inbox = qeng.home / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_bytes(_cmd("hold", "quick"))
    commands.poll(qeng)
    assert (inbox / "processed" / "1.json").exists()


# ------------------------------------------------------------------ own stacks (fixtures/campaigns/quick-fresh.yaml)
@pytest.fixture
def feng(tmp_path):
    b = {"campaign_id": "fq", "home": str(tmp_path / "fhome"), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/fq/", "ssh_cidrs": ["198.51.100.9/32"], "registry": str(tmp_path / "campaigns.json"),
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {"Q1": {"run_id": "fqq1", "prefer": ["a"]}, "Q2": {"run_id": "fqq2", "prefer": ["a"]}}}
    bp = tmp_path / "fb.yaml"
    bp.write_text(yaml.safe_dump(b))
    e = FakeEngine(str(FIXTURES_quick / "quick-fresh.yaml"), str(bp), log=lambda m: None)
    e.cap = {"a": 40}
    e.launched = []
    e.launch_report = lambda cmd, cwd, log: (e.launched.append(cmd), os.getpid())[1]
    return e


def test_quick_fresh_deploys_runs_reports_and_tears_down(feng):
    j = feng.spec.job("quick")
    js = feng.state["jobs"]["quick"]
    assert j.params["deploy"] and j.teardown and feng.spec.doc["topology"] == "smoke"
    feng.remote = {"prep.done": "PREP=ok code abc"}
    feng.step(j)                                     # pending -> running; Q1 deploys, Q2 waits (40 free, 28 reserved by Q1)
    assert js["phase"] == "running" and js["stacks"]["Q1"]["state"] == "deploying"
    assert js["stacks"]["Q2"]["state"] == "undeployed" and "vCPU" in js["stacks"]["Q2"]["note"]
    assert "obench.env deploy --topology smoke --run-id fqq1" in js["stacks"]["Q1"]["deploy"]["cmd"]
    assert not json.loads(Path(feng.bind["registry"]).read_text() if Path(feng.bind["registry"]).exists()
                          else '{"leases": []}').get("leases")
    feng.cap = {"a": 300}
    for _ in range(6):
        feng.step(j)
    assert all(st["state"] in ("running", "idle") for st in js["stacks"].values()), js["stacks"]
    assert {p["tier"] for p in js["parts"].values()} == {"XS", "S"}
    for _ in range(12):
        for st in js["stacks"].values():
            if st.get("state") == "running":
                cr = st["current"]
                feng.remote = {"quicksum ~/runs/%s" % cr: _done_summary(cr, js["parts"][cr]["tests"]),
                               "prep.done": "PREP=ok code abc"}
        feng.step(j)
        if js["phase"] == "reporting":
            break
    assert js["phase"] == "reporting"
    (Path(js["report"]["work"]) / "progress.json").write_text(json.dumps(
        {"state": "ready", "step": "uploading", "ended": "2026-11-08T04:00:00Z", "files": []}))
    feng.step(j)                                     # report ready -> tearing_down
    assert js["phase"] == "tearing_down"
    feng.step(j)                                     # teardown started on both stacks
    assert {st["state"] for st in js["stacks"].values()} == {"tearing_down"}
    assert all("obench.env teardown" in st["teardown"]["cmd"] and "obench.env verify" in st["teardown"]["cmd"]
               for st in js["stacks"].values())
    feng.step(j)
    assert js["phase"] == "done" and {st["state"] for st in js["stacks"].values()} == {"gone"}
    assert any(e["kind"] == "job_finished" and "verified empty" in e["text"] for e in feng.state["events"])
    from obench.campaign.status import build
    assert build(feng)["jobs"][0]["quick_notes"][0].startswith("Sweeps, holds and peaks")
    # a new run deploys again
    assert quick.reset(feng, j, js) == 1 and {st["state"] for st in js["stacks"].values()} == {"undeployed"}


SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


CS = "r1-TC-SER-01-cs"


MIXED = ["r1-TC-SER-01-os", CS, "r2-TC-SER-01-cs"]


def _two_round_plan(tmp_path):
    p = tmp_path / "smoke-2r.yaml"
    p.write_text("schema: obench-plan/1\nextends: %s\nname: smoke-2r\nrounds: 2\n" % SMOKE)
    return str(p)


def test_obench_rerun_runs_a_clickstack_unit_on_the_client_the_round_assigns_to_clickhouse(tmp_path):
    runs = str(tmp_path / "runs")
    cat = catalog.load()
    plan, _ = cli.load_plan(_two_round_plan(tmp_path), cat)
    env = fake.fake_env()
    assert [c["name"] for c in env["clients"]] == ["cli-a", "cli-b"]
    conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True), runs,
                  run_id="cs2", report=False)
    want = {"r1-TC-SER-01-os": "cli-a", "r1-TC-SER-01-cs": "cli-b",      # odd round: client A drives OS-OPT
            "r2-TC-SER-01-os": "cli-b", "r2-TC-SER-01-cs": "cli-a"}      # even round: client A drives ClickHouse
    for u in MIXED + ["r2-TC-SER-01-os"]:
        r = conductor.rerun(runs, "cs2", u, env=fake.fake_env(), reason="client fault")
        assert r["unit"] == u and r["status"] == "done"
        man = json.loads(open(os.path.join(runs, "cs2", u, "manifest.json")).read())
        last = man["attempts"][-1]
        assert last["attempt"] == 2 and last["system"] == u.rsplit("-", 1)[1] and last["client"] == want[u]
        assert man["attempts"][0]["client"] == want[u] and man["attempts"][0]["superseded"]["reason"] == "client fault"
    st = json.loads(open(os.path.join(runs, "cs2", "state.json")).read())
    rec = [s for s in st["steps"] if CS in s["units"]][0]
    assert [x["unit"] for x in rec["reruns"]] == ["r1-TC-SER-01-os", CS]


def test_engine_oom_halts_on_the_second_kill_of_a_unit(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "steps": []})
    units = ["r1-TC-HOLD-01-ch", "r1-TC-HOLD-01-os"]
    high = {"at": "2026-11-16T00:00:00Z", "rss_mb": 13500.0, "mem_total_mb": 15900.0, "rss_fraction": 0.85,
            "over": True, "limit_fraction": 0.8}
    _poll(eng, j, "", st, high, units)               # running: the last reading is kept
    # first kill: recorded, alerted, resumed once as before
    _poll(eng, j, "EXIT=137", st, high, units)
    assert js["phase"] == "running" and js["resumes"] == 1
    assert js["ooms"][0]["units"] == units and js["ooms"][0]["rss_mb"] == 13500.0
    assert js["ooms"][0]["sample_at"] == "2026-11-16T00:00:00Z" and js["ooms"][0]["at"]
    oom = [e for e in eng.state["events"] if e["kind"] == "oom"]
    assert oom[0]["level"] == "alert" and "EXIT=137" in oom[0]["text"] and "13500.0 MB" in oom[0]["text"]
    # second kill of the same unit: halts at once with reason "out of memory"
    js["resumes"] = 0                                # even with a resume left
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    _poll(eng, j, "EXIT=137", st, high, units[:1])
    assert js["phase"] == "halted" and js["history"][-1]["note"].startswith("out of memory")
    assert sum("RESUME=--resume" in c for c in eng.ssh_log) == n0 and len(js["ooms"]) == 2
    assert [e for e in eng.state["events"] if e["kind"] == "halted"][-1]["level"] == "alert"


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


FIXTURES_campaign_add = Path(__file__).resolve().parent / "fixtures" / "campaigns"


SPEC_campaign_add = "campaigns/s-dry-run-02.yaml"        # in the ctl fixture's code tree (from fixtures/campaigns/)


def code_tree(path, *specs):
    """This checkout at `path` (links to its files) with the named fixture specs as its only campaigns."""
    path.mkdir()
    for p in ROOT.iterdir():
        if p.name not in ("campaigns", ".git"):
            (path / p.name).symlink_to(p, target_is_directory=p.is_dir())
    (path / "campaigns").mkdir()
    for s in specs:
        (path / "campaigns" / s).write_bytes((FIXTURES_campaign_add / s).read_bytes())
    return path


@pytest.fixture
def ctl_campaign_add(tmp_path, monkeypatch):
    """A controller home: its bindings (stacks MA2 -> ra2, MB1 -> rb1, MB3 -> rb3), the stacks' env.json and
    known_hosts, the registry; the code tree is this repository with fixture specs as its campaigns."""
    home = tmp_path / "opt"
    src = code_tree(tmp_path / "src", "s-dry-run-02.yaml", "s-dry-run-03.yaml")
    b = {"campaign_id": "d1", "home": str(home), "src": str(src), "key_dir": str(home / "keys"),
         "mirror": "s3://d1-data/runs/d1/", "status_s3": "s3://d1-data/runs/d1/status/", "ttl": "2026-12-01T00:00:00Z",
         "ssh_cidrs": ["198.51.100.9/32"], "registry": str(home / "campaigns.json"), "mc_hub": True,
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {"MA2": {"run_id": "ra2", "prefer": ["a"], "az_id": "usw2-az2"},
                    "MB1": {"run_id": "rb1", "prefer": ["a"], "az_id": "usw2-az1"},
                    "MB3": {"run_id": "rb3", "prefer": ["a"], "az_id": "usw2-az1"}},
         "run_signals": {"other-job": "other-go"}}
    home.mkdir()
    (home / "bindings.yaml").write_text(yaml.safe_dump(b))
    for r in ("ra2", "rb1", "rb3"):
        d = home / "stacks" / r
        d.mkdir(parents=True)
        (d / "env.json").write_text(json.dumps(fake_env(r)))
        (d / "known_hosts").write_text("198.51.100.1 ssh-ed25519 AAAA %s\n" % r)
    monkeypatch.setattr(instance, "UNIT_FILE", str(tmp_path / "etc" / "obench-campaign@.service"))
    monkeypatch.setattr(instance, "DROPIN_DIR", str(tmp_path / "etc" / "obench-campaign@%s.service.d"))
    return home


def test_cli_add_reports_a_refusal_with_rc_2(ctl_campaign_add, capsys):
    rc = campaign_main(["add", "--bindings", str(ctl_campaign_add / "bindings.yaml"), "--spec", SPEC_campaign_add, "--stack", "SA=ra2"])
    assert rc == 2 and "refused: the spec's jobs use stacks" in capsys.readouterr().err


# ------------------------------------------------------------------ G-04
class FakeCh:
    merges = 2
    down = ()

    def __init__(self, env):
        self.hosts = ["h1", "h2", "h3"]

    def query(self, sql, host=None, **k):
        if host in self.down:
            raise ConnectionError("refused")
        return {"rows": [[self.merges, 0, 100]]}


@pytest.fixture
def fake_ch(monkeypatch):
    import obench.backends.chhttp as chh
    FakeCh.merges, FakeCh.down = 2, ()
    monkeypatch.setattr(chh, "ChHttp", FakeCh)
    return FakeCh


def test_g04_after_fails_on_a_node_that_does_not_answer(fake_ch):
    fake_ch.down = ("h2",)
    r = hooks.g04({}, "ch", "after", settle_s=0)
    assert r["status"] == "fail" and r["problems"] == ["h2: no answer"]


def _poll(e, j, done, st, mem, units):
    pg = json.dumps({"written_at": "2026-11-16T00:00:00Z", "unit": units[0], "units_running": units,
                     "step": "r1-TC-HOLD-01", "counters": {}, "memory": mem})
    alive = "" if done else "ALIVE\n"                # a running conductor: no done file, the wrapper alive
    e.remote = {"cat ~/runs/": "%s\n---\n%s\n---\n%s---\n%s\n" % (done, st, alive, pg)}
    e.step(j)


# ------------------------------------------------------------------ D-437: a rerun's load-setting override
def test_d437_a_rerun_signal_carries_a_checked_loader_override(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    ing = ["r1-TC-ING-01-os"]
    for tag, body in (("bad-key", {"units": ing, "reason": "x", "loader_override": {"os_procs": 48}}),
                      ("bad-unit", {"units": UNITS, "reason": "x", "loader_override": {"os_bulk_resend_cap": 500}})):
        (d / ("rerun-t0-r1@%s" % tag)).write_text(json.dumps(body))
        eng.state["signals"]["rerun-t0-r1@%s" % tag] = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(rr, "_probe", _probe([dict(IDLE, units={u: {"attempt": 1, "status": "failed"} for u in ing})]))
    eng.step(j)
    eng.step(j)                                  # one signal per pass
    why = [x["why"] for x in js.get("reruns_refused") or []]
    assert any("not allowed or out of range: os_procs" in w for w in why)
    assert any("OpenSearch load units" in w for w in why) and js["phase"] == "halted"
    (d / "rerun-t0-r1@ok").write_text(json.dumps({"units": ing, "reason": "502 burst",
                                                   "loader_override": {"os_bulk_resend_cap": 500}}))
    eng.state["signals"]["rerun-t0-r1@ok"] = "2026-01-01T00:00:00Z"
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["loader_override"] == {"os_bulk_resend_cap": 500}
    sh = (eng.home / "stacks" / js["run"] / ("rerun-t0-r1-%d.sh" % js["rerun"]["n"])).read_text()
    assert "--loader-override '{\"os_bulk_resend_cap\":500}'" in sh
    assert any("load settings for this rerun" in e["text"] for e in eng.state["events"])


def test_d446_a_rerun_signal_carries_several_load_settings(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    ing = ["r1-TC-ING-01-os"]
    ov = {"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": {
        "index.translog.batch_append.max_size": "16mb", "index.translog.batch_append.max_operations": "50000",
        "index.append_only.enabled": "true"}}
    (d / "rerun-t0-r1@bad").write_text(json.dumps({"units": ing, "reason": "x", "loader_override": {
        "os_index_settings": {"index.refresh_interval": "1s"}}}))
    eng.state["signals"]["rerun-t0-r1@bad"] = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(rr, "_probe", _probe([dict(IDLE, units={u: {"attempt": 1, "status": "failed"} for u in ing})]))
    eng.step(j)
    assert any("index.refresh_interval" in x["why"] for x in js.get("reruns_refused") or [])
    (d / "rerun-t0-r1@ok").write_text(json.dumps({"units": ing, "reason": "429 and 502 bursts",
                                                   "loader_override": ov}))
    eng.state["signals"]["rerun-t0-r1@ok"] = "2026-01-01T00:00:00Z"
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["loader_override"] == ov
    sh = (eng.home / "stacks" / js["run"] / ("rerun-t0-r1-%d.sh" % js["rerun"]["n"])).read_text()
    assert "--loader-override '%s'" % json.dumps(ov, sort_keys=True, separators=(",", ":")) in sh


def test_d437_the_override_is_checked_and_the_budget_uses_its_cap(tmp_path):
    from obench import conductor
    from obench.loaders import os_bulk
    assert conductor.check_loader_override({"os_bulk_resend_cap": 1000}) == {"os_bulk_resend_cap": 1000}
    for bad in ({}, {"os_bulk_resend_cap": 0}, {"os_bulk_resend_cap": True}, {"os_bulk_resend_cap": "9"},
                {"os_procs": 48}, [1]):
        with pytest.raises(ValueError):
            conductor.check_loader_override(bad)
    b = os_bulk.ResendBudget(str(tmp_path), cap=25)
    assert sum(b.allow() for _ in range(40)) == 25                    # a fixed cap, not min(50, max(10, sent/100))
    b2 = os_bulk.ResendBudget(str(tmp_path / "b"))
    assert sum(b2.allow() for _ in range(40)) == os_bulk.BULK_RESEND_FLOOR        # the rule as before

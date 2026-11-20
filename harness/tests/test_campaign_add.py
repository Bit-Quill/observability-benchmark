# SPDX-License-Identifier: Apache-2.0
"""D-170: `obench campaign add` (obench.campaign.instance) adds a campaign to a running controller as its own engine
instance, and deploy/campaign-add.sh (oneclick campaign-add) runs it from an operator checkout. With fakes for
systemctl and the engine's first poll (the real engine with the fake AWS and SSH of test_campaign)."""
import argparse
import hashlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

from obench.campaign import instance, registry
from obench.campaign.cli import main as campaign_main
from test_campaign import FakeEngine, fake_env

ROOT = Path(__file__).resolve().parents[2]
SPEC = "campaigns/s-dry-run-02.yaml"
STACKS = ["SA=ra2", "SB=rb1"]


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    """A controller home: its bindings (stacks MA2 -> ra2, MB1 -> rb1, MB3 -> rb3), the stacks' env.json and
    known_hosts, the registry; the code tree is this repository."""
    home = tmp_path / "opt"
    b = {"campaign_id": "d1", "home": str(home), "src": str(ROOT), "key_dir": str(home / "keys"),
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
    return home


class Sh:
    """systemctl and sudo, faked. `enable --now` runs the engine's first poll: the real engine (fake AWS and SSH)
    on the instance's spec and bindings, one step per job, then its registry upsert."""

    def __init__(self, home, active=(), poll=True, deploy=False):
        self.home, self.active, self.poll, self.deploy, self.calls = home, set(active), poll, deploy, []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:3] == ["sudo", "install", "-m"]:
            Path(argv[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
        if argv[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(argv, 0, "active\n" if argv[2] in self.active else "inactive\n", "")
        if argv[:4] == ["sudo", "systemctl", "enable", "--now"] and self.poll:
            cid = argv[4][len("obench-campaign@"):-len(".service")]
            inst = self.home / "instances" / cid
            env = dict(l.split("=", 1) for l in (inst / "instance.env").read_text().split())
            e = FakeEngine(env["SPEC"], env["BINDINGS"], log=lambda m: None)
            for j in e.spec.jobs:
                if self.deploy:
                    e.bind["stacks"][j.stack]["existing"] = False      # an engine that would deploy
                    (e.home / "stacks" / e.bind["stacks"][j.stack]["run_id"] / "env.json").unlink(missing_ok=True)
                e.step(j)
            e.save()
            registry.upsert(e)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _add(home, sh, **k):
    lines = []
    rc = instance.add(str(home / "bindings.yaml"), k.pop("spec", SPEC), k.pop("stacks", STACKS), sh=sh,
                      sleep=lambda s: None, out=lines.append, **k)
    return rc, lines


def test_add_creates_the_instance_starts_its_unit_and_checks_the_first_poll(ctl):
    sh = Sh(ctl)
    rc, out = _add(ctl, sh, ttl="2027-01-20T00:00:00Z")
    assert rc == 0 and out[-1] == "ADD=ok s-dry-run-02", out
    inst = ctl / "instances" / "s-dry-run-02"
    b = yaml.safe_load((inst / "bindings.yaml").read_text())
    assert oct((inst / "bindings.yaml").stat().st_mode & 0o777) == "0o600"
    assert b["home"] == str(inst / "home") and b["engine_unit"] == "obench-campaign@s-dry-run-02.service"
    assert b["status_s3"] == "s3://d1-data/runs/d1/status/s-dry-run-02/" and b["ttl"] == "2027-01-20T00:00:00Z"
    assert b["mirror"] == "s3://d1-data/runs/d1/" and b["registry"] == str(ctl / "campaigns.json")
    assert b["stacks"] == {
        "SA": {"run_id": "ra2", "prefer": ["a"], "az_id": "usw2-az2", "existing": True, "account": "a",
               "env_from": str(ctl / "stacks" / "ra2" / "env.json")},
        "SB": {"run_id": "rb1", "prefer": ["a"], "az_id": "usw2-az1", "existing": True, "account": "a",
               "env_from": str(ctl / "stacks" / "rb1" / "env.json")}}
    assert "run_signals" not in b                       # the controller's own run signals are not carried over
    assert (inst / "instance.env").read_text() == "SPEC=%s\nBINDINGS=%s\nPOLL_S=60\n" % (
        (ROOT / SPEC).resolve(), inst / "bindings.yaml")
    assert sh.calls[:3] == [["sudo", "install", "-m", "0644", str(ROOT / "infra/campaign/obench-campaign@.service"),
                             instance.UNIT_FILE], ["sudo", "systemctl", "daemon-reload"],
                            ["sudo", "systemctl", "enable", "--now", "obench-campaign@s-dry-run-02.service"]]
    st = json.loads((inst / "home" / "state" / "campaign-state.json").read_text())
    for jid, run in (("s-dry-run-02-a", "ra2"), ("s-dry-run-02-b", "rb1")):
        js = st["jobs"][jid]
        assert js["phase"] == "checking" and js["history"] == [dict(js["history"][0], to="checking", **{
            "from": "pending", "note": "existing stack %s" % run})]
        assert json.loads((inst / "home" / "stacks" / run / "env.json").read_text())["run_id"] == run
        assert (inst / "home" / "stacks" / run / "known_hosts").read_text().endswith(" %s\n" % run)
    assert not (inst / "home" / "bg").exists() or not list((inst / "home" / "bg").iterdir())   # no deploy
    assert any("publishes this campaign as d1-s-dry-run-02" in x for x in out)
    reg = json.loads((ctl / "campaigns.json").read_text())
    assert [c["id"] for c in reg["campaigns"]] == ["s-dry-run-02"] and reg["campaigns"][0]["home"] == str(inst / "home")


def test_hold_puts_every_job_behind_its_run_signal_and_an_installed_unit_is_kept(ctl):
    Path(instance.UNIT_FILE).parent.mkdir(parents=True)
    Path(instance.UNIT_FILE).write_bytes((ROOT / "infra/campaign/obench-campaign@.service").read_bytes())
    sh = Sh(ctl)
    rc, out = _add(ctl, sh, hold=True)
    b = yaml.safe_load((ctl / "instances" / "s-dry-run-02" / "bindings.yaml").read_text())
    assert rc == 0 and b["run_signals"] == {"s-dry-run-02-a": "s-dry-run-02-a-go", "s-dry-run-02-b": "s-dry-run-02-b-go"}
    assert b["ttl"] == "2026-12-01T00:00:00Z"            # the controller's ttl by default
    assert not any(c[:2] == ["sudo", "install"] for c in sh.calls)


def test_an_existing_instance_or_registered_id_is_refused_and_replace_moves_it_aside(ctl):
    assert _add(ctl, Sh(ctl))[0] == 0
    with pytest.raises(instance.Refused, match="instance s-dry-run-02 exists"):
        _add(ctl, Sh(ctl))
    sh = Sh(ctl)
    rc, out = _add(ctl, sh, replace=True)
    assert rc == 0 and ["sudo", "systemctl", "stop", "obench-campaign@s-dry-run-02.service"] in sh.calls
    aside = [p.name for p in (ctl / "instances").iterdir() if p.name.startswith("s-dry-run-02.replaced-")]
    assert len(aside) == 1 and (ctl / "instances" / "s-dry-run-02" / "bindings.yaml").exists()
    reg = json.loads((ctl / "campaigns.json").read_text())
    reg["campaigns"][0]["home"] = "/elsewhere/home"
    (ctl / "campaigns.json").write_text(json.dumps(reg))
    import shutil
    shutil.rmtree(ctl / "instances" / "s-dry-run-02")
    with pytest.raises(instance.Refused, match="already lists campaign s-dry-run-02"):
        _add(ctl, Sh(ctl))
    with pytest.raises(instance.Refused, match="with another home"):
        _add(ctl, Sh(ctl), replace=True)


@pytest.mark.parametrize("stacks,msg", [
    (["SA=ra2"], "the spec's jobs use stacks"),
    (["SA=ra2", "SB=rb1", "SC=rb3"], "the spec's jobs use stacks"),
    (["SA=ra2", "SB=rz9"], "not a stack of the controller's bindings"),
    (["SA=ra2", "SB=ra2"], "one run id is given for two stacks"),
    (["SA=ra2", "SB=rb1;x"], "give LOGICAL=RUN"),
    ([], "at least one --stack")])
def test_bad_stack_mappings_are_refused_before_anything_is_written(ctl, stacks, msg):
    sh = Sh(ctl)
    with pytest.raises(instance.Refused, match=msg):
        _add(ctl, sh, stacks=stacks)
    assert not (ctl / "instances").exists() and sh.calls == []


def test_a_stack_env_naming_another_run_or_torn_down_is_refused(ctl):
    (ctl / "stacks" / "rb1" / "env.json").write_text(json.dumps(fake_env("rz")))
    with pytest.raises(instance.Refused, match="names run 'rz'"):
        _add(ctl, Sh(ctl))
    (ctl / "stacks" / "rb1" / "env.json").write_text(json.dumps(dict(fake_env("rb1"), state="torn_down")))
    with pytest.raises(instance.Refused, match="torn_down"):
        _add(ctl, Sh(ctl))
    (ctl / "stacks" / "rb1" / "env.json").unlink()
    with pytest.raises(instance.Refused, match="no readable"):
        _add(ctl, Sh(ctl))
    assert not (ctl / "instances").exists()


def test_a_stack_in_use_by_an_active_campaign_or_leased_is_refused(ctl, tmp_path):
    st = tmp_path / "other" / "state" / "campaign-state.json"
    st.parent.mkdir(parents=True)
    st.write_text(json.dumps({"jobs": {"x1": {"run": "rb1", "phase": "running"},
                                       "x2": {"run": "ra2", "phase": "done"}}}))
    reg = {"campaigns": [{"id": "other", "home": str(tmp_path / "other"), "state_path": str(st),
                          "engine_unit": "obench-campaign@other.service"}], "leases": []}
    (ctl / "campaigns.json").write_text(json.dumps(reg))
    with pytest.raises(instance.Refused, match="job x1 of campaign other .* is running"):
        _add(ctl, Sh(ctl, active={"obench-campaign@other.service"}))
    assert _add(ctl, Sh(ctl))[0] == 0                   # the same campaign with its engine stopped: allowed
    import shutil
    shutil.rmtree(ctl / "instances")
    reg = {"campaigns": [], "leases": [{"stack": "ra2", "leased_to": "q1", "since": "x"}]}
    (ctl / "campaigns.json").write_text(json.dumps(reg))
    with pytest.raises(instance.Refused, match="leased to q1"):
        _add(ctl, Sh(ctl))


def test_spec_outside_the_code_tree_or_the_controllers_own_campaign_is_refused(ctl):
    with pytest.raises(instance.Refused, match="not a .yaml file in"):
        _add(ctl, Sh(ctl), spec="../etc/x.yaml")
    with pytest.raises(instance.Refused, match="not a .yaml file in"):
        _add(ctl, Sh(ctl), spec="campaigns/none-such.yaml")
    (ctl / "state").mkdir()
    (ctl / "state" / "campaign-state.json").write_text(json.dumps({"campaign": "s-dry-run-02"}))
    with pytest.raises(instance.Refused, match="the controller's own campaign"):
        _add(ctl, Sh(ctl))


def test_a_deploy_on_the_first_poll_stops_the_unit_and_fails(ctl):
    sh = Sh(ctl, deploy=True)
    rc, out = _add(ctl, sh)
    assert rc == 3 and out[-1] == "ADD=fail s-dry-run-02" and any("DEPLOY on an existing stack" in x for x in out)
    assert sh.calls[-2] == ["sudo", "systemctl", "stop", "obench-campaign@s-dry-run-02.service"]


def test_no_first_poll_in_time_fails(ctl):
    t = [0.0]

    def clock():
        t[0] += 100
        return t[0]
    lines = []
    rc = instance.add(str(ctl / "bindings.yaml"), SPEC, STACKS, sh=Sh(ctl, poll=False), sleep=lambda s: None,
                      clock=clock, wait_s=300, out=lines.append)
    assert rc == 3 and any("no first poll" in x for x in lines)


def test_cli_add_reports_a_refusal_with_rc_2(ctl, capsys):
    rc = campaign_main(["add", "--bindings", str(ctl / "bindings.yaml"), "--spec", SPEC, "--stack", "SA=ra2"])
    assert rc == 2 and "refused: the spec's jobs use stacks" in capsys.readouterr().err


# ------------------------------------------------------------------ deploy/campaign-add.sh -> oneclick campaign-add
@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_add", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_add"] = m
    spec.loader.exec_module(m)
    return m


def _env(oc, tmp_path, remote_sha):
    e = object.__new__(oc.Env)
    e.a = argparse.Namespace(campaign_id="d1", profile=None, region="us-west-2")
    e.cid, e.region, e.account, e.state = "d1", "us-west-2", "000000000000", tmp_path
    e.bpath = tmp_path / "bindings.yaml"
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "d1", "controller": {"eip": "203.0.113.5"}}))
    e.key = tmp_path / "k.pem"
    e.sess = types.SimpleNamespace(client=lambda n: None)
    e.cmds = []

    def ssh_out(ip, cmd, timeout=120):
        e.cmds.append(("out", ip, cmd))
        return subprocess.CompletedProcess([], 0 if remote_sha else 1, ("%s  x\n" % remote_sha) if remote_sha else "",
                                           "")
    e.ssh_out = ssh_out
    e.ssh = lambda ip, cmd, **k: e.cmds.append(("run", ip, cmd)) or subprocess.CompletedProcess([], 0, None, None)
    return e


def test_oneclick_runs_campaign_add_on_the_controller_when_the_spec_matches(oc, tmp_path):
    sha = hashlib.sha256((ROOT / SPEC).read_bytes()).hexdigest()
    e = _env(oc, tmp_path, sha)
    assert e.campaign_add(SPEC, STACKS, hold=True, ttl="2027-01-20T00:00:00Z") == 0
    (k1, ip1, c1), (k2, ip2, c2) = e.cmds
    assert (k1, ip1) == ("out", "203.0.113.5") and c1 == "sha256sum /opt/obench-campaign/src/%s" % SPEC
    assert k2 == "run" and c2 == (
        "cd /opt/obench-campaign/src/harness && /opt/obench-campaign/venv/bin/python -m obench.cli campaign add "
        "--bindings /opt/obench-campaign/bindings.yaml --spec %s --stack SA=ra2 --stack SB=rb1 --wait-s 600 --hold "
        "--ttl 2027-01-20T00:00:00Z" % SPEC)


@pytest.mark.parametrize("remote,args,msg", [
    ("0" * 64, (SPEC, STACKS), "differs on the controller"),
    (None, (SPEC, STACKS), "missing"),
    ("x", ("campaigns/../x.yaml", STACKS), "give campaigns/<name>.yaml"),
    ("x", (SPEC, ["SA=ra2", "SB=r;b"]), "give LOGICAL=RUN"),
    ("x", (SPEC, []), "at least one --stack")])
def test_oneclick_campaign_add_refuses_before_it_runs_anything(oc, tmp_path, remote, args, msg):
    e = _env(oc, tmp_path, remote)
    with pytest.raises(SystemExit, match=msg):
        e.campaign_add(*args)
    assert not [c for c in e.cmds if c[0] == "run"]

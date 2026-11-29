# SPDX-License-Identifier: Apache-2.0
"""deploy/oneclick.py with the Mission Control hub (D-109): up writes `commands_s3` for the hub into the engine
bindings and attaches the controller with deploy/mc-hub.sh; down publishes the final state, detaches the
controller and never deletes the hub; verify-empty does not count the hub as a resource of the campaign."""
import argparse
import importlib.util
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACCT = "000000000000"


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_hub", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_hub"] = m
    spec.loader.exec_module(m)
    return m


def env(oc, tmp_path, **kw):
    a = argparse.Namespace(campaign_id="d1", spec="campaigns/p1-os39-np2.yaml", profile=None, region="us-west-2",
                           mc="hub", controls="false", app=None, allow_cidr=[], owner="o", controller_type="c7g.large",
                           ttl="2030-01-01T00:00:00Z", account_profile=[], no_start=True)
    for k, v in kw.items():
        setattr(a, k, v)
    e = object.__new__(oc.Env)
    e.a, e.cid, e.region, e.account = a, a.campaign_id, a.region, ACCT
    e.state = tmp_path / "state"
    (e.state / "keys").mkdir(parents=True)
    e.bpath = e.state / "bindings.yaml"
    e.key = e.state / "keys" / "obench-d1-ctl.pem"
    e.key.write_text("k")
    return e


NAME = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2.yaml"))["name"]


def test_up_writes_commands_s3_for_the_hub_only_with_controls(oc, tmp_path):
    e = env(oc, tmp_path, controls="true")
    assert e.mc_bindings() == {"mc_hub": True,
                               "commands_s3": "s3://obench-mc-hub-%s/commands/d1-%s/" % (ACCT, NAME)}
    assert env(oc, tmp_path / "x", controls="false").mc_bindings() == {"mc_hub": True}
    own = env(oc, tmp_path / "y", controls="true", mc="own").mc_bindings()
    assert own == {"mc_hub": False, "commands_s3": "s3://obench-mc-d1-%s/commands/%s/" % (ACCT, NAME)}
    b = e.bindings({"ControllerIp": "203.0.113.5", "ControllerIpAllocation": "eipalloc-1", "DataBucket": "bk"},
                   "subnet-1", ["192.0.2.1/32"])
    assert b["commands_s3"].endswith("/commands/d1-%s/" % NAME) and b["mc_hub"] is True
    # the engine's reader takes exactly this prefix
    from obench.mc.publish import campaign_key
    assert b["commands_s3"] == "s3://obench-mc-hub-%s/commands/%s/" % (ACCT, campaign_key("d1", NAME))


def _attach(oc, tmp_path, monkeypatch, exists, **kw):
    e = env(oc, tmp_path, **kw)
    calls, built = [], []
    monkeypatch.setattr(oc, "run", lambda cmd, **k: calls.append(cmd))
    e.stack_exists = lambda name: exists
    e.stack_outputs = lambda name: {"Url": "https://mc.example/mc/"}
    e.build_app = lambda *a: built.append(a) or "/b/app-dist.tgz"
    cf = types.SimpleNamespace(describe_stacks=lambda StackName: {"Stacks": [{"Parameters": [
        {"ParameterKey": "ControlsEnabled", "ParameterValue": "false"}]}]})
    e.sess = types.SimpleNamespace(client=lambda n: cf)
    url = e.mc_hub_attach("subnet-1", ["192.0.2.1/32"], "203.0.113.5", "i-1")
    return url, calls, built


def test_up_attaches_to_an_existing_hub_without_building_the_app(oc, tmp_path, monkeypatch):
    url, calls, built = _attach(oc, tmp_path, monkeypatch, True, allow_cidr=["198.51.100.0/24"])
    cmd = calls[0]
    assert cmd[1].endswith("deploy/mc-hub.sh") and cmd[2] == "attach" and cmd[cmd.index("--deployment") + 1] == "d1"
    assert "--app" not in cmd and "--controls" not in cmd and not built
    assert cmd[cmd.index("--allow-cidr") + 1] == "198.51.100.0/24"
    assert url == "https://mc.example/mc/#c=d1-" + NAME


def test_up_creates_the_hub_with_a_built_app_when_it_is_missing(oc, tmp_path, monkeypatch):
    url, calls, built = _attach(oc, tmp_path, monkeypatch, False, controls="true")
    cmd = calls[0]
    assert built and cmd[cmd.index("--app") + 1] == "/b/app-dist.tgz" and cmd[cmd.index("--controls") + 1] == "true"


def test_up_without_allow_cidr_notes_that_only_controllers_reach_the_hub(oc, tmp_path, monkeypatch, capsys):
    _attach(oc, tmp_path, monkeypatch, True)
    out = capsys.readouterr().out
    assert "no --allow-cidr" in out and "reachable only from the attached controllers" in out
    assert "deploy/mc-hub.sh allow --add <your /32>" in out and "--ssh-host ubuntu@203.0.113.5" in out
    _attach(oc, tmp_path / "w", monkeypatch, True, allow_cidr=["198.51.100.0/24"])
    assert "no --allow-cidr" not in capsys.readouterr().out


class NoSuchKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


ATTACHED = "203.0.113.5/32 # controller d1\n"


def _down(oc, tmp_path, monkeypatch, hub=True, detach_fails=False, index=None, allowlist=ATTACHED, hub_exists=True):
    e = env(oc, tmp_path)
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "d1", "mc_hub": hub, "controller": {"account": "a"},
                                       "accounts": {"a": {"account_id": ACCT}}}))
    e.stack_exists = lambda name: hub_exists
    ssh, runs, deleted = [], [], []

    def run(cmd, **k):
        runs.append(cmd)
        if detach_fails and "detach" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(oc, "run", run)
    e.ssh = lambda ip, cmd, **k: ssh.append(cmd) or types.SimpleNamespace(returncode=0)

    def outputs(name):
        if name == "obench-d1-base":
            return {"ControllerIp": "203.0.113.5", "DataBucket": "bk"}
        raise RuntimeError("stack %s does not exist" % name)
    e.stack_outputs = outputs
    e.builder_down = lambda: None
    e.empty_bucket = lambda *a: None
    e.delete_stack = lambda name: deleted.append(name)
    e.verify_empty = lambda *a: 0
    sm = mock.MagicMock()
    s3 = mock.MagicMock()
    objs = {"admin/allowlist.txt": allowlist, "data/index/d1.json": index}

    def get_object(Bucket, Key):
        assert Bucket == "obench-mc-hub-" + ACCT
        if objs.get(Key) is None:
            raise NoSuchKey(Key)
        return {"Body": types.SimpleNamespace(read=lambda: objs[Key].encode())}
    s3.get_object.side_effect = get_object
    e.sess = types.SimpleNamespace(client=lambda n: s3 if n == "s3" else sm)
    monkeypatch.setattr(oc.provision, "down", lambda *a: {})
    return e, ssh, runs, deleted


def test_down_detaches_from_the_hub_and_never_deletes_it(oc, tmp_path, monkeypatch):
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch)
    assert e.down() == 0
    assert "obench-mc-publisher.service" not in ssh[1]          # the hub publisher keeps publishing during teardown
    assert "obench-campaign.service" in ssh[1]
    det = [c for c in runs if "detach" in c]
    assert det and det[0][det[0].index("--deployment") + 1] == "d1"
    assert "obench-mc-hub" not in deleted and deleted == ["obench-mc-d1", "obench-d1-base"]


def test_down_stops_before_the_controller_when_the_detach_fails(oc, tmp_path, monkeypatch):
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch, detach_fails=True)
    with pytest.raises(SystemExit, match="controller is kept"):
        e.down()
    assert deleted == []


def test_legacy_down_stops_the_publisher_and_does_not_detach(oc, tmp_path, monkeypatch):
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch, hub=False, allowlist=None)
    assert e.down() == 0
    assert "obench-mc-publisher.service" in ssh[1] and not [c for c in runs if "detach" in c]


def test_up_refuses_a_hub_deployment_id_with_a_dash_before_touching_the_account(oc, tmp_path, monkeypatch):
    class Reached(Exception):
        pass

    def no_env(a):
        raise Reached(a.mc)
    monkeypatch.setattr(oc, "Env", no_env)
    base = ["up", "--state", str(tmp_path / "s"), "--ssh-cidr", "198.51.100.7/32", "--dataset-root", "s3://b/",
            "--spec", "campaigns/p1-os39-np2.yaml"]
    with pytest.raises(SystemExit, match="no '-'.*prod-full \\+ s-v1"):
        oc.main(base + ["--campaign-id", "prod-full"])
    with pytest.raises(Reached):                       # --mc own keeps the base stack's pattern
        oc.main(base + ["--campaign-id", "prod-full", "--mc", "own"])
    with pytest.raises(Reached):
        oc.main(base + ["--campaign-id", "prod1"])


def test_the_hub_names_are_reserved(oc, tmp_path):
    for cid in ("hub", "mc-hub2"):
        with pytest.raises(SystemExit, match="reserved"):
            oc.main(["down", "--campaign-id", cid, "--state", str(tmp_path / cid)])


def test_verify_empty_does_not_count_the_hub(oc, tmp_path):
    e = env(oc, tmp_path, campaign_id="m")
    e.cid = "m"
    clients = {}

    def client(name):
        c = clients.setdefault(name, mock.MagicMock())
        if name == "sts":
            c.get_caller_identity.return_value = {"Account": ACCT}
        if name == "s3":
            c.list_buckets.return_value = {"Buckets": [{"Name": "obench-mc-hub-" + ACCT}, {"Name": "obench-m-left"}]}
        if name == "secretsmanager":
            c.get_paginator.return_value.paginate.return_value = [
                {"SecretList": [{"Name": "obench-mc-hub-basic"}, {"Name": "obench-mc-hub-csrf"}]}]
        if name == "iam":
            c.get_paginator.return_value.paginate.return_value = [
                {"Roles": [{"RoleName": "obench-mc-hub-web"}], "InstanceProfiles": []}]
        return c
    e.sess = types.SimpleNamespace(client=client)
    rc = e.verify_empty()
    rep = yaml.safe_load((e.state / "verify-empty.json").read_text())
    assert rep["left"] == ["buckets: ['obench-m-left']"] and rep["unknown"] == [] and rc == 4


def test_down_of_a_controller_made_before_the_hub_detaches_when_the_hub_lists_it(oc, tmp_path, monkeypatch):
    """A deployment from before D-109 (no mc_hub in its bindings) that was attached or backfilled into the hub gets the
    final publish too; one whose index is already final, or that the hub does not list, does not."""
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch, hub=False, index='{"final": false}', allowlist=None)
    assert e.down() == 0 and [c for c in runs if "detach" in c]
    e, ssh, runs, deleted = _down(oc, tmp_path / "f", monkeypatch, hub=False, index='{"final": true}', allowlist=None)
    assert e.down() == 0 and not [c for c in runs if "detach" in c]


def test_down_skips_the_detach_when_the_hub_does_not_exist(oc, tmp_path, monkeypatch, capsys):
    """The bindings say mc_hub from the first step of up, but up stopped before the hub was created, or the hub was
    removed with mc-hub.sh down --force: there is nothing to detach, and the teardown goes on."""
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch, hub_exists=False)
    assert e.down() == 0 and not [c for c in runs if "detach" in c]
    assert deleted == ["obench-mc-d1", "obench-d1-base"]
    assert "nothing to detach (the hub obench-mc-hub does not exist)" in capsys.readouterr().out


def test_down_skips_the_detach_when_the_hub_never_had_this_deployment(oc, tmp_path, monkeypatch, capsys):
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch, allowlist="198.51.100.9/32 # controller d0\n")
    assert e.down() == 0 and not [c for c in runs if "detach" in c]
    assert deleted == ["obench-mc-d1", "obench-d1-base"]
    assert "no allowlist entry for this controller and no live index file" in capsys.readouterr().out
    e, ssh, runs, deleted = _down(oc, tmp_path / "f", monkeypatch, allowlist=None, index='{"final": true}')
    assert e.down() == 0 and not [c for c in runs if "detach" in c]       # ended and its entry already removed


def test_down_detaches_when_the_hub_lists_this_controller_or_a_live_index(oc, tmp_path, monkeypatch):
    for i, (lst, idx) in enumerate((("203.0.113.5/32 # controller\n", None), (None, '{"final": false}'),
                                    (ATTACHED, '{"final": true}'))):
        e, ssh, runs, deleted = _down(oc, tmp_path / str(i), monkeypatch, allowlist=lst, index=idx)
        assert e.down() == 0 and [c for c in runs if "detach" in c], (lst, idx)


class NoSuchBucket(Exception):
    response = {"Error": {"Code": "NoSuchBucket"}}


def _preflight(oc, tmp_path, where, mc="hub", hub_exists=False):
    """hub_preflight with a fake S3 whose hub bucket is in `where` (None: the account has no hub)."""
    e = env(oc, tmp_path, mc=mc)
    asked = []

    def location(Bucket):
        asked.append(Bucket)
        if where is None:
            raise NoSuchBucket(Bucket)
        return {"LocationConstraint": None if where == "us-east-1" else where}
    s3 = types.SimpleNamespace(get_bucket_location=location,
                               get_object=mock.MagicMock(side_effect=NoSuchKey("k")),
                               exceptions=types.SimpleNamespace(NoSuchKey=NoSuchKey))
    e.sess = types.SimpleNamespace(client=lambda n: s3)
    e.stack_exists = lambda name: hub_exists
    return e, asked


def test_up_uses_the_hub_in_its_own_region(oc, tmp_path):
    """There is one hub per account. D-171: a deployment in another region than the hub (before: refused) attaches to
    it in the hub's region; it never creates a second one (an up that tried failed after the base stack and the
    controller)."""
    for where in ("eu-west-1", "us-east-1"):
        e, asked = _preflight(oc, tmp_path / where, where)
        e.hub_exists = lambda: False                      # (the hub's own region: a session there, not e.sess)
        e.hub_preflight()
        assert asked == ["obench-mc-hub-" + ACCT] and e.hub_reg == where and e.hub_sess() is not e.sess
    e, _ = _preflight(oc, tmp_path / "same", "us-west-2", hub_exists=True)
    e.hub_preflight()                                    # the hub's own region: on to the index check
    e, _ = _preflight(oc, tmp_path / "none", None)
    e.hub_preflight()                                    # no hub yet: up creates it here
    e, asked = _preflight(oc, tmp_path / "own", "eu-west-1", mc="own")
    e.hub_preflight()                                    # --mc own does not use the hub
    assert asked == []


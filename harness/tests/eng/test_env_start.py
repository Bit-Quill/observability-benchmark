# SPDX-License-Identifier: Apache-2.0
"""`obench env start` (D-168): a stopped stack's hosts are started and waited for (running, status checks ok), their
new public addresses go into env.json and the stack's known_hosts is refreshed; a rerun does nothing more; a
torn-down stack is refused."""
import json

import pytest

from obench import cli
from obench import env as E

IDS = ["i-ch1", "i-ch2", "i-cla", "i-clb"]


def _env(tmp_path, **kw):
    e = {"run_id": "s1", "bucket": "bk", "resources": {"instances": list(IDS)},
         "ch": {"hosts": [{"name": "ch-1", "instance_id": "i-ch1", "public_ip": "198.51.100.1", "private_ip": "10.0.0.1",
                           "private_dns": "ip-10-0-0-1"},
                          {"name": "ch-2", "instance_id": "i-ch2", "public_ip": "198.51.100.2", "private_ip": "10.0.0.2",
                           "private_dns": "ip-10-0-0-2", "public_dns": "old.example"}]},
         "clients": [{"name": "cli-a", "instance_id": "i-cla", "public_ip": "198.51.100.3", "private_ip": "10.0.0.3",
                      "private_dns": "ip-10-0-0-3"},
                     {"name": "cli-b", "instance_id": "i-clb", "public_ip": "198.51.100.4", "private_ip": "10.0.0.4",
                      "private_dns": "ip-10-0-0-4"}]}
    e.update(kw)
    p = tmp_path / "stacks" / "s1" / "env.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(e))
    return p


class FakeEc2(E.Aws):
    """EC2 of one stack: stopped instances become running two describes after start, status checks ok one describe
    later. New public addresses 203.0.113.x on start."""

    def __init__(self, states=None, gone=()):
        super().__init__(None, "us-west-2", log=lambda m: None)
        self.st = dict(states or {i: "stopped" for i in IDS})
        self.gone = set(gone)
        self.age = {}
        self.uploads = []

    def _inst(self, i):
        n = IDS.index(i) + 1
        up = self.st[i] == "running"
        return {"InstanceId": i, "State": {"Name": self.st[i]}, "PrivateIpAddress": "10.0.0.%d" % n,
                "PrivateDnsName": "ip-10-0-0-%d" % n, "PublicIpAddress": "203.0.113.%d" % n if up else None,
                "PublicDnsName": "new%d.example" % n if up else ""}

    def _tick(self):
        for i, a in list(self.age.items()):
            self.age[i] = a + 1
            if self.st[i] == "pending" and a + 1 >= 2:
                self.st[i] = "running"

    def must(self, *args):
        self.calls.append(list(args))
        if args[:2] == ("ec2", "describe-instances"):
            self._tick()
            return {"Reservations": [{"Instances": [self._inst(i) for i in IDS if i not in self.gone]}]}
        if args[:2] == ("ec2", "describe-instance-status"):
            ok = lambda i: "ok" if self.st[i] == "running" and self.age.get(i, 9) >= 3 else "initializing"  # noqa
            for i in self.age:
                self.age[i] += 1
            return {"InstanceStatuses": [{"InstanceId": i, "InstanceStatus": {"Status": ok(i)},
                                          "SystemStatus": {"Status": ok(i)}} for i in IDS]}
        raise AssertionError(args)

    def __call__(self, *args, check=True, parse=True):
        self.calls.append([str(a) for a in args])
        if args[:2] == ("ec2", "start-instances"):
            for i in args[3:]:
                assert self.st[i] == "stopped"
                self.st[i], self.age[i] = "pending", 0
            return {}
        if args[:2] == ("s3", "cp"):
            self.uploads.append((json.loads(open(args[2]).read()), args[3]))
            return ""
        raise AssertionError(args)


def _scan(addr):
    return "# %s:22 SSH-2.0\n%s ssh-ed25519 AAAAkey%s\n" % (addr, addr, addr.rsplit(".", 1)[1])


def test_start_starts_waits_and_refreshes_addresses_and_known_hosts(tmp_path):
    p = _env(tmp_path)
    kh = p.parent / "known_hosts"
    kh.write_text("198.51.100.3 ssh-ed25519 AAAAold\n203.0.113.4 ssh-ed25519 AAAAsomeoneelse\n"
                  "192.0.2.9 ssh-ed25519 AAAAother\n")
    aws = FakeEc2()
    r = E.start(p, aws, poll_s=0, keyscan=_scan)
    assert sorted(r["started"]) == IDS and r["already_running"] == []
    starts = [c for c in aws.calls if c[:2] == ["ec2", "start-instances"]]
    assert len(starts) == 1 and sorted(starts[0][3:]) == IDS
    # status checks were read until ok on every instance
    assert any(c[:2] == ["ec2", "describe-instance-status"] for c in aws.calls)
    e = json.loads(p.read_text())
    assert [h["public_ip"] for h in e["ch"]["hosts"] + e["clients"]] == ["203.0.113.%d" % n for n in (1, 2, 3, 4)]
    assert e["ch"]["hosts"][1]["public_dns"] == "new2.example" and "public_dns" not in e["ch"]["hosts"][0]
    assert e["clients"][0]["private_dns"] == "ip-10-0-0-3" and e["started"]
    # the S3 copy of env.json carries the same addresses
    [(up, dst)] = aws.uploads
    assert dst == "s3://bk/runs/s1/env.json" and up["clients"][1]["public_ip"] == "203.0.113.4"
    # stale entries of the old and new addresses are gone, the clients' new keys are recorded, others are kept
    lines = kh.read_text().splitlines()
    assert lines == ["192.0.2.9 ssh-ed25519 AAAAother", "203.0.113.3 ssh-ed25519 AAAAkey3",
                     "203.0.113.4 ssh-ed25519 AAAAkey4"]
    assert r["known_hosts"]["recorded"] == {"203.0.113.3": 1, "203.0.113.4": 1}


def test_start_is_idempotent(tmp_path):
    p = _env(tmp_path)
    aws = FakeEc2()
    E.start(p, aws, poll_s=0, keyscan=_scan)
    first = (p.read_text(), (p.parent / "known_hosts").read_text())
    aws.calls.clear()
    r = E.start(p, aws, poll_s=0, keyscan=_scan)
    assert r["started"] == [] and sorted(r["already_running"]) == IDS
    assert not [c for c in aws.calls if c[:2] == ["ec2", "start-instances"]]
    e0, e1 = json.loads(first[0]), json.loads(p.read_text())
    e0.pop("started"), e1.pop("started")
    assert e0 == e1 and (p.parent / "known_hosts").read_text() == first[1]


def test_start_starts_only_the_stopped_instances(tmp_path):
    p = _env(tmp_path)
    aws = FakeEc2({"i-ch1": "running", "i-ch2": "stopped", "i-cla": "running", "i-clb": "stopped"})
    r = E.start(p, aws, poll_s=0, keyscan=_scan)
    assert sorted(r["started"]) == ["i-ch2", "i-clb"]
    assert [c[3:] for c in aws.calls if c[:2] == ["ec2", "start-instances"]] == [["i-ch2", "i-clb"]]


@pytest.mark.parametrize("kw,aws", [
    ({"state": "torn_down"}, None),
    ({"state": "teardown_incomplete"}, None),
    ({}, {"states": {"i-ch1": "terminated", "i-ch2": "stopped", "i-cla": "stopped", "i-clb": "stopped"}}),
    ({}, {"gone": ["i-clb"]}),
])
def test_start_refuses_a_torn_down_stack(tmp_path, kw, aws):
    p = _env(tmp_path, **kw)
    fake = FakeEc2(**(aws or {}))
    with pytest.raises(SystemExit, match="refusing start"):
        E.start(p, fake, poll_s=0, keyscan=_scan)
    assert not [c for c in fake.calls if c[:2] == ["ec2", "start-instances"]]


def test_start_fails_when_a_client_does_not_answer_on_ssh(tmp_path):
    p = _env(tmp_path)
    with pytest.raises(SystemExit, match="no ssh host key"):
        E.start(p, FakeEc2(), poll_s=0, keyscan=lambda a: "")
    # env.json was written before the known_hosts step: a rerun continues from it
    assert json.loads(p.read_text())["clients"][0]["public_ip"] == "203.0.113.3"


def test_known_hosts_refresh_keeps_hashed_and_comment_lines(tmp_path):
    kh = tmp_path / "known_hosts"
    kh.write_text("# note\n|1|abc= ssh-ed25519 AAAAh\n198.51.100.3,ip-x ssh-ed25519 AAAAold\n")
    E.refresh_known_hosts(kh, ["198.51.100.3", None], ["203.0.113.3"], keyscan=_scan, delay_s=0)
    assert kh.read_text().splitlines() == ["# note", "|1|abc= ssh-ed25519 AAAAh", "203.0.113.3 ssh-ed25519 AAAAkey3"]


def test_obench_env_start_dispatches_to_the_env_module(monkeypatch):
    seen = []
    monkeypatch.setattr(E, "cli", lambda c, argv: seen.append((c, argv)) or 0)
    assert cli.main(["env", "start", "--env", "x.json"]) == 0
    assert cli.main(["start", "--env", "y.json"]) == 0
    assert seen == [("start", ["--env", "x.json"]), ("start", ["--env", "y.json"])]

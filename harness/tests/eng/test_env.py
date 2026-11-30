# SPDX-License-Identifier: Apache-2.0
"""obench env: the deploy plan of a dry run, start of a stopped stack, and the exit codes of verify."""
import argparse
import json

from obench import env as E, env as envmod
from obench.env import Aws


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


EXPIRED = ("An error occurred (ExpiredToken) when calling the DescribeDomain operation: The security token included "
           "in the request is expired")


THROTTLED = "An error occurred (ThrottlingException) when calling the GetRole operation: Rate exceeded"


NOT_FOUND = {
    "describe-domain": "An error occurred (ResourceNotFoundException) when calling the DescribeDomain operation: "
                       "Domain not found: obench-t1",
    "get-role": "An error occurred (NoSuchEntity) when calling the GetRole operation: The role cannot be found.",
    "get-instance-profile": "An error occurred (NoSuchEntity) when calling the GetInstanceProfile operation",
    "get-schedule": "An error occurred (ResourceNotFoundException) when calling the GetSchedule operation",
    "describe-secret": "An error occurred (ResourceNotFoundException) when calling the DescribeSecret operation",
    "describe-security-groups": "An error occurred (InvalidGroup.NotFound) when calling DescribeSecurityGroups",
}


EMPTY = {"describe-instances": '{"Reservations": []}', "describe-volumes": '{"Volumes": []}',
         "describe-security-groups": '{"SecurityGroups": []}', "describe-key-pairs": '{"KeyPairs": []}'}


class FakeAws(Aws):
    """AWS CLI stand-in: `mode` decides every answer ("gone", "expired", "throttled", "flaky" = expired twice)."""

    def __init__(self, mode):
        super().__init__(None, "us-west-2", log=lambda m: None)
        self.mode = mode
        self.unknown_delay_s = 0
        self.n = 0

    def __call__(self, *args, check=True, parse=True):
        """Never the real CLI: a delete in a test must not reach any account (no subprocess at all)."""
        self.calls.append([str(a) for a in args])
        code, out, err = self._raw([str(a) for a in args])
        if code != 0:
            if check:
                from obench.env import AwsError
                raise AwsError(list(args), err)
            return None
        return out

    def _raw(self, args):
        self.n += 1
        op = args[1]
        if self.mode == "expired" or (self.mode == "flaky" and self.n <= 2):
            return 255, "", EXPIRED
        if self.mode == "throttled":
            return 254, "", THROTTLED
        if "--filters" in args and op in EMPTY:
            return 0, EMPTY[op], ""
        return 254, "", NOT_FOUND.get(op, "An error occurred (ResourceNotFoundException)")


def env():
    return {"run_id": "t1", "os": {"domain": "obench-t1"},
            "resources": {"roles": ["obench-t1-host"], "instance_profiles": ["obench-t1-host"],
                          "schedules": ["obench-t1-stop-hosts"], "secret_arn": "arn:aws:secretsmanager:x:1:secret:s"}}


def test_cli_verify_rc(monkeypatch, tmp_path, capsys):
    import json
    p = tmp_path / "env.json"
    p.write_text(json.dumps(env()))
    for mode, rc in (("gone", 0), ("expired", 4)):
        monkeypatch.setattr(envmod, "Aws", lambda profile, region, dry_run=False, mode=mode: FakeAws(mode))
        assert envmod.main(["verify", "--env", str(p)]) == rc

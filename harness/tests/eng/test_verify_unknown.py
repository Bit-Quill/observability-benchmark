# SPDX-License-Identifier: Apache-2.0
"""A resource counts as gone only on a not-found answer: expired credentials, throttling or network errors leave
its existence unknown (verify_empty, the secret wait, experiment cleanup)."""
import pytest

from obench import env as envmod
from obench.env import Aws, AwsUnknown, verify_empty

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


def test_not_found_is_gone():
    v = verify_empty(env(), FakeAws("gone"))
    assert v["empty"] is True and v["unverified"] == []


@pytest.mark.parametrize("mode", ["expired", "throttled"])
def test_expired_or_throttled_is_never_gone(mode):
    a = FakeAws(mode)
    v = verify_empty(env(), a)
    assert v["empty"] is False
    checks = {u["check"] for u in v["unverified"]}
    assert {"domain", "instances", "volumes", "security_groups", "key_pairs", "roles", "instance_profiles",
            "schedules", "secret"} <= checks
    assert v["domain"] is True and v["instances"] == -1
    assert a.n >= 9 * a.unknown_tries          # every check was retried before giving up


def test_transient_expiry_retries_then_verifies():
    a = FakeAws("flaky")
    assert a.exists("opensearch", "describe-domain", "--domain-name", "obench-t1") is None
    assert a.n == 3


def test_exists_raises_and_secret_wait_raises():
    a = FakeAws("expired")
    with pytest.raises(AwsUnknown):
        a.exists("iam", "get-role", "--role-name", "x")
    with pytest.raises(AwsUnknown):
        envmod._secret_live(FakeAws("expired"), "arn:x", wait_s=0)
    assert envmod._secret_live(FakeAws("gone"), "arn:x", wait_s=0) is False


def test_cli_verify_rc(monkeypatch, tmp_path, capsys):
    import json
    p = tmp_path / "env.json"
    p.write_text(json.dumps(env()))
    for mode, rc in (("gone", 0), ("expired", 4)):
        monkeypatch.setattr(envmod, "Aws", lambda profile, region, dry_run=False, mode=mode: FakeAws(mode))
        assert envmod.main(["verify", "--env", str(p)]) == rc


def test_experiment_cleanup_unknown_is_not_empty(monkeypatch, tmp_path):
    import json
    from obench.experiments import infra
    e = env()
    e["region"] = "us-west-2"
    e["resources"]["exp"] = {"roles": ["obench-t1-snap"], "host_policies": [["obench-t1-host", "obench-t1-exp"]],
                             "domains": []}
    p = tmp_path / "env.json"
    p.write_text(json.dumps(e))
    monkeypatch.setattr(infra, "Aws", lambda profile, region: FakeAws("expired"))
    out = infra.cleanup(str(p), None)
    assert out["empty"] is False and out["unverified"]
    monkeypatch.setattr(infra, "Aws", lambda profile, region: FakeAws("gone"))
    out = infra.cleanup(str(p), None)
    assert out["empty"] is True

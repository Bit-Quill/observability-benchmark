# SPDX-License-Identifier: Apache-2.0
"""The controller and campaign role policy (obench.campaign.provision.scoped_policy): what the engine and the
publisher do stays allowed, and the deny statements keep a controller off its own and the other operator roles, off
a Mission Control bucket's `app/`, `admin/` and `commands/`, off the dashboards' CSRF keys and from opening a bucket.
Evaluated with IAM's rules for these statements: an explicit deny wins, `*` and `?` match any characters, actions
ignore case."""
import fnmatch
import json

import pytest

from obench.campaign import provision

ACCT = "111122223333"
HUB = "obench-mc-hub-%s" % ACCT


def _match(pats, value, case=True):
    pats = [pats] if isinstance(pats, str) else pats
    return any(fnmatch.fnmatchcase(value.lower() if not case else value, p.lower() if not case else p)
               for p in pats)


def _applies(st, action, resource):
    act = _match(st["Action"], action, case=False) if "Action" in st else not _match(st["NotAction"], action, False)
    return act and _match(st["Resource"], resource)


def allowed(pol, action, resource) -> bool:
    st = pol["Statement"]
    if any(s["Effect"] == "Deny" and _applies(s, action, resource) for s in st):
        return False
    return any(s["Effect"] == "Allow" and _applies(s, action, resource) for s in st)


@pytest.fixture(scope="module")
def pol():
    return provision.scoped_policy(ACCT, "us-west-2", ["arn:aws:iam::444455556666:role/obench-d1-xacct"])


def role(name):
    return "arn:aws:iam::%s:role/%s" % (ACCT, name)


def secret(name):
    return "arn:aws:secretsmanager:us-west-2:%s:secret:%s-AbC123" % (ACCT, name)


@pytest.mark.parametrize("action", ["iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:UpdateAssumeRolePolicy",
                                    "iam:DeleteRolePolicy", "iam:PutRolePermissionsBoundary", "iam:PassRole",
                                    "iam:CreateRole", "iam:DeleteRole", "iam:TagRole"])
@pytest.mark.parametrize("name", ["obench-d1-ctl", "obench-d0-ctl", "obench-d1-xacct", "obench-mc-hub-auth",
                                  "obench-mc-hub-cmd", "obench-mc-hub-web", "obench-mc-hub-index", "obench-mc-d1-auth"])
def test_no_controller_can_change_a_controller_campaign_or_mission_control_role(pol, action, name):
    """Its own role (obench-<cid>-ctl) included: the allow on obench-* roles would let it rewrite its own policy."""
    assert not allowed(pol, action, role(name))


@pytest.mark.parametrize("name", ["obench-d1t0-host", "obench-d1t0-sched", "obench-d1t0-snap", "obench-mct0-host"])
@pytest.mark.parametrize("action", ["iam:CreateRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:DeleteRole",
                                    "iam:TagRole", "iam:PassRole", "iam:GetRole"])
def test_the_engine_still_manages_its_run_roles(pol, action, name):
    """obench.env (host and scheduler roles) and obench.experiments.infra (snapshot role) create, tag, pass and
    delete these."""
    assert allowed(pol, action, role(name))


def test_mission_control_buckets_take_controller_writes_only_under_data(pol):
    for b in (HUB, "obench-mc-d1-%s" % ACCT):
        obj = "arn:aws:s3:::%s/" % b
        for k in ("data/d1-smoke-v1/campaign.json", "data/index/d1.json", "data/d1-smoke-v1/reports/run-1/r.html"):
            assert allowed(pol, "s3:PutObject", obj + k) and allowed(pol, "s3:DeleteObject", obj + k), k
        assert allowed(pol, "s3:GetObject", obj + "data/index/d0.json")      # other index files: key collisions
        for k in ("app/index.html", "admin/allowlist.txt", "admin/allowlist.lock", "commands/d0-smoke-v1/c.json"):
            for a in ("s3:PutObject", "s3:DeleteObject", "s3:PutObjectAcl"):
                assert not allowed(pol, a, obj + k), (a, k)
        assert allowed(pol, "s3:GetObject", obj + "commands/d1-smoke-v1/c.json")   # the engine reads its commands
        assert allowed(pol, "s3:ListBucket", "arn:aws:s3:::" + b)


def test_the_data_bucket_is_unchanged_and_no_bucket_can_be_opened(pol):
    data = "arn:aws:s3:::obench-data-d1-%s" % ACCT
    for a in ("s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:ListBucketVersions"):
        assert allowed(pol, a, data + "/runs/d1t0/x") or allowed(pol, a, data), a
    for b in (data, "arn:aws:s3:::" + HUB):
        for a in ("s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:PutBucketAcl", "s3:PutBucketPublicAccessBlock",
                  "s3:DeleteBucket", "s3:PutBucketOwnershipControls"):
            assert not allowed(pol, a, b), (a, b)


def test_dashboard_secrets_are_read_only_and_csrf_keys_are_out_of_reach(pol):
    for sid in ("obench-mc-hub-basic", "obench-mc-d1-basic"):
        assert allowed(pol, "secretsmanager:GetSecretValue", secret(sid))        # obench.mc.truthcheck
        for a in ("secretsmanager:PutSecretValue", "secretsmanager:DeleteSecret", "secretsmanager:PutResourcePolicy",
                  "secretsmanager:UpdateSecret"):
            assert not allowed(pol, a, secret(sid)), (a, sid)
    for sid in ("obench-mc-hub-csrf", "obench-mc-d1-csrf"):
        assert not allowed(pol, "secretsmanager:GetSecretValue", secret(sid))
    for a in ("secretsmanager:CreateSecret", "secretsmanager:GetSecretValue", "secretsmanager:TagResource",
              "secretsmanager:DeleteSecret", "secretsmanager:DescribeSecret"):
        assert allowed(pol, a, secret("obench-d1t0-ch")), a                      # obench.env, obench.backends


def test_the_deny_statements_apply_in_every_account_and_the_policy_fits_iam(pol):
    other = provision.scoped_policy("444455556666", "us-west-2", [])
    assert not allowed(other, "iam:PutRolePolicy", "arn:aws:iam::444455556666:role/obench-d1-xacct")
    assert {s["Sid"] for s in pol["Statement"] if s["Effect"] == "Deny"} == {
        "DenyOperatorRoles", "DenyMcBucketsButData", "DenyBucketControls", "DenyMcPasswordButRead", "DenyMcCsrfKeys"}
    # an inline role policy may hold at most 10,240 characters, whitespace not counted
    assert len(json.dumps(pol, separators=(",", ":"))) < 10240

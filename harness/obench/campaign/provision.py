# SPDX-License-Identifier: Apache-2.0
"""Campaign controller host and cross-account role (run once by the operator, from a workstation with admin
credentials for each account).

    python -m obench.campaign.provision up   --bindings B.yaml [--home-profile P] [--other-profile KEY=P ...]
    python -m obench.campaign.provision down --bindings B.yaml [--home-profile P] [--other-profile KEY=P ...]

`up` creates, in the home account: the controller role + instance profile (EC2, OpenSearch, IAM limited to
`obench-*` roles and profiles, S3 on `obench-*` buckets, Scheduler, Secrets Manager, CloudWatch, Service Quotas,
and sts:AssumeRole on the other accounts' campaign roles only; denied any change to the controller, campaign and
Mission Control roles, writes to a Mission Control bucket's `app/`, `admin/` and `commands/`, bucket policy, ACL and
public access changes, and any use of the dashboard secrets but reading the password), a security group with SSH
from the operator source ranges only, a key pair and one small Graviton instance with the bindings' Elastic IP. In
every other account: a role that trusts only the controller role, with the same scoped permissions there.
Everything is tagged `Project=obench` with a TTL. `down` removes all of it (the Elastic IP is left to whoever
allocated it).
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import boto3
import yaml

CTL = "obench-%s-ctl"
XACCT = "obench-%s-xacct"


# Roles only the operator's credentials write: every deployment's controller and campaign role and the Mission Control
# stacks' Lambda roles. Engine roles (obench-<run>-host, -sched, -snap) match none of these patterns.
OPERATOR_ROLES = ("role/obench-*-ctl", "role/obench-*-xacct", "role/obench-mc-*-auth", "role/obench-mc-*-web",
                  "role/obench-mc-*-index", "role/obench-mc-*-cmd")
ROLE_WRITES = ["iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole", "iam:TagRole", "iam:UntagRole",
               "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
               "iam:UpdateAssumeRolePolicy", "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
               "iam:PassRole"]
# Mission Control bucket prefixes (obench-mc-<id>-<account>, the hub's included) the controller never writes: its
# publisher writes only data/; the commands Lambda writes commands/, which the engine only lists and reads.
MC_OPERATOR_PREFIXES = ("app/*", "admin/*", "commands/*")
MC_OBJECT_WRITES = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectAcl",
                    "s3:PutObjectVersionAcl", "s3:PutObjectTagging", "s3:RestoreObject"]
BUCKET_CONTROLS = ["s3:CreateBucket", "s3:DeleteBucket", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy",
                   "s3:PutBucketAcl", "s3:PutBucketPublicAccessBlock", "s3:PutBucketOwnershipControls",
                   "s3:PutBucketCORS", "s3:PutBucketWebsite", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration",
                   "s3:PutEncryptionConfiguration", "s3:PutBucketNotification", "s3:PutReplicationConfiguration"]


def operator_only(account: str) -> list:
    """Deny statements of the controller and campaign roles, which keep the dashboards behind the gate (D-65, D-109).
    Without them the allows on `obench-*` let a controller rewrite its own role's policy, read the CSRF keys, replace
    a dashboard's app or the hub's allowlist, queue commands for another deployment's engine or open a bucket. They do
    not stop it from creating a new `obench-*` role with any policy and passing it to an instance."""
    return [
        {"Sid": "DenyOperatorRoles", "Effect": "Deny", "Action": ROLE_WRITES,
         "Resource": [f"arn:aws:iam::{account}:{r}" for r in OPERATOR_ROLES]},
        {"Sid": "DenyMcBucketsButData", "Effect": "Deny", "Action": MC_OBJECT_WRITES,
         "Resource": [f"arn:aws:s3:::obench-mc-*-{account}/{p}" for p in MC_OPERATOR_PREFIXES]},
        {"Sid": "DenyBucketControls", "Effect": "Deny", "Action": BUCKET_CONTROLS, "Resource": "arn:aws:s3:::obench-*"},
        # the truth check (obench.mc.truthcheck) reads the password
        {"Sid": "DenyMcPasswordButRead", "Effect": "Deny",
         "NotAction": ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
         "Resource": f"arn:aws:secretsmanager:*:{account}:secret:obench-mc-*-basic-*"},
        {"Sid": "DenyMcCsrfKeys", "Effect": "Deny", "Action": "secretsmanager:*",
         "Resource": f"arn:aws:secretsmanager:*:{account}:secret:obench-mc-*-csrf-*"},
    ]


def scoped_policy(account: str, region: str, assume: list, hub_region: str | None = None) -> dict:
    """`hub_region` (D-171): the region of the account's Mission Control hub when it is not `region`; the hub's
    truth check on this controller then reads the hub's password there (read only, the operator-only denies below
    still hold). None or the same region: the policy is unchanged."""
    st = [
        {"Effect": "Allow", "Action": ["ec2:*"], "Resource": "*",
         "Condition": {"StringEquals": {"aws:RequestedRegion": region}}},
        {"Effect": "Allow", "Action": ["es:*"], "Resource": [f"arn:aws:es:{region}:{account}:domain/obench-*"]},
        {"Effect": "Allow", "Action": ["es:ListDomainNames", "es:ListVersions", "es:ListInstanceTypeDetails",
                                       "es:DescribeDomains", "es:GetCompatibleVersions"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:TagRole",
                                       "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:GetRolePolicy",
                                       "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:PassRole",
                                       "iam:UpdateAssumeRolePolicy", "iam:ListInstanceProfilesForRole"],
         "Resource": f"arn:aws:iam::{account}:role/obench-*"},
        {"Effect": "Allow", "Action": ["iam:CreateInstanceProfile", "iam:DeleteInstanceProfile",
                                       "iam:GetInstanceProfile", "iam:AddRoleToInstanceProfile",
                                       "iam:RemoveRoleFromInstanceProfile", "iam:TagInstanceProfile"],
         "Resource": f"arn:aws:iam::{account}:instance-profile/obench-*"},
        {"Effect": "Allow", "Action": ["iam:CreateServiceLinkedRole"], "Resource": "*",
         "Condition": {"StringEquals": {"iam:AWSServiceName": "opensearchservice.amazonaws.com"}}},
        {"Effect": "Allow", "Action": ["s3:*"], "Resource": ["arn:aws:s3:::obench-*", "arn:aws:s3:::obench-*/*"]},
        {"Effect": "Allow", "Action": ["scheduler:*"],
         "Resource": f"arn:aws:scheduler:{region}:{account}:schedule/default/obench-*"},
        {"Effect": "Allow", "Action": ["secretsmanager:*"],
         "Resource": f"arn:aws:secretsmanager:{region}:{account}:secret:obench-*"},
        {"Effect": "Allow", "Action": ["secretsmanager:GetRandomPassword", "cloudwatch:GetMetricData",
                                       "cloudwatch:ListMetrics", "servicequotas:GetServiceQuota",
                                       "servicequotas:ListServiceQuotas",
                                       "servicequotas:ListRequestedServiceQuotaChangeHistory",
                                       "pricing:GetProducts", "sts:GetCallerIdentity"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["ssm:GetParameter", "ssm:GetParameters"],
         "Resource": f"arn:aws:ssm:{region}::parameter/aws/service/*"},
    ]
    if assume:
        st.append({"Effect": "Allow", "Action": ["sts:AssumeRole"], "Resource": assume})
    if hub_region and hub_region != region:
        st.append({"Effect": "Allow", "Action": ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
                   "Resource": f"arn:aws:secretsmanager:{hub_region}:{account}:secret:obench-mc-hub-basic-*"})
    return {"Version": "2012-10-17", "Statement": st + operator_only(account)}


def tags(b, name):
    return [{"Key": "Project", "Value": "obench"}, {"Key": "Owner", "Value": b.get("owner", "obench")},
            {"Key": "Run", "Value": b["campaign_id"] + "ctl"}, {"Key": "TTL", "Value": b["controller"]["ttl"]},
            {"Key": "Name", "Value": name}]


def up(b, home_profile, other_profiles):
    region = b.get("region", "us-west-2")
    cid = b["campaign_id"]
    home_key = b["controller"]["account"]
    home = b["accounts"][home_key]
    hs = boto3.Session(profile_name=home_profile, region_name=region)
    iam = hs.client("iam")
    ctl_name = CTL % cid
    ctl_arn = f"arn:aws:iam::{home['account_id']}:role/{ctl_name}"
    others = {k: a for k, a in b["accounts"].items() if k != home_key}
    assume = [f"arn:aws:iam::{a['account_id']}:role/{XACCT % cid}" for a in others.values()]
    out = {}
    try:
        iam.create_role(RoleName=ctl_name, Tags=tags(b, ctl_name), AssumeRolePolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                                                    "Action": "sts:AssumeRole"}]}))
    except iam.exceptions.EntityAlreadyExistsException:
        pass
    iam.put_role_policy(RoleName=ctl_name, PolicyName=ctl_name,
                        PolicyDocument=json.dumps(scoped_policy(home["account_id"], region, assume,
                                                                b.get("mc_hub_region"))))
    try:
        iam.create_instance_profile(InstanceProfileName=ctl_name, Tags=tags(b, ctl_name))
        iam.add_role_to_instance_profile(InstanceProfileName=ctl_name, RoleName=ctl_name)
    except iam.exceptions.EntityAlreadyExistsException:
        pass
    out["controller_role"] = ctl_arn
    time.sleep(10)
    for k in others:
        out["xacct_" + k] = up_other(b, home_profile, k, other_profiles[k])
    return _up_controller(b, hs, home, ctl_name, out)


def refresh_controller_policy(b, home_profile) -> None:
    """The controller role's policy again, with sts:AssumeRole on the campaign role of every account in the bindings
    (used after an account is added)."""
    region = b.get("region", "us-west-2")
    cid = b["campaign_id"]
    home = b["accounts"][b["controller"]["account"]]
    assume = [f"arn:aws:iam::{a['account_id']}:role/{XACCT % cid}" for k, a in b["accounts"].items()
              if k != b["controller"]["account"]]
    boto3.Session(profile_name=home_profile, region_name=region).client("iam").put_role_policy(
        RoleName=CTL % cid, PolicyName=CTL % cid,
        PolicyDocument=json.dumps(scoped_policy(home["account_id"], region, assume, b.get("mc_hub_region"))))


def up_other(b, home_profile, k, other_profile) -> str:
    """In account `k`: a role that trusts only the controller role, with the scoped policy, and the controller's
    access to that account's data bucket. Returns the role ARN."""
    region = b.get("region", "us-west-2")
    cid = b["campaign_id"]
    home = b["accounts"][b["controller"]["account"]]
    a = b["accounts"][k]
    ctl_arn = f"arn:aws:iam::{home['account_id']}:role/{CTL % cid}"
    if True:
        os_ = boto3.Session(profile_name=other_profile, region_name=region)
        oiam = os_.client("iam")
        xn = XACCT % cid
        trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": ctl_arn},
                                                          "Action": "sts:AssumeRole"}]}
        for i in range(6):
            try:
                try:
                    oiam.create_role(RoleName=xn, AssumeRolePolicyDocument=json.dumps(trust), Tags=tags(b, xn),
                                     MaxSessionDuration=43200)
                except oiam.exceptions.EntityAlreadyExistsException:
                    oiam.update_assume_role_policy(RoleName=xn, PolicyDocument=json.dumps(trust))
                break
            except oiam.exceptions.MalformedPolicyDocumentException:
                time.sleep(10)        # the new controller role is not visible to the other account yet
        oiam.put_role_policy(RoleName=xn, PolicyName=xn,
                             PolicyDocument=json.dumps(scoped_policy(a["account_id"], region, [])))
        # the controller copies datasets into this account's data bucket and mirrors its archive back
        s3 = os_.client("s3")
        bk = a["data_bucket"]
        pol = {"Version": "2012-10-17", "Statement": [
            {"Sid": "CampaignController", "Effect": "Allow", "Principal": {"AWS": ctl_arn},
             "Action": ["s3:ListBucket", "s3:GetObject", "s3:PutObject", "s3:GetObjectAttributes"],
             "Resource": [f"arn:aws:s3:::{bk}", f"arn:aws:s3:::{bk}/*"]}]}
        s3.put_bucket_policy(Bucket=bk, Policy=json.dumps(pol))
    return f"arn:aws:iam::{a['account_id']}:role/{xn}"


def _up_controller(b, hs, home, ctl_name, out):
    ec2 = hs.client("ec2")
    c = b["controller"]
    vpc = ec2.describe_subnets(SubnetIds=[home["subnet"]])["Subnets"][0]["VpcId"]
    sgn = ctl_name
    sgs = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [sgn]}])["SecurityGroups"]
    if sgs:
        sg = sgs[0]["GroupId"]
        # reconcile: the operator ranges of this run are allowed (a rerun with another --ssh-cidr adds it)
        have = {r["CidrIp"] for p in sgs[0].get("IpPermissions", []) if p.get("FromPort") == 22
                for r in p.get("IpRanges", [])}
        miss = [x for x in c["ssh_from"] if x not in have]
        if miss:
            ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=[{
                "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": x} for x in miss]}])
    else:
        sg = ec2.create_security_group(GroupName=sgn, Description="campaign controller: SSH from operator ranges",
                                       VpcId=vpc, TagSpecifications=[{"ResourceType": "security-group",
                                                                      "Tags": tags(b, sgn)}])["GroupId"]
        ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": x} for x in c["ssh_from"]]}])
    out["sg"] = sg
    kp = Path(b["key_dir_local"]) / (ctl_name + ".pem")
    try:
        have = bool(ec2.describe_key_pairs(KeyNames=[ctl_name])["KeyPairs"])
    except ec2.exceptions.ClientError as e:
        if "InvalidKeyPair.NotFound" not in str(e):
            raise
        have = False
    if not kp.exists() or not have:          # a key file left from an earlier environment of the same name
        if have:
            ec2.delete_key_pair(KeyName=ctl_name)
        k = ec2.create_key_pair(KeyName=ctl_name, KeyType="ed25519",
                                TagSpecifications=[{"ResourceType": "key-pair", "Tags": tags(b, ctl_name)}])
        kp.parent.mkdir(parents=True, exist_ok=True)
        kp.write_text(k["KeyMaterial"])
        kp.chmod(0o600)
    ami = hs.client("ssm").get_parameter(
        Name="/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id")["Parameter"]["Value"]
    ex = ec2.describe_instances(Filters=[{"Name": "tag:Name", "Values": [ctl_name]},
                                         {"Name": "instance-state-name", "Values": ["pending", "running", "stopped"]}])
    ids = [i["InstanceId"] for r in ex["Reservations"] for i in r["Instances"]]
    if not ids:
        for i in range(10):
            try:
                r = ec2.run_instances(
                    ImageId=ami, InstanceType=c["instance_type"], MinCount=1, MaxCount=1, KeyName=ctl_name,
                    SubnetId=home["subnet"], SecurityGroupIds=[sg], IamInstanceProfile={"Name": ctl_name},
                    MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled",
                                     "HttpPutResponseHopLimit": 1},
                    BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": c.get("root_gb", 60),
                                                                            "VolumeType": "gp3", "Encrypted": True,
                                                                            "DeleteOnTermination": True}}],
                    TagSpecifications=[{"ResourceType": t, "Tags": tags(b, ctl_name)} for t in ("instance", "volume")])
                ids = [r["Instances"][0]["InstanceId"]]
                break
            except Exception as e:  # noqa: BLE001  instance profile propagation
                if "Invalid IAM Instance Profile" not in str(e) or i == 9:
                    raise
                time.sleep(10)
    ec2.get_waiter("instance_running").wait(InstanceIds=ids)
    ec2.associate_address(AllocationId=c["eip_allocation"], InstanceId=ids[0], AllowReassociation=True)
    out["instance"] = ids[0]
    out["public_ip"] = c["eip"]
    out["key"] = str(kp)
    return out


def down(b, home_profile, other_profiles) -> dict:
    """Remove the controller instance, its security group, key pair, role and instance profile, and the
    cross-account roles. Idempotent. The Elastic IP is left to whoever allocated it."""
    region = b.get("region", "us-west-2")
    cid = b["campaign_id"]
    ctl_name = CTL % cid
    hs = boto3.Session(profile_name=home_profile, region_name=region)
    ec2, iam = hs.client("ec2"), hs.client("iam")
    out = {}
    ex = ec2.describe_instances(Filters=[{"Name": "tag:Name", "Values": [ctl_name]},
                                         {"Name": "instance-state-name",
                                          "Values": ["pending", "running", "stopping", "stopped"]}])
    ids = [i["InstanceId"] for r in ex["Reservations"] for i in r["Instances"]]
    if ids:
        ec2.terminate_instances(InstanceIds=ids)
        ec2.get_waiter("instance_terminated").wait(InstanceIds=ids)
    out["instances_terminated"] = ids
    for sg in ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [ctl_name]}])["SecurityGroups"]:
        for i in range(30):
            try:
                ec2.delete_security_group(GroupId=sg["GroupId"])
                break
            except ec2.exceptions.ClientError as e:
                if "DependencyViolation" not in str(e) or i == 29:
                    raise
                time.sleep(10)
        out["sg_deleted"] = sg["GroupId"]
    ec2.delete_key_pair(KeyName=ctl_name)

    def drop_role(cl, name):
        try:
            for ip in cl.list_instance_profiles_for_role(RoleName=name)["InstanceProfiles"]:
                cl.remove_role_from_instance_profile(InstanceProfileName=ip["InstanceProfileName"], RoleName=name)
            for pn in cl.list_role_policies(RoleName=name)["PolicyNames"]:
                cl.delete_role_policy(RoleName=name, PolicyName=pn)
            cl.delete_role(RoleName=name)
            return True
        except cl.exceptions.NoSuchEntityException:
            return False
    out["role_deleted"] = drop_role(iam, ctl_name)
    try:
        iam.delete_instance_profile(InstanceProfileName=ctl_name)
        out["profile_deleted"] = True
    except iam.exceptions.NoSuchEntityException:
        out["profile_deleted"] = False
    home_key = b["controller"]["account"]
    for k in b["accounts"]:
        if k != home_key:
            oiam = boto3.Session(profile_name=other_profiles[k], region_name=region).client("iam")
            out["xacct_deleted_" + k] = drop_role(oiam, XACCT % cid)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-campaign-provision")
    ap.add_argument("cmd", choices=("up", "down"))
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--home-profile")
    ap.add_argument("--other-profile", action="append", default=[], help="ACCOUNT_KEY=PROFILE")
    a = ap.parse_args(argv)
    b = yaml.safe_load(open(a.bindings))
    others = dict(x.split("=", 1) for x in a.other_profile)
    fn = up if a.cmd == "up" else down
    print(json.dumps(fn(b, a.home_profile, others), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

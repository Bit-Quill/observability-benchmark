# SPDX-License-Identifier: Apache-2.0
"""Temporary data builder host for regenerating the datasets (tools/regen/regen.sh, D-72).

    python tools/regen/builder.py up   --name NAME --subnet SUBNET --type r8g.48xlarge --ttl ISO --state DIR \
                                        --bucket DATA_BUCKET [--bucket PILOT_BUCKET] [--ssh-from CIDR] [--profile P]
    python tools/regen/builder.py down --state DIR [--profile P]
    python tools/regen/builder.py ip   --state DIR [--public]

Runs where the campaign controller runs (its instance role), or anywhere with `--profile` (a named AWS profile, as
the deploy/*.sh scripts take) and `--ssh-from` (your public address /32: off EC2 there is no instance metadata to read
a private address from). Creates, all named `obench-<NAME>-*` and tagged
Project=obench, Run=NAME, TTL: a key pair (private key written to DIR, mode 0600), a security group that allows SSH
only from `--ssh-from` (default: this host's private address /32, from the instance metadata), a role and instance profile that may read and
write only the named buckets, and one Ubuntu 24.04 arm64 instance with a gp3 root volume. `down` deletes all of it and
fails unless every resource is verified gone.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request

import boto3

AMI_PARAM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"


def _imds(path: str) -> str:
    tok = urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/api/token", method="PUT",
                                                        headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"}),
                                 timeout=5).read().decode()
    return urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/latest/meta-data/" + path,
                                                         headers={"X-aws-ec2-metadata-token": tok}),
                                  timeout=5).read().decode()


def ssh_source(a) -> str:
    """The CIDR the builder's security group admits SSH from: --ssh-from, else this EC2 host's private address."""
    if a.ssh_from:
        return a.ssh_from
    try:
        return _imds("local-ipv4") + "/32"
    except OSError as e:
        raise SystemExit("--ssh-from not given, and this host's private address cannot be read from the EC2 instance "
                         "metadata service (%s): off EC2, pass --ssh-from <your public address>/32" % e)


def _session(a):
    return boto3.Session(profile_name=getattr(a, "profile", None) or None, region_name=a.region)


def _tags(name, ttl):
    return [{"Key": "Project", "Value": "obench"}, {"Key": "Run", "Value": name}, {"Key": "TTL", "Value": ttl},
            {"Key": "Name", "Value": "obench-%s-builder" % name}]


def up(a):
    os.makedirs(a.state, exist_ok=True)
    sp = os.path.join(a.state, "builder.json")
    st = json.load(open(sp)) if os.path.exists(sp) else {"name": a.name}
    region = a.region
    sess = _session(a)
    ec2, iam, ssm = (sess.client(x, region_name=region) for x in ("ec2", "iam", "ssm"))
    base = "obench-%s" % a.name
    tags = _tags(a.name, a.ttl)
    sub = ec2.describe_subnets(SubnetIds=[a.subnet])["Subnets"][0]
    if "key" not in st:
        k = ec2.create_key_pair(KeyName=base, KeyType="ed25519",
                                TagSpecifications=[{"ResourceType": "key-pair", "Tags": tags}])
        kp = os.path.join(a.state, base + ".pem")
        fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, k["KeyMaterial"].encode())
        os.close(fd)
        st["key"] = {"name": base, "file": kp}
        json.dump(st, open(sp, "w"), indent=1)
    if "sg" not in st:
        src = ssh_source(a)
        g = ec2.create_security_group(GroupName=base + "-sg", Description="obench data builder: SSH from the "
                                      "controller only", VpcId=sub["VpcId"],
                                      TagSpecifications=[{"ResourceType": "security-group", "Tags": tags}])
        # --ssh-from may list several /32s (comma-separated): an operator network whose egress rotates over a few
        # addresses reaches the builder from any of them
        ec2.authorize_security_group_ingress(GroupId=g["GroupId"], IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": c.strip()} for c in src.split(",") if c.strip()]}])
        st["sg"] = {"id": g["GroupId"], "ssh_from": src}
        json.dump(st, open(sp, "w"), indent=1)
    if "role" not in st:
        role = base + "-host"
        iam.create_role(RoleName=role, Tags=[{"Key": t["Key"], "Value": t["Value"]} for t in tags],
                        AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{
                            "Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                            "Action": "sts:AssumeRole"}]}))
        res = []
        for b in a.bucket:
            res += ["arn:aws:s3:::%s" % b, "arn:aws:s3:::%s/*" % b]
        iam.put_role_policy(RoleName=role, PolicyName=role, PolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": [
                "s3:ListBucket", "s3:GetObject", "s3:PutObject", "s3:GetObjectAttributes"], "Resource": res}]}))
        iam.create_instance_profile(InstanceProfileName=role)
        iam.add_role_to_instance_profile(InstanceProfileName=role, RoleName=role)
        st["role"] = role
        json.dump(st, open(sp, "w"), indent=1)
        time.sleep(15)                    # instance profile propagation
    if "instance" not in st:
        ami = ssm.get_parameter(Name=AMI_PARAM)["Parameter"]["Value"]
        for attempt in range(18):           # up to 3 minutes: a new profile can take that long to reach EC2
            try:
                r = ec2.run_instances(
                    ImageId=ami, InstanceType=a.type, MinCount=1, MaxCount=1, KeyName=st["key"]["name"],
                    SubnetId=a.subnet, SecurityGroupIds=[st["sg"]["id"]],
                    IamInstanceProfile={"Name": st["role"]}, MetadataOptions={"HttpTokens": "required"},
                    BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {
                        "VolumeSize": a.root_gb, "VolumeType": "gp3", "Iops": 6000, "Throughput": 1000,
                        "DeleteOnTermination": True, "Encrypted": True}}],
                    TagSpecifications=[{"ResourceType": "instance", "Tags": tags},
                                       {"ResourceType": "volume", "Tags": tags}])
                break
            except ec2.exceptions.ClientError as e:
                # EC2 words a not-yet-propagated profile either way
                if ("Invalid IamInstanceProfile" in str(e) or "Invalid IAM Instance Profile" in str(e)) \
                        and attempt < 17:
                    time.sleep(10)
                    continue
                raise
        st["instance"] = r["Instances"][0]["InstanceId"]
        json.dump(st, open(sp, "w"), indent=1)
    ec2.get_waiter("instance_running").wait(InstanceIds=[st["instance"]])
    i = ec2.describe_instances(InstanceIds=[st["instance"]])["Reservations"][0]["Instances"][0]
    st["private_ip"] = i["PrivateIpAddress"]
    st["public_ip"] = i.get("PublicIpAddress")          # the address to use off EC2 (--ssh-from)
    st["type"] = i["InstanceType"]
    json.dump(st, open(sp, "w"), indent=1)
    print(json.dumps(st))


def down(a):
    sp = os.path.join(a.state, "builder.json")
    if not os.path.exists(sp):                # nothing was created, or an earlier down removed it all
        print(json.dumps({"down": None, "left": []}))
        return
    st = json.load(open(sp))
    region = a.region
    sess = _session(a)
    ec2, iam = sess.client("ec2", region_name=region), sess.client("iam", region_name=region)
    if st.get("instance"):
        ec2.terminate_instances(InstanceIds=[st["instance"]])
        ec2.get_waiter("instance_terminated").wait(InstanceIds=[st["instance"]])
    if st.get("sg"):
        for _ in range(12):
            try:
                ec2.delete_security_group(GroupId=st["sg"]["id"])
                break
            except ec2.exceptions.ClientError as e:
                if "InvalidGroup.NotFound" in str(e):
                    break
                time.sleep(10)
    if st.get("role"):
        r = st["role"]
        for f, kw in ((iam.remove_role_from_instance_profile, {"InstanceProfileName": r, "RoleName": r}),
                      (iam.delete_instance_profile, {"InstanceProfileName": r}),
                      (iam.delete_role_policy, {"RoleName": r, "PolicyName": r}),
                      (iam.delete_role, {"RoleName": r})):
            try:
                f(**kw)
            except iam.exceptions.NoSuchEntityException:
                pass
    if st.get("key"):
        ec2.delete_key_pair(KeyName=st["key"]["name"])
    left = []
    if st.get("instance"):
        s = ec2.describe_instances(InstanceIds=[st["instance"]])["Reservations"][0]["Instances"][0]["State"]["Name"]
        if s != "terminated":
            left.append("instance %s" % s)
    if st.get("sg"):
        try:
            ec2.describe_security_groups(GroupIds=[st["sg"]["id"]])
            left.append("security group")
        except ec2.exceptions.ClientError as e:
            if "InvalidGroup.NotFound" not in str(e):
                raise
    if st.get("role"):
        try:
            iam.get_role(RoleName=st["role"])
            left.append("role")
        except iam.exceptions.NoSuchEntityException:
            pass
    if st.get("key"):
        if ec2.describe_key_pairs(Filters=[{"Name": "key-name", "Values": [st["key"]["name"]]}])["KeyPairs"]:
            left.append("key pair")
    print(json.dumps({"down": st.get("name"), "left": left}))
    if left:
        raise SystemExit(4)
    # every resource is gone: a later up must create new ones, not reuse these ids
    if st.get("key", {}).get("file") and os.path.exists(st["key"]["file"]):
        os.remove(st["key"]["file"])
    os.remove(sp)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="builder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("up")
    u.add_argument("--name", required=True)
    u.add_argument("--subnet", required=True)
    u.add_argument("--type", default="r8g.48xlarge")
    u.add_argument("--root-gb", type=int, default=800)
    u.add_argument("--ttl", required=True)
    u.add_argument("--state", required=True)
    u.add_argument("--bucket", action="append", required=True)
    u.add_argument("--ssh-from")
    ip = sub.add_parser("ip")
    ip.add_argument("--public", action="store_true", help="the public address, to reach the builder from off EC2")
    for p in (u, sub.add_parser("down"), ip):
        if p is not u:
            p.add_argument("--state", required=True)
        p.add_argument("--region", default="us-west-2")
        p.add_argument("--profile", help="named AWS profile (default: the default credential chain)")
    a = ap.parse_args(argv)
    if a.cmd == "up":
        up(a)
    elif a.cmd == "down":
        down(a)
    else:
        st = json.load(open(os.path.join(a.state, "builder.json")))
        addr = st.get("public_ip") if a.public else st["private_ip"]
        if not addr:
            raise SystemExit("no public address recorded in %s/builder.json (rerun `up`)" % a.state)
        print(addr)


if __name__ == "__main__":
    main()

# SPDX-License-Identifier: Apache-2.0
"""A second OpenSearch domain on a kept stack, on the general engine (D-415): OS-GEN.

`python -m obench.osgen create --env <stack env.json>` creates, beside the stack's own domain (`env.os.domain`), the
domain `<that name><suffix>` (default suffix `g`) with the same engine version, data and manager nodes, gp3 volumes,
subnet, security group, encryption, endpoint options, advanced options and access policy (the stack's host role), and
the engine mode GENERAL with the use case OBSERVABILITY; automatic software update off. It adds the domain to the host
role's policy (`host_policy` covers `env.os_gen`), waits until the domain is active with an endpoint, and writes
`env.os_gen`: the same record as `env.os` for that domain. A round job with `params.os_domain: gen` runs on it
(campaign engine `job_env`): the engine's guards, the run env and every report read that domain as the job's
OpenSearch system. Nothing of the stack's own domain, its ClickHouse hosts or its clients changes.

`create` is idempotent: a domain that exists is not created again (its engine mode must be GENERAL). `--dry-run`
prints the calls without making them.

D-452: `--instance-type T` gives the new domain data nodes of type T instead of the stack domain's (everything else
as before), and `--key K` writes its record as `env.K` instead of `env.os_gen` (K is `os_gen` followed by letters or
digits, e.g. `os_gen8`); a job with `params.os_domain: <K without os_>` runs on it. A stack can hold several such
domains; the host role's policy covers each (`env.host_policy`). An existing domain of another data node type is
refused, as one of another engine mode is.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import re

from .env import Aws, _domain_config, host_policy, load_env, save_env, tag_list

SUFFIX = "g"
KEY = "os_gen"
KEY_RE = re.compile(r"os_gen[a-z0-9]*")
ENGINE_MODE = "GENERAL"
USE_CASE = "OBSERVABILITY"


def gen_name(env: dict, suffix: str = SUFFIX) -> str:
    return env["os"]["domain"] + suffix


def create_args(env: dict, src: dict, name: str, use_case: str = USE_CASE, instance_type: str | None = None) -> list:
    """The create-domain arguments of the OS-GEN domain: everything as the stack's domain `src` (its describe-domain
    DomainStatus) except the name, the engine mode, the tags and, given `instance_type`, the data nodes' type
    (D-452)."""
    cc = src["ClusterConfig"]
    c = {"InstanceType": instance_type or cc["InstanceType"], "InstanceCount": cc["InstanceCount"],
         "ZoneAwarenessEnabled": False,
         "DedicatedMasterEnabled": bool(cc.get("DedicatedMasterEnabled")), "WarmEnabled": False,
         "MultiAZWithStandbyEnabled": False}
    if c["DedicatedMasterEnabled"]:
        c.update({"DedicatedMasterType": cc["DedicatedMasterType"], "DedicatedMasterCount": cc["DedicatedMasterCount"]})
    e = src["EBSOptions"]
    ebs = {"EBSEnabled": True, "VolumeType": e["VolumeType"], "VolumeSize": e["VolumeSize"], "Iops": e["Iops"],
           "Throughput": e["Throughput"]}
    v = src["VPCOptions"]
    ep = src.get("DomainEndpointOptions") or {}
    acct, region = env["account"], env["region"]
    ap = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": env["os"]["role_arn"]},
                                                   "Action": "es:ESHttp*",
                                                   "Resource": f"arn:aws:es:{region}:{acct}:domain/{name}/*"}]}
    args = ["opensearch", "create-domain", "--domain-name", name, "--engine-version", src["EngineVersion"],
            "--engine-mode", ENGINE_MODE, "--use-case", use_case, "--cluster-config", json.dumps(c),
            "--ebs-options", json.dumps(ebs),
            "--vpc-options", json.dumps({"SubnetIds": v["SubnetIds"], "SecurityGroupIds": v["SecurityGroupIds"]}),
            "--encryption-at-rest-options", "Enabled=true", "--node-to-node-encryption-options", "Enabled=true",
            "--domain-endpoint-options", "EnforceHTTPS=true,TLSSecurityPolicy=%s" % (
                ep.get("TLSSecurityPolicy") or "Policy-Min-TLS-1-2-PFS-2023-10"),
            "--access-policies", json.dumps(ap, separators=(",", ":")),
            "--software-update-options", "AutoSoftwareUpdateEnabled=false",
            "--tag-list", json.dumps(tag_list(env, name) + [{"Key": "EngineMode", "Value": ENGINE_MODE}])]
    adv = src.get("AdvancedOptions") or {}
    if adv:
        args += ["--advanced-options", json.dumps(adv)]
    return args


def os_record(env: dict, ds: dict) -> dict:
    """`env.os_gen`: the record of `env.os` for the OS-GEN domain (describe-domain DomainStatus `ds`)."""
    cc = ds["ClusterConfig"]
    eb = ds["EBSOptions"]
    ep = (ds.get("Endpoints") or {}).get("vpc") or ds.get("Endpoint")
    return {"domain": ds["DomainName"], "engine_version": ds["EngineVersion"], "engine_mode": ds.get("EngineMode"),
            "use_case": ds.get("UseCase"), "instance_type": cc["InstanceType"], "count": cc["InstanceCount"],
            "masters": ({"instance_type": cc["DedicatedMasterType"], "count": cc["DedicatedMasterCount"]}
                        if cc.get("DedicatedMasterEnabled") else None),
            "ebs": {"gb": eb["VolumeSize"], "iops": eb["Iops"], "throughput": eb["Throughput"]},
            "replicas": env["os"].get("replicas", 0), "role_arn": env["os"]["role_arn"],
            "endpoint": ("https://" + ep) if ep else None, "service_software": ds.get("ServiceSoftwareOptions"),
            "domain_config": _domain_config(ds)}


def create(env_path: str, aws: Aws, suffix: str = SUFFIX, wait_s: int = 5400, poll_s: int = 60,
           log=print, instance_type: str | None = None, key: str = KEY) -> dict:
    if not KEY_RE.fullmatch(key):
        raise SystemExit("--key %r: os_gen followed by lower-case letters or digits" % key)
    env = load_env(env_path)
    rd = Aws(aws.profile, aws.region, log=aws.log)        # describe calls are real, also in a dry run
    src = (rd.must("opensearch", "describe-domain", "--domain-name", env["os"]["domain"]) or {}).get("DomainStatus")
    if not src:
        raise SystemExit("cannot describe the stack's domain %s" % env["os"]["domain"])
    name = gen_name(env, suffix)
    have = rd.exists("opensearch", "describe-domain", "--domain-name", name)
    want_type = instance_type or src["ClusterConfig"]["InstanceType"]
    for k, rec in env.items():
        if k != key and KEY_RE.fullmatch(k) and (rec or {}).get("domain") == name:
            raise SystemExit("%s is already env.%s" % (name, k))
    if have is None:
        log("creating %s (engine mode %s, use case %s, data nodes %s) beside %s" % (
            name, ENGINE_MODE, USE_CASE, want_type, src["DomainName"]))
        aws(*create_args(env, src, name, instance_type=instance_type))
    else:
        hs = have.get("DomainStatus") or {}
        mode = hs.get("EngineMode")
        if mode and mode != ENGINE_MODE:
            raise SystemExit("%s exists with engine mode %s, not %s" % (name, mode, ENGINE_MODE))
        typ = (hs.get("ClusterConfig") or {}).get("InstanceType")
        if typ and typ != want_type:
            raise SystemExit("%s exists with data nodes %s, not %s" % (name, typ, want_type))
        log("%s exists: not created again" % name)
    # the host role may call the new domain (host_policy covers every env.os_gen* once it names the domain)
    env[key] = dict(env.get(key) or {}, domain=name, role_arn=env["os"]["role_arn"])
    role = env["os"]["role_arn"].rsplit("/", 1)[-1]
    aws("iam", "put-role-policy", "--role-name", role, "--policy-name", role, "--policy-document",
        json.dumps(host_policy(env)))
    if aws.dry_run:
        return {"domain": name, "dry_run": True, "calls": aws.calls}
    t0 = time.time()
    while True:
        ds = (aws.must("opensearch", "describe-domain", "--domain-name", name) or {}).get("DomainStatus") or {}
        ep = (ds.get("Endpoints") or {}).get("vpc")
        if ds.get("Created") and not ds.get("Processing") and ep:
            break
        if time.time() - t0 > wait_s:
            save_env(env, env_path)
            raise SystemExit("%s not active after %d s (processing %s, endpoint %s)" % (
                name, wait_s, ds.get("Processing"), ep))
        time.sleep(poll_s)
    env[key] = os_record(env, ds)
    save_env(env, env_path)
    log("%s active: %s, engine mode %s, data nodes %s, service software %s" % (
        name, env[key]["endpoint"], ds.get("EngineMode"), env[key]["instance_type"],
        (ds.get("ServiceSoftwareOptions") or {}).get("CurrentVersion")))
    return {"domain": name, "key": key, "endpoint": env[key]["endpoint"], "engine_mode": ds.get("EngineMode"),
            "instance_type": env[key]["instance_type"],
            "service_software": (ds.get("ServiceSoftwareOptions") or {}).get("CurrentVersion")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.osgen", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create the stack's OS-GEN domain and write env.os_gen (or env.<key>)")
    c.add_argument("--env", required=True)
    c.add_argument("--suffix", default=SUFFIX)
    c.add_argument("--instance-type", help="the data nodes' type (default: the stack domain's), D-452")
    c.add_argument("--key", default=KEY, help="the env record to write (default os_gen; e.g. os_gen8), D-452")
    c.add_argument("--profile")
    c.add_argument("--wait-s", type=int, default=5400)
    c.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    env = load_env(a.env)
    aws = Aws(a.profile, env["region"], dry_run=a.dry_run)
    print(json.dumps(create(a.env, aws, a.suffix, a.wait_s, instance_type=a.instance_type, key=a.key), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

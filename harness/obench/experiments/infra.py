# SPDX-License-Identifier: Apache-2.0
"""Operator-side pieces of the experiments (need AWS control-plane rights; run where `obench deploy` runs).

  setup     snapshot role (trusted by the domain service, read/write only under exp/<run>/ in the data bucket),
            an extra inline policy on the run's host role (pass the snapshot role, sign requests to the restore
            domain, read/write exp/<run>/), optionally a second domain of the same type for restores
  restore-env  wait until the restore domain is active and write an env.json that points at it
  x5        read-only service-update facts of one domain (DescribeDomain ServiceSoftwareOptions, off-peak window,
            software update options, scheduled actions, upgrade status, domain maintenances)
  cleanup   remove everything `setup` created (run before `obench teardown`, whose role deletion needs it gone)
Every created resource is tagged like the run and recorded under env["resources"]["exp"].
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from ..env import Aws, AwsUnknown, load_env, save_env, tag_list, trust


def exp_prefix(env: dict) -> str:
    return f"exp/{env['run_id']}"


def snap_role_name(env):
    return f"obench-{env['run_id']}-snap"


def restore_domain_name(env):
    return f"obench-{env['run_id']}-r"


def snap_policy(env: dict) -> dict:
    b, p = env["data_bucket"], exp_prefix(env)
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{b}",
         "Condition": {"StringLike": {"s3:prefix": [f"{p}/*", f"{p}/"]}}},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
         "Resource": f"arn:aws:s3:::{b}/{p}/*"}]}


def host_exp_policy(env: dict) -> dict:
    a, r, b, p = env["account"], env["region"], env["data_bucket"], exp_prefix(env)
    dom = f"arn:aws:es:{r}:{a}:domain/{restore_domain_name(env)}"
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["iam:PassRole"], "Resource": f"arn:aws:iam::{a}:role/{snap_role_name(env)}"},
        {"Effect": "Allow", "Action": ["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpDelete",
                                       "es:ESHttpHead"], "Resource": [dom, dom + "/*"]},
        {"Effect": "Allow", "Action": ["es:DescribeDomain"], "Resource": dom},
        # ClickHouse BACKUP writes and removes a .lock object in its destination
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
         "Resource": f"arn:aws:s3:::{b}/{p}/*"},
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{b}"}]}


def create_domain_like(aws: Aws, env: dict, name: str) -> None:
    """A second domain with the run domain's type, count, storage, VPC subnet, security group and access policy."""
    o = env["os"]
    cc = {"InstanceType": o["instance_type"], "InstanceCount": o["count"], "ZoneAwarenessEnabled": False,
          "DedicatedMasterEnabled": bool(o["masters"])}
    if o["masters"]:
        cc.update({"DedicatedMasterType": o["masters"]["instance_type"], "DedicatedMasterCount": o["masters"]["count"]})
    acct, region = env["account"], env["region"]
    ap = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": o["role_arn"]},
                                                   "Action": "es:ESHttp*",
                                                   "Resource": f"arn:aws:es:{region}:{acct}:domain/{name}/*"}]}
    aws("opensearch", "create-domain", "--domain-name", name, "--engine-version", o["engine_version"],
        "--engine-mode", o["engine_mode"], "--use-case", o["use_case"], "--cluster-config", json.dumps(cc),
        "--ebs-options", json.dumps({"EBSEnabled": True, "VolumeType": "gp3", "VolumeSize": o["ebs"]["gb"],
                                     "Iops": o["ebs"]["iops"], "Throughput": o["ebs"]["throughput"]}),
        "--vpc-options", json.dumps({"SubnetIds": [env["subnet"]], "SecurityGroupIds": [env["resources"]["sgs"]["domain"]]}),
        "--encryption-at-rest-options", "Enabled=true", "--node-to-node-encryption-options", "Enabled=true",
        "--domain-endpoint-options", "EnforceHTTPS=true,TLSSecurityPolicy=Policy-Min-TLS-1-2-PFS-2023-10",
        "--access-policies", json.dumps(ap, separators=(",", ":")),
        "--software-update-options", "AutoSoftwareUpdateEnabled=false",
        "--tag-list", json.dumps(tag_list(env, name)))


def setup(env_path: str, profile: str | None, restore_domain: bool = False) -> dict:
    env = load_env(env_path)
    aws = Aws(profile, env["region"])
    ex = env["resources"].setdefault("exp", {"roles": [], "host_policies": [], "domains": []})
    role = snap_role_name(env)
    if role not in ex["roles"]:
        aws("iam", "create-role", "--role-name", role, "--assume-role-policy-document",
            json.dumps(trust("es.amazonaws.com")), "--tags", json.dumps(tag_list(env)))
        ex["roles"].append(role)
        save_env(env, env_path)
    aws("iam", "put-role-policy", "--role-name", role, "--policy-name", role,
        "--policy-document", json.dumps(snap_policy(env)))
    host_role = env["os"]["role_arn"].split("/")[-1]
    pol = f"obench-{env['run_id']}-exp"
    aws("iam", "put-role-policy", "--role-name", host_role, "--policy-name", pol,
        "--policy-document", json.dumps(host_exp_policy(env)))
    if [host_role, pol] not in ex["host_policies"]:
        ex["host_policies"].append([host_role, pol])
    env["exp"] = {"snap_role_arn": f"arn:aws:iam::{env['account']}:role/{role}",
                  "s3": f"s3://{env['data_bucket']}/{exp_prefix(env)}/", "restore_domain": restore_domain_name(env)}
    save_env(env, env_path)
    if restore_domain and restore_domain_name(env) not in ex["domains"]:
        time.sleep(10)  # IAM propagation
        create_domain_like(aws, env, restore_domain_name(env))
        ex["domains"].append(restore_domain_name(env))
        save_env(env, env_path)
    return {"exp": env["exp"], "resources": ex}


def restore_env(env_path: str, profile: str | None, out: str, timeout_s: int = 3600) -> dict:
    env = load_env(env_path)
    aws = Aws(profile, env["region"])
    name = restore_domain_name(env)
    t_end = time.time() + timeout_s
    while True:
        d = aws("opensearch", "describe-domain", "--domain-name", name)["DomainStatus"]
        ep = (d.get("Endpoints") or {}).get("vpc")
        if ep and d.get("Processing") is False:
            break
        if time.time() > t_end:
            raise SystemExit(f"{name} not active after {timeout_s} s")
        time.sleep(30)
    e2 = copy.deepcopy(env)
    e2["os"]["domain"] = name
    e2["os"]["endpoint"] = "https://" + ep
    e2["os"]["service_software"] = d.get("ServiceSoftwareOptions")
    e2["restore_of"] = env["os"]["domain"]
    save_env(e2, out)
    return {"domain": name, "endpoint": e2["os"]["endpoint"], "service_software": e2["os"]["service_software"]}


def x5(domain: str, profile: str | None, region: str, out: str) -> dict:
    """Read-only facts about service software updates of one domain."""
    aws = Aws(profile, region)
    d = aws("opensearch", "describe-domain", "--domain-name", domain)["DomainStatus"]
    res = {"experiment": "x5", "domain": domain, "checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "engine_version": d.get("EngineVersion"), "engine_mode": d.get("EngineMode"),
           "ServiceSoftwareOptions": d.get("ServiceSoftwareOptions"),
           "OffPeakWindowOptions": d.get("OffPeakWindowOptions"), "SoftwareUpdateOptions": d.get("SoftwareUpdateOptions"),
           "AutoTuneOptions": d.get("AutoTuneOptions"), "DomainProcessingStatus": d.get("DomainProcessingStatus"),
           "ModifyingProperties": d.get("ModifyingProperties")}
    for key, args in (("ScheduledActions", ("list-scheduled-actions", "--domain-name", domain)),
                      ("UpgradeStatus", ("get-upgrade-status", "--domain-name", domain)),
                      ("ChangeProgress", ("describe-domain-change-progress", "--domain-name", domain)),
                      ("Maintenances", ("list-domain-maintenances", "--domain-name", domain)),
                      ("CompatibleVersions", ("get-compatible-versions", "--domain-name", domain))):
        try:
            res[key] = aws("opensearch", *args)
        except Exception as e:  # noqa: BLE001 - recorded verbatim
            res[key] = {"error": str(e)[:1500]}
    sso = res["ServiceSoftwareOptions"] or {}
    opw = ((res["OffPeakWindowOptions"] or {}).get("OffPeakWindow") or {}).get("WindowStartTime") or {}
    res["reading"] = {
        "update_available": sso.get("UpdateAvailable"), "new_version": sso.get("NewVersion") or None,
        "automated_update_date": sso.get("AutomatedUpdateDate"),
        "automated_update_scheduled": not str(sso.get("AutomatedUpdateDate", "1970")).startswith("1970"),
        "optional_deployment": sso.get("OptionalDeployment"),
        "auto_software_update": (res["SoftwareUpdateOptions"] or {}).get("AutoSoftwareUpdateEnabled"),
        "blue_green_uses_latest": (res["SoftwareUpdateOptions"] or {}).get("UseLatestServiceSoftwareForBlueGreen"),
        "off_peak_enabled": (res["OffPeakWindowOptions"] or {}).get("Enabled"),
        "off_peak_start_utc": f"{opw.get('Hours', 0):02d}:{opw.get('Minutes', 0):02d}" if opw else None,
        "scheduled_actions": len((res.get("ScheduledActions") or {}).get("ScheduledActions") or []),
    }
    p = Path(out)
    p.mkdir(parents=True, exist_ok=True)
    (p / "result.json").write_text(json.dumps(res, indent=1, default=str))
    return res


def cleanup(env_path: str, profile: str | None) -> dict:
    env = load_env(env_path)
    aws = Aws(profile, env["region"])
    ex = env["resources"].get("exp") or {"roles": [], "host_policies": [], "domains": []}
    for d in ex["domains"]:
        aws("opensearch", "delete-domain", "--domain-name", d, check=False)
    for hr, pol in ex["host_policies"]:
        aws("iam", "delete-role-policy", "--role-name", hr, "--policy-name", pol, check=False)
    for r in ex["roles"]:
        aws("iam", "delete-role-policy", "--role-name", r, "--policy-name", r, check=False)
        aws("iam", "delete-role", "--role-name", r, check=False)
    t0 = time.time()
    left = list(ex["domains"])
    unknown = []

    def present(fn, label):
        # gone only on a not-found answer; an unknown answer keeps the resource listed and is reported
        try:
            return fn() is not None
        except AwsUnknown as e:
            unknown.append({"check": label, "error": str(e)[:300]})
            return True
    while left and time.time() - t0 < 3600:
        unknown.clear()
        left = [d for d in left if present(lambda: aws.exists("opensearch", "describe-domain", "--domain-name", d),
                                           "domain " + d)]
        if left:
            time.sleep(30)
    out = {"domains_left": left,
           "roles_left": [r for r in ex["roles"] if present(lambda: aws.exists("iam", "get-role", "--role-name", r),
                                                            "role " + r)],
           "host_policies_left": [p for hr, p in ex["host_policies"]
                                  if present(lambda: aws.exists("iam", "get-role-policy", "--role-name", hr,
                                                                "--policy-name", p), "policy " + p)]}
    out["unverified"] = list(unknown)
    out["empty"] = not (out["domains_left"] or out["roles_left"] or out["host_policies_left"] or out["unverified"])
    if out["empty"]:
        env["resources"]["exp"] = {"roles": [], "host_policies": [], "domains": []}
    save_env(env, env_path)
    return out

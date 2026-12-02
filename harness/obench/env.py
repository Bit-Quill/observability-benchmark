# SPDX-License-Identifier: Apache-2.0
"""Run environments: deploy, inspect, extend and tear down one benchmark topology, and read env.json.

env.json describes one deployed run and is read by every other component (backends, loaders, telemetry, cold
cycles). It is written by `deploy`, uploaded to s3://<bucket>/runs/<run_id>/env.json and pulled onto the client hosts.

  python -m obench.env deploy   --topology dev --run-id d1 --env runs/d1/env.json --bucket B --subnet S \
                                --ssh-cidr 203.0.113.7/32 --ttl 2026-11-08T18:00Z --key-dir DIR [--profile P]
  python -m obench.env wait     --env runs/d1/env.json         # domain active + every host bootstrapped
  python -m obench.env status   --env runs/d1/env.json
  python -m obench.env extend   --env runs/d1/env.json --ttl 2026-11-09T06:00Z
  python -m obench.env start    --env runs/d1/env.json         # a stopped stack: hosts running, addresses refreshed
  python -m obench.env teardown --env runs/d1/env.json --force --confirm d1
  python -m obench.env pull     --run-id d1 --bucket B --out /opt/obench/env.json      (on a run host)
  python -m obench.env software-update --env runs/d1/env.json --to <build> --dry-run | --confirm d1   (D-343)

D-171: a topology whose `os` says `external: true` deploys no OpenSearch domain. `deploy --os-external FILE` names the
external domain the run uses instead (FILE: {"endpoint", "auth": "basic", "basic_auth_file", "declared"}, never the
password itself): env.json then carries `os.external: true` and its endpoint, and every lifecycle step (deploy, wait,
status, extend, start, teardown, verify, the TTL schedules) leaves the domain alone. A command that reads an env.json
uses its region unless --region is given.

Provisioning uses the AWS CLI. Every resource carries the tags Project=obench, Owner, Run and TTL. Hosts get public
IPs in the given subnet (SSH only from the listed /32 addresses); the domain and ClickHouse ports accept traffic only
from the client security group. EventBridge Scheduler stops the EC2 hosts at TTL and deletes the domain 12 h later.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOPOLOGIES = REPO / "infra" / "deploy" / "topologies.yaml"
AMI_PARAM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
LOAD_RX = re.compile(r"^[a-z][a-z0-9]{0,15}$")
RUN_RX = re.compile(r"^[a-z][a-z0-9]{0,11}$")
# the engine's CODE_TREE: a run on a hand-deployed stack reads its plan from plans/ and builds its report from tools/
# and docs/
CODE_DIRS = ("harness", "infra", "plans", "queries", "schemas", "tools", "generator", "docs", "samples", "README.md")
SCHEMA = "obench-env/1"


# ----------------------------------------------------------------------------------------------- env.json helpers
def env_accounts(env: dict) -> list:
    """The account ids an env names (its own and any in `accounts`/`account_id`), for obench.redact."""
    out = []
    if not isinstance(env, dict):
        return out
    for k in ("account", "account_id"):
        v = str(env.get(k) or "")
        if len(v) == 12 and v.isdigit() and v != "000000000000":
            out.append(v)
    for v in (env.get("accounts") or {}).values() if isinstance(env.get("accounts"), dict) else ():
        v = str((v or {}).get("id") if isinstance(v, dict) else v)
        if len(v) == 12 and v.isdigit():
            out.append(v)
    return sorted(set(out))


def load_env(path) -> dict:
    with open(path) as f:
        return json.load(f)


def save_env(env: dict, path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(env, indent=1, sort_keys=True))
    os.replace(tmp, p)


def names(env: dict, load: str | None = None) -> dict:
    """Index and database names of one load (a unique name per load: no load can read or drop another's data).

    `env["round_targets"][str(env["round"])]` wins when present (the conductor sets `round`); otherwise the names
    derive from the load id (`env["load"]`, default r1). Inside a conductor run, `env["targets"]` (set per unit by
    the run core, e.g. a scaling unit's own suffixed names) wins over both. `cs_database`, the database of the
    ClickStack schema, is always the exporter database with `_cs` appended (obench.chschema)."""
    def out(load_id, os_logs, os_spans, db, w2=None):
        if load is None:
            from .oslayout import name_of
            from .osspans import spans_name
            os_logs = name_of(env) or os_logs           # D-299, D-367: the daily alias or the ch-exact index
            os_spans = spans_name(env) or os_spans      # D-320: the Improved spans index's own name, when given
        r = {"load": load_id, "os_logs": os_logs, "os_spans": os_spans, "ch_database": db,
             "cs_database": db + "_cs"}
        if env.get("workload") == "w2":                  # D-308: the W2 index and database of the load
            from . import w2schema
            r["os_w2"] = (w2 or {}).get("os_w2") or w2schema.os_index(r)
            r["w2_database"] = (w2 or {}).get("w2_database") or w2schema.database(r)
        return r
    t = env.get("targets") if load is None else None
    if t and t.get("os_logs") and t.get("clickhouse_database"):
        return out(env.get("_targets_key") or f"r{env.get('round')}", t["os_logs"], t["os_spans"],
                   t["clickhouse_database"], t)
    rt = (env.get("round_targets") or {}).get(str(env.get("round"))) if load is None else None
    if rt:
        return out(rt.get("load", f"r{env.get('round')}"), rt["os_logs"], rt["os_spans"], rt["clickhouse_database"],
                   rt)
    load = load or env.get("load", "r1")
    if not LOAD_RX.match(load):
        raise ValueError(f"load id {load!r} must match {LOAD_RX.pattern}")
    return out(load, f"obench-logs-{load}", f"obench-spans-{load}", f"obench_{load}")


def round_targets(rounds=6) -> dict:
    out = {}
    for r in range(1, rounds + 1):
        n = names({}, f"r{r}")
        out[str(r)] = {"load": n["load"], "os_logs": n["os_logs"], "os_spans": n["os_spans"],
                       "clickhouse_database": n["ch_database"]}
    return out


def load_topologies(path=TOPOLOGIES) -> dict:
    import yaml
    with open(path) as f:
        return yaml.safe_load(f)


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ttl(s: str) -> dt.datetime:
    s = s.strip().replace("Z", "+00:00")
    if re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d\+", s):
        s = s.replace("+", ":00+", 1)
    return dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc)


def tag_list(env: dict, name: str | None = None) -> list:
    t = [{"Key": "Project", "Value": "obench"}, {"Key": "Owner", "Value": env["owner"]},
         {"Key": "Run", "Value": env["run_id"]}, {"Key": "TTL", "Value": env["ttl"]}]
    if name:
        t.append({"Key": "Name", "Value": name})
    return t


# ----------------------------------------------------------------------------------------------------- AWS CLI
class AwsError(RuntimeError):
    def __init__(self, args, stderr):
        super().__init__(f"aws {' '.join(args[:3])}: {stderr.strip()[:1500]}")
        self.stderr = stderr


class AwsUnknown(RuntimeError):
    """A describe call failed for a reason other than "not found" (expired or missing credentials, throttling,
    network): the resource's existence is unknown and must never be read as "gone"."""


# error codes that mean the named resource does not exist (any other error leaves its existence unknown)
NOT_FOUND = ("ResourceNotFoundException", "InvalidInstanceID.NotFound", "InvalidGroup.NotFound",
             "InvalidGroupId.NotFound", "InvalidKeyPair.NotFound", "InvalidVolume.NotFound", "NoSuchEntity",
             "NoSuchBucket", "NoSuchKey", "InvalidAllocationID.NotFound", "InvalidPlacementGroup.Unknown",
             "InvalidNetworkInterfaceID.NotFound", "(404)")


def is_not_found(stderr: str) -> bool:
    return any(c in (stderr or "") for c in NOT_FOUND)


OS_SERVICE = "opensearchservice.amazonaws.com"


def ensure_os_service_linked_role(aws, log=None) -> str:
    """The OpenSearch service-linked role (AWSServiceRoleForAmazonOpenSearchService), which a VPC domain needs. A
    fresh account has none: its first `create-domain` with VPC options fails ("you must enable a service-linked role")
    and only creates the role as a side effect. Creating it first is idempotent: an existing role is fine. ->
    "created", "exists" or "unknown" (any other failure is logged and left to create-domain, which reports it)."""
    log = log or (lambda m: None)
    rc, _out, err = aws._raw(["iam", "create-service-linked-role", "--aws-service-name", OS_SERVICE])
    if rc == 0:
        log("OpenSearch service-linked role created")
        return "created"
    if "has been taken" in err or "already exists" in err:
        return "exists"
    log("OpenSearch service-linked role not created (create-domain will report it): %s" % err.strip()[:300])
    return "unknown"


class Aws:
    """Thin AWS CLI runner (JSON output). `dry_run` records commands without running them."""

    def __init__(self, profile: str | None, region: str, dry_run: bool = False, log=None):
        self.profile, self.region, self.dry_run = profile, region, dry_run
        self.calls = []
        self.log = log or (lambda m: print(m, file=sys.stderr, flush=True))

    def __call__(self, *args, check=True, parse=True):
        cmd = ["aws"] + (["--profile", self.profile] if self.profile else []) + \
              ["--region", self.region, "--output", "json", *[str(a) for a in args]]
        self.calls.append([str(a) for a in args])
        if self.dry_run:
            return {}
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            if check:
                raise AwsError(list(args), p.stderr)
            return None
        out = p.stdout.strip()
        if parse and out:
            try:
                return json.loads(out)
            except ValueError:
                return out
        return out

    # retries of a call whose existence check failed for an unknown reason; each call is a new CLI process, so an
    # expired assumed-role session is re-assumed (credential_source / role_arn profiles) on the next attempt
    unknown_tries = 5
    unknown_delay_s = 20.0

    def _raw(self, args):
        cmd = ["aws"] + (["--profile", self.profile] if self.profile else []) + \
              ["--region", self.region, "--output", "json", *[str(a) for a in args]]
        self.calls.append([str(a) for a in args])
        if self.dry_run:
            return 0, "{}", ""
        p = subprocess.run(cmd, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def exists(self, *args):
        """Describe one named resource: its description when it exists, None only on a not-found error. Any other
        failure is retried; if it persists, AwsUnknown is raised (never read as "gone")."""
        last = ""
        for i in range(self.unknown_tries):
            rc, out, err = self._raw(args)
            if rc == 0:
                try:
                    return json.loads(out) if out.strip() else {}
                except ValueError:
                    return out
            if is_not_found(err):
                return None
            last = err
            self.log(f"existence of {' '.join(map(str, args[:3]))} unknown ({i + 1}/{self.unknown_tries}): "
                     f"{err.strip()[:200]}")
            if i < self.unknown_tries - 1 and not self.dry_run:
                time.sleep(self.unknown_delay_s)
        raise AwsUnknown(f"aws {' '.join(map(str, args[:3]))}: {last.strip()[:500]}")

    def must(self, *args):
        """A list/describe call whose result must be real (an empty list is "none", a failure is not): retried,
        then AwsUnknown."""
        last = ""
        for i in range(self.unknown_tries):
            rc, out, err = self._raw(args)
            if rc == 0:
                try:
                    return json.loads(out) if out.strip() else {}
                except ValueError:
                    return out
            last = err
            self.log(f"{' '.join(map(str, args[:3]))} failed ({i + 1}/{self.unknown_tries}): {err.strip()[:200]}")
            if i < self.unknown_tries - 1 and not self.dry_run:
                time.sleep(self.unknown_delay_s)
        raise AwsUnknown(f"aws {' '.join(map(str, args[:3]))}: {last.strip()[:500]}")


def _retry(fn, what, tries=8, delay=10, log=print):
    for i in range(tries):
        try:
            return fn()
        except AwsError as e:
            if i == tries - 1:
                raise
            log(f"retry {what} ({i + 1}/{tries}): {str(e)[:200]}")
            time.sleep(delay)


# ------------------------------------------------------------------------------------------------- policies, data
def host_policy(env: dict) -> dict:
    a, r, run, b = env["account"], env["region"], env["run_id"], env["bucket"]
    db = env.get("data_bucket") or b
    doms = [f"arn:aws:es:{r}:{a}:domain/{env['os']['domain']}"]
    for k in sorted(env):
        # D-415, D-452: the stack's general-engine domains (obench.osgen: env.os_gen, env.os_gen8, ...), beside its own
        if re.fullmatch(r"os_gen[a-z0-9]*", k) and (env.get(k) or {}).get("domain"):
            doms.append(f"arn:aws:es:{r}:{a}:domain/{env[k]['domain']}")
    # D-171: an external domain is not in this account; the hosts get no OpenSearch permission at all
    es = [] if env["os"].get("external") else [
        {"Effect": "Allow", "Action": ["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpDelete",
                                       "es:ESHttpHead"], "Resource": [x for d in doms for x in (d, d + "/*")]},
        {"Effect": "Allow", "Action": ["es:DescribeDomain", "es:DescribeDomains", "es:DescribeDomainNodes",
                                       "es:DescribeDomainConfig", "es:StartDomainMaintenance",
                                       "es:GetDomainMaintenanceStatus", "es:ListDomainMaintenances"],
         "Resource": doms[0] if len(doms) == 1 else doms}]
    return {"Version": "2012-10-17", "Statement": es + [
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{b}"},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": f"arn:aws:s3:::{b}/runs/{run}/*"},
        {"Effect": "Allow", "Action": ["s3:GetObject"],
         "Resource": [f"arn:aws:s3:::{b}/samples/*", f"arn:aws:s3:::{b}/datasets/*"]},
        # datasets and the run archive may live in a separate data bucket
        {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{db}"},
        {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": [f"arn:aws:s3:::{db}/datasets/*",
                                                                   f"arn:aws:s3:::{db}/samples/*"]},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": f"arn:aws:s3:::{db}/runs/{run}/*"},
        {"Effect": "Allow", "Action": ["secretsmanager:GetSecretValue"], "Resource": env["ch"]["secret_arn"]},
        {"Effect": "Allow", "Action": ["cloudwatch:GetMetricData", "cloudwatch:ListMetrics"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["ec2:RebootInstances"], "Resource": f"arn:aws:ec2:{r}:{a}:instance/*",
         "Condition": {"StringEquals": {"aws:ResourceTag/Run": run}}},
        {"Effect": "Allow", "Action": ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"], "Resource": "*"}]}


def sched_policy(env: dict) -> dict:
    a, r = env["account"], env["region"]
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["ec2:StopInstances"], "Resource": f"arn:aws:ec2:{r}:{a}:instance/*",
         "Condition": {"StringEquals": {"aws:ResourceTag/Run": env["run_id"]}}}] + ([] if env["os"].get("external") else [
        {"Effect": "Allow", "Action": ["es:DeleteDomain"],
         "Resource": f"arn:aws:es:{r}:{a}:domain/{env['os']['domain']}"}])}


def trust(service: str) -> dict:
    return {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": service},
                                                     "Action": "sts:AssumeRole"}]}


def user_data(env: dict, role: str) -> str:
    """EC2 user data: fetch the harness tarball from the run prefix and run the host bootstrap for `role`."""
    r, b, run = env["region"], env["bucket"], env["run_id"]
    return f"""#!/bin/bash
set -uo pipefail
exec >>/var/log/obench-bootstrap.log 2>&1
export DEBIAN_FRONTEND=noninteractive RUN={run} BUCKET={b} REGION={r}
for i in 1 2 3 4 5 6; do apt-get update -qq && apt-get install -y -qq python3-boto3 && break; sleep 10; done
mkdir -p /opt/obench/src
for i in $(seq 1 30); do
  python3 -c "import boto3; boto3.client('s3', region_name='{r}').download_file('{b}', 'runs/{run}/code.tgz', '/opt/obench/code.tgz')" && break
  sleep 10
done
tar -xzf /opt/obench/code.tgz -C /opt/obench/src
bash /opt/obench/src/infra/deploy/host/bootstrap.sh {role}
"""


def code_tarball(dest: Path) -> Path:
    def flt(ti):
        n = ti.name
        if "__pycache__" in n or n.endswith(".pyc") or "/.pytest_cache" in n:
            return None
        return ti
    with tarfile.open(dest, "w:gz") as t:
        for d in CODE_DIRS:
            if (REPO / d).exists():
                t.add(REPO / d, arcname=d, filter=flt)
    return dest


def make_tls(tmp: Path, run_id: str, region: str) -> dict:
    """Per-run CA and one server certificate for `*.<region>.compute.internal` (the hosts' private DNS names)."""
    def sh(*a):
        subprocess.run(list(a), check=True, capture_output=True, cwd=tmp)
    sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "14",
       "-subj", f"/CN=obench-{run_id}-ca", "-addext", "basicConstraints=critical,CA:TRUE",
       "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
       "-subj", f"/CN=*.{region}.compute.internal")
    (tmp / "ext.cnf").write_text(f"subjectAltName=DNS:*.{region}.compute.internal\nbasicConstraints=CA:FALSE\n"
                                 "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    sh("openssl", "x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
       "-out", "server.crt", "-days", "14", "-extfile", "ext.cnf")
    return {f: tmp / f for f in ("ca.pem", "server.crt", "server.key")}


# --------------------------------------------------------------------------------------------------------- deploy
EXTERNAL_KEYS = ("endpoint", "auth", "basic_auth_file")


def _declared_nodes(v) -> dict:
    """"3 x or2.4xlarge.search" -> {"count": 3, "instance_type": "or2.4xlarge.search"}; anything else -> {}. Words after
    the instance type are allowed (D-188: "3 x m7g.large.search dedicated cluster managers")."""
    m = re.match(r"^\s*(\d+)\s*[xX×]\s*(\S+)(?:\s+\D.*)?\s*$", str(v or ""))
    return {"count": int(m.group(1)), "instance_type": m.group(2)} if m else {}


def _declared_ebs(v) -> dict | None:
    """"gp3 1000 GiB / 9000 IOPS / 1000 MiB/s per node" -> {"gb": 1000, "iops": 9000, "throughput": 1000}."""
    m = re.search(r"(\d+)\s*GiB\D+(\d+)\s*IOPS\D+(\d+)\s*MiB/s", str(v or ""))
    return {"gb": int(m.group(1)), "iops": int(m.group(2)), "throughput": int(m.group(3))} if m else None


def external_os(path) -> dict:
    """D-171: env `os` of an external OpenSearch domain from FILE ({"endpoint", "auth": "basic", "basic_auth_file",
    "declared": {...}, "version_pin", "label"}). The file names the path of the credentials file on the hosts, never the password: a file
    with a `password` (or `user`) key is refused. The node counts and types come from what the domain's owner declared
    (`declared`), and are shown as declared, not verified."""
    d = json.loads(Path(path).read_text())
    if "password" in d or "user" in d:
        raise SystemExit("--os-external %s: must not hold credentials; name basic_auth_file instead" % path)
    missing = [k for k in EXTERNAL_KEYS if not d.get(k)]
    if missing or d.get("auth") != "basic":
        raise SystemExit("--os-external %s: needs %s with auth basic (missing %s)" % (path, EXTERNAL_KEYS, missing))
    if not str(d["endpoint"]).startswith("https://"):
        raise SystemExit("--os-external %s: the endpoint must be https://" % path)
    dec = dict(d.get("declared") or {})
    data, masters = _declared_nodes(dec.get("data_nodes")), _declared_nodes(dec.get("masters"))
    return {"external": True, "auth": "basic", "basic_auth_file": d["basic_auth_file"],
            "endpoint": str(d["endpoint"]).rstrip("/"), "domain": None, "declared": dec,
            "engine_version": dec.get("version"), "engine_mode": None, "use_case": None,
            "instance_type": data.get("instance_type"), "count": data.get("count", 3),
            "masters": masters or None, "ebs": _declared_ebs(dec.get("storage")), "replicas": 0,
            "service_software": None, "version_pin": str(d["version_pin"]) if d.get("version_pin") else None,
            "label": d.get("label"),
            # D-188: the domain ARN when the operator gave one, and how the stack's AZ ID was chosen (both optional)
            **{k: str(d[k]) for k in ("domain_arn", "az_choice") if d.get(k)}}


def deploy(a) -> dict:
    topo_all = load_topologies()
    if a.topology not in topo_all:
        raise SystemExit(f"unknown topology {a.topology}; have {sorted(topo_all)}")
    if not RUN_RX.match(a.run_id):
        raise SystemExit(f"run id must match {RUN_RX.pattern}")
    topo = topo_all[a.topology]
    ext_file = getattr(a, "os_external", None)
    if bool((topo.get("os") or {}).get("external")) != bool(ext_file):
        raise SystemExit("topology %s %s an external OpenSearch domain: %s --os-external" % (
            a.topology, "uses" if ext_file is None else "does not use", "pass" if ext_file is None else "drop"))
    aws = Aws(a.profile, a.region, a.dry_run)
    log = aws.log
    env_path = Path(a.env)
    if env_path.exists() and not a.dry_run:
        raise SystemExit(f"{env_path} exists: run teardown first or choose another --env")
    ttl = _iso(parse_ttl(a.ttl))
    data_bucket = getattr(a, "data_bucket", None) or a.bucket
    ident = aws("sts", "get-caller-identity")
    sub = (aws("ec2", "describe-subnets", "--subnet-ids", a.subnet) or {}).get("Subnets", [{}])[0]
    ami = (aws("ssm", "get-parameter", "--name", AMI_PARAM) or {}).get("Parameter", {}).get("Value", "ami-dryrun")
    run = a.run_id
    env = {
        "schema": SCHEMA, "run_id": run, "topology": a.topology, "account": ident.get("Account", "000000000000"),
        "region": a.region, "owner": a.owner, "ttl": ttl, "created": _iso(_now()), "bucket": a.bucket,
        "data_bucket": data_bucket, "s3_prefix": f"runs/{run}", "vpc": sub.get("VpcId"), "subnet": a.subnet,
        "az": sub.get("AvailabilityZone"), "az_id": sub.get("AvailabilityZoneId"), "ami": ami, "load": "r1",
        "round_targets": round_targets(),
        "os": external_os(ext_file) if ext_file else
              {"domain": f"obench-{run}", "engine_version": a.os_version, "engine_mode": "OPTIMIZED",
               "use_case": "OBSERVABILITY", **{k: topo["os"][k] for k in ("instance_type", "count", "masters", "ebs",
                                                                          "replicas")},
               "endpoint": None, "service_software": None},
        "ch": {"version": a.ch_version, "tag": f"v{a.ch_version}-{a.ch_channel}", "https_port": 8443,
               "tcp_port": 9000, "user": "obench", "cluster": "obench", "secret_arn": None,
               "ca_file": "/opt/obench/tls/ca.pem", "ca_s3": f"runs/{run}/tls/ca.pem", "hosts": [],
               **{k: topo["ch"][k] for k in ("instance_type", "count", "data", "root_gb")}},
        "clients": [], "client_spec": topo["clients"], "loader": topo.get("loader", {}),
        "prices": topo.get("prices", {}),
        "ssh": {"user": "ubuntu", "key_name": f"obench-{run}", "key_file": str(Path(a.key_dir) / f"obench-{run}.pem"),
                "cidrs": a.ssh_cidr},
        "intra_key": {"s3": f"runs/{run}/keys/intra", "file": "/opt/obench/keys/intra"},
        "archive": {"s3": f"s3://{data_bucket}/runs/{run}/"},
        "resources": {"roles": [], "instance_profiles": [], "sgs": {}, "instances": [], "schedules": [],
                      "key_pair": None, "secret_arn": None, "domain": None, "s3_sensitive": [f"runs/{run}/tls/",
                                                                                         f"runs/{run}/keys/"]},
    }

    def save():
        if not a.dry_run:
            save_env(env, env_path)
    save()
    res = env["resources"]
    acct, region = env["account"], env["region"]
    tmp = Path(tempfile.mkdtemp(prefix="obench-deploy-"))
    try:
        # SSH key pair for the operator, intra-run key for client -> host qualification and cold cycles
        kp = aws("ec2", "create-key-pair", "--key-name", env["ssh"]["key_name"], "--key-type", "ed25519",
                 "--tag-specifications", json.dumps([{"ResourceType": "key-pair", "Tags": tag_list(env)}]))
        res["key_pair"] = env["ssh"]["key_name"]
        if not a.dry_run:
            kf = Path(env["ssh"]["key_file"])
            kf.parent.mkdir(parents=True, exist_ok=True)
            kf.write_text(kp["KeyMaterial"] if kp["KeyMaterial"].endswith("\n") else kp["KeyMaterial"] + "\n")
            os.chmod(kf, 0o600)
        save()
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"obench-{run}-intra",
                        "-f", str(tmp / "intra")], check=True)
        env["intra_key"]["pub"] = (tmp / "intra.pub").read_text().strip()
        pw = tmp / "pw"
        pw.write_text(secrets.token_urlsafe(24))
        os.chmod(pw, 0o600)
        sec = aws("secretsmanager", "create-secret", "--name", f"obench-{run}-ch",
                  "--description", "ClickHouse benchmark user password", "--secret-string", f"file://{pw}",
                  "--tags", json.dumps(tag_list(env)))
        env["ch"]["secret_arn"] = res["secret_arn"] = sec.get("ARN", "arn:dryrun")
        save()
        tls = make_tls(tmp, run, region)
        for f, p in tls.items():
            aws("s3", "cp", str(p), f"s3://{a.bucket}/runs/{run}/tls/{f}", "--sse", "AES256", parse=False)
        for f in ("intra", "intra.pub"):
            aws("s3", "cp", str(tmp / f), f"s3://{a.bucket}/runs/{run}/keys/{f}", "--sse", "AES256", parse=False)

        # IAM: host role (+ instance profile) and the scheduler role for the TTL guards
        host_role, sched_role = f"obench-{run}-host", f"obench-{run}-sched"
        aws("iam", "create-role", "--role-name", host_role, "--assume-role-policy-document",
            json.dumps(trust("ec2.amazonaws.com")), "--tags", json.dumps(tag_list(env)))
        res["roles"].append(host_role)
        save()
        aws("iam", "put-role-policy", "--role-name", host_role, "--policy-name", host_role,
            "--policy-document", json.dumps(host_policy(env)))
        aws("iam", "create-instance-profile", "--instance-profile-name", host_role, "--tags", json.dumps(tag_list(env)))
        res["instance_profiles"].append(host_role)
        save()
        aws("iam", "add-role-to-instance-profile", "--instance-profile-name", host_role, "--role-name", host_role)
        aws("iam", "create-role", "--role-name", sched_role, "--assume-role-policy-document",
            json.dumps(trust("scheduler.amazonaws.com")), "--tags", json.dumps(tag_list(env)))
        res["roles"].append(sched_role)
        save()
        aws("iam", "put-role-policy", "--role-name", sched_role, "--policy-name", sched_role,
            "--policy-document", json.dumps(sched_policy(env)))
        env["os"]["role_arn"] = f"arn:aws:iam::{acct}:role/{host_role}"

        # Security groups: client (SSH from the operator), ClickHouse, domain
        def sg(name, desc):
            g = aws("ec2", "create-security-group", "--group-name", f"obench-{run}-{name}", "--description", desc,
                    "--vpc-id", env["vpc"] or "vpc-dryrun", "--tag-specifications",
                    json.dumps([{"ResourceType": "security-group", "Tags": tag_list(env, f"obench-{run}-{name}")}]))
            res["sgs"][name] = g.get("GroupId", f"sg-{name}")
            save()
            return res["sgs"][name]
        csg = sg("client", "obench client hosts: ssh from operator /32s")
        hsg = sg("ch", "obench clickhouse hosts: https/ssh/iperf from clients, native tcp between nodes")
        external = bool(env["os"].get("external"))      # D-171: no domain, so no domain security group
        dsg = None if external else sg("domain", "obench domain: 443 from clients")

        def ingress(g, perms):
            aws("ec2", "authorize-security-group-ingress", "--group-id", g, "--ip-permissions", json.dumps(perms))
        ssh_ranges = [{"CidrIp": c} for c in a.ssh_cidr]
        ingress(csg, [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": ssh_ranges,
                       "UserIdGroupPairs": [{"GroupId": csg}]},
                      {"IpProtocol": "tcp", "FromPort": 5201, "ToPort": 5201, "UserIdGroupPairs": [{"GroupId": csg}]}])
        ingress(hsg, [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": ssh_ranges,
                       "UserIdGroupPairs": [{"GroupId": csg}]},
                      {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "UserIdGroupPairs": [{"GroupId": csg}]},
                      {"IpProtocol": "tcp", "FromPort": 5201, "ToPort": 5201, "UserIdGroupPairs": [{"GroupId": csg}]},
                      {"IpProtocol": "tcp", "FromPort": 9000, "ToPort": 9000, "UserIdGroupPairs": [{"GroupId": hsg}]}])
        if not external:
            ingress(dsg, [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                           "UserIdGroupPairs": [{"GroupId": csg}]}])

        # OS-OPT domain first: it takes the longest. The access policy names only the host role.
        o = env["os"]
        dom = o["domain"]
        if external:
            log("external OpenSearch domain (D-171): no domain is created")

        if not external:
            cc = {"InstanceType": o["instance_type"], "InstanceCount": o["count"], "ZoneAwarenessEnabled": False,
                  "DedicatedMasterEnabled": bool(o["masters"])}
            if o["masters"]:
                cc.update({"DedicatedMasterType": o["masters"]["instance_type"],
                           "DedicatedMasterCount": o["masters"]["count"]})
            ap = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": o["role_arn"]},
                                                           "Action": "es:ESHttp*",
                                                           "Resource": f"arn:aws:es:{region}:{acct}:domain/{dom}/*"}]}
            ensure_os_service_linked_role(aws, log)
            if not a.dry_run:
                time.sleep(12)  # IAM propagation before the domain validates the policy principal
            _retry(lambda: aws(
                "opensearch", "create-domain", "--domain-name", dom, "--engine-version", o["engine_version"],
                "--engine-mode", o["engine_mode"], "--use-case", o["use_case"], "--cluster-config", json.dumps(cc),
                "--ebs-options", json.dumps({"EBSEnabled": True, "VolumeType": "gp3", "VolumeSize": o["ebs"]["gb"],
                                             "Iops": o["ebs"]["iops"], "Throughput": o["ebs"]["throughput"]}),
                "--vpc-options", json.dumps({"SubnetIds": [a.subnet], "SecurityGroupIds": [dsg]}),
                "--encryption-at-rest-options", "Enabled=true", "--node-to-node-encryption-options", "Enabled=true",
                "--domain-endpoint-options", "EnforceHTTPS=true,TLSSecurityPolicy=Policy-Min-TLS-1-2-PFS-2023-10",
                "--access-policies", json.dumps(ap, separators=(",", ":")),
                "--software-update-options", "AutoSoftwareUpdateEnabled=false",
                "--tag-list", json.dumps(tag_list(env, dom))), "create-domain", tries=4, delay=20, log=log)
            res["domain"] = dom
            save()

        # Harness code for the hosts
        tb = code_tarball(tmp / "code.tgz")
        aws("s3", "cp", str(tb), f"s3://{a.bucket}/runs/{run}/code.tgz", parse=False)

        # EC2 hosts
        def launch(role, spec, n, sgid, names_):
            bdm = [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": spec.get("root_gb", 20), "VolumeType": "gp3",
                                                      "Encrypted": True, "DeleteOnTermination": True}}]
            if role == "ch":
                d = spec["data"]
                bdm.append({"DeviceName": "/dev/sdf", "Ebs": {"VolumeSize": d["gb"], "VolumeType": "gp3",
                                                              "Iops": d["iops"], "Throughput": d["throughput"],
                                                              "Encrypted": True, "DeleteOnTermination": True}})
            udf = tmp / f"ud-{role}.sh"
            udf.write_text(user_data(env, role))
            tags = [{"ResourceType": t, "Tags": tag_list(env, f"obench-{run}-{role}")} for t in ("instance", "volume")]
            r = _retry(lambda: aws(
                "ec2", "run-instances", "--image-id", ami, "--instance-type", spec["instance_type"], "--count", n,
                "--key-name", env["ssh"]["key_name"], "--subnet-id", a.subnet, "--security-group-ids", sgid,
                "--iam-instance-profile", f"Name={host_role}", "--block-device-mappings", json.dumps(bdm),
                "--metadata-options", "HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=2",
                "--user-data", f"file://{udf}", "--tag-specifications", json.dumps(tags)),
                f"run-instances {role}", tries=8, delay=10, log=log)
            insts = sorted(r.get("Instances", []), key=lambda i: i["AmiLaunchIndex"])
            ids = [i["InstanceId"] for i in insts]
            res["instances"] += ids
            save()
            for iid, nm in zip(ids, names_):
                aws("ec2", "create-tags", "--resources", iid, "--tags", json.dumps([{"Key": "Name",
                                                                                    "Value": f"obench-{run}-{nm}"}]))
            return ids
        ch_names = [f"ch-{i + 1}" for i in range(env["ch"]["count"])]
        cl_names = [f"cli-{chr(97 + i)}" for i in range(env["client_spec"]["count"])]
        ch_ids = launch("ch", env["ch"], env["ch"]["count"], hsg, ch_names)
        cl_ids = launch("client", env["client_spec"], env["client_spec"]["count"], csg, cl_names)
        if not a.dry_run and (ch_ids or cl_ids):
            aws("ec2", "wait", "instance-running", "--instance-ids", *(ch_ids + cl_ids), parse=False)
            d = aws("ec2", "describe-instances", "--instance-ids", *(ch_ids + cl_ids))
            by = {i["InstanceId"]: i for rr in d["Reservations"] for i in rr["Instances"]}
        else:
            by = {}

        def hostrec(iid, nm):
            i = by.get(iid, {})
            return {"name": nm, "instance_id": iid, "private_dns": i.get("PrivateDnsName"),
                    "private_ip": i.get("PrivateIpAddress"), "public_ip": i.get("PublicIpAddress"),
                    "instance_type": i.get("InstanceType")}
        env["ch"]["hosts"] = [hostrec(i, n) for i, n in zip(ch_ids, ch_names)]
        env["clients"] = [hostrec(i, n) for i, n in zip(cl_ids, cl_names)]
        save()
        envf = tmp / "env.json"
        envf.write_text(json.dumps(env, indent=1, sort_keys=True))
        aws("s3", "cp", str(envf), f"s3://{a.bucket}/runs/{run}/env.json", parse=False)

        # TTL guards: stop the hosts at TTL, delete the domain 12 h later (the domain cannot be stopped)
        if not a.no_schedules:
            put_schedules(aws, env)
            save()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if a.dry_run:
        print(json.dumps(aws.calls, indent=1))
    return env


def put_schedules(aws: Aws, env: dict, update=False) -> None:
    run = env["run_id"]
    role_arn = f"arn:aws:iam::{env['account']}:role/obench-{run}-sched"
    ttl = parse_ttl(env["ttl"])
    ids = [h["instance_id"] for h in env["ch"]["hosts"] + env["clients"]]
    items = [(f"obench-{run}-stop-hosts", ttl, "arn:aws:scheduler:::aws-sdk:ec2:stopInstances",
              {"InstanceIds": ids})]
    if not env["os"].get("external"):          # D-171: an external domain has no TTL guard of ours
        items.append((f"obench-{run}-delete-domain", ttl + dt.timedelta(hours=12),
                      "arn:aws:scheduler:::aws-sdk:opensearch:deleteDomain", {"DomainName": env["os"]["domain"]}))
    for name, when, arn, inp in items:
        target = {"Arn": arn, "RoleArn": role_arn, "Input": json.dumps(inp)}
        args = ("--name", name, "--schedule-expression", f"at({when.strftime('%Y-%m-%dT%H:%M:%S')})",
                "--schedule-expression-timezone", "UTC", "--flexible-time-window", "Mode=OFF",
                "--target", json.dumps(target), "--action-after-completion", "DELETE")
        _retry(lambda: aws("scheduler", "update-schedule" if update else "create-schedule", *args),
               f"schedule {name}", tries=6, delay=10, log=aws.log)
        if name not in env["resources"]["schedules"]:
            env["resources"]["schedules"].append(name)


# ---------------------------------------------------------------------------------------------- wait and status
def s3_json(aws: Aws, bucket: str, key: str):
    tmp = Path(tempfile.mkdtemp(prefix="obench-s3-"))
    try:
        r = aws("s3", "cp", f"s3://{bucket}/{key}", str(tmp / "x.json"), check=False, parse=False)
        if r is None:
            return None
        return json.loads((tmp / "x.json").read_text())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _domain_config(ds: dict) -> dict:
    from .qualify.osinfo import domain_config
    return domain_config(ds)


def status(env: dict, aws: Aws) -> dict:
    o = env["os"]
    out = {"run_id": env["run_id"], "topology": env["topology"], "ttl": env["ttl"], "now": _iso(_now())}
    d = None if o.get("external") else aws("opensearch", "describe-domain", "--domain-name", o["domain"], check=False)
    if o.get("external"):
        out["domain"] = {"external": True, "processing": False, "note": "external OpenSearch domain (D-171): not in "
                         "this account, not described"}
    elif d:
        ds = d["DomainStatus"]
        out["domain"] = {"processing": ds.get("Processing"), "created": ds.get("Created"),
                         "deleted": ds.get("Deleted"), "endpoint": (ds.get("Endpoints") or {}).get("vpc"),
                         "engine_version": ds.get("EngineVersion"),
                         "service_software": ds.get("ServiceSoftwareOptions", {}),
                         "domain_processing_status": ds.get("DomainProcessingStatus"),
                         "config": _domain_config(ds)}                       # D-275
    else:
        out["domain"] = None
    ids = env["resources"]["instances"]
    insts = {}
    if ids:
        r = aws("ec2", "describe-instances", "--instance-ids", *ids, check=False) or {"Reservations": []}
        for rr in r["Reservations"]:
            for i in rr["Instances"]:
                insts[i["InstanceId"]] = {"state": i["State"]["Name"], "launch": i.get("LaunchTime"),
                                          "public_ip": i.get("PublicIpAddress")}
    out["instances"] = insts
    boot = {}
    for h in env["ch"]["hosts"] + env["clients"]:
        j = s3_json(aws, env["bucket"], f"runs/{env['run_id']}/bootstrap/{h['name']}.json")
        boot[h["name"]] = None if j is None else {"ok": j.get("ok"), "step": j.get("step"), "rc": j.get("rc")}
    out["bootstrap"] = boot
    created = parse_ttl(env["created"])
    hours = (_now() - created).total_seconds() / 3600
    p = env.get("prices", {})
    if env["os"].get("external"):      # D-171: the external domain is not billed to this account
        p = dict(p, os_node=0, os_master=0)
    rate = (env["os"]["count"] * p.get("os_node", 0) +
            ((env["os"].get("masters") or {}).get("count", 0)) * p.get("os_master", 0) +
            env["ch"]["count"] * p.get("ch_node", 0) + len(env["clients"]) * p.get("client", 0))
    out["spend_estimate"] = {"hours": round(hours, 2), "usd_per_h": round(rate, 3), "usd": round(rate * hours, 2),
                             "note": "instance list prices only; storage and transfer not included"}
    return out


def purge_sensitive(env: dict, aws: Aws) -> dict:
    """Delete every version and delete marker under the run's key prefixes (`resources.s3_sensitive`: the intra-run
    SSH key and the TLS files the hosts fetch at bootstrap). {prefix: versions deleted}."""
    out = {}
    for prefix in (env.get("resources") or {}).get("s3_sensitive", []):
        d = aws("s3api", "list-object-versions", "--bucket", env["bucket"], "--prefix", prefix) or {}
        objs = [{"Key": v["Key"], "VersionId": v["VersionId"]} for k in ("Versions", "DeleteMarkers")
                for v in (d.get(k) or []) if v.get("Key", "").startswith(prefix)]
        for i in range(0, len(objs), 1000):
            aws("s3api", "delete-objects", "--bucket", env["bucket"], "--delete",
                json.dumps({"Objects": objs[i:i + 1000], "Quiet": True}))
        out[prefix] = len(objs)
    return out


def wait_ready(env_path, aws: Aws, timeout_s=3600) -> dict:
    env = load_env(env_path)
    t_end = time.time() + timeout_s
    while True:
        st = status(env, aws)
        dom = st["domain"] or {}
        boot = st["bootstrap"]
        failed = [n for n, b in boot.items() if b and b.get("ok") is False]
        dom_ok = dom.get("external") or (dom.get("endpoint") and dom.get("processing") is False)
        boot_ok = all(b and b.get("ok") for b in boot.values())
        print(json.dumps({"t": _iso(_now()), "domain_ok": bool(dom_ok), "boot": boot}), flush=True)
        if failed:
            raise SystemExit(f"bootstrap failed on {failed}")
        if dom_ok and not env["os"].get("endpoint"):
            env["os"]["endpoint"] = "https://" + dom["endpoint"]
            env["os"]["service_software"] = dom["service_software"]
            # D-275: the domain's configuration as describe-domain gives it once the domain is ready
            env["os"]["domain_config"] = dict(dom.get("config") or {}, recorded_at=_iso(_now()))
            save_env(env, env_path)
            tmp = Path(tempfile.mkdtemp(prefix="obench-env-"))
            (tmp / "env.json").write_text(json.dumps(env, indent=1, sort_keys=True))
            aws("s3", "cp", str(tmp / "env.json"), f"s3://{env['bucket']}/runs/{env['run_id']}/env.json", parse=False)
            shutil.rmtree(tmp, ignore_errors=True)
        if dom_ok and boot_ok:
            # every host has fetched its keys and certificates: no key material stays in S3
            st["purged_sensitive"] = purge_sensitive(env, aws)
            env["resources"]["s3_sensitive_purged"] = _iso(_now())
            save_env(env, env_path)
            return st
        if time.time() > t_end:
            raise SystemExit("timeout waiting for the environment")
        time.sleep(30)


# ----------------------------------------------------------------------------------------------- extend, teardown
def extend(env_path, aws: Aws, ttl: str) -> dict:
    env = load_env(env_path)
    env["ttl"] = _iso(parse_ttl(ttl))
    res = env["resources"]
    t = json.dumps([{"Key": "TTL", "Value": env["ttl"]}])
    ec2_ids = list(res["instances"]) + list(res["sgs"].values())
    vols = aws("ec2", "describe-volumes", "--filters", f"Name=tag:Run,Values={env['run_id']}")
    ec2_ids += [v["VolumeId"] for v in vols.get("Volumes", [])]
    if ec2_ids:
        aws("ec2", "create-tags", "--resources", *ec2_ids, "--tags", t)
    if not env["os"].get("external"):          # D-171: an external domain is not ours to tag
        arn = f"arn:aws:es:{env['region']}:{env['account']}:domain/{env['os']['domain']}"
        aws("opensearch", "add-tags", "--arn", arn, "--tag-list", t, check=False)
    for r in res["roles"]:
        aws("iam", "tag-role", "--role-name", r, "--tags", t, check=False)
    if res.get("secret_arn"):
        aws("secretsmanager", "tag-resource", "--secret-id", res["secret_arn"], "--tags", t, check=False)
    if res["schedules"]:
        put_schedules(aws, env, update=True)
    save_env(env, env_path)
    return {"run_id": env["run_id"], "ttl": env["ttl"]}


TORN_DOWN = ("torn_down", "teardown_incomplete", "teardown_unverified")


def _keyscan(addr: str) -> str:
    p = subprocess.run(["ssh-keyscan", "-T", "10", addr], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def refresh_known_hosts(kh: Path, drop: list, scan: list, keyscan=_keyscan, tries=30, delay_s=10.0,
                        log=None) -> dict:
    """The stack's known_hosts after a start: the entries of the hosts' old and new public addresses are removed (a
    new address may have belonged to another host before), then the new addresses of `scan` are recorded on first
    contact, as an SSH connection with StrictHostKeyChecking=accept-new does after a deploy. {addr: key lines}."""
    log = log or (lambda m: print(m, file=sys.stderr, flush=True))
    kh = Path(kh)
    lines = kh.read_text().splitlines() if kh.exists() else []
    gone = {a for a in drop if a}

    def host_of(line):
        f = line.split()
        return f[0].split(",") if f and not line.startswith("#") else []
    keep = [ln for ln in lines if not gone.intersection(host_of(ln))]
    added = {}
    for addr in [a for a in scan if a]:
        got = []
        for i in range(tries):
            got = [ln for ln in keyscan(addr).splitlines() if ln.strip() and not ln.startswith("#")
                   and host_of(ln) == [addr]]
            if got:
                break
            log("ssh host key of %s not readable yet (%d/%d)" % (addr, i + 1, tries))
            if i < tries - 1:
                time.sleep(delay_s)
        if not got:
            raise SystemExit("no ssh host key from %s: the host does not answer on port 22" % addr)
        keep += got
        added[addr] = len(got)
    kh.parent.mkdir(parents=True, exist_ok=True)
    tmp = kh.with_suffix(".tmp")
    tmp.write_text("".join(ln + "\n" for ln in keep))
    os.chmod(tmp, 0o600)
    os.replace(tmp, kh)
    return {"dropped": sorted(gone), "recorded": added}


def stop(env_path, aws: Aws, confirm: str | None = None) -> dict:
    """Stop a stack's EC2 instances (`resources.instances`: the ClickHouse hosts and the clients) and keep them, their
    volumes and data; `start` brings them back. The OpenSearch domain is managed and not stopped. Needs
    `--confirm <run_id>`. Idempotent: stopped instances are not stopped again."""
    env = load_env(env_path)
    run = env["run_id"]
    if confirm != run:
        raise SystemExit("refusing stop: pass --confirm %s" % run)
    ids = list(env["resources"]["instances"])
    d = aws.must("ec2", "describe-instances", "--instance-ids", *ids)
    st = {i["InstanceId"]: i["State"]["Name"] for r in d.get("Reservations", []) for i in r["Instances"]}
    todo = [i for i in ids if st.get(i) in ("running", "pending")]
    if todo:
        aws("ec2", "stop-instances", "--instance-ids", *todo)
    return {"run_id": run, "stopped": todo, "already": [i for i in ids if i not in todo], "states_before": st}


def start(env_path, aws: Aws, timeout_s=1200, poll_s=15.0, keyscan=_keyscan, upload=True) -> dict:
    """Start a stopped stack: its EC2 instances (`resources.instances`) are started and waited for until they are
    running with their instance and system status checks ok. The new public addresses go into every host record of
    env.json (and its copy in S3), and the stack's known_hosts (next to env.json) is refreshed. Idempotent: running
    instances are not started again. A torn-down stack (env state, or an instance terminated or missing) is refused.
    The OpenSearch domain is managed and not stopped, so it is not touched."""
    log = aws.log
    env = load_env(env_path)
    run = env["run_id"]
    if env.get("state") in TORN_DOWN:
        raise SystemExit("refusing start: %s is %s" % (run, env["state"]))
    ids = list(env["resources"]["instances"])
    if not ids:
        raise SystemExit("refusing start: %s has no instances in env.json" % run)

    def describe():
        d = aws.must("ec2", "describe-instances", "--instance-ids", *ids)
        return {i["InstanceId"]: i for r in d.get("Reservations", []) for i in r["Instances"]}
    by = describe()
    missing = [i for i in ids if i not in by]
    dead = [i for i in ids if i in by and by[i]["State"]["Name"] in ("shutting-down", "terminated")]
    if missing or dead:
        raise SystemExit("refusing start: %s is torn down (instances terminated %s, missing %s)" % (run, dead,
                                                                                                missing))
    t_end = time.time() + timeout_s
    started = []
    while True:
        states = {i: by[i]["State"]["Name"] for i in ids}
        stopped = [i for i in ids if states[i] == "stopped" and i not in started]
        if stopped:
            aws("ec2", "start-instances", "--instance-ids", *stopped)
            started += stopped
            log("%s: started %s" % (run, " ".join(stopped)))
        if all(s == "running" for s in states.values()):
            break
        if time.time() > t_end:
            raise SystemExit("%s: instances not running after %d s: %s" % (run, timeout_s, states))
        time.sleep(poll_s)
        by = describe()
    while True:
        d = aws.must("ec2", "describe-instance-status", "--instance-ids", *ids, "--include-all-instances")
        st = {s["InstanceId"]: ((s.get("InstanceStatus") or {}).get("Status"),
                                (s.get("SystemStatus") or {}).get("Status")) for s in d.get("InstanceStatuses", [])}
        if all(st.get(i) == ("ok", "ok") for i in ids):
            break
        if time.time() > t_end:
            raise SystemExit("%s: status checks not ok after %d s: %s" % (run, timeout_s, st))
        time.sleep(poll_s)
    by = describe()
    old, new = [], []
    for h in env["ch"]["hosts"] + env["clients"]:
        i = by[h["instance_id"]]
        old.append(h.get("public_ip"))
        h["public_ip"] = i.get("PublicIpAddress")
        new.append(h["public_ip"])
        if "public_dns" in h:
            h["public_dns"] = i.get("PublicDnsName") or None
        for k, src in (("private_ip", "PrivateIpAddress"), ("private_dns", "PrivateDnsName")):
            if i.get(src):
                h[k] = i[src]
    env["started"] = _iso(_now())
    save_env(env, env_path)
    if upload:
        tmp = Path(tempfile.mkdtemp(prefix="obench-env-"))
        try:
            (tmp / "env.json").write_text(json.dumps(env, indent=1, sort_keys=True))
            aws("s3", "cp", str(tmp / "env.json"), f"s3://{env['bucket']}/runs/{run}/env.json", parse=False)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    # the engine and the operator reach the clients over SSH (client A drives each unit, B through A's intra key)
    kh = refresh_known_hosts(Path(env_path).parent / "known_hosts", old + new,
                             [c["public_ip"] for c in env["clients"]], keyscan=keyscan,
                             delay_s=min(10.0, poll_s), log=log)
    return {"run_id": run, "started": started, "already_running": [i for i in ids if i not in started],
            "clients": {c["name"]: c["public_ip"] for c in env["clients"]},
            "ch": {h["name"]: h["public_ip"] for h in env["ch"]["hosts"]}, "known_hosts": kh}


def teardown(env_path, aws: Aws, force=False, confirm=None) -> dict:
    env = load_env(env_path)
    run = env["run_id"]
    if env.get("state") != "archived" and not (force and confirm == run):
        raise SystemExit("refusing teardown: run state is not 'archived'; pass --force --confirm <run_id>")
    res = env["resources"]
    log = aws.log
    t0 = time.time()
    for s in res["schedules"]:
        aws("scheduler", "delete-schedule", "--name", s, check=False)
    if res.get("domain"):
        aws("opensearch", "delete-domain", "--domain-name", res["domain"], check=False)
    if res["instances"]:
        aws("ec2", "terminate-instances", "--instance-ids", *res["instances"], check=False)
        aws("ec2", "wait", "instance-terminated", "--instance-ids", *res["instances"], check=False, parse=False)
    if res.get("domain"):
        # only a not-found answer ends the wait; an unknown answer (expired credentials, throttling) keeps waiting
        while True:
            try:
                if aws.exists("opensearch", "describe-domain", "--domain-name", res["domain"]) is None:
                    break
            except AwsUnknown as e:
                log(f"domain state unknown, still waiting: {e}")
            if time.time() - t0 > 3600:
                log("domain still present (or unknown) after 60 min")
                break
            time.sleep(30)
    log(f"domain and hosts gone after {round(time.time() - t0)} s")
    # the domain's VPC ENIs are released asynchronously; referenced groups go last
    for name in ("domain", "ch", "client"):
        g = res["sgs"].get(name)
        if not g:
            continue
        for i in range(60):
            if aws("ec2", "delete-security-group", "--group-id", g, check=False, parse=False) is not None:
                break
            try:
                if aws.exists("ec2", "describe-security-groups", "--group-ids", g) is None:
                    break
            except AwsUnknown as e:
                log(f"security group {g} state unknown: {e}")
            time.sleep(15)
    if res.get("key_pair"):
        aws("ec2", "delete-key-pair", "--key-name", res["key_pair"], check=False)
        kf = Path(env["ssh"]["key_file"])
        if kf.exists():
            kf.unlink()
    if res.get("secret_arn"):
        aws("secretsmanager", "delete-secret", "--secret-id", res["secret_arn"], "--force-delete-without-recovery",
            check=False)
    for p in res["instance_profiles"]:
        for r in res["roles"]:
            aws("iam", "remove-role-from-instance-profile", "--instance-profile-name", p, "--role-name", r,
                check=False)
        aws("iam", "delete-instance-profile", "--instance-profile-name", p, check=False)
    for r in res["roles"]:
        aws("iam", "delete-role-policy", "--role-name", r, "--policy-name", r, check=False)
        aws("iam", "delete-role", "--role-name", r, check=False)
    try:
        purge_sensitive(env, aws)
    except Exception as e:  # noqa: BLE001  verify_empty below is the check
        print("purge of the key prefixes: %s" % e, file=sys.stderr)
    v = verify_empty(env, aws)
    env["state"] = "torn_down" if v["empty"] else ("teardown_unverified" if v.get("unverified")
                                                   else "teardown_incomplete")
    env["teardown"] = v
    save_env(env, env_path)
    return v


def _secret_live(aws: Aws, arn, wait_s: int = 90) -> bool:
    """A force-deleted secret stays visible for a short time; poll until DescribeSecret stops finding it (or shows
    it deleted). An unknown answer raises AwsUnknown."""
    if not arn:
        return False
    end = time.time() + (0 if aws.dry_run else wait_s)
    while True:
        d = aws.exists("secretsmanager", "describe-secret", "--secret-id", arn)
        if d is None or (isinstance(d, dict) and d.get("DeletedDate")):
            return False
        if time.time() >= end:
            return True
        time.sleep(10)


def verify_empty(env: dict, aws: Aws) -> dict:
    """Every resource of the run is gone. A resource counts as gone only on a not-found answer (or an empty list
    from a successful call); a check that fails for another reason after retries is listed in `unverified`, and
    `empty` is then False."""
    run, res = env["run_id"], env["resources"]
    flt = f"Name=tag:Run,Values={run}"
    live = "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down"
    out, unverified = {}, []

    def check(key, fn, unknown_value):
        try:
            out[key] = fn()
        except AwsUnknown as e:
            out[key] = unknown_value
            unverified.append({"check": key, "error": str(e)[:300]})

    if env["os"].get("external"):            # D-171: the run made no domain, and an external one is not ours
        out["domain"] = False
    else:
        check("domain", lambda: aws.exists("opensearch", "describe-domain", "--domain-name", env["os"]["domain"])
              is not None, True)
    check("instances", lambda: len([i for r in aws.must("ec2", "describe-instances", "--filters", flt, live)
                                    .get("Reservations", []) for i in r["Instances"]]), -1)
    check("volumes", lambda: len(aws.must("ec2", "describe-volumes", "--filters", flt).get("Volumes", [])), -1)
    check("security_groups", lambda: len(aws.must("ec2", "describe-security-groups", "--filters", flt)
                                         .get("SecurityGroups", [])), -1)
    check("key_pairs", lambda: len(aws.must("ec2", "describe-key-pairs", "--filters", flt).get("KeyPairs", [])), -1)
    check("roles", lambda: [r for r in res["roles"] if aws.exists("iam", "get-role", "--role-name", r) is not None],
          ["?"])
    check("instance_profiles", lambda: [p for p in res["instance_profiles"] if aws.exists(
        "iam", "get-instance-profile", "--instance-profile-name", p) is not None], ["?"])
    check("schedules", lambda: [x for x in res["schedules"] if aws.exists("scheduler", "get-schedule", "--name", x)
                                is not None], ["?"])
    check("secret", lambda: _secret_live(aws, res.get("secret_arn")), True)
    out["unverified"] = unverified
    out["empty"] = (not unverified and not out["domain"] and out["instances"] == 0 and out["volumes"] == 0 and
                    out["security_groups"] == 0 and out["key_pairs"] == 0 and not out["roles"] and
                    not out["instance_profiles"] and not out["schedules"] and not out["secret"])
    out["checked"] = _iso(_now())
    return out


def pull(run_id: str, bucket: str, out: str, region: str) -> None:
    import boto3
    boto3.client("s3", region_name=region).download_file(bucket, f"runs/{run_id}/env.json", out)


# ------------------------------------------------------------------------------------------------------------ CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-env")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, env_required=True):
        p.add_argument("--env", required=env_required)
        p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
        p.add_argument("--region", default=None, help="default: the env's own region, else us-west-2")
    d = sub.add_parser("deploy")
    common(d)
    d.add_argument("--topology", required=True)
    d.add_argument("--run-id", required=True)
    d.add_argument("--bucket", required=True)
    d.add_argument("--data-bucket", help="bucket holding datasets/ and the run archive (default: --bucket)")
    d.add_argument("--subnet", required=True)
    d.add_argument("--ssh-cidr", action="append", required=True)
    d.add_argument("--ttl", required=True)
    d.add_argument("--key-dir", required=True)
    d.add_argument("--owner", default=os.environ.get("USER", "obench"))
    from .targets import defaults as target_defaults      # infra/deploy/targets.yaml
    tg = target_defaults()
    d.add_argument("--ch-version", default=tg["ch_version"])
    d.add_argument("--ch-channel", default=tg["ch_channel"])
    d.add_argument("--os-version", default=tg["os_engine_version"])
    d.add_argument("--os-external", help="D-171: JSON naming the external OpenSearch domain (endpoint, auth basic, "
                   "basic_auth_file on the hosts, declared hardware); required by a topology with os.external")
    d.add_argument("--no-schedules", action="store_true")
    d.add_argument("--dry-run", action="store_true")
    for c in ("wait", "status"):
        common(sub.add_parser(c))
    e = sub.add_parser("extend")
    common(e)
    e.add_argument("--ttl", required=True)
    s = sub.add_parser("start", help="start a stopped stack's hosts; refresh env.json addresses and known_hosts")
    common(s)
    s.add_argument("--timeout", type=int, default=1200, help="seconds for running + status checks ok")
    so = sub.add_parser("stop", help="stop a stack's EC2 hosts (kept with their data); start brings them back")
    common(so)
    so.add_argument("--confirm", required=True, help="the stack's run id")
    t = sub.add_parser("teardown")
    common(t)
    t.add_argument("--force", action="store_true")
    t.add_argument("--confirm")
    v = sub.add_parser("verify")
    common(v)
    from . import swupdate                                 # D-343: the service-software update of a kept stack
    swupdate.add_parser(sub)
    pl = sub.add_parser("pull")
    pl.add_argument("--run-id", required=True)
    pl.add_argument("--bucket", required=True)
    pl.add_argument("--out", required=True)
    pl.add_argument("--region", default="us-west-2")
    a = ap.parse_args(argv)
    if a.cmd == "pull":
        pull(a.run_id, a.bucket, a.out, a.region)
        return 0
    if a.region is None:
        # a command on a deployed env runs in the env's region (D-171: a stack outside us-west-2)
        e = getattr(a, "env", None)
        a.region = (load_env(e).get("region") if a.cmd != "deploy" and e and Path(e).exists() else None) or "us-west-2"
    if a.cmd == "software-update":     # its --dry-run reads the domain for real and changes nothing (D-343)
        from . import swupdate
        return swupdate.cli(a, Aws(a.profile, a.region))
    aws = Aws(a.profile, a.region, getattr(a, "dry_run", False))
    if a.cmd == "deploy":
        env = deploy(a)
        print(json.dumps({"run_id": env["run_id"], "env": a.env, "ch_hosts": env["ch"]["hosts"],
                          "clients": env["clients"]}, indent=1))
    elif a.cmd == "wait":
        print(json.dumps(wait_ready(a.env, aws), indent=1, default=str))
    elif a.cmd == "status":
        print(json.dumps(status(load_env(a.env), aws), indent=1, default=str))
    elif a.cmd == "extend":
        print(json.dumps(extend(a.env, aws, a.ttl)))
    elif a.cmd == "start":
        print(json.dumps(start(a.env, aws, timeout_s=a.timeout), indent=1))
    elif a.cmd == "stop":
        print(json.dumps(stop(a.env, aws, a.confirm), indent=1))
    elif a.cmd == "teardown":
        r = teardown(a.env, aws, a.force, a.confirm)
        print(json.dumps(r, indent=1))
        return 0 if r["empty"] else (4 if r.get("unverified") else 2)
    elif a.cmd == "verify":
        r = verify_empty(load_env(a.env), aws)
        print(json.dumps(r, indent=1))
        return 0 if r["empty"] else (4 if r.get("unverified") else 2)
    return 0


def cli(command: str, argv: list) -> int:
    """Entry point for `obench deploy|status|extend|start|teardown|verify|wait|pull ...` and `obench env <command>
    ...` (dispatched by obench.cli)."""
    return main([command, *argv])


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0
"""D-171: which AZ of a region is closest to an endpoint (deploy/az-probe.sh calls this module).

  deploy/az-probe.sh --region R --url https://HOST [--auth-file F] [--profile P] [--n 300] [--ssh-cidr X/32]
      [--topology headline-v2-extos] [--ttl ISO] [--out result.json] [--keep-on-failure]

One CloudFormation stack (infra/network/az-probe.yaml) starts one small instance in the default subnet of every AZ ID
of the region. Each instance gets the probe program (infra/network/az_probe_remote.py) and, with --auth-file, the
endpoint's credentials file (mode 600) over SSH, and measures n times each: TCP connect, TLS handshake, `GET /` and
`GET /_cluster/health` (p50, p90, p99). The result also says whether the topology's instance types (ClickHouse
nodes, load clients, the controller) are offered in that AZ ID, and recommends the AZ ID with the lowest
`GET /_cluster/health` p50 among those that offer them all. The stack is then deleted and the script checks that
no instance, volume, security group or key pair of it is left (`verify`); the exit code is 0 only when the
measurement worked and nothing is left. OBENCH_SSH_PROXY (an SSH ProxyCommand) is used when set. Needs the AWS CLI
v2, ssh, scp and ssh-keygen; Python standard library only.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import random
import re
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "infra" / "network" / "az-probe.yaml"
REMOTE = ROOT / "infra" / "network" / "az_probe_remote.py"
# (instance type, AMI architecture parameter) of the probe host, the first one offered in every AZ ID is used
PROBE_TYPES = (("t4g.small", "arm64"), ("t3.small", "amd64"))
AMI = "/aws/service/canonical/ubuntu/server/24.04/stable/current/%s/hvm/ebs-gp3/ami-id"
CONTROLLER_TYPE = "c7g.large"
MAX_AZ = 6


def log(m):
    print("%s %s" % (dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%SZ"), m), file=sys.stderr, flush=True)


class Aws:
    def __init__(self, region, profile=None):
        self.base = ["aws", "--region", region, "--output", "json"] + (["--profile", profile] if profile else [])

    def __call__(self, *args, check=True):
        p = subprocess.run(self.base + [str(a) for a in args], capture_output=True, text=True)
        if p.returncode and check:
            raise RuntimeError("aws %s: %s" % (" ".join(map(str, args[:2])), p.stderr.strip()[-600:]))
        out = p.stdout.strip()
        return (json.loads(out) if out else {}) if p.returncode == 0 else None


def topology_types(name) -> list:
    """The EC2 instance types the topology deploys (ClickHouse nodes, load clients) and the controller's."""
    sys.path.insert(0, str(ROOT / "harness"))
    import yaml
    t = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))[name]
    return sorted({t["ch"]["instance_type"], t["clients"]["instance_type"], CONTROLLER_TYPE})


def recommend(azs: dict, need: list) -> dict:
    """The AZ ID with the lowest GET /_cluster/health p50 (then p90) among those that offer every type in `need` and
    measured without errors. -> {"az_id", "why"} (az_id None when no AZ ID qualifies)."""
    ok = []
    for z, r in azs.items():
        h = ((r.get("result") or {}).get("get_health") or {})
        if not all((r.get("offered") or {}).get(t) for t in need) or h.get("p50") is None or h.get("errors"):
            continue
        ok.append((h["p50"], h.get("p90") or 0, z))
    if not ok:
        return {"az_id": None, "why": "no AZ ID offers every type and measured without errors"}
    ok.sort()
    p50, p90, z = ok[0]
    out = {"az_id": z, "why": "lowest GET /_cluster/health p50 %.2f ms (p90 %.2f ms) of %d AZ IDs that offer %s"
           % (p50, p90, len(ok), ", ".join(need))}
    st = {}
    for r in azs.values():
        for k in ("get_root", "get_health"):
            for code, n in (((r.get("result") or {}).get(k) or {}).get("http_status") or {}).items():
                st[code] = st.get(code, 0) + n
    if set(st) - {"200"}:
        # the round trips are still measured, but not of an authenticated request: say so
        out["warning"] = "the GET requests were answered %s, not all 200%s" % (
            ", ".join("%s x%d" % kv for kv in sorted(st.items())),
            ": the credentials were rejected" if "401" in st else "")
    return out


def my_ip() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as r:
        return r.read().decode().strip()


def ssh_opts(key, kh):
    # OBENCH_SSH_PROXY: an SSH ProxyCommand when new public addresses are not reachable from the operator's network
    # (as for deploy/up.sh); its own address must then be one of the --ssh-cidr ranges
    px = ["-o", "ProxyCommand=%s" % os.environ["OBENCH_SSH_PROXY"]] if os.environ.get("OBENCH_SSH_PROXY") else []
    return ["-F", "/dev/null", "-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=%s" % kh] + px


def probe_host(ip, key, kh, url, auth_file, n) -> dict:
    o = ssh_opts(key, kh)
    for i in range(40):
        r = subprocess.run(["ssh", *o, "ubuntu@" + ip, "true"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            break
        time.sleep(10)
    else:
        raise RuntimeError("no SSH to the probe host")
    files = [str(REMOTE)] + ([auth_file] if auth_file else [])
    subprocess.run(["scp", *o, *files, "ubuntu@%s:" % ip], check=True, capture_output=True)
    cmd = "umask 077 && python3 az_probe_remote.py --url %s --n %d" % (shlex.quote(url), n)
    if auth_file:
        name = os.path.basename(auth_file)
        cmd = "ch" + "mod 600 %s && %s --auth-file %s; rc=$?; rm -f %s; exit $rc" % (name, cmd, name, name)
    r = subprocess.run(["ssh", *o, "ubuntu@" + ip, cmd], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                       timeout=3600)
    if r.returncode:
        raise RuntimeError("probe rc %d: %s" % (r.returncode, r.stderr.strip()[-400:]))
    return json.loads(r.stdout)


def verify_gone(aws, stack, probe_id, instance_ids) -> dict:
    """Nothing of the probe is left: the stack is deleted, and no instance (not terminated), volume, security group
    or key pair of it exists."""
    out = {}
    s = aws("cloudformation", "describe-stacks", "--stack-name", stack, check=False)
    out["stack"] = None if s is None else s["Stacks"][0]["StackStatus"]
    live = "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down"
    r = aws("ec2", "describe-instances", "--filters", "Name=tag:Run,Values=%s" % probe_id, live)
    out["instances"] = [i["InstanceId"] for x in r.get("Reservations", []) for i in x["Instances"]]
    out["volumes"] = [v["VolumeId"] for v in aws("ec2", "describe-volumes", "--filters", "Name=attachment.instance-id,"
                                                 "Values=%s" % ",".join(instance_ids or ["none"])).get("Volumes", [])]
    out["security_groups"] = [g["GroupId"] for g in aws("ec2", "describe-security-groups", "--filters",
                                                        "Name=group-name,Values=obench-%s" % probe_id)
                              .get("SecurityGroups", [])]
    out["key_pairs"] = [k["KeyName"] for k in aws("ec2", "describe-key-pairs", "--filters",
                                                  "Name=key-name,Values=obench-%s" % probe_id).get("KeyPairs", [])]
    out["empty"] = out["stack"] in (None, "DELETE_COMPLETE") and not any(
        out[k] for k in ("instances", "volumes", "security_groups", "key_pairs"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="az-probe", description=__doc__.split("\n")[0])
    ap.add_argument("--region", required=True)
    ap.add_argument("--url", required=True, help="https://HOST of the endpoint")
    ap.add_argument("--auth-file", help="mode-600 JSON {user, password} for HTTP Basic (copied to the hosts only)")
    ap.add_argument("--profile")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--ssh-cidr", action="append", default=[],
                    help="an operator SSH source range, /24 or narrower, repeatable up to 4 (default: this host's "
                         "address as seen by AWS; a network that leaves from a NAT pool needs every range)")
    ap.add_argument("--topology", default="headline-v2-extos")
    ap.add_argument("--ttl", default=None, help="TTL tag (default now + 1 day); the stack is deleted at the end")
    ap.add_argument("--out", help="result JSON (default: stdout only)")
    ap.add_argument("--keep-on-failure", action="store_true", help="do not delete the stack when a probe fails")
    a = ap.parse_args(argv)
    if not a.url.startswith("https://"):
        raise SystemExit("--url must be https://")
    if a.n < 300:
        raise SystemExit("--n must be at least 300")
    if a.auth_file and os.stat(a.auth_file).st_mode & 0o077:
        raise SystemExit("--auth-file must be mode 600")
    ttl = a.ttl or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cidrs = list(a.ssh_cidr) or [my_ip() + "/32"]
    if len(cidrs) > 4 or not all(re.match(r"^\d+\.\d+\.\d+\.\d+/(2[4-9]|3[0-2])$", c) for c in cidrs):
        raise SystemExit("--ssh-cidr: at most 4 IPv4 ranges, /24 or narrower")
    aws = Aws(a.region, a.profile)
    need = topology_types(a.topology)
    zones = sorted((z["ZoneId"], z["ZoneName"]) for z in aws("ec2", "describe-availability-zones", "--filters",
                   "Name=zone-type,Values=availability-zone", "Name=state,Values=available")["AvailabilityZones"])
    if len(zones) > MAX_AZ:
        raise SystemExit("%d AZ IDs; the template holds %d" % (len(zones), MAX_AZ))
    probe_types = [t for t, _ in PROBE_TYPES]
    offers = aws("ec2", "describe-instance-type-offerings", "--location-type", "availability-zone-id", "--filters",
                 "Name=instance-type,Values=%s" % ",".join(need + probe_types))["InstanceTypeOfferings"]
    offered = {}
    for o in offers:
        offered.setdefault(o["Location"], set()).add(o["InstanceType"])
    ptype, arch = next(((t, ar) for t, ar in PROBE_TYPES if all(t in offered.get(z, ()) for z, _ in zones)),
                       (None, None))
    if not ptype:
        raise SystemExit("no probe instance type of %s is offered in every AZ ID" % probe_types)
    vpc = aws("ec2", "describe-vpcs", "--filters", "Name=is-default,Values=true")["Vpcs"]
    if not vpc:
        raise SystemExit("the region has no default VPC")
    vpc = vpc[0]["VpcId"]
    subnets = {}
    for z, _ in zones:
        s = aws("ec2", "describe-subnets", "--filters", "Name=availability-zone-id,Values=%s" % z,
                "Name=default-for-az,Values=true")["Subnets"]
        if s:
            subnets[z] = s[0]["SubnetId"]
    probe_id = "azp" + dt.datetime.now(dt.timezone.utc).strftime("%m%d%H%M") + "".join(
        random.choice(string.ascii_lowercase) for _ in range(3))
    stack = "obench-" + probe_id
    tmp = Path(tempfile.mkdtemp(prefix="obench-azp-"))
    rep = {"region": a.region, "probe_id": probe_id, "n": a.n, "probe_instance_type": ptype, "ttl": ttl,
           "topology": a.topology, "types_needed": need, "auth": bool(a.auth_file), "azs": {}}
    for z, name in zones:
        rep["azs"][z] = {"zone": name, "subnet": subnets.get(z),
                         "offered": {t: t in offered.get(z, ()) for t in need}}
    ids, failed = [], False
    try:
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", stack, "-f", str(tmp / "key")],
                       check=True)
        params = ["ProbeId=%s" % probe_id, "Ttl=%s" % ttl, "VpcId=%s" % vpc] + [
            "SshCidr%d=%s" % (i + 1, c) for i, c in enumerate(cidrs)] + [
                  "PublicKey=%s" % (tmp / "key.pub").read_text().strip(), "InstanceType=%s" % ptype,
                  "ImageId=%s" % (AMI % arch)]
        slots = [z for z, _ in zones if subnets.get(z)]
        params += ["Subnet%d=%s" % (i + 1, subnets[z]) for i, z in enumerate(slots)]
        log("stack %s: %d probe hosts (%s) in %s" % (stack, len(slots), ptype, ", ".join(slots)))
        subprocess.run(aws.base + ["cloudformation", "deploy", "--stack-name", stack, "--template-file", str(TEMPLATE),
                                   "--parameter-overrides", *params, "--tags", "Project=obench", "Run=" + probe_id,
                                   "TTL=" + ttl], check=True, stdout=subprocess.DEVNULL)
        outs = {o["OutputKey"]: o["OutputValue"] for o in aws("cloudformation", "describe-stacks", "--stack-name",
                                                               stack)["Stacks"][0].get("Outputs", [])}
        ids = [i for i in outs.get("Instances", "").split(",") if i]
        d = aws("ec2", "describe-instances", "--instance-ids", *ids)
        hosts = {}
        azmap = {name: z for z, name in zones}
        for x in d["Reservations"]:
            for i in x["Instances"]:
                hosts[azmap[i["Placement"]["AvailabilityZone"]]] = i["PublicIpAddress"]
        log("measuring from %d hosts, n=%d each" % (len(hosts), a.n))
        with cf.ThreadPoolExecutor(len(hosts)) as ex:
            fut = {z: ex.submit(probe_host, ip, tmp / "key", tmp / "known_hosts", a.url, a.auth_file, a.n)
                   for z, ip in hosts.items()}
            for z, f in fut.items():
                try:
                    rep["azs"][z]["result"] = f.result()
                except Exception as e:  # noqa: BLE001  recorded per AZ ID
                    failed = True
                    rep["azs"][z]["error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
    except Exception as e:  # noqa: BLE001  the stack is still deleted below
        failed = True
        rep["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])
    finally:
        if failed and a.keep_on_failure:
            log("probe failed: stack %s kept (--keep-on-failure); delete it with aws cloudformation delete-stack" % stack)
            rep["verify"] = {"kept": stack}
        else:
            try:
                aws("cloudformation", "delete-stack", "--stack-name", stack)
                subprocess.run(aws.base + ["cloudformation", "wait", "stack-delete-complete", "--stack-name", stack],
                               capture_output=True)
                rep["verify"] = verify_gone(aws, stack, probe_id, ids)
            except Exception as e:  # noqa: BLE001  expired credentials, throttling: say so, never "nothing left"
                rep["verify"] = {"empty": False, "unverified": "%s: %s" % (type(e).__name__, str(e)[:300])}
            if rep["verify"].get("empty"):
                log("stack %s deleted; left: nothing" % stack)
            else:
                log("STACK %s NOT VERIFIED GONE (%s): delete it with aws cloudformation delete-stack --stack-name %s "
                    "--region %s and check again" % (stack, rep["verify"], stack, a.region))
        shutil.rmtree(tmp, ignore_errors=True)
    rep["recommended"] = recommend(rep["azs"], need)
    txt = json.dumps(rep, indent=1)
    if a.out:
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(txt)
    print(txt)
    return 0 if not failed and rep["verify"].get("empty") else 3


if __name__ == "__main__":
    sys.exit(main())

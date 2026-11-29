# SPDX-License-Identifier: Apache-2.0
"""One-command campaign environment: `deploy/up.sh` and `deploy/down.sh` call this module.

up:   preflight (identity, region, AZ ID, subnet, vCPU, EIP quotas) -> base stack (data bucket + controller Elastic IP)
      -> bindings file (written to the operator's state directory, never to the repository) -> controller role,
      security group, key and instance (obench.campaign.provision) -> code, bindings and bootstrap on the controller
      -> dataset copy with the per-file manifest check (obench.campaign.dscopy, run on the controller) -> Mission
      Control (deploy/mc-up.sh, gate checks before any upload) -> engine started from the campaign spec in the
      repository -> URL and the password command printed. Mission Control is the account's hub by default (D-109,
      deploy/mc-hub.sh attach: created when missing, the controller's address added to its allowlist, the hub
      publisher installed, `commands_s3` for the hub in the bindings when --controls true); --mc own deploys a
      stack for this deployment alone, as before.
down: engine stopped -> every stack the engine deployed torn down and verified -> the hub's final publish (every
      campaign ended, its documents kept in the hub, frozen), its publisher stopped and the controller's allowlist
      entry removed (deploy/mc-hub.sh detach), or a per-deployment Mission Control stack deleted -> controller, base
      stack removed -> verify-empty: every resource named for the campaign must answer not-found. The hub itself is
      never deleted here.
start: a stopped deployment back up (D-168): the controller (found by its Name tag; its Elastic IP keeps the address)
      is started and waited for until it runs with status checks ok and answers on SSH; then `obench env start` runs
      on the controller for each listed stack only (its hosts started, the new addresses in env.json, the stack's
      known_hosts refreshed). Nothing else is started: the engine's own services come up as they were enabled.
campaign-add: another campaign on a running controller as its own engine instance (D-170): the spec file must be the
      same in this checkout and in the controller's code tree (SHA-256); then `obench campaign add` runs on the
      controller (obench.campaign.instance: instance directory, bindings with only the given stacks, each
      `existing: true` with env_from, instance.env, the obench-campaign@<name> unit started, its first poll checked:
      every job checking an existing stack, no deploy). Nothing is created in AWS, unless --new-stack names stacks
      of the spec that the instance deploys (D-340): then the preflight (vCPU and Elastic IP quotas against
      everything running in the region, the arithmetic printed; the spec's datasets complete in the controller's data
      bucket) runs first, and on success the new stacks' entries are added to the state directory's bindings too
      (D-341). down and start --stacks all handle them with the controller's own stacks. With --tree <commit> (D-173) the
      instance runs from its own code tree: `git archive` of that commit, unpacked on the controller and moved to
      /opt/obench-campaign/src-<name>, its spec SHA-256 checked against the commit's, the unit pointed at it by a
      drop-in; the shared /opt/obench-campaign/src is not touched.
dataset-check: read-only, creates nothing: the spec's pins are built (no `unbuilt`), and every dataset it copies (each
      tier, pre-built set and sample) is complete at --dataset-root: its manifest's SHA-256 equals the pin, a ready
      marker is there, and every manifest file exists with its manifest size (obench.campaign.dscopy.verify). `up` runs
      the same check before it creates anything.
Both are idempotent: a rerun continues from what exists.
D-171: `up --os-external FILE` runs a spec whose topology has an external OpenSearch domain (`os.external`): FILE (the
operator's private target file, mode 600: endpoint, auth basic, user, password, declared hardware) is read here; the
bindings get `os` (external, endpoint, auth, the controller path of the credentials file, declared hardware, never the
password) and the user and password go to the controller only as a mode-600 file. The account's hub may be in
another region than the deployment: it is used in its own region.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import boto3
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
from obench.campaign import provision  # noqa: E402
from obench.mc.publish import DEPLOYMENT as HUB_DEPLOYMENT, campaign_key  # noqa: E402

HOME = "/opt/obench-campaign"
# D-341: every stack of a deployment has its env.json here, the controller campaign's and those an added campaign
# deployed (instances/<id>/home/stacks/<run> links to its directory); down tears down and start --stacks all starts
# exactly these
STACK_ENVS = HOME + "/stacks/*/env.json"

# D-343: the os-update code tree on the controller (%s: the commit's first 12 hex), and the read-only status of the
# listed stacks (python3 - <home> <run ids> on the controller): each stack's latest software-update record and the
# end of its log
OS_UPDATE_TOOLS = HOME + "/tools/os-update-%s"
OS_UPDATE_STATUS = r"""
import glob, json, os, sys
for r in sys.argv[2:]:
    d = "%s/stacks/%s" % (sys.argv[1], r)
    print("== %s" % r)
    js, ls = sorted(glob.glob(d + "/software-update-*.json")), sorted(glob.glob(d + "/software-update-*.log"))
    if not js and not ls:
        print("no software update recorded")
    if js:
        rec = json.load(open(js[-1]))
        st = (rec.get("steps") or [{}])[-1]
        print(os.path.basename(js[-1]), "| result:", rec.get("result") or "running", "| last step:", st.get("step"),
              st.get("at"))
        for c in rec.get("status_changes") or []:
            print("  ", c.get("at"), c.get("UpdateStatus"), c.get("CurrentVersion"), "Processing", c.get("Processing"))
    if ls:
        print("".join(open(ls[-1]).readlines()[-5:]), end="")
"""


def stacks_list_cmd(envs: str = STACK_ENVS) -> str:
    """D-341: prints the run id of every stack of the controller (STACK_ENVS) whose env.json does not say torn down,
    one per line, sorted (deploy/start.sh --stacks all)."""
    from obench.env import TORN_DOWN
    return ("python3 -c 'import glob, json, os, sys; [print(os.path.basename(os.path.dirname(p))) for p in "
            "sorted(glob.glob(sys.argv[1])) if json.load(open(p)).get(\"state\") not in sys.argv[2:]]' '%s' %s" % (
                envs, " ".join(TORN_DOWN)))


def stacks_loop(body: str, envs: str = STACK_ENVS) -> str:
    """The shell loop over every stack of the controller: `body` runs with $e (its env.json) and $r (its run id)."""
    return "for e in %s; do [ -f \"$e\" ] || continue; r=$(basename $(dirname $e)); %s done" % (envs, body)
HUB = "obench-mc-hub"             # the account's Mission Control stack (D-109); deploy/down.sh never deletes it


def log(m):
    print("%s %s" % (dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%SZ"), m), flush=True)


def run(cmd, **kw):
    log("$ " + " ".join(shlex.quote(c) for c in cmd))
    return subprocess.run(cmd, check=True, **kw)


RUN_ID = re.compile(r"^[a-z][a-z0-9]{0,11}$")   # a stack's run id (obench.env RUN_RX)
LOGICAL = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,15}$")   # a spec's stack name (SA, MB1)
SPEC_REL = re.compile(r"^campaigns/[a-z0-9][a-z0-9-]{0,60}\.yaml$")
TTL_RX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
VCPU_QUOTA = "L-1216C47A"          # EC2 Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, in vCPU
VCPU_OF = {"large": 2, "xlarge": 4, "2xlarge": 8, "4xlarge": 16, "8xlarge": 32}
# besides the stacks: the controller (c7g.large, 2 vCPU) and the temporary dashboard build host (c7g.xlarge, 4 vCPU),
# which runs while the controller is up, plus 2 spare
VCPU_EXTRA = 8


def vcpu_in_use(instances: list, own: set) -> tuple:
    """(vCPU, count) of the pending or running instances, and [(name, vCPU)] of those left out: this deployment's own
    controller and dashboard build host (by Name tag), which a rerun of `up` finds running and VCPU_EXTRA already
    counts."""
    used, n, skipped = 0, 0, []
    for i in instances:
        vcpu = i["CpuOptions"]["CoreCount"] * i["CpuOptions"].get("ThreadsPerCore", 1)
        name = next((t["Value"] for t in i.get("Tags") or [] if t.get("Key") == "Name"), "")
        if name in own:
            skipped.append((name, vcpu))
            continue
        used += vcpu
        n += 1
    return used, n, skipped


def vcpu_check(topo: dict, stacks: int, quota: float, used: int, instances: int, keep_free: int = 0,
               of_total: int | None = None, extra: int = VCPU_EXTRA,
               extra_note: str = "controller 2, dashboard build host 4, spare 2") -> dict:
    """The preflight's vCPU arithmetic: need = per stack x stacks + VCPU_EXTRA, where per stack = the ClickHouse nodes
    plus the load clients of the topology (an OpenSearch domain does not count against the EC2 quota), and `stacks`
    is the largest number of stacks that can be up at once (concurrent_stacks; `of_total`: how many the spec names).
    free = the account's quota minus the vCPU of every pending or running instance in the region, those of unrelated
    work included. -> {ok, need, free, lines (the breakdown), error}."""
    parts = [(k, t["instance_type"], int(t["count"]), VCPU_OF[t["instance_type"].split(".")[1]])
             for k, t in (("ClickHouse", topo["ch"]), ("clients", topo["clients"]))]
    per_stack = sum(n * v for _, _, n, v in parts)
    need = per_stack * stacks + extra
    free = int(quota) - used
    lines = ["vCPU per stack %d = %s" % (per_stack, " + ".join("%s %d x %s (%d)" % (k, n, it, n * v)
                                                               for k, it, n, v in parts)),
             "vCPU need %d = %d x %d stack(s)%s + %d (%s)" % (
                 need, per_stack, stacks, (" up at once (of %d in the spec; the engine queues the rest)" % of_total)
                 if of_total and of_total != stacks else "", extra, extra_note),
             "vCPU free %d = quota %s %d - %d in use by %d pending or running instance(s) in the account%s" % (
                 free, VCPU_QUOTA, int(quota), used, instances,
                 ", keep %d free" % keep_free if keep_free else "")]
    ok = free >= need + keep_free
    err = None if ok else (
        "not enough on-demand vCPU: need %d + keep %d free, have %d. Request an increase of quota %s (EC2 Running "
        "On-Demand Standard instances) to at least %d, e.g. aws service-quotas request-service-quota-increase "
        "--service-code ec2 --quota-code %s --desired-value %d, and wait until it is applied" % (
            need, keep_free, free, VCPU_QUOTA, used + need + keep_free, VCPU_QUOTA, used + need + keep_free))
    return {"ok": ok, "need": need, "free": free, "per_stack": per_stack, "lines": lines, "error": err}


EIP_QUOTA = "L-0263D0A3"           # EC2-VPC Elastic IPs (per region)


def eip_check(quota: float, allocated: int, wanted: list, existing: set) -> dict:
    """The preflight's Elastic IP arithmetic: need = the addresses `up` allocates that do not exist yet (`wanted`:
    [(what, Name tag)]; an address with that Name tag in `existing` is reused, as a rerun of `up` does), free = the
    account's quota minus every address allocated in the region, those of unrelated work included.
    -> {ok, need, free, lines, error}."""
    new = [(w, n) for w, n in wanted if n not in existing]
    need = len(new)
    free = int(quota) - allocated
    lines = ["Elastic IPs need %d = %s" % (need, " + ".join("%s 1" % w for w, _ in new) or "none new") +
             ("; reused: %s" % ", ".join(w for w, n in wanted if n in existing) if need < len(wanted) else ""),
             "Elastic IPs free %d = quota %s %d - %d allocated in the region" % (free, EIP_QUOTA, int(quota),
                                                                               allocated)]
    ok = free >= need
    err = None if ok else (
        "not enough Elastic IPs: need %d, have %d. Release unused addresses or request an increase of quota %s "
        "(EC2-VPC Elastic IPs) to at least %d, e.g. aws service-quotas request-service-quota-increase "
        "--service-code ec2 --quota-code %s --desired-value %d, and wait until it is applied" % (
            need, free, EIP_QUOTA, allocated + need, EIP_QUOTA, allocated + need))
    return {"ok": ok, "need": need, "free": free, "lines": lines, "error": err}


def spec_stacks(spec) -> list:
    """Every stack the campaign deploys: each job's `stack`, and a quick job's own stacks (`params.stacks` with
    `params.deploy`). Stacks a quick job leases from another campaign are not this campaign's, nor the stack a
    historical job ran on (D-150: the engine never deploys it)."""
    names = set()
    for j in spec["jobs"]:
        if j.get("kind") == "historical":
            continue
        names.add(j["stack"])
        p = j.get("params") or {}
        if p.get("deploy"):
            names.update(p.get("stacks") or [])
    return sorted(names)


def job_stacks(j) -> set:
    """The stacks one job of the spec has up while it runs: its `stack`, and a quick job's own stacks."""
    p = j.get("params") or {}
    return {j["stack"]} | (set(p.get("stacks") or []) if p.get("deploy") else set())


def concurrent_stacks(spec) -> list:
    """The largest set of stacks that can be up at the same time. The engine deploys a job's stack only after every
    job in its `needs` is done (run_needs wait on a stack that is already up, so they do not count), so two jobs
    overlap unless one needs the other, directly or through other jobs. The answer is the stacks of the set of
    mutually independent jobs with the most stacks (jobs that share a stack count it once)."""
    jobs = {j["id"]: j for j in spec["jobs"] if j.get("kind") != "historical"}     # D-150: never deployed
    after = {}

    def needs_all(jid, seen=()):
        if jid not in after:
            out = set()
            for n in jobs[jid].get("needs") or []:
                if n in jobs and n not in seen:
                    out |= {n} | needs_all(n, seen + (jid,))
            after[jid] = out
        return after[jid]
    ids = sorted(jobs)
    apart = {a: {b for b in ids if b != a and b not in needs_all(a) and a not in needs_all(b)} for a in ids}
    if len(ids) > 20:                     # the search below grows with the job count; never under-count
        return spec_stacks(spec)
    best = set()

    def grow(stacks, rest):
        nonlocal best
        if len(stacks) > len(best):
            best = set(stacks)
        for k, b in enumerate(rest):
            grow(stacks | job_stacks(jobs[b]), [c for c in rest[k + 1:] if c in apart[b]])
    grow(set(), ids)
    return sorted(best)


def tier_pin(ds, tier) -> str:
    """The manifest pin a tier is copied against: its own entry in `dataset.pins`, else `manifest_sha256` for the
    spec's main tier; '' (copy without a pin) only for a tier the spec does not pin at all."""
    pin = (ds.get("pins") or {}).get(tier)
    if pin:
        return pin
    return ds.get("manifest_sha256", "") if tier == ds.get("tier") else ""


PIN_RX = re.compile(r"^[0-9a-f]{64}$")


def unbuilt_pins(ds) -> list:
    """D-123: the dataset entries of a spec whose manifest pin is not a SHA-256 yet (`unbuilt`: the tier has not been
    built with the current tier definition). `up` refuses such a spec before it creates anything."""
    out = []
    for t in ds.get("tiers") or {}:
        pin = tier_pin(ds, t)
        if pin and not PIN_RX.match(str(pin)):
            out.append("dataset.pins.%s" % t)
    for kind in ("prebuilt", "samples"):
        for name, d in (ds.get(kind) or {}).items():
            if not PIN_RX.match(str(d.get("manifest_sha256", ""))):
                out.append("dataset.%s.%s" % (kind, name))
    return out


def dataset_entries(ds) -> list:
    """(name, prefix under the dataset root, pin) of every dataset `up` copies: the tiers, the pre-built sets and the
    samples (a sample is read from its `source` when it has one)."""
    out = [(t, pfx, tier_pin(ds, t)) for t, pfx in (ds.get("tiers") or {}).items()]
    out += [("prebuilt %s" % t, pb["prefix"], pb.get("manifest_sha256", "")) for t, pb in (ds.get("prebuilt") or {}).items()]
    out += [("sample %s" % n, d.get("source") or d["prefix"], d.get("manifest_sha256", ""))
            for n, d in (ds.get("samples") or {}).items()]
    return out


def dataset_check(spec_path, root, s3=None, region="us-west-2", profile=None, doc=None) -> dict:
    """The dataset preflight of a spec, read-only (see the module docstring). `doc`: the spec already read (from a
    commit, campaign-add --tree), else the file in this checkout."""
    from obench.campaign import dscopy
    ds = (doc or yaml.safe_load(open(ROOT / spec_path)))["dataset"]
    rep = {"spec": str(spec_path), "dataset_root": root, "unbuilt": unbuilt_pins(ds), "datasets": []}
    if not rep["unbuilt"]:
        s3 = s3 or boto3.Session(profile_name=profile, region_name=region).client("s3")
        for name, pfx, pin in dataset_entries(ds):
            src = "%s/%s/" % (root.rstrip("/"), pfx.strip("/"))
            v = dscopy.verify(src, pin or None, s3=s3)
            v["name"] = name
            rep["datasets"].append(v)
    rep["ok"] = not rep["unbuilt"] and all(v["ok"] for v in rep["datasets"])
    return rep


class Env:
    def __init__(self, a):
        self.a = a
        self.cid = a.campaign_id
        self.region = a.region
        self.sess = boto3.Session(profile_name=a.profile, region_name=a.region)
        self.state = Path(a.state).expanduser()
        self.state.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state, 0o700)
        self.account = self.sess.client("sts").get_caller_identity()["Account"]
        self.bpath = self.state / "bindings.yaml"
        self.key = self.state / "keys" / ("obench-%s-ctl.pem" % self.cid)

    def cli(self):
        return ["--region", self.region] + (["--profile", self.a.profile] if self.a.profile else [])

    # ------------------------------------------------------------ the hub's region (D-171)
    @property
    def hub_reg(self) -> str:
        """The region of the account's hub: `up` reads it from the hub bucket's location (this deployment's region
        for a new hub); later commands take the bindings' `mc_hub_region`, written only when it differs."""
        if not hasattr(self, "_hub_reg"):
            bp = getattr(self, "bpath", None)
            b = yaml.safe_load(open(bp)) if bp is not None and bp.exists() else None
            self._hub_reg = (b or {}).get("mc_hub_region") or getattr(self, "region", None)
        return self._hub_reg

    def hub_sess(self):
        return self.sess if self.hub_reg == getattr(self, "region", None) else boto3.Session(profile_name=self.a.profile,
                                                                            region_name=self.hub_reg)

    def hub_exists(self) -> bool:
        if self.hub_reg == getattr(self, "region", None):
            return self.stack_exists(HUB)
        cf = self.hub_sess().client("cloudformation")
        try:
            cf.describe_stacks(StackName=HUB)
            return True
        except cf.exceptions.ClientError as e:
            if "does not exist" in str(e):
                return False
            raise

    def hub_outputs(self) -> dict:
        if self.hub_reg == getattr(self, "region", None):
            return self.stack_outputs(HUB)
        s = self.hub_sess().client("cloudformation").describe_stacks(StackName=HUB)["Stacks"][0]
        return {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}

    # ------------------------------------------------------------ external OpenSearch target (D-171)
    def os_external(self, spec) -> dict | None:
        """The bindings' `os` for --os-external, after the checks: the spec's topology says external exactly when
        the option is given, the file is mode 600 and has endpoint, auth basic, user and password. None without it."""
        topo = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))[spec.get("topology", "headline")]
        wants = bool((topo.get("os") or {}).get("external"))
        f = getattr(self.a, "os_external", None)
        if wants != bool(f):
            raise SystemExit("%s: topology %s %s an external OpenSearch domain: %s --os-external" % (
                self.a.spec, spec.get("topology"), "uses" if wants else "does not use", "pass" if wants else "drop"))
        if not f:
            return None
        p = Path(f).expanduser()
        if os.stat(p).st_mode & 0o077:
            raise SystemExit("--os-external %s must be mode 600" % p)
        d = json.loads(p.read_text())
        miss = [k for k in ("endpoint", "user", "password") if not d.get(k)]
        if miss or d.get("auth") != "basic" or not str(d["endpoint"]).startswith("https://"):
            raise SystemExit("--os-external %s: needs an https endpoint, auth basic, user and password (missing %s)"
                             % (p, miss))
        if d.get("region") and d["region"] != self.region:
            log("note: the external domain's region is %s, the deployment's %s" % (d["region"], self.region))
        self._os_auth = {"user": d["user"], "password": d["password"]}
        return {"external": True, "endpoint": str(d["endpoint"]).rstrip("/"), "auth": "basic",
                "basic_auth_file": HOME + "/keys/os-basic-auth.json", "declared": d.get("declared") or {},
                **({"domain_arn": str(d["domain_arn"])} if d.get("domain_arn") else {})}   # D-188: optional

    def push_os_auth(self, ip) -> None:
        """The external domain's user and password as a mode-600 file in the state directory's keys/ and on the
        controller (HOME/keys/os-basic-auth.json); its content is never printed or logged."""
        auth = getattr(self, "_os_auth", None)
        if not auth:
            return
        f = self.state / "keys" / "os-basic-auth.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(auth, fh)
        os.chmod(f, 0o600)
        self.scp(ip, f, HOME + "/keys/os-basic-auth.json")
        self.ssh(ip, "ch" + "mod 600 %s/keys/os-basic-auth.json" % HOME)

    # ------------------------------------------------------------ preflight
    def preflight(self, topology):
        for tool in ("aws", "ssh", "scp", "tar", "curl"):
            if subprocess.run(["which", tool], capture_output=True).returncode:
                raise SystemExit("missing tool: " + tool)
        ec2 = self.sess.client("ec2")
        az = {z["ZoneId"]: z["ZoneName"] for z in ec2.describe_availability_zones()["AvailabilityZones"]}
        if self.a.az_id not in az:
            raise SystemExit("AZ ID %s not in %s" % (self.a.az_id, self.region))
        if self.a.subnet:
            subnet = self.a.subnet
        else:
            s = ec2.describe_subnets(Filters=[{"Name": "availability-zone-id", "Values": [self.a.az_id]},
                                              {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
            if not s:
                raise SystemExit("no default subnet in %s; pass --subnet" % self.a.az_id)
            subnet = s[0]["SubnetId"]
        self.subnets = self.placement_subnets(ec2, az, subnet)
        topo = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))[topology]
        q = self.sess.client("service-quotas").get_service_quota(ServiceCode="ec2", QuotaCode=VCPU_QUOTA)
        instances = [i for r in ec2.get_paginator("describe_instances").paginate(Filters=[
                     {"Name": "instance-state-name", "Values": ["pending", "running"]}])
                     for res in r["Reservations"] for i in res["Instances"]]
        own = {"obench-%s-ctl" % self.cid, "obench-%s-mcbuild" % self.cid}
        used, n_inst, skipped = vcpu_in_use(instances, own)
        spec = yaml.safe_load(open(ROOT / self.a.spec))
        v = vcpu_check(topo, len(concurrent_stacks(spec)), q["Quota"]["Value"], used, n_inst, self.a.keep_free_vcpu,
                       of_total=len(spec_stacks(spec)))
        log("preflight: account ok, AZ %s = %s, subnet %s" % (self.a.az_id, az[self.a.az_id], subnet))
        for name, vcpu in skipped:
            log("preflight: %s (%d vCPU) is this deployment's own and already in the need, not counted as in use"
                % (name, vcpu))
        for line in v["lines"]:
            log("preflight: " + line)
        if not v["ok"]:
            raise SystemExit(v["error"])
        self.eip_preflight(ec2)
        return subnet

    def placement_subnets(self, ec2, az: dict, subnet: str) -> dict:
        """D-115: AZ ID -> subnet for every AZ ID of the spec's `placements`: --placement-subnet AZID=SUBNET, else the
        default subnet of that AZ ID; the controller's subnet serves its own AZ ID. Each subnet must be in its AZ ID.
        Empty when the spec has no `placements`."""
        from obench.campaign.spec import placement_of
        spec = yaml.safe_load(open(ROOT / self.a.spec))
        zones = sorted(set(placement_of(spec).values()))
        if not zones:
            if self.a.placement_subnet:
                raise SystemExit("--placement-subnet given, but the spec has no placements")
            return {}
        given = {}
        for x in self.a.placement_subnet:
            k, _, v = x.partition("=")
            if not k or not v:
                raise SystemExit("--placement-subnet %s: expected AZID=SUBNET" % x)
            given[k] = v
        unknown = sorted(set(given) - set(zones))
        if unknown:
            raise SystemExit("--placement-subnet for AZ IDs the spec does not place: %s" % ", ".join(unknown))
        out = {}
        for z in zones:
            if z not in az:
                raise SystemExit("placements: AZ ID %s not in %s" % (z, self.region))
            sid = given.get(z) or (subnet if z == self.a.az_id else None)
            if not sid:
                s = ec2.describe_subnets(Filters=[{"Name": "availability-zone-id", "Values": [z]},
                                                  {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
                if not s:
                    raise SystemExit("no default subnet in %s; pass --placement-subnet %s=SUBNET" % (z, z))
                sid = s[0]["SubnetId"]
            got = ec2.describe_subnets(SubnetIds=[sid])["Subnets"][0]["AvailabilityZoneId"]
            if got != z:
                raise SystemExit("subnet %s is in %s, not %s" % (sid, got, z))
            out[z] = sid
            log("preflight: placement %s -> subnet %s" % (z, sid))
        return out

    def eip_wanted(self) -> list:
        """The Elastic IPs `up` allocates, [(what, Name tag)]: the controller's (base stack) and, when the dashboard
        app is built here, the temporary build host's (infra/mission-control/builder.sh), which is allocated while
        the controller's is held. Benchmark stacks allocate none."""
        out = [("controller", "obench-%s-ctl" % self.cid)]
        builds = not self.a.app and (self.a.mc != "hub" or not self.hub_exists())
        if builds:
            out.append(("dashboard build host", "obench-%s-mcbuild" % self.cid))
        return out

    def eip_preflight(self, ec2) -> dict:
        q = self.sess.client("service-quotas").get_service_quota(ServiceCode="ec2", QuotaCode=EIP_QUOTA)
        addrs = ec2.describe_addresses()["Addresses"]
        names = {t["Value"] for a in addrs for t in a.get("Tags") or [] if t.get("Key") == "Name"}
        v = eip_check(q["Quota"]["Value"], len(addrs), self.eip_wanted(), names)
        for line in v["lines"]:
            log("preflight: " + line)
        if not v["ok"]:
            raise SystemExit(v["error"])
        return v

    # ------------------------------------------------------------ CloudFormation helpers
    def stack_outputs(self, name):
        cf = self.sess.client("cloudformation")
        s = cf.describe_stacks(StackName=name)["Stacks"][0]
        return {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}

    def deploy_stack(self, name, template, params):
        run(["aws", "cloudformation", "deploy", "--stack-name", name, "--template-file", str(template),
             "--no-fail-on-empty-changeset", "--parameter-overrides"] + ["%s=%s" % kv for kv in params.items()] +
            ["--tags", "Project=obench", "TTL=" + self.a.ttl, "Run=" + self.cid] + self.cli(),
            stdout=subprocess.DEVNULL)
        return self.stack_outputs(name)

    # ------------------------------------------------------------ SSH to the controller
    def ssh_base(self, ip):
        # OBENCH_SSH_PROXY: an SSH ProxyCommand (for example through a host in the same VPC) when the controller's
        # public address is not reachable from the operator's network
        px = ["-o", "ProxyCommand=%s" % os.environ["OBENCH_SSH_PROXY"]] if os.environ.get("OBENCH_SSH_PROXY") else []
        return ["-F", "/dev/null", "-i", str(self.key), "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=%s" % (self.state / "known_hosts")] + px

    def ssh(self, ip, cmd, stdin=None, check=True, timeout=3600):
        log("ssh controller: " + cmd[:160])
        return subprocess.run(["ssh"] + self.ssh_base(ip) + ["ubuntu@" + ip, cmd], input=stdin, text=True,
                              check=check, timeout=timeout)

    def scp(self, ip, src, dst):
        run(["scp"] + self.ssh_base(ip) + [str(src), "ubuntu@%s:%s" % (ip, dst)])

    def wait_ssh(self, ip):
        for _ in range(60):
            r = subprocess.run(["ssh"] + self.ssh_base(ip) + ["ubuntu@" + ip, "cloud-init status --wait >/dev/null 2>&1; echo ready"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if "ready" in r.stdout:
                return
            time.sleep(10)
        raise SystemExit("controller not reachable over SSH")

    # ------------------------------------------------------------ up
    def bindings(self, base, subnet, ssh_cidrs):
        ip = base["ControllerIp"]
        return {
            "campaign_id": self.cid, "owner": self.a.owner, "region": self.region, "home": HOME,
            "src": HOME + "/src", "python": HOME + "/venv/bin/python", "key_dir": HOME + "/keys",
            "key_dir_local": str(self.state / "keys"),
            "mirror": "s3://%s/runs/%s/" % (base["DataBucket"], self.cid),
            "status_s3": "s3://%s/runs/%s/status/" % (base["DataBucket"], self.cid),
            "ttl": self.a.ttl, "infra_retries": 1, "auto_resumes": 1,
            "ssh_cidrs": sorted(set(ssh_cidrs + [ip + "/32"])),
            "controller": {"account": "a", "instance_type": self.a.controller_type, "usd_per_h": 0.1445,
                           "root_gb": 60, "ttl": self.a.ttl, "eip": ip,
                           "eip_allocation": base["ControllerIpAllocation"], "ssh_from": ssh_cidrs,
                           "created": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
            "accounts": {"a": {"account_id": self.account, "profile": None, "bucket": base["DataBucket"],
                               "data_bucket": base["DataBucket"], "subnet": subnet, "reserve_vcpu": 4,
                               **({"subnets": self.subnets} if getattr(self, "subnets", None) else {})}},
            "stacks": {s: {"run_id": "%s%s" % (self.cid, s.lower()), "prefer": ["a"],
                           **({"az_id": self.placement[s]} if s in self.placement else {})}
                       for s in self.stack_names()},
            **self.mc_bindings(),
            **({"os": self.ext_os} if getattr(self, "ext_os", None) else {}),
            **({"mc_hub_region": self.hub_reg} if self.a.mc == "hub" and self.hub_reg != self.region else {}),
        }

    def mc_bindings(self) -> dict:
        """The Mission Control part of the bindings: `mc_hub` when the deployment feeds the hub, and with --controls
        true `commands_s3`, the prefix the dashboard's commands for the engine's campaign are queued under (the
        engine reads S3 commands only when its bindings name it)."""
        name = yaml.safe_load(open(ROOT / self.a.spec))["name"]
        out = {"mc_hub": self.a.mc == "hub"}
        if self.a.controls == "true":
            if self.a.mc == "hub":
                out["commands_s3"] = "s3://%s-%s/commands/%s/" % (HUB, self.account, campaign_key(self.cid, name))
            else:
                out["commands_s3"] = "s3://obench-mc-%s-%s/commands/%s/" % (self.cid, self.account, name)
        return out

    def stack_exists(self, name) -> bool:
        cf = self.sess.client("cloudformation")
        try:
            cf.describe_stacks(StackName=name)
            return True
        except cf.exceptions.ClientError as e:
            if "does not exist" in str(e):
                return False
            raise

    def hub_region(self) -> str | None:
        """The region of the account's hub bucket, or None when the account has no hub. (S3 answers the bucket's
        location from any region.)"""
        try:
            loc = self.sess.client("s3").get_bucket_location(Bucket="%s-%s" % (HUB, self.account))
        except Exception as e:  # noqa: BLE001  only not-found means no hub; any other error is raised
            if ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code") in ("NoSuchBucket", "404",
                                                                                          "NotFound"):
                return None
            raise
        return loc.get("LocationConstraint") or "us-east-1"    # us-east-1 has no location constraint

    def hub_preflight(self):
        """There is one hub per account (its bucket and role names carry the account, not the region): a hub in
        another region than this deployment is used in its own region (D-171; its stack, secret and allowlist are
        changed there), never created again here. Refuse a deployment id whose ended runs the hub keeps (its index
        file is final): their documents would be replaced. mc-hub.sh forget removes them."""
        if self.a.mc != "hub":
            return
        self._hub_reg = self.hub_region() or self.region
        if self.hub_reg != self.region:
            log("Mission Control: the account's hub %s is in %s; this deployment is in %s and attaches to it there"
                % (HUB, self.hub_reg, self.region))
        if not self.hub_exists():
            return
        s3 = self.hub_sess().client("s3")
        try:
            d = json.loads(s3.get_object(Bucket="%s-%s" % (HUB, self.account),
                                         Key="data/index/%s.json" % self.cid)["Body"].read())
        except s3.exceptions.NoSuchKey:
            return
        if d.get("final"):
            raise SystemExit("the Mission Control hub keeps ended runs of a deployment named %s: choose another "
                             "--campaign-id, or remove them with deploy/mc-hub.sh forget --deployment %s --confirm %s"
                             % (self.cid, self.cid, self.cid))

    @property
    def placement(self) -> dict:
        from obench.campaign.spec import placement_of
        return placement_of(yaml.safe_load(open(ROOT / self.a.spec)))

    def stack_names(self):
        return spec_stacks(yaml.safe_load(open(ROOT / self.a.spec)))

    def up(self):
        spec = yaml.safe_load(open(ROOT / self.a.spec))
        unbuilt = unbuilt_pins(spec["dataset"])
        if unbuilt:
            raise SystemExit("%s: %s not built yet: run tools/regen/build-datasets.sh, commit samples/v5/ and paste the "
                             "printed pins (D-123)" % (self.a.spec, ", ".join(unbuilt)))
        chk = dataset_check(self.a.spec, self.a.dataset_root, s3=self.sess.client("s3"))
        if not chk["ok"]:
            raise SystemExit("%s: dataset preflight failed at %s: %s" % (self.a.spec, self.a.dataset_root, "; ".join(
                "%s: %s" % (v["name"], ", ".join(v["problems"])) for v in chk["datasets"] if not v["ok"])))
        log("dataset preflight: %s" % ", ".join("%s %s... (%d files)" % (v["name"], v["manifest_sha256"][:12],
                                                                         v["files"]) for v in chk["datasets"]))
        cidrs = []
        for c in self.a.ssh_cidr:
            n = ipaddress.ip_network(c, strict=True)
            if n.version != 4 or n.prefixlen < 24:
                raise SystemExit("refusing SSH CIDR %s (IPv4 /24 or narrower)" % c)
            cidrs.append(str(n))
        self.ext_os = self.os_external(spec)
        if self.a.mc == "hub":
            self._hub_reg = self.hub_region() or self.region
        subnet = self.preflight(spec.get("topology", "headline"))
        self.hub_preflight()
        log("[1/7] base stack (data bucket, controller address)")
        base = self.deploy_stack("obench-%s-base" % self.cid, ROOT / "infra" / "campaign" / "base.yaml",
                                 {"CampaignId": self.cid, "Ttl": self.a.ttl})
        b = self.bindings(base, subnet, cidrs)
        if self.bpath.exists():          # keep the first creation time across reruns
            b["controller"]["created"] = yaml.safe_load(open(self.bpath))["controller"].get("created")
        (self.state / "keys").mkdir(exist_ok=True)
        self.bpath.write_text(yaml.safe_dump(b, sort_keys=False))
        os.chmod(self.bpath, 0o600)
        ip = base["ControllerIp"]
        log("[2/7] controller (role, security group, key, instance)")
        out = provision.up(b, self.a.profile, {})
        log("controller %s at %s" % (out["instance"], ip))
        self.wait_ssh(ip)
        log("[3/7] code, bindings and bootstrap")
        tgz = self.state / "src.tgz"
        files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
        with tarfile.open(tgz, "w:gz") as tf:
            for f in files.decode().split("\0"):
                if f and (ROOT / f).is_file():
                    tf.add(ROOT / f, arcname=f)
        self.ssh(ip, "sudo mkdir -p %s && sudo chown ubuntu:ubuntu %s && mkdir -p %s/src %s/keys" % (HOME, HOME, HOME, HOME))
        self.scp(ip, tgz, HOME + "/src.tgz")
        self.scp(ip, self.bpath, HOME + "/bindings.yaml")
        self.push_os_auth(ip)
        self.ssh(ip, "cd %s && rm -rf src && mkdir src && tar -xzf src.tgz -C src && chmod 600 bindings.yaml && "
                     "SPEC=%s bash src/infra/campaign/controller-bootstrap.sh > bootstrap.log 2>&1; tail -1 bootstrap.log"
                 % (HOME, shlex.quote(self.a.spec)))
        log("[4/7] dataset copy with the manifest check")
        ds = spec["dataset"]
        for t, pfx in ds["tiers"].items():
            # every tier from its own prefix under the dataset root (same relative layout as the spec's tiers)
            src = "%s/%s/" % (self.a.dataset_root.rstrip("/"), pfx.strip("/"))
            pinned = tier_pin(ds, t)
            self.ssh(ip, "cd %s/src/harness && %s/venv/bin/python -m obench.campaign.dscopy --src %s --dst s3://%s/%s/ %s"
                     " > %s/logs/dscopy-%s.log 2>&1; rc=$?; tail -3 %s/logs/dscopy-%s.log; exit $rc" % (
                         HOME, HOME, shlex.quote(src), base["DataBucket"], pfx.strip("/"),
                         ("--pinned " + pinned) if pinned else "", HOME, t, HOME, t))
        for t, pb in (ds.get("prebuilt") or {}).items():       # D-118: the pre-built OS-OPT bodies a tier loads
            src = "%s/%s/" % (self.a.dataset_root.rstrip("/"), pb["prefix"].strip("/"))
            self.ssh(ip, "cd %s/src/harness && %s/venv/bin/python -m obench.campaign.dscopy --src %s --dst s3://%s/%s/ "
                         "--pinned %s --workers 32 > %s/logs/dscopy-%s-prebuilt.log 2>&1; rc=$?; "
                         "tail -3 %s/logs/dscopy-%s-prebuilt.log; exit $rc" % (
                             HOME, HOME, shlex.quote(src), base["DataBucket"], pb["prefix"].strip("/"),
                             pb["manifest_sha256"], HOME, t, HOME, t))
        for name, smp in (ds.get("samples") or {}).items():     # small datasets the plans read (e.g. COMPAT G-15)
            # `source` (optional) is where the sample is read from when it differs from where the plans read it
            src = "%s/%s/" % (self.a.dataset_root.rstrip("/"), (smp.get("source") or smp["prefix"]).strip("/"))
            self.ssh(ip, "cd %s/src/harness && %s/venv/bin/python -m obench.campaign.dscopy --src %s --dst s3://%s/%s/ "
                         "--pinned %s > %s/logs/dscopy-%s.log 2>&1; rc=$?; tail -3 %s/logs/dscopy-%s.log; exit $rc" % (
                             HOME, HOME, shlex.quote(src), base["DataBucket"], smp["prefix"].strip("/"),
                             smp["manifest_sha256"], HOME, name, HOME, name))
        log("[5/7] Mission Control (%s)" % ("the account's hub %s" % HUB if self.a.mc == "hub" else "own stack"))
        if self.a.mc == "hub":
            url = self.mc_hub_attach(subnet, cidrs, ip, out["instance"])
        else:
            url = self.mc_own(subnet, cidrs, ip, out["instance"])
        if self.a.no_start:
            log("[6/7] engine not started (--no-start)")
        else:
            log("[6/7] start the campaign engine (%s)" % self.a.spec)
            self.ssh(ip, "sudo systemctl enable --now obench-campaign.service && sleep 20 && systemctl is-active "
                         "obench-campaign.service")
        mco = self.hub_outputs() if self.a.mc == "hub" else self.stack_outputs("obench-mc-%s" % self.cid)
        log("[7/7] UP=ok")
        print("Dashboard: %s (user %s)" % (url, mco["User"]))
        print("Password: run %s%s" % (mco["PasswordCommand"], (" --profile " + self.a.profile) if self.a.profile else ""))
        print("Engine status without the dashboard: ssh -i %s ubuntu@%s cat %s/www/campaign-status.json" % (self.key, ip, HOME))

    def mc_hub_attach(self, subnet, cidrs, ip, instance) -> str:
        """deploy/mc-hub.sh attach: the hub is created when missing (with the app, built here unless --app), else
        its own app is reused. Returns the dashboard URL with this deployment's campaign selected."""
        exists = self.hub_exists()
        app = self.a.app or (None if exists else self.build_app(subnet, cidrs, ip, instance))
        cmd = ["bash", str(ROOT / "deploy" / "mc-hub.sh"), "attach", "--deployment", self.cid,
               "--ssh-key", str(self.key), "--ssh-host", "ubuntu@" + ip, "--known-hosts", str(self.state / "known_hosts"),
               "--bindings-remote", HOME + "/bindings.yaml", "--python-remote", HOME + "/venv/bin/python",
               "--region", self.hub_reg]
        if app:
            cmd += ["--app", app]
        if not exists:
            cmd += ["--controls", self.a.controls]
        for c in self.a.allow_cidr:
            cmd += ["--allow-cidr", c]
        if not self.a.allow_cidr:
            log("note: no --allow-cidr: this deployment adds only its controller to the hub's allowlist, so unless the "
                "hub already lists your address the dashboard is reachable only from the attached controllers; add "
                "yours with deploy/mc-hub.sh allow --add <your /32> --ssh-key %s --ssh-host ubuntu@%s --known-hosts %s"
                " --region %s%s" % (self.key, ip, self.state / "known_hosts", self.hub_reg,
                                    (" --profile " + self.a.profile) if self.a.profile else ""))
        if self.a.profile:
            cmd += ["--profile", self.a.profile]
        run(cmd)
        if exists and self.a.controls == "true":
            p = {x["ParameterKey"]: x.get("ParameterValue") for x in self.hub_sess().client("cloudformation").describe_stacks(
                StackName=HUB)["Stacks"][0].get("Parameters", [])}
            if p.get("ControlsEnabled") != "true":
                log("WARNING: the hub's run controls are off (ControlsEnabled=false): this engine reads the hub's "
                    "commands, but the dashboard refuses them until the hub is updated with deploy/mc-hub.sh attach "
                    "--controls true")
        name = yaml.safe_load(open(ROOT / self.a.spec))["name"]
        return self.hub_outputs()["Url"] + "#c=" + campaign_key(self.cid, name)

    def mc_own(self, subnet, cidrs, ip, instance) -> str:
        """A Mission Control stack for this deployment alone (--mc own)."""
        app = self.a.app or self.build_app(subnet, cidrs, ip, instance)
        allow = sorted(set([ip + "/32"] + list(self.a.allow_cidr)))
        mc = ["bash", str(ROOT / "deploy" / "mc-up.sh"), "--campaign-id", self.cid, "--ttl", self.a.ttl, "--app", app,
              "--ssh-key", str(self.key), "--ssh-host", "ubuntu@" + ip, "--known-hosts", str(self.state / "known_hosts"),
              "--bindings-remote", HOME + "/bindings.yaml", "--python-remote", HOME + "/venv/bin/python",
              "--region", self.region, "--state", str(self.state), "--controls", self.a.controls]
        for c in allow:
            mc += ["--allow-cidr", c]
        if self.a.profile:
            mc += ["--profile", self.a.profile]
        run(mc)
        return self.stack_outputs("obench-mc-%s" % self.cid)["Url"]

    def build_app(self, subnet, cidrs, ctl_ip, ctl_instance):
        """Build the app on a temporary build host, reached through the controller (same VPC): a new host's public
        address is not always reachable from the operator network, the controller's Elastic IP is."""
        bstate = self.state / "builder"
        name = "obench-%s-mcbuild" % self.cid
        priv = self.sess.client("ec2").describe_instances(InstanceIds=[ctl_instance])["Reservations"][0][
            "Instances"][0]["PrivateIpAddress"]
        cmd = ["bash", str(ROOT / "infra" / "mission-control" / "builder.sh"), "up", "--name", name, "--subnet", subnet,
               "--state", str(bstate), "--ttl", self.a.ttl, "--region", self.region, "--ssh-cidr", priv + "/32",
               "--jump", "ubuntu@" + ctl_ip, "--jump-key", str(self.key),
               "--jump-known-hosts", str(self.state / "known_hosts")]
        for c in cidrs:
            cmd += ["--ssh-cidr", c]
        if os.environ.get("OBENCH_SSH_PROXY"):
            # the operator cannot reach the new controller's address either, so the controller is no jump host here:
            # go through the operator's proxy to the build host's public address (the proxy's address is a --ssh-cidr)
            cmd += ["--proxy", os.environ["OBENCH_SSH_PROXY"]]
        if self.a.profile:
            cmd += ["--profile", self.a.profile]
        try:                          # a build host that never became reachable is torn down too
            run(cmd)
            run(["bash", str(ROOT / "infra" / "mission-control" / "build.sh"), "--state", str(bstate), "--out",
                 str(self.state / "build")])
        finally:
            self.builder_down()
        return str(self.state / "build" / "app-dist.tgz")

    def builder_down(self):
        bstate = self.state / "builder"
        if (bstate / "builder.env").exists():
            run(["bash", str(ROOT / "infra" / "mission-control" / "builder.sh"), "down", "--state", str(bstate),
                 "--region", self.region] + (["--profile", self.a.profile] if self.a.profile else []))

    # ------------------------------------------------------------ down
    def empty_bucket(self, name, s3=None):
        s3 = s3 or self.sess.client("s3")
        try:
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=name):
                objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                for i in range(0, len(objs), 1000):
                    s3.delete_objects(Bucket=name, Delete={"Objects": objs[i:i + 1000], "Quiet": True})
        except s3.exceptions.NoSuchBucket:
            pass

    def delete_stack(self, name):
        cf = self.sess.client("cloudformation")
        try:
            cf.describe_stacks(StackName=name)
        except cf.exceptions.ClientError as e:
            if "does not exist" in str(e):
                return
            raise
        cf.delete_stack(StackName=name)
        cf.get_waiter("stack_delete_complete").wait(StackName=name, WaiterConfig={"Delay": 15, "MaxAttempts": 120})

    def hub_object(self, key):
        """The body of an object in the hub bucket, or None when it does not exist."""
        try:
            return self.hub_sess().client("s3").get_object(Bucket="%s-%s" % (HUB, self.account), Key=key)["Body"].read()
        except Exception as e:  # noqa: BLE001  only not-found means absent; any other error is raised
            if ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return None
            raise

    def hub_attached(self, b, ip) -> bool:
        """Whether `down` detaches this deployment from the hub (deploy/mc-hub.sh detach): the hub stack exists and
        this deployment was attached to it, i.e. the hub's kept allowlist (admin/allowlist.txt) has its controller's
        entry, or the hub has a live (not final) index file for it (written by the publisher that attach or backfill
        installed, also for a controller made before the hub). `mc_hub` in the bindings is written in the first step
        of `up`, before the hub is created or the controller attached, so it proves neither; it only decides whether
        a skipped detach is logged."""
        why = None
        if not self.hub_exists():
            why = "the hub %s does not exist" % HUB
        else:
            try:
                lst = self.hub_object("admin/allowlist.txt")
                idx = self.hub_object("data/index/%s.json" % self.cid)
            except Exception as e:  # noqa: BLE001  cannot tell: detach decides (and reports) when the bindings name the hub
                log("WARNING: cannot read the hub bucket (%s: %s)" % (type(e).__name__, str(e)[:200]))
                return bool((b or {}).get("mc_hub"))
            for line in (lst or b"").decode().splitlines():
                body, _, note = line.partition("#")
                w = note.split()
                if w[:1] == ["controller"] and (w[1:2] == [self.cid] or (ip and body.strip() == ip + "/32"
                                                                          and len(w) == 1)):
                    return True
            if idx is not None and not json.loads(idx).get("final"):
                return True
            why = "the hub has no allowlist entry for this controller and no live index file for %s" % self.cid
        if (b or {}).get("mc_hub"):
            log("Mission Control: nothing to detach (%s): this deployment was never attached, or the hub was removed"
                % why)
        return False

    def mc_hub_detach(self, ip, reachable):
        """deploy/mc-hub.sh detach: the final publish (every campaign ended, frozen in the hub), the hub publisher
        stopped, the controller's allowlist entry removed and the denial proven from it. The hub stays."""
        if not (ip and reachable and self.key.exists()):
            log("WARNING: the controller is not reachable: no final publish into the hub (its campaigns show as stale), "
                "and its allowlist entry %s/32 stays until removed with deploy/mc-hub.sh allow --remove %s/32 "
                "--ssh-host <another attached controller> ..." % (ip or "-", ip or "-"))
            return
        cmd = ["bash", str(ROOT / "deploy" / "mc-hub.sh"), "detach", "--deployment", self.cid,
               "--ssh-key", str(self.key), "--ssh-host", "ubuntu@" + ip, "--known-hosts", str(self.state / "known_hosts"),
               "--bindings-remote", HOME + "/bindings.yaml", "--python-remote", HOME + "/venv/bin/python",
               "--region", self.hub_reg] + (["--profile", self.a.profile] if self.a.profile else [])
        try:
            run(cmd)
        except subprocess.CalledProcessError:
            raise SystemExit("detaching from the Mission Control hub failed; the controller is kept so it can be "
                             "retried (deploy/down.sh again continues from here)")

    def down(self):
        b = yaml.safe_load(open(self.bpath)) if self.bpath.exists() else None
        reachable = False
        ip = None
        try:
            ip = self.stack_outputs("obench-%s-base" % self.cid)["ControllerIp"]
        except Exception:  # noqa: BLE001
            pass
        hub = self.hub_attached(b, ip)
        if ip and self.key.exists():
            log("[1/5] stop the engine%s; tear down every stack the engine deployed"
                % ("" if hub else " and the publisher"))
            r = self.ssh(ip, "true", check=False, timeout=60)
            reachable = r.returncode == 0
            if reachable:
                # a hub publisher keeps publishing during the teardown; its final publish follows in step 2
                self.ssh(ip, "sudo systemctl disable --now obench-campaign.service %sobench-campaign-page.service "
                             "2>/dev/null; true" % ("" if hub else "obench-mc-publisher.service "))
                rc = self.ssh(ip, "cd %s/src/harness && rc=0; %s; exit $rc" % (HOME, stacks_loop(
                    "%s/venv/bin/python -m obench.env teardown --env $e --force --confirm $r; "
                    "%s/venv/bin/python -m obench.env verify --env $e || rc=4;" % (HOME, HOME))),
                    check=False, timeout=5400).returncode
                if rc != 0:
                    raise SystemExit("stack teardown not verified (rc=%d); controller kept for inspection" % rc)
        log("[2/5] Mission Control")
        self.builder_down()           # left by an up that stopped while building the app
        if hub:
            self.mc_hub_detach(ip, reachable)
        try:
            mco = self.stack_outputs("obench-mc-%s" % self.cid)
            self.empty_bucket(mco["Bucket"])
        except Exception:  # noqa: BLE001
            mco = None
        self.delete_stack("obench-mc-%s" % self.cid)
        sm = self.sess.client("secretsmanager")
        try:
            sm.delete_secret(SecretId="obench-mc-%s-basic" % self.cid, ForceDeleteWithoutRecovery=True)
        except sm.exceptions.ResourceNotFoundException:
            pass
        log("[3/5] controller")
        others = dict(x.split("=", 1) for x in self.a.account_profile)
        if b:
            for k in b.get("accounts") or {}:
                if k != (b.get("controller") or {}).get("account", "a") and k not in others:
                    raise SystemExit("account %s was added: pass --account-profile %s=<profile> so it is removed too"
                                     % (k, k))
            log(json.dumps(provision.down(b, self.a.profile, others)))
            for k, prof in others.items():
                bk = (b["accounts"].get(k) or {}).get("data_bucket")
                if bk:
                    s3o = boto3.Session(profile_name=prof, region_name=self.region).client("s3")
                    self.empty_bucket(bk, s3o)
                    try:
                        s3o.delete_bucket(Bucket=bk)
                    except s3o.exceptions.NoSuchBucket:
                        pass
        log("[4/5] base stack")
        try:
            self.empty_bucket(self.stack_outputs("obench-%s-base" % self.cid)["DataBucket"])
        except Exception:  # noqa: BLE001
            pass
        self.delete_stack("obench-%s-base" % self.cid)
        log("[5/5] verify empty")
        rc = self.verify_empty()
        for k, prof in others.items():
            rc = max(rc, self.verify_empty(boto3.Session(profile_name=prof, region_name=self.region), "-" + k))
        if rc == 0:
            log("DOWN=ok verified empty")
        return rc

    # ------------------------------------------------------------ start
    def controller_address(self) -> str:
        """The controller's Elastic IP: from the bindings in the state directory, else the base stack's output."""
        b = yaml.safe_load(open(self.bpath)) if self.bpath.exists() else None
        ip = ((b or {}).get("controller") or {}).get("eip")
        if not ip:
            try:
                ip = self.stack_outputs("obench-%s-base" % self.cid)["ControllerIp"]
            except Exception:  # noqa: BLE001
                ip = None
        if not ip:
            raise SystemExit("no controller address for %s in %s or the base stack" % (self.cid, self.bpath))
        return ip

    def start(self, stacks, poll_s=10.0, timeout_s=1200) -> dict:
        every = list(stacks) == ["all"]
        for r in [] if every else stacks:
            if not RUN_ID.match(r):
                raise SystemExit("--stacks: %r is not a stack run id" % r)
        ec2 = self.sess.client("ec2")
        name = provision.CTL % self.cid
        ip = self.controller_address()
        t_end = time.time() + timeout_s

        def find():
            ex = ec2.describe_instances(Filters=[{"Name": "tag:Name", "Values": [name]}, {
                "Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
            return [i for r in ex["Reservations"] for i in r["Instances"]]
        found = find()
        if len(found) != 1:
            raise SystemExit("controller %s: %d live instances (%s); deploy/up.sh creates it" % (
                name, len(found), ", ".join(i["InstanceId"] for i in found) or "none"))
        iid = found[0]["InstanceId"]
        started = False
        while True:
            st = found[0]["State"]["Name"]
            if st == "stopped" and not started:
                log("[1/3] start the controller %s" % iid)
                ec2.start_instances(InstanceIds=[iid])
                started = True
            elif st == "running":
                break
            if time.time() > t_end:
                raise SystemExit("controller %s still %s after %d s" % (iid, st, timeout_s))
            time.sleep(poll_s)
            found = [i for i in find() if i["InstanceId"] == iid] or found
        if not started:
            log("[1/3] controller %s already running" % iid)
        while True:
            s = ec2.describe_instance_status(InstanceIds=[iid], IncludeAllInstances=True)["InstanceStatuses"]
            ok = [x for x in s if (x.get("InstanceStatus") or {}).get("Status") == "ok"
                  and (x.get("SystemStatus") or {}).get("Status") == "ok"]
            if ok:
                break
            if time.time() > t_end:
                raise SystemExit("controller %s: status checks not ok after %d s" % (iid, timeout_s))
            time.sleep(poll_s)
        have = found[0].get("PublicIpAddress")
        if have != ip:
            raise SystemExit("controller %s has address %s, not its Elastic IP %s" % (iid, have, ip))
        log("[2/3] controller %s at %s: wait for SSH" % (iid, ip))
        self.wait_ssh(ip)
        if every:
            # D-341: every stack of the controller that is not torn down, the added campaigns' new stacks included
            r = self.ssh_out(ip, stacks_list_cmd())
            if r.returncode:
                raise SystemExit("listing the controller's stacks failed: %s" % (r.stderr or "")[-300:])
            stacks = [x for x in r.stdout.split() if x]
            bad = [x for x in stacks if not RUN_ID.match(x)]
            if bad:
                raise SystemExit("the controller lists stack directories that are not run ids: %s" % bad)
            log("--stacks all: %s" % (", ".join(stacks) or "none"))
        log("[3/3] stacks: %s" % (", ".join(stacks) or "none listed"))
        for r in stacks:
            e = "%s/stacks/%s/env.json" % (HOME, r)
            self.ssh(ip, "test -f %s || { echo 'no %s on the controller'; exit 3; }; cd %s/src/harness && "
                         "%s/venv/bin/python -m obench.env start --env %s" % (e, e, HOME, HOME, e), timeout=1800)
        log("START=ok")
        return {"controller": iid, "started": started, "ip": ip, "stacks": list(stacks)}

    # ------------------------------------------------------------ campaign-add
    def ssh_out(self, ip, cmd, timeout=120) -> subprocess.CompletedProcess:
        return subprocess.run(["ssh"] + self.ssh_base(ip) + ["ubuntu@" + ip, cmd], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)

    @staticmethod
    def git(*args, text=False) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(ROOT)] + list(args), capture_output=True, text=text)

    def tree_upload(self, ip, commit, spec) -> tuple:
        """--tree (D-173): `git archive` of `commit` unpacked into a staging directory on the controller; returns
        (staging directory, full commit, the spec's SHA-256 in that commit)."""
        r = self.git("rev-parse", "--verify", "%s^{commit}" % commit, text=True)
        if r.returncode or not re.match(r"^[0-9a-f]{40}$", r.stdout.strip()):
            raise SystemExit("--tree %s: not a commit of this checkout" % commit)
        full = r.stdout.strip()
        blob = self.git("show", "%s:%s" % (full, spec))
        if blob.returncode:
            raise SystemExit("--tree %s: the commit has no %s" % (full[:12], spec))
        name = str((yaml.safe_load(blob.stdout) or {}).get("name") or "")
        if not re.match(r"^[a-z0-9][a-z0-9-]{0,39}$", name):
            raise SystemExit("%s at %s: name %r is not a campaign id" % (spec, full[:12], name))
        tgz = self.state / ("tree-%s.tgz" % full[:12])
        if self.git("archive", "--format=tar.gz", "-o", str(tgz), full).returncode:
            raise SystemExit("git archive %s failed" % full[:12])
        stage = "%s/src-%s.new-%s" % (HOME, name, full[:12])
        rtgz = "%s/src-%s-%s.tgz" % (HOME, name, full[:12])
        self.scp(ip, tgz, rtgz)
        r = self.ssh_out(ip, "python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' %s && "
                             "mkdir %s && tar -xzf %s -C %s && rm -f %s && sha256sum %s/%s" % (
                                 stage, stage, rtgz, stage, rtgz, stage, shlex.quote(spec)), timeout=600)
        if r.returncode:
            raise SystemExit("unpacking %s on the controller failed: %s" % (full[:12], (r.stderr or "")[-300:]))
        return stage, full, (r.stdout.split() or [""])[0], hashlib.sha256(blob.stdout).hexdigest()

    def repo_text(self, rel, commit=None) -> bytes:
        """A file of this checkout, or of `commit` (--tree) when given."""
        if not commit:
            if not (ROOT / rel).is_file():
                raise SystemExit("%s: not in this checkout" % rel)
            return (ROOT / rel).read_bytes()
        r = self.git("show", "%s:%s" % (commit, rel))
        if r.returncode:
            raise SystemExit("--tree %s: the commit has no %s" % (commit, rel))
        return r.stdout

    def new_stacks_preflight(self, spec, doc, topos, new, keep_free=0) -> dict:
        """D-340: before anything is created for the stacks campaign-add deploys, as `up`'s preflight: vCPU and
        Elastic IP quotas against everything pending or running in the region (the controller and every other
        stack included), with the arithmetic printed, and the spec's datasets complete in the controller's data
        bucket (the copy `up` made; read-only). Stopped hosts of this deployment are listed, not counted."""
        b = yaml.safe_load(open(self.bpath)) if self.bpath.exists() else {}
        acct = ((b or {}).get("controller") or {}).get("account") or "a"
        a = ((b or {}).get("accounts") or {}).get(acct) or {}
        topo_name = doc.get("topology", "headline")
        if topo_name not in topos:
            raise SystemExit("%s: topology %s is not in infra/deploy/topologies.yaml" % (spec, topo_name))
        ec2 = self.sess.client("ec2")
        q = self.sess.client("service-quotas").get_service_quota(ServiceCode="ec2", QuotaCode=VCPU_QUOTA)
        instances = [i for r in ec2.get_paginator("describe_instances").paginate(Filters=[
                     {"Name": "instance-state-name", "Values": ["pending", "running"]}])
                     for res in r["Reservations"] for i in res["Instances"]]
        used, n_inst, _ = vcpu_in_use(instances, set())
        sub = {"jobs": [j for j in doc.get("jobs") or [] if j.get("kind") != "historical" and j.get("stack") in new]}
        reserve = int(a.get("reserve_vcpu") or 0)
        v = vcpu_check(topos[topo_name], len(concurrent_stacks(sub)), q["Quota"]["Value"], used, n_inst, keep_free,
                       of_total=len(new), extra=reserve,
                       extra_note="reserve_vcpu of account %s in the bindings, which the engine keeps free" % acct)
        stopped = [i for r in ec2.get_paginator("describe_instances").paginate(Filters=[
                   {"Name": "instance-state-name", "Values": ["stopped", "stopping"]},
                   {"Name": "tag:Run", "Values": [self.cid + "*"]}]) for res in r["Reservations"]
                   for i in res["Instances"]]
        svcpu = vcpu_in_use(stopped, set())[0]
        log("preflight: new stacks %s, topology %s" % (", ".join(new), topo_name))
        for line in v["lines"]:
            log("preflight: " + line)
        log("preflight: not counted: %d stopped instance(s) of this deployment, %d vCPU, which deploy/start.sh "
            "needs free when it starts them" % (len(stopped), svcpu))
        if not v["ok"]:
            raise SystemExit(v["error"])
        eq = self.sess.client("service-quotas").get_service_quota(ServiceCode="ec2", QuotaCode=EIP_QUOTA)
        addrs = ec2.describe_addresses()["Addresses"]
        names = {t["Value"] for x in addrs for t in x.get("Tags") or [] if t.get("Key") == "Name"}
        e = eip_check(eq["Quota"]["Value"], len(addrs), [], names)
        for line in e["lines"]:
            log("preflight: " + line + (" (a benchmark stack allocates no Elastic IP)" if "need" in line else ""))
        if not e["ok"]:
            raise SystemExit(e["error"])
        bucket = a.get("data_bucket")
        if not bucket:
            raise SystemExit("%s: no data_bucket for account %s: the datasets cannot be checked" % (self.bpath, acct))
        chk = dataset_check(spec, "s3://%s/" % bucket, s3=self.sess.client("s3"), doc=doc)
        if not chk["ok"]:
            raise SystemExit("%s: dataset preflight failed in the controller's data bucket: %s" % (spec, "; ".join(
                ["%s not built" % u for u in chk["unbuilt"]] +
                ["%s: %s" % (x["name"], ", ".join(x["problems"])) for x in chk["datasets"] if not x["ok"]])))
        log("preflight: datasets in the controller's data bucket: %s" % ", ".join(
            "%s %s... (%d files)" % (x["name"], x["manifest_sha256"][:12], x["files"]) for x in chk["datasets"]))
        return {"vcpu": v, "eip": e, "datasets": chk}

    def register_local(self, doc, new) -> None:
        """D-341: the new stacks' entries in the state directory's bindings too (atomic, the previous file kept), so
        a later command that pushes these bindings to the controller (account-add) keeps them."""
        from obench.campaign.instance import new_stack_entry, write_bindings
        if not self.bpath.exists():
            log("note: no %s: the new stacks are only in the controller's bindings" % self.bpath)
            return
        b = yaml.safe_load(open(self.bpath)) or {}
        st = b.setdefault("stacks", {})
        add = {lg: new_stack_entry(b, doc, lg) for lg in new}
        add = {lg: e for lg, e in add.items() if st.get(lg) != e}
        if not add:
            return
        st.update(add)
        bak = write_bindings(self.bpath, b, dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        log("state bindings %s: added %s (previous file kept as %s)" % (
            self.bpath, ", ".join("%s=%s" % (lg, e["run_id"]) for lg, e in add.items()), bak.name))

    def campaign_add(self, spec, stacks, hold=False, replace=False, ttl=None, wait_s=600, tree=None, new=(),
                     keep_free=0) -> int:
        """Add the campaign of `spec` to the running controller as its own engine instance (D-170); with `tree`, run
        it from its own code tree, `git archive` of that commit (D-173); with `new`, the instance deploys those
        stacks of the spec as kept stacks of the controller (D-340), after the preflight."""
        if not SPEC_REL.match(spec or ""):
            raise SystemExit("--spec %r: give campaigns/<name>.yaml" % spec)
        new = list(new or [])
        if not stacks and not new:
            raise SystemExit("give at least one --stack LOGICAL=RUN (or --new-stack LOGICAL)")
        for it in stacks:
            lg, sep, r = it.partition("=")
            if not sep or not LOGICAL.match(lg) or not RUN_ID.match(r):
                raise SystemExit("--stack %r: give LOGICAL=RUN, e.g. SA=<run id>" % it)
        for lg in new:
            if not LOGICAL.match(lg) or not RUN_ID.match(("%s%s" % (self.cid, lg)).lower()):
                raise SystemExit("--new-stack %r: give a stack name of the spec, e.g. SB (run id <deployment><name> "
                                 "of at most 12)" % lg)
        if len(set(new)) != len(new) or set(new) & {it.partition("=")[0] for it in stacks}:
            raise SystemExit("--new-stack %s: each stack once, and not also with --stack" % ", ".join(new))
        if ttl and not TTL_RX.match(ttl):
            raise SystemExit("--ttl %r: give a UTC time like 2027-01-20T00:00:00Z" % ttl)
        ip = self.controller_address()
        if new:
            commit = None
            if tree:
                r = self.git("rev-parse", "--verify", "%s^{commit}" % tree, text=True)
                if r.returncode:
                    raise SystemExit("--tree %s: not a commit of this checkout" % tree)
                commit = r.stdout.strip()
            doc = yaml.safe_load(self.repo_text(spec, commit))
            topos = yaml.safe_load(self.repo_text("infra/deploy/topologies.yaml", commit))
            log("[0/2] preflight for the new stacks %s (nothing is created before it passes)" % ", ".join(new))
            self.new_stacks_preflight(spec, doc, topos, new, keep_free=keep_free)
        stage = None
        if tree:
            log("[1/2] controller %s: git archive %s, unpacked beside the shared tree" % (ip, tree))
            stage, full, have, want = self.tree_upload(ip, tree, spec)
            src = stage
        else:
            local = ROOT / spec
            if not local.is_file():
                raise SystemExit("%s: not in this checkout" % spec)
            want = hashlib.sha256(local.read_bytes()).hexdigest()
            log("[1/2] controller %s: compare %s with its code tree" % (ip, spec))
            r = self.ssh_out(ip, "sha256sum %s/src/%s" % (HOME, shlex.quote(spec)))
            have = (r.stdout.split() or [""])[0] if r.returncode == 0 else ""
            src = HOME + "/src"
        if have != want:
            if stage:
                self.ssh_out(ip, "python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' "
                                 + stage)
            raise SystemExit("%s differs on the controller (%s, here %s): install the code tree that holds this spec "
                             "in %s/src first" % (spec, have[:12] or "missing", want[:12], HOME) if not stage else
                             "%s in the unpacked tree (%s) differs from commit %s (%s)" % (
                                 spec, have[:12] or "missing", tree, want[:12]))
        cmd = "cd %s/harness && %s/venv/bin/python -m obench.cli campaign add --bindings %s/bindings.yaml " \
              "--spec %s %s --wait-s %d" % (src, HOME, HOME, shlex.quote(spec),
                                           " ".join("--stack " + shlex.quote(x) for x in stacks), int(wait_s))
        cmd += "".join(" --new-stack " + shlex.quote(x) for x in new)
        cmd += (" --hold" if hold else "") + (" --replace" if replace else "") + \
            ((" --ttl " + shlex.quote(ttl)) if ttl else "") + \
            ((" --tree-from %s --tree-commit %s" % (stage, full)) if stage else "")
        log("[2/2] obench campaign add on the controller")
        r = self.ssh(ip, cmd, check=False, timeout=int(wait_s) + 300)
        rc = r.returncode if r is not None else 0
        if stage and rc:                 # a refused add leaves the staging tree: remove it (the instance's is moved)
            self.ssh_out(ip, "python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' " + stage)
        if new and rc == 0:
            self.register_local(doc, new)
        log("CAMPAIGN_ADD=%s (rc %s)" % ("ok" if rc == 0 else "fail", rc))
        return rc

    # ------------------------------------------------------------ os-update (D-343)
    def tools_upload(self, ip, commit) -> str:
        """`git archive` of `commit`, unpacked once on the controller in OS_UPDATE_TOOLS; -> that directory."""
        r = self.git("rev-parse", "--verify", "%s^{commit}" % commit, text=True)
        if r.returncode or not re.match(r"^[0-9a-f]{40}$", r.stdout.strip()):
            raise SystemExit("--tree %s: not a commit of this checkout" % commit)
        full = r.stdout.strip()
        if self.git("cat-file", "-e", "%s:harness/obench/swupdate.py" % full).returncode:
            raise SystemExit("--tree %s: the commit has no harness/obench/swupdate.py" % full[:12])
        d = OS_UPDATE_TOOLS % full[:12]
        tgz = self.state / ("tools-%s.tgz" % full[:12])
        if self.git("archive", "--format=tar.gz", "-o", str(tgz), full).returncode:
            raise SystemExit("git archive %s failed" % full[:12])
        self.ssh_out(ip, "mkdir -p %s/tools" % HOME)
        self.scp(ip, tgz, d + ".tgz")
        r = self.ssh_out(ip, "test -f %s/harness/obench/swupdate.py || { rm -rf %s.new && mkdir %s.new && tar -xzf "
                             "%s.tgz -C %s.new && mv %s.new %s; }; rm -f %s.tgz; test -f %s/harness/obench/swupdate.py"
                         % ((d,) * 9), timeout=600)
        if r.returncode:
            raise SystemExit("unpacking %s on the controller failed: %s" % (full[:12], (r.stderr or "")[-300:]))
        return d

    def os_update(self, stacks, to, tree, dry_run=False, parallel=False, status=False, timeout_h=6.0,
                  poll_s=60.0) -> int:
        """D-343: the service-software update of kept stacks (deploy/os-update.sh)."""
        from obench.swupdate import BUILD_RX
        if not stacks or any(not RUN_ID.match(r) for r in stacks) or len(set(stacks)) != len(stacks):
            raise SystemExit("--stacks %s: give the run ids of kept stacks, each once" % ",".join(stacks))
        ip = self.controller_address()
        if status:
            r = subprocess.run(["ssh"] + self.ssh_base(ip) + ["ubuntu@" + ip, "python3 - %s %s" % (
                HOME, " ".join(stacks))], input=OS_UPDATE_STATUS, capture_output=True, text=True, timeout=120)
            print(r.stdout, end="")
            return r.returncode
        if not BUILD_RX.match(to or ""):
            raise SystemExit("--to %r: give a service-software build like OpenSearch_3_9_R20261119-P2" % to)
        if not tree:
            raise SystemExit("--tree <commit> is required: the code that runs the update")
        if not 0 < float(timeout_h) <= 48 or not 1 <= float(poll_s) <= 600:
            raise SystemExit("--timeout-h %s --poll-s %s: give 0 < hours <= 48 and 1 <= seconds <= 600" % (
                timeout_h, poll_s))
        log("[1/3] controller %s: the code of %s" % (ip, tree))
        tools = self.tools_upload(ip, tree)
        py = "%s/venv/bin/python" % HOME
        todo = []
        log("[2/3] dry run of every stack (read-only): %s" % ", ".join(stacks))
        for r in stacks:
            e = "%s/stacks/%s/env.json" % (HOME, r)
            out = self.ssh_out(ip, "test -f %s || { echo 'no %s on the controller'; exit 3; }; cd %s/harness && %s -m "
                                   "obench.env software-update --env %s --to %s --home %s --dry-run" % (
                                       e, e, tools, py, e, shlex.quote(to), HOME), timeout=7200)
            print(out.stdout, end="")
            if out.returncode:
                print(out.stderr[-2000:], end="", file=sys.stderr)
                log("OS_UPDATE=refused (dry run of %s rc %s): nothing was started" % (r, out.returncode))
                return out.returncode or 3
            if "already on %s" % to in out.stdout:
                log("%s: already on %s, skipped" % (r, to))
                continue
            todo.append(r)
        if dry_run or not todo:
            log("OS_UPDATE=%s" % ("dry-run ok: nothing was started" if dry_run else "nothing to do"))
            return 0
        st = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        cmds = {r: "cd %s/harness && %s -m obench.env software-update --env %s/stacks/%s/env.json --to %s --confirm "
                   "%s --home %s --timeout-h %s --poll-s %s > %s/stacks/%s/software-update-%s.log 2>&1" % (
                       tools, py, HOME, r, shlex.quote(to), r, HOME, float(timeout_h), float(poll_s), HOME, r, st)
                for r in todo}
        chains = [[cmds[r]] for r in todo] if parallel else [[cmds[r] for r in todo]]
        log("[3/3] start %s: %s" % ("in parallel" if parallel else "one after the other, stopping at the first "
                                    "failure", ", ".join(todo)))
        for ch in chains:
            r = self.ssh_out(ip, "nohup setsid bash -c %s > /dev/null 2>&1 < /dev/null & echo started $!" % (
                shlex.quote(" && ".join(ch)),))
            if r.returncode:
                raise SystemExit("starting the update failed: %s" % (r.stderr or "")[-300:])
            print(r.stdout, end="")
        for r in todo:
            log("log: %s/stacks/%s/software-update-%s.log" % (HOME, r, st))
        log("watch: deploy/os-update.sh --campaign-id %s --stacks %s --status" % (self.cid, ",".join(todo)))
        log("OS_UPDATE=started")
        return 0

    # ------------------------------------------------------------ account-add
    def account_add(self, key, prof) -> int:
        """Add an extra account to a running campaign environment: a private data bucket there, a role the
        controller role alone may assume (scoped like the controller's own), the controller's permission to assume
        it, and the account in the bindings (pushed to the controller with an AWS CLI profile for it)."""
        if not re.match(r"^[a-z][a-z0-9]{0,7}$", key) or key == "a":
            raise SystemExit("account key must be a short lowercase name other than 'a'")
        b = yaml.safe_load(open(self.bpath))
        osess = boto3.Session(profile_name=prof, region_name=self.region)
        acct = osess.client("sts").get_caller_identity()["Account"]
        cid = self.cid
        ctl_arn = "arn:aws:iam::%s:role/%s" % (self.account, provision.CTL % cid)
        bk = "obench-data-%s-%s" % (cid, acct)
        s3o = osess.client("s3")
        log("[1/4] data bucket %s in the added account" % bk)
        try:
            s3o.create_bucket(Bucket=bk, CreateBucketConfiguration={"LocationConstraint": self.region})
        except (s3o.exceptions.BucketAlreadyOwnedByYou,):
            pass
        s3o.put_public_access_block(Bucket=bk, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        s3o.put_bucket_encryption(Bucket=bk, ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
        s3o.put_bucket_tagging(Bucket=bk, Tagging={"TagSet": [{"Key": "Project", "Value": "obench"},
                                                              {"Key": "TTL", "Value": self.a.ttl},
                                                              {"Key": "Run", "Value": cid}]})
        log("[2/4] role %s trusted by the controller role only" % (provision.XACCT % cid))
        b["accounts"][key] = {"account_id": acct, "profile": "acct-" + key, "bucket": bk, "data_bucket": bk,
                              "subnet": self.subnet_in(osess), "reserve_vcpu": 0}
        tmp = dict(b, accounts={k: v for k, v in b["accounts"].items() if k in ("a", key)})
        provision.up_other(tmp, self.a.profile, key, prof)          # role, its policy and the bucket policy
        s3o.put_bucket_policy(Bucket=bk, Policy=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Sid": "TlsOnly", "Effect": "Deny", "Principal": {"AWS": "*"}, "Action": "s3:*",
             "Resource": ["arn:aws:s3:::%s" % bk, "arn:aws:s3:::%s/*" % bk],
             "Condition": {"Bool": {"aws:SecureTransport": "false"}}},
            {"Sid": "CampaignController", "Effect": "Allow", "Principal": {"AWS": ctl_arn},
             "Action": ["s3:ListBucket", "s3:GetObject", "s3:PutObject", "s3:GetObjectAttributes"],
             "Resource": ["arn:aws:s3:::%s" % bk, "arn:aws:s3:::%s/*" % bk]}]}))
        log("[3/4] the controller may assume the added account's role")
        provision.refresh_controller_policy(b, self.a.profile)
        self.bpath.write_text(yaml.safe_dump(b, sort_keys=False))
        ip = self.stack_outputs("obench-%s-base" % cid)["ControllerIp"]
        log("[4/4] bindings and AWS profile on the controller")
        self.scp(ip, self.bpath, HOME + "/bindings.yaml")
        self.ssh(ip, "grep -q '^\\[profile acct-%s\\]' ~/.aws/config || printf '[profile acct-%s]\\nrole_arn = "
                     "arn:aws:iam::%s:role/%s\\ncredential_source = Ec2InstanceMetadata\\nregion = %s\\n' >> ~/.aws/config"
                 % (key, key, acct, provision.XACCT % cid, self.region))
        self.ssh(ip, "for i in 1 2 3 4 5 6; do aws sts get-caller-identity --profile acct-%s --query Account --output "
                     "text > /dev/null 2>&1 && echo ASSUME=ok && exit 0; sleep 10; done; echo ASSUME=fail; exit 1" % key)
        log("ACCOUNT-ADD=ok %s" % key)
        return 0

    def subnet_in(self, sess):
        s = sess.client("ec2").describe_subnets(Filters=[{"Name": "availability-zone-id", "Values": [self.a.az_id]},
                                                         {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
        if not s:
            raise SystemExit("the added account has no default subnet in %s" % self.a.az_id)
        return s[0]["SubnetId"]

    def verify_empty(self, sess=None, suffix="") -> int:
        """Every campaign resource must answer not-found (an empty list counts as not-found; an error is unknown).
        `sess` checks an added account (the same names, scoped by the campaign id)."""
        cid = self.cid
        left, unknown = [], []
        sess = sess or self.sess
        acct_id = sess.client("sts").get_caller_identity()["Account"]

        def chk(what, fn):
            try:
                v = [x for x in fn() if not str(x).startswith(HUB)]     # the account's hub is not this campaign's
                if v:
                    left.append("%s: %s" % (what, v))
            except Exception as e:  # noqa: BLE001
                unknown.append("%s: %s" % (what, type(e).__name__))

        ec2 = sess.client("ec2")
        chk("instances", lambda: [i["InstanceId"] for r in ec2.describe_instances(Filters=[
            {"Name": "tag:Run", "Values": [cid + "*", "obench-%s-*" % cid]},     # stacks; the app build host
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]}])
            ["Reservations"] for i in r["Instances"]])
        chk("security groups", lambda: [g["GroupName"] for g in ec2.describe_security_groups(Filters=[
            {"Name": "group-name", "Values": ["obench-%s*" % cid]}])["SecurityGroups"]])
        chk("key pairs", lambda: [k["KeyName"] for k in ec2.describe_key_pairs(Filters=[
            {"Name": "key-name", "Values": ["obench-%s*" % cid]}])["KeyPairs"]])
        chk("elastic ips", lambda: [a["PublicIp"] for a in ec2.describe_addresses(Filters=[
            {"Name": "tag:Run", "Values": [cid, "obench-%s-*" % cid]}])["Addresses"]])
        chk("volumes", lambda: [v["VolumeId"] for v in ec2.describe_volumes(Filters=[
            {"Name": "tag:Run", "Values": [cid + "*", "obench-%s-*" % cid]}])["Volumes"]])
        iam = sess.client("iam")
        chk("iam roles", lambda: [r["RoleName"] for p in iam.get_paginator("list_roles").paginate()
                                  for r in p["Roles"] if r["RoleName"].startswith(("obench-%s" % cid, "obench-mc-%s-" % cid))])
        chk("instance profiles", lambda: [r["InstanceProfileName"] for p in iam.get_paginator(
            "list_instance_profiles").paginate() for r in p["InstanceProfiles"]
            if r["InstanceProfileName"].startswith("obench-%s" % cid)])
        s3 = sess.client("s3")
        chk("buckets", lambda: [x["Name"] for x in s3.list_buckets()["Buckets"]
                                if x["Name"] in ("obench-data-%s-%s" % (cid, acct_id), "obench-mc-%s-%s" % (cid, acct_id))
                                or x["Name"].startswith("obench-%s" % cid)])
        cf = sess.client("cloudformation")
        chk("stacks", lambda: [s["StackName"] for p in cf.get_paginator("list_stacks").paginate()
                               for s in p["StackSummaries"] if s["StackStatus"] != "DELETE_COMPLETE"
                               and s["StackName"] in ("obench-%s-base" % cid, "obench-mc-%s" % cid)])
        es = sess.client("opensearch")
        chk("opensearch domains", lambda: [d["DomainName"] for d in es.list_domain_names()["DomainNames"]
                                           if d["DomainName"].startswith("obench-%s" % cid)])
        sm = sess.client("secretsmanager")
        chk("secrets", lambda: [s["Name"] for p in sm.get_paginator("list_secrets").paginate(
            IncludePlannedDeletion=True) for s in p["SecretList"] if s["Name"].startswith(
            ("obench-%s" % cid, "obench-mc-%s-" % cid))])
        lg = sess.client("logs")
        chk("log groups", lambda: [g["logGroupName"] for g in lg.describe_log_groups(
            logGroupNamePrefix="/aws/lambda/obench-mc-%s-" % cid)["logGroups"]])
        apigw = sess.client("apigateway")
        chk("rest apis", lambda: [x["name"] for x in apigw.get_rest_apis(limit=500)["items"]
                                  if x["name"] == "obench-mc-%s" % cid])
        rep = {"left": left, "unknown": unknown}
        (self.state / ("verify-empty%s.json" % suffix)).write_text(json.dumps(rep, indent=1))
        print(json.dumps(rep, indent=1))
        return 0 if not left and not unknown else 4


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="oneclick")
    ap.add_argument("cmd", choices=("up", "down", "start", "verify-empty", "account-add", "dataset-check",
                                    "campaign-add", "os-update"))
    ap.add_argument("--campaign-id")
    ap.add_argument("--spec", default=None, help="campaign spec, relative to the repository, a file in campaigns/ "
                    "(required for up, dataset-check and campaign-add)")
    ap.add_argument("--profile")
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--az-id", default="usw2-az2")
    ap.add_argument("--subnet")
    ap.add_argument("--placement-subnet", action="append", default=[],
                    help="AZID=SUBNET for an AZ ID of the spec's placements (repeatable; default: its default subnet)")
    ap.add_argument("--state", help="operator state directory (bindings, keys); default ~/.obench/<campaign-id>")
    ap.add_argument("--ssh-cidr", action="append", default=[], help="operator SSH source range (repeatable)")
    ap.add_argument("--allow-cidr", action="append", default=[], help="extra dashboard allowlist entry (repeatable)")
    ap.add_argument("--dataset-root", help="s3://bucket/ (or s3://bucket/prefix/) holding the spec's dataset tiers at "
                    "their spec paths, e.g. datasets/S/42/; every tier is copied with the manifest check")
    ap.add_argument("--app", help="pre-built app archive; default: build it on a temporary build host")
    ap.add_argument("--ttl", default=None, help="UTC time (default now + 60 days; campaign-add: the instance's "
                    "bindings ttl, default the controller's)")
    ap.add_argument("--owner", default=os.environ.get("USER", "obench"))
    ap.add_argument("--controller-type", default="c7g.large")
    ap.add_argument("--keep-free-vcpu", type=int, default=0, help="vCPU the preflight must leave free for other work")
    ap.add_argument("--no-start", action="store_true", help="stop after Mission Control is live (no engine start)")
    ap.add_argument("--controls", choices=("true", "false"), default="false", help="Mission Control run controls")
    ap.add_argument("--mc", choices=("hub", "own"), default="hub", help="Mission Control: the account's hub "
                    "(obench-mc-hub, D-109; default) or a stack for this deployment alone")
    ap.add_argument("--stacks", default="", help="start: comma-separated run ids of the stacks to start, or all "
                    "(every stack of the controller that is not torn down; default: none, the controller only)")
    ap.add_argument("--account-profile", action="append", default=[],
                    help="KEY=PROFILE of an extra account (account-add: the one to add; down: every added one)")
    ap.add_argument("--stack", action="append", default=[], metavar="LOGICAL=RUN",
                    help="campaign-add: a stack of the spec and the kept stack (run id) it uses (repeatable)")
    ap.add_argument("--new-stack", action="append", default=[], metavar="LOGICAL",
                    help="campaign-add (D-340): a stack of the spec that the instance deploys as a kept stack of the "
                    "controller, run id <campaign-id><logical> in lower case (repeatable); vCPU, Elastic IP and "
                    "dataset preflight first")
    ap.add_argument("--hold", action="store_true", help="campaign-add: every job waits for the run signal <job>-go")
    ap.add_argument("--replace", action="store_true", help="campaign-add: stop the instance of the same name and "
                    "move its directory aside first")
    ap.add_argument("--wait-s", type=int, default=600, help="campaign-add: how long to wait for the first poll")
    ap.add_argument("--os-external", help="up (D-171): the operator's private file of the external OpenSearch "
                    "domain (mode 600: endpoint, auth basic, user, password, declared); required by a spec whose "
                    "topology has an external domain")
    ap.add_argument("--tree", default=None, help="campaign-add: run the instance from its own code tree, `git "
                    "archive` of this commit in /opt/obench-campaign/src-<name> (default: the shared tree)")
    ap.add_argument("--to", help="os-update (D-343): the target service-software build")
    ap.add_argument("--dry-run", action="store_true", help="os-update: every check, read-only; nothing started")
    ap.add_argument("--parallel", action="store_true", help="os-update: all stacks at once (default: one after the "
                    "other, stopping at the first failure)")
    ap.add_argument("--status", action="store_true", help="os-update: each stack's latest record, read-only")
    ap.add_argument("--timeout-h", type=float, default=6.0, help="os-update: per stack, until the update completes")
    ap.add_argument("--poll-s", type=float, default=60.0, help="os-update: seconds between describe-domain reads")
    a = ap.parse_args(argv)
    if a.cmd in ("up", "dataset-check", "campaign-add") and not a.spec:
        raise SystemExit("--spec campaigns/<name>.yaml is required for %s; the specs: %s" % (a.cmd, ", ".join(
            sorted("campaigns/" + p.name for p in (ROOT / "campaigns").glob("*.yaml")))))
    if a.cmd != "campaign-add":
        a.ttl = a.ttl or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if a.cmd == "dataset-check":
        if not a.dataset_root:
            raise SystemExit("--dataset-root is required")
        rep = dataset_check(a.spec, a.dataset_root, region=a.region, profile=a.profile)
        print(json.dumps(rep, indent=1))
        return 0 if rep["ok"] else 3
    if not a.campaign_id:
        raise SystemExit("--campaign-id is required")
    if a.campaign_id == "hub" or a.campaign_id.startswith("mc-hub"):
        raise SystemExit("--campaign-id %s is reserved for the Mission Control hub" % a.campaign_id)
    if a.cmd == "up" and a.mc == "hub" and not HUB_DEPLOYMENT.match(a.campaign_id):
        raise SystemExit("--campaign-id %s: with the Mission Control hub (--mc hub, the default) a deployment id is 2 "
                         "to 21 of a-z 0-9 with no '-': each campaign is published under <deployment>-<campaign id>, "
                         "campaign ids contain '-', and the key must split at its first '-' (else prod + full-s-v1 "
                         "and prod-full + s-v1 give the same key). Choose such an id, or pass --mc own"
                         % a.campaign_id)
    a.state = a.state or os.path.expanduser("~/.obench/" + a.campaign_id)
    e = Env(a)
    if a.cmd == "account-add":
        if len(a.account_profile) != 1:
            raise SystemExit("account-add needs exactly one --account-profile KEY=PROFILE")
        k, _, prof = a.account_profile[0].partition("=")
        return e.account_add(k, prof)
    if a.cmd == "up":
        if not a.ssh_cidr:
            raise SystemExit("--ssh-cidr is required (the operator's SSH source range)")
        if not a.dataset_root:
            raise SystemExit("--dataset-root is required")
        e.up()
        return 0
    if a.cmd == "campaign-add":
        return e.campaign_add(a.spec, a.stack, hold=a.hold, replace=a.replace, ttl=a.ttl, wait_s=a.wait_s,
                              tree=a.tree, new=a.new_stack, keep_free=a.keep_free_vcpu)
    if a.cmd == "os-update":
        return e.os_update([x.strip() for x in a.stacks.split(",") if x.strip()], a.to, a.tree, dry_run=a.dry_run,
                           parallel=a.parallel, status=a.status, timeout_h=a.timeout_h,
                           poll_s=a.poll_s)
    if a.cmd == "start":
        e.start([x.strip() for x in a.stacks.split(",") if x.strip()])
        return 0
    if a.cmd == "verify-empty":
        return e.verify_empty()
    return e.down()


if __name__ == "__main__":
    sys.exit(main())

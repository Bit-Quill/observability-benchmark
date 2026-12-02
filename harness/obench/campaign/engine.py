# SPDX-License-Identifier: Apache-2.0
"""Campaign engine: job state machines over stacks, polled every `poll_s` seconds; all state in one JSON file
(local, mirrored to S3 after every change) so a restarted engine continues where it was.

Stack job phases (sweep, round, tuned_round, repro, experiment):
    pending -> queued (no capacity) -> deploying -> waiting_ready -> checking -> preparing -> ready
    -> running -> archiving -> tearing_down -> done
    halted (needs an operator: second failure, guard violation, G-01 mismatch), failed_deploy
    A stack bound `existing: true` goes pending -> checking (D-170): its env.json comes from the campaign home or,
    when the home has none, from the binding's `env_from` (copied with its known_hosts when it names the same run
    id). Without either it halts with the reason; it is never deployed, torn down for a retry or deployed again.
    Operator `restart-<job>@<tag>` (round, tuned_round, repro; halted or running, D-68): aborting (STOP, then the
    conductor and its loaders are stopped, the attempt's run folder is archived under `aborted-<n>/` with the reason,
    its load targets are dropped on both engines) -> preparing (current code tree) -> ready -> running as a new
    conductor run `<run>-<job>-a<n+1>`; every aborted attempt is listed in the job record.
Provision (provision, D-342): the stack job phases up to ready, then done with the stack kept; nothing is loaded
    and no plan runs.
Adopted stack (adopt): running -> done (the conductor halted at the round boundary it was told to stop at).
Tune (tune, D-62): pending -> preparing -> preflight -> trials (one conductor run per candidate slot) -> archiving
    -> tearing_down -> done; the selection by the rule of plans/T1-candidates.yaml is frozen in state `tuned`, and
    the tuned rounds load with it (env `tuning`). No operator signal.

Failure policy: an infrastructure failure (deploy, readiness, preparation, a conductor halt that is not a gate
decision, a lost host process) gets one automatic retry or `--resume`; a second failure halts that job only and
records an event. A failed unit is never relabelled: the conductor keeps every attempt.

Guards (every poll, per stack with hosts): AZ ID of every instance and of the domain subnet, instance types,
ClickHouse tag, OS-OPT ServiceSoftwareOptions (CurrentVersion equal to the campaign's pinned version; an update
that is available with an automated date inside the job window halts that job's scoring).
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import re
import os
import shlex
import subprocess
import tarfile
import time
from pathlib import Path

from .spec import HISTORICAL, PROVISION, STACK_KINDS, load_bindings, load_spec

STACK_VCPU = {"headline": 112, "headline-v2": 112, "headline-v2-extos": 112, "headline-v2-euw1": 112, "smoke": 28, "dev": 8}     # EC2 vCPU per stack: CH hosts + 2 clients (OS-OPT is managed)
RESTARTABLE = ("round", "tuned_round", "repro", "tune")
# phases in which a held job is still stepped: something of it is in flight (a conductor run, an archive, a teardown)
HOLD_PASSES = ("running", "trials", "archiving", "tearing_down", "teardown_unverified", "aborting", "deploying",
               "recovering", "rerunning")
TERMINAL = ("done", "halted", "failed_deploy", "rejected")
# phases after which nothing of the job can happen any more. `halted` is terminal for the job's own stepping but
# waits for an operator (a restart or rerun signal, a Mission Control command): the engine keeps polling for those
FINISHED = ("done", "failed_deploy", "rejected")
# the conductor's halt rule "N failed units" (obench.conductor._halt_reason)
FAILED_UNITS_HALT = re.compile(r"^\d+ failed units?$")
HOME_ACCT_PROFILE = None


OS_DOMAIN_RE = re.compile(r"gen[a-z0-9]*")         # D-452: gen, gen8, ...: the env record os_<name> (obench.osgen)
OS_GEN_KEY_RE = re.compile(r"os_gen[a-z0-9]*")


def os_gen_keys(env: dict) -> list:
    """D-452: the env keys of the stack's general-engine domains (os_gen, os_gen8, ...) that name a domain."""
    return sorted(k for k in env if OS_GEN_KEY_RE.fullmatch(k) and (env.get(k) or {}).get("domain"))


def job_loader(job, loader: dict) -> dict:
    """D-455: the run env `loader` of a round job: its frozen setting (Engine.loader_env) with the job's own
    `params.loader_override` on top (the keys and checks of a rerun's override, D-437, D-446: OpenSearch bulk size,
    whole-bulk re-send cap, index settings added at create), so every load of the job uses it from its first attempt.
    The loads record it as a rerun's (loadoverride.of, D-447) and the reports name it applied only from the load's
    own records (D-448). A job without one gets its frozen setting unchanged."""
    lo = (job.params or {}).get("loader_override")
    if not lo:
        return loader
    from ..loadoverride import check
    return dict(loader, **check(lo))


def os_type_pin(pins: dict, env: dict) -> str | None:
    """D-452: the data node type the guards expect of the job's domain: `pins.types.<env key>` when the job runs on
    one of the stack's general-engine domains and the spec pins that key (e.g. os_gen8), else `pins.types.os`."""
    types = (pins or {}).get("types") or {}
    okey = next((k for k in os_gen_keys(env) if env[k]["domain"] == (env.get("os") or {}).get("domain")), "os")
    return types.get(okey) or types.get("os")


def job_env(job, env: dict | None) -> dict | None:
    """D-415: the stack env as a job sees it. A job with `params.os_domain: gen` runs on the stack's general-engine
    domain (obench.osgen, env `os_gen`): its env's `os` is that record, so the guards, the run env and every record
    of the job name that domain. Any other job sees the stack env unchanged. D-452: `params.os_domain: <name>` for
    any name gen followed by letters or digits runs on env `os_<name>` the same way (e.g. gen8, env `os_gen8`)."""
    if env is None:
        return None
    dom = str((job.params or {}).get("os_domain") or "own")
    if dom != "own" and not OS_DOMAIN_RE.fullmatch(dom):
        raise ValueError("job %s: params.os_domain %r (own, or gen followed by letters or digits)" % (job.id, dom))
    if dom == "own":
        return env
    key = "os_" + dom
    if not (env.get(key) or {}).get("endpoint"):
        raise ValueError("job %s runs on the general-engine domain env.%s, but stack %s has none (obench.osgen "
                         "create%s)" % (job.id, key, env.get("run_id"), "" if key == "os_gen" else " --key " + key))
    e = dict(env)
    e["os"] = dict(env[key])
    return e


def now() -> float:
    return time.time()


def iso(t: float | None = None) -> str:
    return dt.datetime.fromtimestamp(t if t is not None else now(), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> float:
    s = s.replace("Z", "+00:00")
    return dt.datetime.fromisoformat(s).timestamp()


# The code tree the engine ships to the clients and checks there (tools/treehash.py hashes the same list): everything
# a client runs, including what the round report reads through tools/workloads_appendix.py (docs/ and samples/).
CODE_TREE = ("harness", "infra", "plans", "queries", "schemas", "tools", "generator", "docs", "samples", "README.md")


def treehash(root: str) -> tuple:
    import hashlib
    out = []

    def add(p):
        with open(p, "rb") as fh:
            out.append("%s %s" % (os.path.relpath(p, root), hashlib.sha256(fh.read()).hexdigest()))
    for top in CODE_TREE:
        if os.path.isfile(os.path.join(root, top)):
            add(os.path.join(root, top))
            continue
        for d, dirs, files in os.walk(os.path.join(root, top)):
            dirs[:] = [x for x in dirs if x not in ("__pycache__", ".pytest_cache")]
            for f in files:
                if f.endswith(".pyc"):
                    continue
                add(os.path.join(d, f))
    return hashlib.sha256("\n".join(sorted(out)).encode()).hexdigest(), len(out)



def workload_env(params: dict) -> dict:
    """D-360: the run-env keys of a job's workload: {"workload": <name>} for a job of another workload than W1 (the
    W2 jobs), so every process that reads env-run.json names that workload's index and database; {} for W1."""
    w = (params or {}).get("workload")
    return {"workload": str(w)} if w and w != "w1" else {}

class Engine:
    def __init__(self, spec_path: str, bindings_path: str, log=None):
        self.spec = load_spec(spec_path)
        self.bind = load_bindings(bindings_path)
        self.home = Path(self.bind["home"])
        for d in ("state", "stacks", "logs", "www", "bg"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        self.state_path = self.home / "state" / "campaign-state.json"
        self.src = Path(self.bind.get("src") or Path(__file__).resolve().parents[3])
        self._log = log or (lambda m: print("%s %s" % (iso(), m), flush=True))
        self.state = self.load_state()
        self._last_upload = 0.0
        self._quota_cache = {}
        self._az_cache = {}

    # ------------------------------------------------------------------ state
    def load_state(self) -> dict:
        if self.state_path.exists():
            st = json.loads(self.state_path.read_text())
        else:
            st = {"campaign": self.spec.name, "created": iso(), "jobs": {}, "events": [], "signals": {},
                  "frozen": {}, "stacks": {}, "event_seq": 0}
        st["spec_hash"] = self.spec.hash
        # D-83: loader settings frozen by another campaign's sweep, carried in the spec (`frozen`, with the source
        # named in each entry's evidence); a job's loader_from may name them. A setting frozen here wins.
        for k, v in (self.spec.doc.get("frozen") or {}).items():
            st.setdefault("frozen", {}).setdefault(k, dict(v, inherited=True))
        for j in self.spec.jobs:
            # D-150: a historical job that already ran keeps the state it recorded; a new one is never pending
            st["jobs"].setdefault(j.id, {"phase": HISTORICAL if j.kind == HISTORICAL else "pending", "kind": j.kind,
                                         "stack": j.stack, "history": [], "retries": 0, "resumes": 0})
        sigdir = self.home / "signals"
        if sigdir.exists():
            for f in sigdir.iterdir():
                st["signals"].setdefault(f.name, iso(f.stat().st_mtime))
        return st

    def save(self, upload=False):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True, default=str))
        tmp.replace(self.state_path)
        if upload or now() - self._last_upload > 300:
            self.publish()

    def log(self, m):
        self._log(m)

    def event(self, job: str | None, kind: str, text: str, level: str = "info"):
        self.state["event_seq"] = self.state.get("event_seq", 0) + 1
        ev = {"id": self.state["event_seq"], "t": iso(), "job": job, "kind": kind, "text": text, "level": level}
        self.state["events"].append(ev)
        self.state["events"] = self.state["events"][-500:]
        self.log("EVENT %s %s %s" % (job, kind, text))

    def set_phase(self, jid: str, phase: str, note: str = ""):
        js = self.state["jobs"][jid]
        if js["phase"] != phase:
            js["history"].append({"t": iso(), "from": js["phase"], "to": phase, "note": note})
            if str(js.get("note") or "").startswith("waiting for "):
                js["note"] = ""             # D-172: what the job waited for in its old phase is not its state any more
            js["phase"] = phase
            js["phase_since"] = iso()
            self.log("job %s -> %s %s" % (jid, phase, note))

    # ------------------------------------------------------------------ accounts, AWS
    def acct(self, key: str) -> dict:
        return self.bind["accounts"][key]

    def aws(self, acct_key: str):
        from ..env import Aws
        a = self.acct(acct_key)
        return Aws(a.get("profile"), self.spec.doc.get("region", "us-west-2"))

    def stack_bind(self, logical: str) -> dict:
        return self.bind["stacks"][logical]

    def stack_az(self, run: str) -> str | None:
        """The AZ ID a stack must be in: its binding's `az_id` (the spec's `placements`, D-115), else `pins.az_id`."""
        for sb in self.bind["stacks"].values():
            if sb.get("run_id") == run and sb.get("az_id"):
                return sb["az_id"]
        return (self.spec.doc.get("pins") or {}).get("az_id")

    def stack_subnet(self, acct_key: str, run: str) -> str:
        """The subnet a stack deploys into: the account's subnet of the stack's AZ ID (`subnets`, D-115), else the
        account's one `subnet`. An account with `subnets` and none for the AZ ID is a bindings error."""
        a = self.acct(acct_key)
        subs = a.get("subnets") or {}
        if not subs:
            return a["subnet"]
        az = self.stack_az(run)
        if az not in subs:
            raise ValueError("bindings: account %s has no subnet for AZ ID %s (stack %s)" % (acct_key, az, run))
        return subs[az]

    def stack_env_path(self, run: str) -> Path:
        return self.home / "stacks" / run / "env.json"

    def env_from_problem(self, run: str) -> str | None:
        """Copy the binding's `env_from` env.json (an existing or leased stack's env, from the home that deployed it)
        and the known_hosts beside it into this campaign's home, once, when the home has none. For an existing stack
        (D-170) a file that does not parse or names another run id is not copied. Returns why nothing was copied, or
        None (copied, or the home already has one)."""
        p = self.stack_env_path(run)
        if p.exists():
            return None
        sbs = [sb for sb in self.bind["stacks"].values() if sb.get("run_id") == run and sb.get("env_from")]
        if not sbs:
            return "no env.json in %s and no env_from in the bindings" % p.parent
        src = Path(sbs[0]["env_from"])
        if not src.exists():
            return "no env.json in %s and env_from %s does not exist" % (p.parent, src)
        if sbs[0].get("existing"):
            try:
                named = json.loads(src.read_text()).get("run_id")
            except (OSError, ValueError, AttributeError) as e:
                return "env_from %s cannot be read (%s)" % (src, type(e).__name__)
            if named != run:
                return "env_from %s names run %r, not %r" % (src, named, run)
        import shutil
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        shutil.copy(src, tmp)
        kh = src.parent / "known_hosts"
        if kh.exists():
            shutil.copy(kh, p.parent / "known_hosts")
        tmp.replace(p)
        self.log("stack %s: env.json and known_hosts copied from %s" % (run, src.parent))
        return None

    def stack_env(self, run: str, job=None) -> dict | None:
        p = self.stack_env_path(run)
        if not p.exists():
            self.env_from_problem(run)          # a leased or existing stack: its owner's env, copied once
        if not p.exists():
            return None
        e = json.loads(p.read_text())
        e["ssh"]["key_file"] = str(Path(self.bind["key_dir"]) / ("obench-%s.pem" % e["run_id"]))
        return job_env(job, e) if job is not None else e

    def is_existing(self, job) -> bool:
        """The job's stack is bound `existing: true` (D-170): it was deployed elsewhere and is never deployed, torn
        down for a retry or deployed again by this engine."""
        return bool((self.bind.get("stacks") or {}).get(job.stack, {}).get("existing"))

    def existing_problem(self, run: str) -> str | None:
        """Why an existing stack cannot be used (D-170): no env.json in the home and none to copy from env_from, or
        an env.json that names another run id. None when its env is there."""
        why = self.env_from_problem(run)
        if why:
            return why
        try:
            named = json.loads(self.stack_env_path(run).read_text()).get("run_id")
        except (OSError, ValueError, AttributeError) as e:
            return "env.json in %s cannot be read (%s)" % (self.stack_env_path(run).parent, type(e).__name__)
        if named != run:
            return "env.json in %s names run %r, not %r" % (self.stack_env_path(run).parent, named, run)
        return None

    def halt_existing(self, job, js, run, why):
        self.set_phase(job.id, "halted", "existing stack %s: %s (an existing stack is never deployed)" % (run, why))
        self.event(job.id, "halted", "%s: existing stack %s not usable: %s; nothing was deployed" % (job.id, run, why),
                   "alert")

    def capacity(self, acct_key: str) -> dict:
        """Free on-demand standard vCPU in the region: quota minus running/pending instances minus reservations of
        stacks this engine is deploying that may not be visible yet."""
        c = self._quota_cache.get(acct_key)
        if c and now() - c["t"] < 300:
            return c
        aws = self.aws(acct_key)
        # a failed call must not look like free capacity: AwsUnknown propagates and nothing is placed this poll
        q = aws.must("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", "L-1216C47A")
        quota = float((q.get("Quota") or {}).get("Value") or 0)
        d = aws.must("ec2", "describe-instances", "--filters", "Name=instance-state-name,Values=running,pending")
        used = 0
        for r in d.get("Reservations", []):
            for i in r["Instances"]:
                if i["InstanceType"].split(".")[0][0] in "acdhimrtz":     # standard families (A, C, D, H, I, M, R, T, Z)
                    co = i.get("CpuOptions") or {}
                    used += int(co.get("CoreCount", 1)) * int(co.get("ThreadsPerCore", 1))
        c = {"t": now(), "quota": quota, "used": used, "free": quota - used - float(self.acct(acct_key).get(
            "reserve_vcpu", 0))}
        self._quota_cache[acct_key] = c
        self.state.setdefault("capacity", {})[acct_key] = {k: v for k, v in c.items() if k != "t"} | {"at": iso()}
        return c

    def reserved(self, acct_key: str) -> int:
        """vCPU of stacks this engine started deploying that the cached instance count may not include yet."""
        n = 0
        cache_t = (self._quota_cache.get(acct_key) or {}).get("t", 0)
        for jid, js in self.state["jobs"].items():
            if js.get("account") != acct_key or js["phase"] not in ("deploying", "recovering"):
                continue
            started = parse_iso((js.get("deploy") or {}).get("started") or iso(0))
            if not js.get("hosts_visible") or started >= cache_t - 60:
                n += STACK_VCPU.get(self.spec.doc.get("topology", "headline"), 112)
        for d in (self.state.get("deploying") or {}).values():     # stacks a quick job is deploying (own stacks)
            if d.get("account") == acct_key:
                n += int(d.get("vcpu") or 0)
        return n

    # ------------------------------------------------------------------ background processes
    def bg(self, name: str, cmd: str, cwd: str | None = None) -> dict:
        d = self.home / "bg" / name
        d.mkdir(parents=True, exist_ok=True)
        rc = d / "rc"
        if rc.exists():
            rc.unlink()
        full = "(%s) > %s 2>&1; echo $? > %s" % (cmd, shlex.quote(str(d / "log")), shlex.quote(str(rc)))
        p = subprocess.Popen(["bash", "-c", full], cwd=cwd or str(self.src / "harness"), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"name": name, "pid": p.pid, "dir": str(d), "started": iso()}

    @staticmethod
    def bg_rc(rec: dict) -> int | None:
        """rc of a background command; None while it runs; -1 when its process is gone without an rc file."""
        rc = Path(rec["dir"]) / "rc"
        if rc.exists():
            try:
                return int(rc.read_text().strip() or -1)
            except ValueError:
                return -1
        try:
            os.kill(rec["pid"], 0)
            return None
        except OSError:
            time.sleep(1)
            return int(rc.read_text().strip()) if rc.exists() else -1

    @staticmethod
    def bg_tail(rec: dict, n=1500) -> str:
        p = Path(rec["dir"]) / "log"
        return p.read_text(errors="replace")[-n:] if p.exists() else ""

    def py(self) -> str:
        return self.bind.get("python", "python3")

    # ------------------------------------------------------------------ SSH to a stack's client A
    def ssh_args(self, env: dict) -> list:
        kh = self.home / "stacks" / env["run_id"] / "known_hosts"
        return ["-F", "/dev/null", "-i", env["ssh"]["key_file"], "-o", "StrictHostKeyChecking=accept-new",
                "-o", "UserKnownHostsFile=%s" % kh, "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=4", "-o", "BatchMode=yes"]

    def host_a(self, env: dict) -> str:
        return "%s@%s" % (env["ssh"].get("user", "ubuntu"), env["clients"][0]["public_ip"])

    def ssh(self, env: dict, cmd: str, timeout=120) -> subprocess.CompletedProcess:
        return subprocess.run(["ssh", *self.ssh_args(env), self.host_a(env), "timeout %d bash -lc %s" % (
            timeout, shlex.quote(cmd))], capture_output=True, text=True, timeout=timeout + 30)

    def scp_to(self, env: dict, local: str, remote: str, timeout=600):
        return subprocess.run(["scp", *self.ssh_args(env), local, "%s:%s" % (self.host_a(env), remote)],
                              capture_output=True, text=True, timeout=timeout)

    def scp_from(self, env: dict, remote: str, local: str, timeout=600):
        return subprocess.run(["scp", *self.ssh_args(env), "%s:%s" % (self.host_a(env), remote), local],
                              capture_output=True, text=True, timeout=timeout)

    def remote_json(self, env: dict, path: str):
        r = self.ssh(env, "cat %s 2>/dev/null" % path, timeout=60)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        try:
            return json.loads(r.stdout)
        except ValueError:
            return None

    # ------------------------------------------------------------------ guards
    def az_ids(self, acct_key: str) -> dict:
        if acct_key not in self._az_cache:
            d = self.aws(acct_key).must("ec2", "describe-availability-zones")
            self._az_cache[acct_key] = {z["ZoneName"]: z["ZoneId"] for z in d.get("AvailabilityZones", [])}
        return self._az_cache[acct_key]

    def guards(self, acct_key: str, env: dict, window_end: float | None) -> dict:
        exp = dict(self.spec.doc.get("pins") or {})
        exp["az_id"] = self.stack_az(env.get("run_id")) or exp.get("az_id")   # D-115: the stack's own placement
        aws = self.aws(acct_key)
        problems, warn = [], []
        # failed describe calls raise (AwsUnknown) instead of reading as "no instances": a guard never decides on an
        # unknown answer; the engine records the error and polls again
        d = aws.must("ec2", "describe-instances", "--instance-ids", *env["resources"]["instances"])
        insts = [i for r in d.get("Reservations", []) for i in r["Instances"]]
        azmap = self.az_ids(acct_key)
        want_types = {h["instance_id"]: h.get("instance_type") for h in env["ch"]["hosts"] + env["clients"]}
        spec_types = {"ch": env["ch"]["instance_type"], "client": env["client_spec"]["instance_type"]}
        for i in insts:
            az = azmap.get(i["Placement"]["AvailabilityZone"])
            if exp.get("az_id") and az != exp["az_id"]:
                problems.append("%s in %s, not %s" % (i["InstanceId"], az, exp["az_id"]))
            if i["InstanceId"] in want_types and want_types[i["InstanceId"]] and \
                    i["InstanceType"] != want_types[i["InstanceId"]]:
                problems.append("%s is %s" % (i["InstanceId"], i["InstanceType"]))
            if i["State"]["Name"] not in ("running",):
                problems.append("%s is %s" % (i["InstanceId"], i["State"]["Name"]))
        if len(insts) != len(env["resources"]["instances"]):
            problems.append("instances: %d of %d found" % (len(insts), len(env["resources"]["instances"])))
        if exp.get("ch_tag") and env["ch"].get("tag") != exp["ch_tag"]:
            problems.append("CH tag %s, not %s" % (env["ch"].get("tag"), exp["ch_tag"]))
        for k, t in spec_types.items():
            if exp.get("types", {}).get(k) and t != exp["types"][k]:
                problems.append("%s type %s, not %s" % (k, t, exp["types"][k]))
        if env["os"].get("external"):
            # D-171: the domain is not in this account. Its version (G-01), health (G-04) and node restarts (G-08)
            # are read over HTTP by the conductor on the clients; the engine checks only the EC2 hosts here
            return {"at": iso(), "ok": not problems, "problems": problems, "warnings": warn,
                    "service_software": None, "domain_processing": None, "domain_az_ids": None,
                    "update_in_window": False, "instances": len(insts),
                    "os_external": "external OpenSearch domain: not described (not in this account)"}
        dd = aws.must("opensearch", "describe-domain", "--domain-name", env["os"]["domain"])
        ds = dd.get("DomainStatus") or {}
        sso = ds.get("ServiceSoftwareOptions") or {}
        cc = ds.get("ClusterConfig") or {}
        if exp.get("os_service_software") and sso.get("CurrentVersion") and \
                sso["CurrentVersion"] != exp["os_service_software"]:
            problems.append("G-01: ServiceSoftwareVersion %s, not %s" % (sso["CurrentVersion"],
                                                                         exp["os_service_software"]))
        ev = exp.get("os_engine_version")                     # D-276: the spec's engine version of our own domain
        if ev and ds.get("EngineVersion") and ds["EngineVersion"] != ev:
            problems.append("G-01: EngineVersion %s, not %s" % (ds["EngineVersion"], ev))
        # D-452: a job on one of the stack's general-engine domains (job_env) checks that domain's data node type
        # against `pins.types.<its env key>` (e.g. os_gen8) when the spec pins one, else against `pins.types.os`
        want_os = os_type_pin(exp, env)
        if want_os and cc.get("InstanceType") and cc["InstanceType"] != want_os:
            problems.append("domain type %s" % cc.get("InstanceType"))
        sub_az = None
        try:
            subs = (ds.get("VPCOptions") or {}).get("AvailabilityZones") or []
            sub_az = [azmap.get(z) for z in subs]
            if exp.get("az_id") and sub_az and any(z != exp["az_id"] for z in sub_az):
                problems.append("domain AZ %s" % sub_az)
        except Exception:  # noqa: BLE001
            pass
        update_in_window = False
        if sso.get("UpdateAvailable"):
            warn.append("service update available: %s" % sso.get("NewVersion"))
            aud = sso.get("AutomatedUpdateDate")
            try:
                t = parse_iso(str(aud)) if aud else 0
            except ValueError:
                t = 0
            if t > 86400 and (window_end is None or t <= window_end):
                update_in_window = True
                problems.append("service update %s scheduled %s inside the job window" % (sso.get("NewVersion"),
                                                                                          aud))
        return {"at": iso(), "ok": not problems, "problems": problems, "warnings": warn,
                "service_software": {k: sso.get(k) for k in ("CurrentVersion", "NewVersion", "UpdateAvailable",
                                                             "AutomatedUpdateDate", "OptionalDeployment",
                                                             "UpdateStatus", "Cancellable")},
                "domain_processing": ds.get("Processing"), "domain_az_ids": sub_az,
                "update_in_window": update_in_window, "instances": len(insts)}

    # ------------------------------------------------------------------ dependencies
    def done(self, jid: str) -> bool:
        return self.state["jobs"][jid]["phase"] == "done"

    def frozen_for(self, job) -> dict | None:
        """Loader setting per system from the job's sweeps, later sweeps overriding earlier ones; None until every
        one of them has frozen its setting."""
        out = {}
        for src in job.loader_from:
            f = self.state["frozen"].get(src)
            if f is None:
                return None
            out.update({k: v for k, v in f.items() if k in ("os", "ch")})
        if job.loader_from:
            out["sources"] = list(job.loader_from)
        return out

    def loader_env(self, job, frozen) -> dict:
        """env `loader` of a job from its frozen setting. With the pre-built OS-OPT path, `os_parquet` keeps the
        Parquet path's own frozen setting (the last loader_from sweep whose OS setting is not pre-built) for a tier
        that has no pre-built set, e.g. the tier S load of TC-SCL-01 (D-70)."""
        loader = {}
        for sysname, key in (("os", "os_procs"), ("ch", "ch_procs")):
            f = (frozen or {}).get(sysname)
            if f:
                loader[key] = int(f["conc"])
                if sysname == "os":
                    loader["bulk_mb"] = float(f.get("bulk_mb", 10))
                    if f.get("prebuilt"):
                        loader["prebuilt"] = True
        if loader.get("prebuilt"):
            for src in job.loader_from:
                f = (self.state["frozen"].get(src) or {}).get("os")
                if f and not f.get("prebuilt"):
                    loader["os_parquet"] = {"os_procs": int(f["conc"]), "bulk_mb": float(f.get("bulk_mb", 10)),
                                            "from": src}
        if loader:
            loader["concurrent_targets"] = True
        return loader

    # ------------------------------------------------------------------ the loop
    def run(self, once=False, poll_s=60):
        self.event(None, "engine_start", "engine started (spec %s, commit tree %s)" % (
            self.spec.hash[:12], treehash(str(self.src))[0][:12]))
        self.save(upload=True)
        while True:
            t0 = now()
            sigdir = self.home / "signals"
            if sigdir.exists():
                for f in sigdir.iterdir():
                    if f.name not in self.state["signals"]:
                        self.state["signals"][f.name] = iso(f.stat().st_mtime)
                        self.event(None, "signal", "operator signal %s" % f.name)
            for j in self.spec.jobs:
                try:
                    self.step(j)
                except Exception as e:  # noqa: BLE001  one job's error never stops the others
                    import traceback
                    js = self.state["jobs"][j.id]
                    js["last_error"] = "%s: %s" % (type(e).__name__, e)
                    js["last_traceback"] = traceback.format_exc()[-3000:]
                    js["errors"] = js.get("errors", 0) + 1
                    self.log("job %s error %s" % (j.id, js["last_error"]))
                    if js["errors"] >= int(self.bind.get("max_poll_errors", 30)):
                        self.set_phase(j.id, "halted", "repeated engine errors: " + js["last_error"])
                        self.event(j.id, "halted", "repeated engine errors: " + js["last_error"], "alert")
                self.save()
            try:
                from . import campreport
                campreport.poll(self)        # D-113: the merged report once every job has ended
            except Exception as e:  # noqa: BLE001  the report never stops the engine or a job
                self.log("campaign report: %s: %s" % (type(e).__name__, e))
            try:
                self.remind_kept_stacks()
            except Exception as e:  # noqa: BLE001  a reminder never stops the engine
                self.log("kept stacks: %s: %s" % (type(e).__name__, e))
            try:
                from .status import build as build_status
                build_status(self)
            except Exception as e:  # noqa: BLE001  the status page is for people; never stops the engine
                self.log("status: %s: %s" % (type(e).__name__, e))
            self.save()
            try:
                from . import registry
                registry.upsert(self)
            except Exception as e:  # noqa: BLE001  the registry is for the dashboard; never stops the engine
                self.log("registry: %s" % e)
            try:
                from . import commands
                commands.poll(self)
            except Exception as e:  # noqa: BLE001
                self.log("commands: %s" % e)
            persistent = bool(self.bind.get("persistent"))
            if once or (not persistent and self.finished()):
                self.save(upload=True)
                return
            time.sleep(max(5.0, poll_s - (now() - t0)))

    KEPT_REMIND_S = 12 * 3600

    def remind_kept_stacks(self) -> None:
        """D-118: a job with `teardown: false` ends done with its stack up and costing. While the engine runs, each
        such stack gets a `stack_kept` warning every `kept_stack_remind_h` hours (binding, default 12) naming its
        TTL, so a kept stack is never forgotten; `deploy/down.sh` (or `obench.env teardown`) ends it."""
        every = float(self.bind.get("kept_stack_remind_h") or self.KEPT_REMIND_S / 3600) * 3600
        for j in self.spec.jobs:
            js = self.state["jobs"].get(j.id) or {}
            run = js.get("run")
            if j.kind in ("addendum", HISTORICAL):   # an addendum's stack is the `after` job's, which reminds already;
                continue                             # a historical job's stack is not the engine's (D-150)
            if j.teardown or js.get("phase") != "done" or not run or (self.state["stacks"].get(run) or {}).get("down"):
                continue
            last = js.get("kept_reminded")
            if last and now() - parse_iso(last) < every:
                continue
            first = not last
            js["kept_reminded"] = iso()
            if first:
                continue                     # job_finished already said "stack kept"; remind from the next period
            ttl = ""
            try:
                ttl = json.loads(self.stack_env_path(run).read_text()).get("ttl") or ""
            except (OSError, ValueError):
                pass
            self.event(j.id, "stack_kept", "%s kept after %s (teardown: false), still up%s; deploy/down.sh ends it" % (
                run, j.id, ", TTL %s" % ttl if ttl else ""), "warn")

    def finished(self) -> bool:
        """Every job is finished, so the engine may exit. A halted job is not finished: its documented recoveries
        (`restart-<job>@<tag>`, `rerun-<job>@<tag>`, the dashboard's controls) are read only by a running engine.
        Nor is a campaign whose merged report (campreport, D-113) is building or due."""
        if not all(self.state["jobs"][j.id]["phase"] in FINISHED for j in self.spec.jobs if j.kind != HISTORICAL):
            return False
        from . import campreport
        try:
            return not campreport.pending(self)
        except Exception:  # noqa: BLE001  a broken report record never keeps the engine up
            return True

    def leased_away(self, job) -> dict | None:
        """The registry lease of this job's stack to another campaign (the owner does nothing on it meanwhile)."""
        run = (self.bind["stacks"].get(job.stack) or {}).get("run_id")
        try:
            from . import registry
            for le in registry.read(self).get("leases") or []:
                if le.get("stack") == run and le.get("leased_to") != self.spec.name:
                    return le
        except Exception:  # noqa: BLE001
            return None
        return None

    def signal_given(self, sig: str) -> bool:
        """An operator gate signal counts when it is present by its exact name or as `<name>@<tag>`. One rule for the
        run, first-trial and post-plan signals, so a writer that tags its signal (`fullm-go@gate`) opens the gate
        too; `<name>-x` or `<name>x` does not count."""
        return any(s == sig or s.startswith(sig + "@") for s in self.state["signals"])

    def hold_of(self, jid: str) -> dict | None:
        """Operator hold: the newest of the signals hold-<job>@<tag> / hold-all@<tag> and release-<job>@<tag> /
        release-all@<tag> decides. A held job is not stepped unless a process of it is in flight (HOLD_PASSES)."""
        last = None
        for name, t in self.state["signals"].items():
            for kind in ("hold", "release"):
                if name.startswith("%s-%s@" % (kind, jid)) or name.startswith("%s-all@" % kind):
                    if last is None or (t, name) > (last[0], last[1]):
                        last = (t, name, kind)
        if not last or last[2] != "hold":
            return None
        p = self.home / "signals" / last[1]
        reason = (p.read_text().strip() if p.exists() else "") or "held by the operator"
        return {"signal": last[1], "since": last[0], "reason": reason}

    def step(self, job):
        js = self.state["jobs"][job.id]
        if job.kind == HISTORICAL:           # D-150: never deployed, prepared, run, rerun or torn down; no signal acts
            return
        if job.kind == "addendum":           # D-124: a plan on a finished job's kept stack (campaign.addendum)
            from .addendum import step_addendum
            return step_addendum(self, job, js)
        # operator: `reprepare-<job>` (or `reprepare-<job>@<tag>` for a later one) installs the current code tree on
        # a ready stack again, before its run starts
        done_sigs = js.setdefault("reprepared", [k[len("reprepared_"):] for k in js if k.startswith("reprepared_")])
        for sig in sorted(self.state["signals"]):
            if (sig == "reprepare-" + job.id or sig.startswith("reprepare-%s@" % job.id)) and sig not in done_sigs:
                if js["phase"] != "ready":
                    break
                done_sigs.append(sig)
                self.set_phase(job.id, "checking", "re-prepare requested (%s)" % sig)
                self.event(job.id, "reprepare", "%s: code and dataset installed again on request" % js.get("run"))
                break
        rs_done = js.setdefault("restarts_done", [])
        for sig in sorted(self.state["signals"]):
            if not sig.startswith("restart-%s@" % job.id) or sig in rs_done:
                continue
            ok_phases = ("halted", "trials", "preflight", "preparing", "pending") if job.kind == "tune" else \
                ("halted", "running")
            if job.kind not in RESTARTABLE or js["phase"] not in ok_phases:
                if js.get("restart_ignored") != sig:
                    js["restart_ignored"] = sig
                    self.event(job.id, "restart_ignored", "%s: %s ignored (kind %s, phase %s; only %s jobs that are "
                               "halted or running restart)" % (js.get("run"), sig, job.kind, js["phase"],
                                                               "/".join(RESTARTABLE)), "warn")
                break
            self.begin_restart(job, js, sig)      # raises before any state change if the host is not reachable
            rs_done.append(sig)
            break
        rp_done = js.setdefault("reposts_done", [])
        for sig in sorted(self.state["signals"]):
            if sig.startswith("repost-%s@" % job.id) and sig not in rp_done:
                rp_done.append(sig)
                self.request_repost(job, js, sig)
                break
        # recovery on the loaded data (campaign.rerun): `rerun-<job>@<tag>` reruns failed units, then resumes
        from . import rerun as rerun_mod
        rr_done = js.setdefault("reruns_done", [])
        for sig in sorted(self.state["signals"]):
            if sig.startswith("rerun-%s@" % job.id) and sig not in rr_done:
                rr_done.append(sig)
                if rerun_mod.request(self, job, js, sig):
                    return                   # the reruns started; followed from the next poll
                break
        if js["phase"] == rerun_mod.RERUN_PHASE:
            return rerun_mod.poll(self, job, js)
        h = self.hold_of(job.id)
        if h:
            if js.get("held") != h:
                js["held"] = h
                self.event(job.id, "held", "%s held: %s" % (job.id, h["reason"]))
            if js["phase"] not in HOLD_PASSES:
                js["note"] = "held: %s" % h["reason"]
                return
        elif js.pop("held", None):
            if str(js.get("note") or "").startswith("held: "):
                js["note"] = ""                   # the hold's note is not the job's state any more
            self.event(job.id, "released", "%s released" % job.id)
        if job.kind == "quick":
            from .quick import step_quick
            return step_quick(self, job, js)
        lease = self.leased_away(job)
        if lease:
            js["note"] = "stack %s leased to %s since %s" % (lease["stack"], lease["leased_to"], lease["since"])
            return
        n = str(js.get("note") or "")
        if n.startswith("stack ") and " leased to " in n:
            js["note"] = ""                       # the lease ended: its note is not the job's state any more
        if js["phase"] in TERMINAL:
            return
        if job.kind == "adopt":
            return self.step_adopt(job, js)
        if job.kind == "tune":
            return self.step_tune(job, js)
        return self.step_stack(job, js)

    # ------------------------------------------------------------------ adopt (a stack already running a plan)
    def step_adopt(self, job, js):
        sb = self.stack_bind(job.stack)
        run = sb["run_id"]
        env = self.stack_env(run, job)
        js.setdefault("run", run)
        js["account"] = sb["account"]
        if js["phase"] == "pending":
            js["started"] = js.get("started") or iso()
            self.set_phase(job.id, "running", "adopted %s, stop after round %s" % (run, job.params.get(
                "stop_after_round")))
            self.event(job.id, "job_started", "adopted running stack %s (rehearsal)" % run)
        if run not in self.state["stacks"]:
            self.record_stack(run, sb["account"])
        cr = sb.get("conductor_run", run)
        st = self.remote_json(env, "~/runs/%s/state.json" % cr)
        if st is None:
            js["unreachable"] = js.get("unreachable", 0) + 1
            if js["unreachable"] == 3:
                self.event(job.id, "unreachable", "conductor host of %s not reachable 3 polls" % run, "alert")
            return
        js["unreachable"] = 0
        js["conductor"] = summarize_conductor(st)
        js["guards"] = self.guards(sb["account"], env, None)
        h = st.get("halted") or {}
        stop_r = int(job.params.get("stop_after_round", 0) or 0)
        if h:
            before = h.get("before") or ""
            if before in (job.params.get("expected_stops") or []):
                js["note"] = "expected stop before %s (host resume script)" % before
                return
            if stop_r and before.startswith("r%d-" % (stop_r + 1)) and "STOP" in (h.get("reason") or ""):
                js["ended"] = iso()
                self.set_phase(job.id, "done", "stopped at the end of round %d" % stop_r)
                self.event(job.id, "job_finished", "rehearsal %s stopped at the end of round %d" % (run, stop_r))
                return
            if not js.get("halt_reported") == h.get("at"):
                js["halt_reported"] = h.get("at")
                self.event(job.id, "conductor_halt", "%s halted: %s (%s)" % (run, h.get("reason"), before or
                                                                             h.get("step")), "alert")
            if job.params.get("halt_is_final"):
                # nothing on the host resumes this halt: the adopted job ends here (jobs that only need it to have
                # ended, e.g. tune with start_after_terminal, can start)
                js["ended"] = iso()
                self.set_phase(job.id, "halted", "conductor halted: %s at %s" % (h.get("reason"), before or
                                                                                h.get("step")))
                return
        if st.get("state") in ("archived", "reported"):
            self.set_phase(job.id, "done", "run finished")

    # ------------------------------------------------------------------ tune (T1 by the fixed rule, D-62)
    def step_tune(self, job, js):
        """T1 tuning on an existing stack, no operator: prepare -> preflight (are the candidates' settings accepted)
        -> one trial per candidate slot (plans/T1-trial.yaml; slot 0 = baselines) -> select by the rule of
        plans/T1-candidates.yaml -> frozen selection record -> archive -> teardown. A failed trial is recorded and
        its candidates excluded; it gets one automatic resume for an infrastructure stop, never a rerun.
        `params.start_after_terminal`: dependencies that only have to have ended (done or halted), e.g. an unscored
        rehearsal whose stack the tune job reloads anyway."""
        term = set(job.params.get("start_after_terminal") or [])
        for d in job.needs:
            ph_d = self.state["jobs"][d]["phase"]
            if not (ph_d == "done" or (d in term and ph_d in TERMINAL)):
                return
        if js["phase"] == "pending" and any(self.state["jobs"][d]["phase"] != "done" for d in job.needs):
            js["started_after"] = {d: {"phase": self.state["jobs"][d]["phase"],
                                       "note": (self.state["jobs"][d].get("history") or [{}])[-1].get("note")}
                                   for d in job.needs}
        sb = self.stack_bind(job.stack)
        run = sb["run_id"]
        js["run"], js["account"] = run, sb["account"]
        env = self.stack_env(run, job)
        ph = js["phase"]
        if ph == "aborting":
            return self.poll_abort(job, js, env)
        if ph == "pending" and not self.datasets_ready(job, js):
            return
        if ph == "pending":
            from .. import tuning
            cands = tuning.load_candidates(str(self.src / job.params.get("candidates", "plans/T1-candidates.yaml")))
            js["candidates"] = {"path": job.params.get("candidates", "plans/T1-candidates.yaml"),
                                "sha256": cands["sha256"], "slots": cands["slots"]}
            js["started"] = js.get("started") or iso()
            js["trials"] = []
            if run not in self.state["stacks"]:
                self.record_stack(run, sb["account"])
            g = self.guards(sb["account"], env, None)
            js["guards"] = g
            if not g["ok"]:
                js["note"] = "guards before tuning: " + "; ".join(g["problems"])
                if not js.get("guard_alerted"):
                    js["guard_alerted"] = True
                    self.event(job.id, "guards", "%s: %s (tuning waits)" % (run, js["note"]), "alert")
                return
            js["prep"] = self.start_prepare(job, js, env)
            self.set_phase(job.id, "preparing", "code + dataset on both clients of %s" % run)
            self.event(job.id, "job_started", "T1 tuning on %s: %d candidate slots per system, rule %s" % (
                run, cands["slots"], cands["sha256"][:12]))
            return
        if ph == "preparing":
            r = self.ssh(env, "cat ~/camp/prep.done 2>/dev/null; tail -c 600 ~/camp/prep.log 2>/dev/null")
            if r.returncode != 0:
                return self.count_unreachable(job, js)
            if "PREP=ok" in r.stdout:
                js["prep_result"] = r.stdout[-600:]
                self.ssh(env, "rm -f ~/camp/tune-preflight.json; cd ~/obench/harness && nohup /opt/obench/venv/bin/"
                              "python -m obench.tuning preflight --env ~/run/env-run.json --candidates ../%s --out "
                              "~/camp/tune-preflight.json > ~/camp/tune-preflight.log 2>&1 < /dev/null &" %
                         js["candidates"]["path"], timeout=30)
                self.set_phase(job.id, "preflight", "candidate settings created empty and dropped")
            elif "PREP=fail" in r.stdout:
                return self.infra_failure(job, js, "prepare: " + r.stdout[-500:], reprepare=True)
            return
        if ph == "checking":          # after 30 unreachable polls: poll the current step again
            self.set_phase(job.id, "trials" if js.get("current_trial") else "preparing", "host reachable again?")
            return
        if ph == "preflight":
            pf = self.remote_json(env, "~/camp/tune-preflight.json")
            if pf is None:
                if now() - parse_iso(js["phase_since"]) < float(job.params.get("preflight_timeout_s", 1800)):
                    return
                tail = self.ssh(env, "tail -c 600 ~/camp/tune-preflight.log 2>/dev/null").stdout
                self.event(job.id, "tune_preflight", "%s: preflight did not finish; candidates go to their trials "
                           "unchecked: %s" % (run, tail[-300:]), "warn")
                pf = {}
            js["preflight"] = pf
            bad = {k: v.get("error") for k, v in pf.items() if not v.get("ok")}
            if bad:
                self.event(job.id, "tune_refused", "candidates refused at preflight (their slots run the baseline): "
                           + "; ".join("%s: %s" % (k, (e or "")[:200]) for k, e in bad.items()), "warn")
            js["trial"] = 0
            self.set_phase(job.id, "trials", "slot 0 of %d" % js["candidates"]["slots"])
            return self.start_trial(job, js, env)
        if ph == "trials":
            return self.poll_trial(job, js, env)
        if ph == "archiving":
            rc = self.bg_rc(js["archive"])
            if rc is None:
                return
            if rc != 0:
                js["archive_retries"] = js.get("archive_retries", 0) + 1
                if js["archive_retries"] <= 2:
                    js["archive"] = self.start_archive(job, js, env)
                    return
                self.set_phase(job.id, "halted", "archive failed: " + self.bg_tail(js["archive"], 400))
                self.event(job.id, "halted", "%s: archive mirror failed, stack kept" % run, "alert")
                return
            if not job.teardown:
                js["ended"] = iso()
                self.set_phase(job.id, "done", "archived; stack kept")
                return
            js["teardown"] = self.bg("teardown-" + run, self.teardown_cmd(sb["account"], self.stack_env_path(run),
                                                                          run))
            self.set_phase(job.id, "tearing_down")
            return
        if ph == "teardown_unverified":
            return self.step_unverified(job, js, run, sb["account"])
        if ph == "tearing_down":
            rc = self.bg_rc(js["teardown"])
            if rc is None:
                return
            self.teardown_result(job, js, run, rc, "done")

    def tune_cands(self, job, js) -> dict:
        from .. import tuning
        c = tuning.load_candidates(str(self.src / js["candidates"]["path"]))
        if c["sha256"] != js["candidates"]["sha256"]:
            raise RuntimeError("candidates file changed after the tune job started (%s != %s)" % (
                c["sha256"][:12], js["candidates"]["sha256"][:12]))
        return c

    def trial_settings(self, job, js, k) -> dict:
        """Slot k's settings; a candidate refused at preflight is replaced by its system's baseline."""
        from .. import tuning
        cands = self.tune_cands(job, js)
        sl = tuning.slot(cands, k)
        for s in tuning.SYSTEMS:
            if not (js.get("preflight") or {}).get(sl["ids"][s], {}).get("ok", True):
                sl[s] = {}
                sl["ids"][s] = cands["systems"][s][0]["id"]
        return sl

    def start_trial(self, job, js, env):
        k = js["trial"]
        run = js["run"]
        if job.loader_from and self.frozen_for(job) is None:
            js["note"] = "waiting for the loader setting of %s" % ", ".join(job.loader_from)
            return
        sig = job.params.get("run_signal") or (self.bind.get("run_signals") or {}).get(job.id)
        if k == 0 and sig and not self.signal_given(sig):
            js["note"] = "waiting for the operator signal %s (or %s@<tag>) before the first trial load" % (sig, sig)
            return
        sl = self.trial_settings(job, js, k)
        if k > 0 and all(sl["ids"][s] == self.tune_cands(job, js)["systems"][s][0]["id"] for s in ("os", "ch")):
            js["trials"].append({"slot": k, "ids": sl["ids"], "skipped": "both candidates refused at preflight"})
            return self.next_trial(job, js, env)
        n = int(js.get("attempt") or 1)
        cr = ("%s-tune-t%d" % (run, k))[:36] + ("-a%d" % n if n > 1 else "")
        frozen = self.frozen_for(job) if job.loader_from else None
        loader = self.loader_env(job, frozen)
        trial = {"slot": k, "ids": sl["ids"], "conductor_run": cr, "started": iso()}
        # every trial loads into the same round-1 names: the load drops the previous trial's (and the rehearsal's)
        # data first, so one copy of tier M is stored at a time
        rt = (env.get("round_targets") or {}).get("1") or {
            "load": "tune", "os_logs": "obench-logs-tune", "os_spans": "obench-spans-tune",
            "clickhouse_database": "obench_tune"}
        self.write_run_env(env, {"loader": loader, "datasets_prebuilt": self.prebuilt_binding(js["account"]),
                                 "tuning": {"os": sl["os"], "ch": sl["ch"]}, "round_targets": {"1": rt},
                                 "campaign": {"name": self.spec.name, "job": job.id, "kind": job.kind,
                                              "scored": False, "trial": k, "candidates": sl["ids"],
                                              "spec_hash": self.spec.hash, "code_hash": js.get("code_hash"),
                                              "loader_from": job.loader_from}})
        plan = self.tune_cands(job, js)["plan"] or "plans/T1-trial.yaml"
        body = ("$PY -m obench.cli run --plan ../%s --env ~/run/env-run.json --run-id %s --runs ~/runs "
                "$RESUME >> ~/runs/%s.log 2>&1" % (plan, cr, cr))
        name = "tune-t%d" % k
        sp = self.home / "stacks" / run / ("run-%s.sh" % name)
        sp.write_text(RUN_WRAPPER.format(body=body, done="~/runs/%s.done" % cr))
        r = self.scp_to(env, str(sp), "camp/run-%s.sh" % name)
        if r.returncode != 0:
            raise RuntimeError("scp trial script: " + r.stderr[-300:])
        self.launch_script(env, name, "~/runs/%s.done" % cr, resume=False)
        js["current_trial"] = trial
        js["trial_resumes"] = 0
        self.write_record(job, js, env, frozen, extra={"trial": trial, "tuning": {"os": sl["os"], "ch": sl["ch"]}},
                          name="tune-t%d" % k)
        self.event(job.id, "trial_started", "T1 slot %d on %s: %s / %s" % (k, run, sl["ids"]["os"],
                                                                         sl["ids"]["ch"]))

    def launch_script(self, env, name, done, resume: bool):
        cmd = "mkdir -p ~/runs; rm -f %s; RESUME=%s nohup bash ~/camp/run-%s.sh > /dev/null 2>&1 < /dev/null &" % (
            done, "--resume" if resume else "", name)
        r = self.ssh(env, cmd, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("launch: " + r.stderr[-300:])

    def poll_trial(self, job, js, env):
        run = js["run"]
        if not js.get("current_trial"):
            return self.start_trial(job, js, env)
        t = js["current_trial"]
        cr = t["conductor_run"]
        js["guards"] = g = self.guards(js["account"], env, None)
        if not g["ok"] and (g["update_in_window"] or any(p.startswith("G-01") for p in g["problems"])):
            self.ssh(env, "touch ~/runs/%s/STOP" % cr)
            self.set_phase(job.id, "halted", "tuning halted: " + "; ".join(g["problems"]))
            self.event(job.id, "scoring_halted", "%s: %s" % (run, "; ".join(g["problems"])), "alert")
            return
        r = self.ssh(env, "cat ~/runs/%s.done 2>/dev/null; echo ---; cat ~/runs/%s/state.json 2>/dev/null; "
                          "echo ---; pgrep -f 'run-tune-t%d.sh' > /dev/null && echo ALIVE" % (cr, cr, t["slot"]))
        if r.returncode != 0:
            return self.count_unreachable(job, js)
        js["unreachable"] = 0
        done, sj, alive = (r.stdout.split("---\n") + ["", "", ""])[:3]
        st = None
        try:
            st = json.loads(sj) if sj.strip() else None
        except ValueError:
            pass
        if st:
            js["conductor"] = summarize_conductor(st)
        finished = "EXIT=" in done
        if not finished and "ALIVE" in alive:
            return
        if not finished and st is None and now() - parse_iso(t["started"]) < 900:
            return                     # starting: no state file yet
        state = (st or {}).get("state")
        if state not in ("archived", "reported"):
            gate = state in ("qual_failed", "compat_blocked", "blocked_answers", "preflight_failed")
            if not gate and js.get("trial_resumes", 0) < int(self.bind.get("auto_resumes", 1)):
                js["trial_resumes"] = js.get("trial_resumes", 0) + 1
                self.event(job.id, "auto_resume", "%s slot %d: one automatic resume (state %s, %s)" % (
                    run, t["slot"], state, (st or {}).get("halted")), "warn")
                self.stop_leftovers(job, env, cr)
                self.launch_script(env, "tune-t%d" % t["slot"], "~/runs/%s.done" % cr, resume=True)
                return
            t["failed"] = "conductor ended in %s: %s" % (state, (st or {}).get("halted"))
            self.event(job.id, "trial_failed", "%s slot %d recorded as failed, its candidates are excluded: %s" % (
                run, t["slot"], t["failed"]), "warn")
        m = self.ssh(env, "cd ~/obench/harness && /opt/obench/venv/bin/python -m obench.tuning metrics --run-dir "
                          "~/runs/%s --out ~/camp/tune-metrics-t%d.json > /dev/null && cat ~/camp/tune-metrics-t%d.json"
                     % (cr, t["slot"], t["slot"]), timeout=300)
        try:
            met = json.loads(m.stdout)
        except ValueError:
            met = {}
            t["metrics_error"] = (m.stderr or m.stdout)[-400:]
        t.update(ended=iso(), os=met.get("os"), ch=met.get("ch"), state=state)
        js["trials"].append(t)
        js.pop("current_trial", None)
        self.event(job.id, "trial_finished", "%s slot %d ended (%s); valid os=%s ch=%s" % (
            run, t["slot"], state, (met.get("os") or {}).get("valid"), (met.get("ch") or {}).get("valid")))
        return self.next_trial(job, js, env)

    def next_trial(self, job, js, env):
        js["trial"] += 1
        if js["trial"] < js["candidates"]["slots"]:
            self.set_phase(job.id, "trials", "slot %d of %d" % (js["trial"], js["candidates"]["slots"]))
            return self.start_trial(job, js, env)
        return self.finish_tune(job, js, env)

    def finish_tune(self, job, js, env):
        from .. import tuning
        cands = self.tune_cands(job, js)
        trials = [None] * cands["slots"]
        for t in js["trials"]:
            trials[t["slot"]] = t
        sel = tuning.select(cands, trials, js.get("preflight"))
        sel.update(job=job.id, stack=js["run"], selected=iso(), code_tree_hash=js.get("code_hash"),
                   code_commit=self.bind.get("commit") if js.get("code_hash") == treehash(str(self.src))[0] else None,
                   spec_hash=self.spec.hash, candidates=js["candidates"],
                   trials=[{k: t.get(k) for k in ("slot", "ids", "conductor_run", "state", "failed", "skipped")}
                           for t in js["trials"]])
        self.state.setdefault("tuned", {})[job.id] = sel
        p = self.home / "stacks" / js["run"] / ("record-%s-selection.json" % job.id)
        p.write_text(json.dumps(sel, indent=1, default=str))
        (self.home / "state" / ("tuned-%s.json" % job.id)).write_text(json.dumps(sel, indent=1, default=str))
        js["selection"] = {s: {k: v.get(k) for k in ("layout", "load", "note")} for s, v in sel["systems"].items()}
        self.event(job.id, "tuning_selected", "T1 selection frozen: " + "; ".join(
            "%s layout %s, load %s" % (s, v.get("layout") or "T0", v.get("load") or "T0")
            for s, v in sel["systems"].items()))
        js["archive"] = self.start_archive(job, js, env)
        self.set_phase(job.id, "archiving", "selection frozen")
        self.save(upload=True)

    # ------------------------------------------------------------------ stack jobs
    def os_external(self) -> dict | None:
        """D-171: the bindings' external OpenSearch target (`os.external: true`), or None. A topology with an external
        `os` needs it, and bindings with it need such a topology."""
        from ..env import load_topologies
        o = self.bind.get("os") or {}
        topo = self.spec.doc.get("topology", "headline")
        wants = bool(((load_topologies().get(topo) or {}).get("os") or {}).get("external"))
        if bool(o.get("external")) != wants:
            raise RuntimeError("topology %s %s an external OpenSearch domain, but the bindings %s os.external" % (
                topo, "uses" if wants else "does not use", "lack" if wants else "set"))
        return o if wants else None

    def deploy_cmd(self, acct_key, run, env_p) -> str:
        a = self.acct(acct_key)
        ttl = self.bind.get("ttl") or iso(now() + 60 * 86400)
        cidrs = " ".join("--ssh-cidr %s" % c for c in self.bind["ssh_cidrs"])
        prof = ("--profile %s" % a["profile"]) if a.get("profile") else ""
        # the spec's pinned ClickHouse release (pins.ch_tag, e.g. v26.10.4.207-stable) selects the release deployed
        tag = (self.spec.doc.get("pins") or {}).get("ch_tag") or ""
        m = re.match(r"^v(\d+(?:\.\d+){3})-(\w+)$", tag)
        chv = ("--ch-version %s --ch-channel %s " % (m.group(1), m.group(2))) if m else ""
        region = self.spec.doc.get("region", "us-west-2")
        if region != "us-west-2":                 # obench.env deploy's default region (D-171: a stack elsewhere)
            chv += "--region %s " % region
        ext = self.os_external()
        if ext:
            p = Path(env_p).parent / "os-external.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"endpoint": ext["endpoint"], "auth": ext.get("auth", "basic"),
                                     "basic_auth_file": EXTERNAL_AUTH_CLIENT,
                                     "declared": ext.get("declared") or {},
                                     "version_pin": (self.spec.doc.get("pins") or {}).get("os_version"),
                                     "label": (self.spec.doc.get("pins") or {}).get("os_label"),
                                     # D-188: optional, for the reports' identity block
                                     **({"domain_arn": ext["domain_arn"]} if ext.get("domain_arn") else {}),
                                     **({"az_choice": self.spec.doc["pins"]["az_choice"]}
                                        if (self.spec.doc.get("pins") or {}).get("az_choice") else {})}, indent=1))
            chv += "--os-external %s " % p
        elif (self.spec.doc.get("pins") or {}).get("os_engine_version"):
            # D-276: the spec's engine version for the stack's own domain (else obench.env's default, targets.yaml)
            chv += "--os-version %s " % self.spec.doc["pins"]["os_engine_version"]
        return ("%s -m obench.env deploy --topology %s --run-id %s --env %s %s --bucket %s --data-bucket %s "
                "--subnet %s %s --ttl %s --key-dir %s %s&& %s -m obench.env wait --env %s %s" % (
                    self.py(), self.spec.doc.get("topology", "headline"), run, env_p, prof, a["bucket"],
                    a["data_bucket"], self.stack_subnet(acct_key, run), cidrs, ttl, self.bind["key_dir"], chv, self.py(), env_p, prof))

    def teardown_cmd(self, acct_key, env_p, run) -> str:
        a = self.acct(acct_key)
        prof = ("--profile %s" % a["profile"]) if a.get("profile") else ""
        return ("%s -m obench.env teardown --env %s %s --force --confirm %s; %s -m obench.env verify --env %s %s"
                % (self.py(), env_p, prof, run, self.py(), env_p, prof))

    def mark_stack_down(self, run):
        s = self.state["stacks"].setdefault(run, {})
        s["down"] = iso()

    def place(self, job, js) -> str | None:
        sb = self.stack_bind(job.stack)
        need = STACK_VCPU.get(self.spec.doc.get("topology", "headline"), 112)
        for ak in ([sb["account"]] if sb.get("account") else list(sb.get("prefer") or self.bind["accounts"])):
            c = self.capacity(ak)
            if c["free"] - self.reserved(ak) >= need:
                return ak
        return None

    def step_stack(self, job, js):
        sb = self.stack_bind(job.stack)
        run = sb["run_id"]
        env_p = self.stack_env_path(run)
        env_p.parent.mkdir(parents=True, exist_ok=True)
        ph = js["phase"]
        js["run"] = run
        if ph == "pending":
            if not all(self.done(d) for d in job.needs):
                return
            if sb.get("existing"):
                # D-170: an existing stack takes its env from the home or from env_from, and is never deployed
                why = self.existing_problem(run)
                if why:
                    js["account"] = sb.get("account")
                    return self.halt_existing(job, js, run, why)
                js["account"] = sb["account"]
                js["started"] = iso()
                self.set_phase(job.id, "checking", "existing stack %s" % run)
                self.event(job.id, "job_started", "%s on existing stack %s" % (job.kind, run))
                self.record_stack(run, sb["account"])
                return
            ak = self.place(job, js)
            if not ak:
                if "queued_since" not in js:
                    js["queued_since"] = iso()
                    self.set_phase(job.id, "queued", "no capacity in %s" % (sb.get("prefer") or "any account"))
                return
            return self.start_deploy(job, js, ak, run, env_p)
        if ph == "queued":
            ak = self.place(job, js)
            if ak:
                return self.start_deploy(job, js, ak, run, env_p)
            waited = now() - parse_iso(js["queued_since"])
            if waited > 3600 and not js.get("queue_alerted"):
                js["queue_alerted"] = True
                self.event(job.id, "queued_capacity", "%s queued for capacity for %.1f h" % (run, waited / 3600),
                           "alert")
            return
        if ph == "recovering":
            return self.step_recovering(job, js, run, env_p)
        if ph in ("deploying",):
            rc = self.bg_rc(js["deploy"])
            if env_p.exists():
                js["hosts_visible"] = bool(json.loads(env_p.read_text()).get("clients"))
                if js["hosts_visible"] and run not in self.state["stacks"]:
                    self.record_stack(run, js["account"])
            if rc is None:
                return
            if rc == 0:
                self.record_stack(run, js["account"])
                self.set_phase(job.id, "checking", "deployed and ready")
                return
            return self.infra_failure(job, js, "deploy/wait rc=%s: %s" % (rc, self.bg_tail(js["deploy"], 600)),
                                      redeploy=True)
        env = self.stack_env(run, job)
        if ph == "aborting":
            return self.poll_abort(job, js, env)
        if ph == "checking":
            if not self.datasets_ready(job, js):
                return
            g = self.guards(js["account"], env, None)
            js["guards"] = g
            if not g["ok"]:
                if any(p.startswith("G-01") for p in g["problems"]):
                    self.set_phase(job.id, "rejected", "; ".join(g["problems"]))
                    self.event(job.id, "g01_mismatch", "%s: %s (stack kept for the operator)" % (
                        run, "; ".join(g["problems"])), "alert")
                    return
                return self.infra_failure(job, js, "guards: " + "; ".join(g["problems"]))
            js["preflight"] = {"service_software": g["service_software"]}
            js["prep"] = self.start_prepare(job, js, env)
            self.set_phase(job.id, "preparing", "code + dataset on both clients")
            return
        if ph == "preparing":
            r = self.ssh(env, "cat ~/camp/prep.done 2>/dev/null; tail -c 600 ~/camp/prep.log 2>/dev/null")
            if r.returncode != 0:
                return self.count_unreachable(job, js)
            out = r.stdout
            if "PREP=ok" in out:
                js["prep_result"] = out[-600:]
                self.set_phase(job.id, "ready", "dataset verified, code %s on both clients" % js["code_hash"][:12])
            elif "PREP=fail" in out:
                return self.infra_failure(job, js, "prepare: " + out[-500:], reprepare=True)
            return
        if ph == "ready":
            if job.kind == PROVISION:
                # D-342: deployed (or existing), checked and prepared; nothing is loaded and no plan runs
                js["ended"] = iso()
                self.set_phase(job.id, "done", "provisioned: checked and prepared, nothing loaded; stack kept")
                self.event(job.id, "job_finished", "%s %s provisioned: checked and prepared, nothing loaded (stack "
                           "kept)" % (job.kind, run))
                return
            if not all(self.done(d) for d in job.run_needs):
                return
            sig = job.params.get("run_signal") or (self.bind.get("run_signals") or {}).get(job.id)
            if sig and not self.signal_given(sig):
                js["note"] = "waiting for the operator signal %s (or %s@<tag>)" % (sig, sig)
                return
            frozen = self.frozen_for(job)
            if frozen is None:
                js["note"] = "waiting for the loader setting of %s" % ", ".join(job.loader_from)
                return
            return self.start_run(job, js, env, frozen)
        if ph == "running":
            return self.poll_run(job, js, env)
        if ph == "archiving":
            rc = self.bg_rc(js["archive"])
            if rc is None:
                return
            if rc != 0:
                js["archive_retries"] = js.get("archive_retries", 0) + 1
                if js["archive_retries"] <= 2:
                    js["archive"] = self.start_archive(job, js, env)
                    return
                self.set_phase(job.id, "halted", "archive failed: " + self.bg_tail(js["archive"], 400))
                self.event(job.id, "halted", "%s: archive mirror failed, stack kept" % run, "alert")
                return
            if not job.teardown:
                js["ended"] = iso()
                self.set_phase(job.id, "done", "archived; stack kept")
                self.event(job.id, "job_finished", "%s %s finished and archived (stack kept)" % (job.kind, run))
                return
            js["teardown"] = self.bg("teardown-" + run, self.teardown_cmd(js["account"], env_p, run))
            self.set_phase(job.id, "tearing_down")
            return
        if ph == "tearing_down":
            rc = self.bg_rc(js["teardown"])
            if rc is None:
                return
            self.teardown_result(job, js, run, rc, "done")
        if ph == "teardown_unverified":
            return self.step_unverified(job, js, run, js["account"])

    def record_stack(self, run, acct_key):
        env = json.loads(self.stack_env_path(run).read_text())
        s = self.state["stacks"].setdefault(run, {})
        s.update(account=acct_key, created=env.get("created"), prices=env.get("prices"),
                 usd_per_h=stack_rate(env), domain=env["os"]["domain"],
                 cli_a=(env.get("clients") or [{}])[0].get("public_ip"),
                 service_software=(env["os"].get("service_software") or {}).get("CurrentVersion"))

    def start_deploy(self, job, js, ak, run, env_p):
        if self.is_existing(job):           # D-170: the last check before a deploy command is built
            return self.halt_existing(job, js, run, "the engine reached its deploy step")
        js["account"] = ak
        js.pop("queued_since", None)
        js["started"] = js.get("started") or iso()
        if env_p.exists():
            env_p.rename(env_p.with_suffix(".json.failed-%d" % int(now())))
        js["deploy"] = self.bg("deploy-%s-%d" % (run, js["retries"]), self.deploy_cmd(ak, run, env_p))
        js["hosts_visible"] = False
        self.set_phase(job.id, "deploying", "account %s" % ak)
        self.event(job.id, "job_started", "%s: deploying stack %s in account %s" % (job.kind, run, ak))

    def infra_failure(self, job, js, why, redeploy=False, reprepare=False):
        run = js["run"]
        if job.kind == "addendum":           # D-124: never redeploys or re-prepares a kept stack; the operator decides
            self.set_phase(job.id, "halted", "infrastructure failure: " + why[-300:])
            self.event(job.id, "halted", "%s: addendum halted: %s" % (run, why[-300:]), "alert")
            return
        if redeploy and self.is_existing(job):    # D-170: never torn down for a retry, never deployed again
            js["failures"] = js.get("failures", []) + [{"t": iso(), "why": why[-800:], "capacity": False}]
            return self.halt_existing(job, js, run, "infrastructure failure, no redeploy: " + why[-300:])
        env_p = self.stack_env_path(run)
        capacity = any(x in why for x in ("VcpuLimitExceeded", "InsufficientInstanceCapacity",
                                          "InstanceLimitExceeded"))
        js["failures"] = js.get("failures", []) + [{"t": iso(), "why": why[-800:], "capacity": capacity}]
        if redeploy and capacity:
            # not the stack's fault: tear down what was created, give the slot back and queue again
            self.event(job.id, "capacity", "%s: no capacity at deploy (%s); torn down and queued again" % (
                run, why[-200:]), "warn")
            js["teardown"] = self.bg("teardown-%s-cap%d" % (run, len(js["failures"])),
                                     self.teardown_cmd(js["account"], env_p, run))
            js["after_teardown"] = "queue"
            self.set_phase(job.id, "recovering", "capacity")
            return
        if js["retries"] >= int(self.bind.get("infra_retries", 1)):
            self.set_phase(job.id, "halted", "second infrastructure failure: " + why[-300:])
            self.event(job.id, "halted", "%s halted after a second failure: %s" % (js.get("run"), why[-300:]),
                       "alert")
            return
        js["retries"] += 1
        self.event(job.id, "auto_retry", "%s: infrastructure failure, one automatic retry: %s" % (
            js.get("run"), why[-300:]), "warn")
        if redeploy:
            js["teardown"] = self.bg("teardown-%s-retry" % run, self.teardown_cmd(js["account"], env_p, run))
            js["after_teardown"] = "deploy"
            self.set_phase(job.id, "recovering", "teardown before the retry")
        elif reprepare:
            js["prep"] = self.start_prepare(job, js, self.stack_env(run, job))
            self.set_phase(job.id, "preparing", "retry")
        else:
            self.set_phase(job.id, "checking", "retry")

    # ------------------------------------------------------------------ teardown verification
    VERIFY_UNKNOWN_RC = 4      # `obench verify`: a check failed for a reason other than not-found

    def verify_cmd(self, acct_key, env_p) -> str:
        a = self.acct(acct_key)
        prof = ("--profile %s" % a["profile"]) if a.get("profile") else ""
        return "%s -m obench.env verify --env %s %s" % (self.py(), env_p, prof)

    def teardown_result(self, job, js, run, rc, cont):
        """rc of teardown + verify. 0: gone, continue with `cont`; 4: existence unknown (credentials, throttling):
        `teardown_unverified`, re-verified every `reverify_s` until it is known; else: resources left, halted."""
        if rc == 0:
            return self.after_teardown(job, js, run, cont)
        if rc == self.VERIFY_UNKNOWN_RC:
            js["after_verify"] = cont
            js["unverified_since"] = iso()
            js["verify"] = None
            self.set_phase(job.id, "teardown_unverified", "could not verify the stack is gone")
            self.event(job.id, "teardown_unverified", "%s: teardown ran but the resources could not be verified "
                       "gone (describe calls failed: %s); re-verifying" % (run, self.bg_tail(js["teardown"], 300)),
                       "alert")
            return
        self.set_phase(job.id, "halted", "teardown/verify rc=%s" % rc)
        self.event(job.id, "halted", "teardown of %s not verified empty: %s" % (
            run, self.bg_tail(js["teardown"], 400)), "alert")

    def step_unverified(self, job, js, run, acct_key):
        v = js.get("verify")
        if v:
            rc = self.bg_rc(v)
            if rc is None:
                return
            js["verify"] = None
            js["verify_attempts"] = js.get("verify_attempts", 0) + 1
            if rc == 0:
                self.event(job.id, "teardown_verified", "%s verified gone after %d re-checks" % (
                    run, js["verify_attempts"]))
                return self.after_teardown(job, js, run, js.pop("after_verify", "done"))
            if rc != self.VERIFY_UNKNOWN_RC:
                self.set_phase(job.id, "halted", "re-verify found resources left (rc=%s)" % rc)
                self.event(job.id, "halted", "%s: resources left after teardown: %s" % (run, self.bg_tail(v, 400)),
                           "alert")
                return
            js["last_verify"] = iso()
        last = js.get("last_verify") or js.get("unverified_since")
        if now() - parse_iso(last) >= float(self.bind.get("reverify_s", 900)):
            js["verify"] = self.bg("verify-%s-%d" % (run, js.get("verify_attempts", 0)),
                                   self.verify_cmd(acct_key, self.stack_env_path(run)))

    def after_teardown(self, job, js, run, cont):
        self.mark_stack_down(run)
        if cont == "done":
            js["ended"] = iso()
            self.set_phase(job.id, "done", "torn down and verified empty")
            self.event(job.id, "job_finished", "%s %s finished; stack %s torn down and verified empty" % (
                job.kind, job.id, run))
            return
        if cont == "queue":
            js["account"] = None
            js["queued_since"] = iso()
            js.pop("queue_alerted", None)
            self._quota_cache.clear()
            self.set_phase(job.id, "queued", "waiting for capacity")
            return
        self.start_deploy(job, js, js["account"], run, self.stack_env_path(run))

    def step_recovering(self, job, js, run, env_p):
        rc = self.bg_rc(js["teardown"])
        if rc is None:
            return
        if rc != 0:
            return self.teardown_result(job, js, run, rc, js.pop("after_teardown", "deploy"))
        self.mark_stack_down(run)
        if js.pop("after_teardown", "deploy") == "queue":
            js["account"] = None
            js["queued_since"] = iso()
            js.pop("queue_alerted", None)
            self._quota_cache.clear()
            self.set_phase(job.id, "queued", "waiting for capacity")
        else:
            self.start_deploy(job, js, js["account"], run, env_p)

    def count_unreachable(self, job, js):
        js["unreachable"] = js.get("unreachable", 0) + 1
        if js["unreachable"] == 3:
            self.event(job.id, "unreachable", "%s client A not reachable 3 polls" % js.get("run"), "alert")
        if js["unreachable"] >= 30:
            self.infra_failure(job, js, "client A unreachable for 30 polls")
            js["unreachable"] = 0

    def datasets_ready(self, job, js) -> bool:
        """Every tier of the spec has its ready marker in the job's data bucket, and the samples are there. The marker
        is `dataset.ready_marker` (default `_READY`). `_READY` also satisfies `_VERIFIED`: campaign.dscopy writes
        `_READY` after the same per-file manifest check that `--no-ready` marks with `_VERIFIED`, so a spec that names
        `_VERIFIED` (a dataset bucket filled by tools/regen) accepts a tier `up` copied into the campaign's bucket."""
        a = self.acct(js["account"])
        marker = self.spec.doc["dataset"].get("ready_marker", "_READY")
        accept = [marker] + (["_READY"] if marker == "_VERIFIED" else [])
        missing = []
        for t, pfx in self.spec.doc["dataset"]["tiers"].items():
            if not any(self.aws(js["account"]).exists("s3api", "head-object", "--bucket", a["data_bucket"], "--key",
                                                      pfx.rstrip("/") + "/" + m) for m in accept):
                missing.append(t)
        if missing:
            js["note"] = "waiting for dataset %s in %s (%s)" % (",".join(missing), a["data_bucket"], " or ".join(accept))
            return self.data_wait(job, js)
        bad = self.prebuilt_problems(job, js)
        if bad:
            js["note"] = "waiting for pre-built OS-OPT bodies: " + "; ".join(bad)
            return self.data_wait(job, js)
        js.pop("data_wait_since", None)
        js.pop("data_wait_alerted", None)
        return self.samples_ready(job, js)

    DATA_WAIT_ALERT_S = 900

    def data_wait(self, job, js) -> bool:
        """D-118: a job that waits for its data (its stack may already be up and costing) alerts once after
        DATA_WAIT_ALERT_S, with the note naming what is missing. Returns False (not ready)."""
        t0 = js.setdefault("data_wait_since", iso())
        if not js.get("data_wait_alerted") and now() - parse_iso(t0) >= self.DATA_WAIT_ALERT_S:
            js["data_wait_alerted"] = iso()
            self.event(job.id, "data_wait", "%s waiting for data for %d min: %s" % (
                js.get("run"), self.DATA_WAIT_ALERT_S // 60, js.get("note")), "alert")
        return False

    def prebuilt_problems(self, job, js) -> list:
        """D-118: every `dataset.prebuilt` set of the job's tiers is in the job's data bucket: its ready marker
        (`_READY`, or `_VERIFIED` from tools/regen) and a manifest whose full-object SHA-256 (the checksum
        campaign.dscopy asks S3 for) equals the spec's pin. A loader that starts without them fails at G-03 after
        the stack was deployed and the other system loaded."""
        a = self.acct(js["account"])
        want = set(job.params.get("tiers") or (self.spec.doc["dataset"].get("tiers") or {}).keys())
        out = []
        for tier, pb in sorted((self.spec.doc["dataset"].get("prebuilt") or {}).items()):
            if tier not in want:
                continue
            pfx = pb["prefix"].rstrip("/") + "/"
            aws = self.aws(js["account"])
            if not any(aws.exists("s3api", "head-object", "--bucket", a["data_bucket"], "--key", pfx + m) is not None
                       for m in ("_READY", "_VERIFIED")):
                out.append("%s: no ready marker under %s" % (tier, pfx))
                continue
            h = aws.exists("s3api", "head-object", "--bucket", a["data_bucket"], "--key", pfx + "manifest.json",
                           "--checksum-mode", "ENABLED")
            if h is None:
                out.append("%s: no %smanifest.json" % (tier, pfx))
                continue
            got = h.get("ChecksumSHA256") if isinstance(h, dict) else None
            if got and pb.get("manifest_sha256"):
                hexd = base64.b64decode(got).hex()
                if hexd != pb["manifest_sha256"]:
                    out.append("%s: manifest sha256 %s... is not the pin %s..." % (
                        tier, hexd[:12], pb["manifest_sha256"][:12]))
        return out

    # ------------------------------------------------------------------ samples in each stack's account
    def sample_source(self) -> str:
        k = self.bind.get("dataset_source")
        if k:
            return k
        return next(k for k, a in self.bind["accounts"].items() if not a.get("profile"))

    def samples_ready(self, job, js) -> bool:
        """Every `dataset.samples` prefix (small datasets the plans read, e.g. the G-15 template re-test) exists in
        the job's data bucket: copied from the source account with a per-file SHA-256 check (campaign.dscopy),
        marked by `_READY`. False while a copy runs; a failed copy is an infrastructure failure."""
        samples = (self.spec.doc.get("dataset") or {}).get("samples") or {}
        src_k, ak = self.sample_source(), js["account"]
        if not samples or ak == src_k or self.acct(ak)["data_bucket"] == self.acct(src_k)["data_bucket"]:
            return True
        dst = self.acct(ak)["data_bucket"]
        cp = (js.get("sample_copy") or {})
        if cp.get("bg"):
            rc = self.bg_rc(cp["bg"])
            if rc is None:
                js["note"] = "copying samples to %s" % dst
                return False
            js["sample_copy"] = {"rc": rc, "at": iso(), "tail": self.bg_tail(cp["bg"], 400)}
            if rc != 0:
                self.infra_failure(job, js, "sample copy rc=%s: %s" % (rc, js["sample_copy"]["tail"]))
                return False
        missing = [n for n, s in samples.items() if not self.aws(ak).exists(
            "s3api", "head-object", "--bucket", dst, "--key", s["prefix"].rstrip("/") + "/_READY")]
        if not missing:
            return True
        if (js.get("sample_copy") or {}).get("rc") == 0:
            self.infra_failure(job, js, "samples %s still not ready after a successful copy" % missing)
            return False
        sp = self.acct(src_k).get("profile")
        dp = self.acct(ak).get("profile")
        cmds = []
        for n in missing:
            s = samples[n]
            pfx = s["prefix"].rstrip("/") + "/"
            cmds.append("%s -m obench.campaign.dscopy --src s3://%s/%s --dst s3://%s/%s --pinned %s --workers 4 "
                        "--src-profile %s%s" % (self.py(), self.acct(src_k)["data_bucket"], pfx, dst, pfx,
                                                s["manifest_sha256"], sp or "-",
                                                (" --profile %s" % dp) if dp else ""))
        js["sample_copy"] = {"bg": self.bg("samples-%s-%s" % (js["run"], int(now())), " && ".join(cmds)),
                             "samples": missing}
        js["note"] = "copying samples %s to %s" % (",".join(missing), dst)
        self.event(job.id, "samples_copy", "%s: copying samples %s to the stack account" % (js["run"],
                                                                                         ",".join(missing)))
        return False

    # ------------------------------------------------------------------ restart a round (operator signal, D-68)
    def begin_restart(self, job, js, sig, reason=None, auto=False):
        run = js["run"]
        if job.kind == "tune":
            js["conductor_run"] = (js.get("current_trial") or {}).get("conductor_run")
        if not js.get("conductor_run"):
            # no conductor ran in this attempt (it halted before its run started): nothing to stop or archive
            js["retries"] = 0
            js["errors"] = 0
            js.setdefault("restarts_without_run", []).append({"signal": sig, "at": iso(), "from_phase": js["phase"],
                                                              "note": (js.get("history") or [{}])[-1].get("note")})
            if job.kind == "tune":
                self.reset_tune(js)
            self.set_phase(job.id, "pending" if job.kind == "tune" else "checking",
                           "restart (%s): no conductor ran in this attempt" % sig)
            self.event(job.id, "restart", "%s: %s; no conductor ran in attempt %d, checking again" % (
                run, sig, int(js.get("attempt") or 1)), "warn")
            return
        n = len(js.get("aborted") or []) + 1
        last = (js.get("history") or [{}])[-1]
        reason = reason or "operator signal %s while %s%s" % (sig, js["phase"], (" (%s)" % last.get("note")) if
                                                              js["phase"] == "halted" and last.get("note") else "")
        env = self.stack_env(run, job)
        cr = js.get("conductor_run") or self.conductor_run_id(job, run)
        a = self.acct(js["account"])
        info = {"n": n, "conductor_run": cr, "signal": sig, "reason": reason[:1500], "from_phase": js["phase"],
                "conductor": js.get("conductor"), "requested": iso(),
                "archive": "s3://%s/runs/%s/aborted-%d/%s/" % (a["data_bucket"], run, n, cr),
                **({"auto": True} if auto else {})}
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        tb, _h, _n = self.code_tarball()
        # D-415: a job on the general-engine domain loads only OpenSearch; its restart drops only that domain's
        # targets and keeps the ClickHouse tables the stack's first job loaded
        systems = " --systems os" if (job.params.get("os_domain") or "own") != "own" else ""          # D-452
        script = ABORT_SCRIPT.format(job=job.id, n=n, cr=cr, cli_b=cli_b, round=int(job.round or 1), tb=tb.name,
                                     systems=systems,
                                     wait_s=int(self.bind.get("restart_stop_wait_s", 120)), archive=info["archive"])
        sp = self.home / "stacks" / run / ("abort-%s-%d.sh" % (job.id, n))
        sp.write_text(script)
        rj = self.home / "stacks" / run / ("abort-%s-%d.json" % (job.id, n))
        rj.write_text(json.dumps(info, indent=1, default=str))
        self.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/abort-%s-%d.done" % (job.id, n))
        for local, remote in ((str(tb), "camp/" + tb.name), (str(sp), "camp/abort-%s-%d.sh" % (job.id, n)),
                              (str(rj), "camp/abort-%s-%d.json" % (job.id, n))):
            r = self.scp_to(env, local, remote)
            if r.returncode != 0:
                raise RuntimeError("scp %s: %s" % (local, r.stderr[-300:]))
        r = self.ssh(env, "nohup bash ~/camp/abort-%s-%d.sh > /dev/null 2>&1 < /dev/null &" % (job.id, n), timeout=30)
        if r.returncode != 0:
            raise RuntimeError("abort start: " + r.stderr[-300:])
        js["restart"] = info
        self.set_phase(job.id, "aborting", "restart %d requested (%s)" % (n, sig) if not auto else
                       "automatic restart %d (%s)" % (n, reason[:300]))
        self.event(job.id, "restart", "%s: restart requested by %s; aborting attempt %s (%s)" % (
            run, sig, cr, reason[:300]), "warn")

    def reset_tune(self, js):
        """A restarted tune job starts over: preflight and every trial again, on the current data and code."""
        for k in ("trials", "current_trial", "preflight", "trial", "candidates", "selection", "trial_resumes",
                  "conductor_run", "conductor", "prep", "prep_result", "guard_alerted", "note"):
            js.pop(k, None)

    def poll_abort(self, job, js, env):
        info = js["restart"]
        r = self.ssh(env, "cat ~/camp/abort-%s-%d.done 2>/dev/null; tail -c 800 ~/camp/abort-%s-%d.log 2>/dev/null" % (
            job.id, info["n"], job.id, info["n"]))
        if r.returncode != 0:
            return self.count_unreachable(job, js)
        out = r.stdout
        if "ABORT=ok" in out:
            info.update(ended=iso(), log_tail=out[-600:])
            js.setdefault("aborted", []).append(info)
            js["attempt"] = info["n"] + 1
            for k in ("conductor_run", "conductor", "run_started", "halt_reported", "restart", "unreachable"):
                js.pop(k, None)
            js["resumes"] = 0
            js["retries"] = 0
            js["errors"] = 0
            # through `checking` again: dataset and samples in the account, guards, then the current code tree
            if job.kind == "tune":
                self.reset_tune(js)
            self.set_phase(job.id, "pending" if job.kind == "tune" else "checking",
                           "attempt %d: dataset, samples, guards, current code tree" % js["attempt"])
            self.event(job.id, "restart_prepared", "%s: attempt %s archived to %s and its targets dropped; "
                       "preparing attempt %d" % (js["run"], info["conductor_run"], info["archive"], js["attempt"]))
            return
        if "ABORT=fail" in out:
            info.update(ended=iso(), log_tail=out[-600:])
            self.set_phase(job.id, "halted", "restart failed: " + out[-300:])
            self.event(job.id, "halted", "%s: restart failed: %s" % (js["run"], out[-300:]), "alert")
            return
        if now() - parse_iso(info["requested"]) > float(self.bind.get("restart_timeout_s", 3600)):
            self.set_phase(job.id, "halted", "restart did not finish within the timeout")
            self.event(job.id, "halted", "%s: restart did not finish: %s" % (js["run"], out[-300:]), "alert")

    # ------------------------------------------------------------------ code and data on the clients
    def code_tarball(self) -> tuple:
        h, n = treehash(str(self.src))
        tb = self.home / "state" / ("code-%s.tgz" % h[:16])
        if not tb.exists():
            with tarfile.open(tb, "w:gz") as t:
                for d in CODE_TREE:
                    p = self.src / d
                    if p.exists():
                        t.add(p, arcname=d, filter=lambda ti: None if ("__pycache__" in ti.name or
                                                                      ti.name.endswith(".pyc") or
                                                                      ".pytest_cache" in ti.name) else ti)
        return tb, h, n

    def start_prepare(self, job, js, env) -> dict:
        tb, h, n = self.code_tarball()
        js["code_hash"] = h
        js["code_files"] = n
        ds = self.spec.doc["dataset"]
        a = self.acct(js["account"])
        # `params.tiers` of a job limits the tiers installed on its clients (a tier S round needs no tier M copy)
        want = set(job.params.get("tiers") or ds["tiers"])
        if job.params.get("workload") == "w2":
            # D-311: a W2 job installs its W2 tiers (spec `dataset.w2_tiers`, pinned by `dataset.w2_pins`) and no W1
            # tier; prepare puts them in /opt/obench/data/w2/<tier>/
            tiers = " ".join("--w2-tier %s=%s" % (t, p) for t, p in (ds.get("w2_tiers") or {}).items() if t in want)
            pins = {"w2/" + t: v for t, v in (ds.get("w2_pins") or {}).items() if t in want}
        else:
            tiers = " ".join("--tier %s=%s" % (t, p) for t, p in ds["tiers"].items() if t in want)
            pins = {t: v for t, v in dict(ds.get("pins") or {ds["tier"]: ds["manifest_sha256"]}).items() if t in want}
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        script = PREP_SCRIPT.format(run=env["run_id"], bucket=a["bucket"], tiers=tiers, hash=h,
                                    pins=" ".join("%s=%s" % kv for kv in sorted(pins.items())), cli_b=cli_b,
                                    tb=tb.name)
        sp = self.home / "stacks" / env["run_id"] / "prep.sh"
        sp.write_text(script)
        self.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/prep.done")
        for local, remote in ((str(tb), "camp/" + tb.name), (str(sp), "camp/prep.sh")):
            r = self.scp_to(env, local, remote)
            if r.returncode != 0:
                raise RuntimeError("scp %s: %s" % (local, r.stderr[-300:]))
        if env["os"].get("external"):
            self.copy_external_auth(env, cli_b)
        self.ssh(env, "nohup bash ~/camp/prep.sh > /dev/null 2>&1 < /dev/null &", timeout=30)
        return {"started": iso(), "code_hash": h}

    def copy_external_auth(self, env, cli_b) -> None:
        """D-171: the external domain's credentials file (the bindings' `os.basic_auth_file` on the controller, mode
        600) to EXTERNAL_AUTH_CLIENT on client A and from there to client B, mode 600 in a mode-700 directory. Never
        under ~/run, which the archive uploads; the file's content is never read or logged here."""
        src = (self.bind.get("os") or {}).get("basic_auth_file")
        if not src or not Path(src).is_file():
            raise RuntimeError("external OpenSearch domain: the bindings' os.basic_auth_file is missing")
        if os.stat(src).st_mode & 0o077:
            raise RuntimeError("external OpenSearch domain: %s must be mode 600" % src)
        d = os.path.dirname(EXTERNAL_AUTH_CLIENT)
        r = self.ssh(env, "install -d -m 700 %s" % d)
        if r.returncode != 0:
            raise RuntimeError("auth dir on client A: " + r.stderr[-300:])
        r = self.scp_to(env, src, EXTERNAL_AUTH_CLIENT)
        if r.returncode != 0:
            raise RuntimeError("scp auth file: " + r.stderr[-300:])
        cmd = "ch" + "mod 600 %s" % EXTERNAL_AUTH_CLIENT
        if cli_b:
            o = shlex.quote("ssh " + INTRA_OPTS)
            cmd += (" && ssh %s ubuntu@%s 'install -d -m 700 %s' && rsync -a -e %s %s ubuntu@%s:%s"
                    % (INTRA_OPTS, cli_b, d, o, EXTERNAL_AUTH_CLIENT, cli_b, EXTERNAL_AUTH_CLIENT))
        r = self.ssh(env, cmd)
        if r.returncode != 0:
            raise RuntimeError("auth file to the clients: " + r.stderr[-300:])

    def prebuilt_binding(self, acct_key) -> dict:
        """{tier: {bucket, prefix, sha256}} of the pre-built OS-OPT bulk sets in this account's data bucket."""
        out = {}
        for tier, pb in (self.spec.doc["dataset"].get("prebuilt") or {}).items():
            out[tier] = {"bucket": self.acct(acct_key)["data_bucket"], "prefix": pb["prefix"],
                         "sha256": pb.get("manifest_sha256")}
        return out

    def write_run_env(self, env, extra: dict) -> None:
        """Merge `extra` into ~/run/env-run.json on client A and copy it to client B. `os_label` is not a key of its
        own: it becomes the run env's `os.label`, the OpenSearch system's name in the reports (report.extos)."""
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        pyc = ("import json,sys; p='/home/ubuntu/run/env-run.json'; e=json.load(open(p)); x=json.loads(sys.argv[1]); "
               "lab=x.pop('os_label', None); e.update(x); "
               "lab and e.setdefault('os', {}).update(label=lab); "
               "json.dump(e, open(p,'w'), indent=1, sort_keys=True)")
        cmd = "python3 -c %s %s" % (shlex.quote(pyc), shlex.quote(json.dumps(extra)))
        if cli_b:
            cmd += " && rsync -a -e %s ~/run/ ubuntu@%s:run/" % (shlex.quote("ssh " + INTRA_OPTS), cli_b)
        r = self.ssh(env, cmd)
        if r.returncode != 0:
            raise RuntimeError("run env update: " + r.stderr[-400:])

    # ------------------------------------------------------------------ run / sweep
    def conductor_run_id(self, job, run) -> str:
        base = ("%s-%s" % (run, job.id.replace("_", "-")))[:36]
        n = int(self.state["jobs"][job.id].get("attempt") or 1)
        return base if n <= 1 else "%s-a%d" % (base, n)

    def start_run(self, job, js, env, frozen):
        run = js["run"]
        g = self.guards(js["account"], env, now() + job.estimate_h * 3600)
        js["guards"] = g
        if not g["ok"]:
            if any(p.startswith("G-01") for p in g["problems"]):
                self.set_phase(job.id, "rejected", "; ".join(g["problems"]))
                self.event(job.id, "g01_mismatch", "%s: %s" % (run, "; ".join(g["problems"])), "alert")
                return
            return self.infra_failure(job, js, "guards before run: " + "; ".join(g["problems"]))
        if job.kind == "sweep":
            p = job.params
            grids = p.get("grid") or {}
            lines = []
            pbf = " --prebuilt" if p.get("prebuilt") else ""
            for s in p.get("systems", ["os", "ch"]):
                lines.append("$PY -m obench.cli ingest-sweep --env ~/run/env-run.json --system {s} --grid {g} "
                             "--out ~/camp/sweep --ramp-s {r} --steady-s {st} --settle-s {se} --max-extend {mx}{nb} >> "
                             "~/camp/sweep.log 2>&1; echo \"{s}=$?\" >> ~/camp/sweep.rc".format(
                                 s=s, g=",".join(str(x) for x in grids[s]), r=p.get("ramp_s", 120),
                                 st=p.get("steady_s", 600), se=p.get("settle_s", 180), mx=p.get("max_extend", 5),
                                 nb=("" if p.get("bulk_step", True) else " --no-bulk-step") + (
                                     pbf if s == "os" else "")))
            if p.get("prebuilt"):
                self.write_run_env(env, {"datasets_prebuilt": self.prebuilt_binding(js["account"])})
            dbk = self.acct(js["account"])["data_bucket"]
            body = "\n".join(lines) + "\n$PY -m obench.archive ~/camp/sweep s3://%s/runs/%s/sweep/ >> ~/camp/sweep.log 2>&1\n" % (dbk, run)
            script = RUN_WRAPPER.format(body=body, done="~/camp/sweep.done")
        else:
            cr = self.conductor_run_id(job, run)
            js["conductor_run"] = cr
            loader = job_loader(job, self.loader_env(job, frozen))      # D-455
            extra = {"loader": loader, "datasets_prebuilt": self.prebuilt_binding(js["account"]), "campaign": {"name": self.spec.name, "job": job.id, "kind": job.kind,
                                                    "scored": job.scored, "round_index": job.round,
                                                    "spec_hash": self.spec.hash, "code_hash": js.get("code_hash"),
                                                    "loader_from": job.loader_from}}
            df = job.params.get("data_from")
            if df:
                # D-294: the campaign job whose load this round reads (a plan without a load step), for its reports
                extra["campaign"]["data_from"] = ({k: str(df[k]) for k in ("campaign", "job") if df.get(k)}
                                                  if isinstance(df, dict) else {"job": str(df)})
            # the spec's name of the OpenSearch system (pins.os_label) on every round, also on an existing stack, whose
            # env.json kept the label of the spec that deployed it (or none: a domain of the stack's own)
            lab = job.params.get("os_label") or (self.spec.doc.get("pins") or {}).get("os_label")
            if lab:
                extra["os_label"] = str(lab)
            # D-299: the job's OpenSearch logs layout, written on every round job (env-run.json is merged, so a job
            # without the parameter must not inherit an earlier job's daily layout)
            extra["os_logs_layout"] = dict(job.params.get("os_logs_layout") or {"layout": "single"})
            from .. import caches, oslayout, osspans
            oslayout.of(extra)
            oslayout.check(extra)
            oslayout.name_of(extra)               # D-367: the daily and ch-exact layouts need their name
            # D-320, D-321, D-322, D-323: the spans layout, the OS-OPT cache policy, the in-place cache conversion of
            # reused indices and the ClickHouse query settings of the job, written on every round job (env-run.json is
            # merged; a job without them gets the defaults: current spans, engine-default caches, no settings)
            extra["os_spans_layout"] = dict(job.params.get("os_spans_layout") or {"layout": "current"})
            extra[caches.POLICY_KEY] = str(job.params.get(caches.POLICY_KEY) or "default")
            extra["os_cache_convert"] = bool(job.params.get("os_cache_convert"))
            extra["ch_query_settings"] = dict(job.params.get("ch_query_settings") or {})
            # D-415: on a stack with a general-engine domain (env.os_gen), every round job writes the OpenSearch
            # record of its own domain (job_env), so the shared run env names the job's domain whichever job of the
            # stack wrote it last; a stack without one is unchanged
            if os_gen_keys(env):                                    # D-452: any of them
                extra["os"] = dict(env["os"])
                if (job.params.get("workload") or "w1") == "w2":     # D-416: the W2 index layout of the job's domain
                    from .. import w2schema
                    extra["os_w2_layout"] = w2schema.layout(job.params)
            # D-378, D-403: the job's overrides of the cluster settings the run expects the domain's owner to have set
            # (G-14 fails every OS-OPT unit while one differs); written on every round job, so a job without them
            # inherits none: the conductor puts them over its plan's and DEFAULT_EXPECTED (null drops a key)
            extra["os_expect_cluster_settings"] = dict(job.params.get("os_expect_cluster_settings") or {})
            from ..qualify import hooks as _hooks
            _hooks.expect_overrides(extra["os_expect_cluster_settings"], "job %s" % job.id)
            # D-360: the job's workload in the run env, so every process that reads env-run.json (the loader
            # workers, client B's units) names the W2 index and database; a W1 job writes none
            extra.update(workload_env(job.params))
            osspans.of(extra)
            caches.policy(extra)
            rec_extra = None
            if job.kind == "tuned_round":
                src = job.params.get("tuning_from") or next((d for d in job.needs if self.spec.job(d).kind == "tune"),
                                                            None)
                sel = (self.state.get("tuned") or {}).get(src)
                if sel is None:
                    raise RuntimeError("tuned round %s: no frozen T1 selection from %s" % (job.id, src))
                extra["tuning"] = sel["tuning"]
                rec_extra = {"tuning": sel["tuning"], "tuning_selection": {
                    "from": src, "candidates_sha256": sel.get("candidates_sha256"),
                    "systems": {s: {k: v.get(k) for k in ("layout", "load", "note")} for s, v in sel["systems"].items()}}}
            self.write_run_env(env, extra)
            plan = job.plan
            sel = "--round-index %d" % job.round if job.round else ""
            body = ("$PY -m obench.cli run --plan ../%s %s --env ~/run/env-run.json --run-id %s --runs ~/runs "
                    "$RESUME >> ~/runs/%s.log 2>&1" % (plan, sel, cr, cr))
            script = RUN_WRAPPER.format(body=body, done="~/runs/%s.done" % cr)
            self.write_record(job, js, env, frozen, extra=rec_extra)
        sp = self.home / "stacks" / run / ("run-%s.sh" % job.id)
        sp.write_text(script)
        r = self.scp_to(env, str(sp), "camp/run-%s.sh" % job.id)
        if r.returncode != 0:
            raise RuntimeError("scp run script: " + r.stderr[-300:])
        self.launch(env, job, resume=False)
        js["run_started"] = iso()
        self.set_phase(job.id, "running")
        self.event(job.id, "run_started", "%s %s started on %s%s" % (
            job.kind, job.id, run, (" with loader %s" % json.dumps(frozen)) if frozen else ""))

    def launch(self, env, job, resume: bool):
        cmd = "mkdir -p ~/runs; rm -f %s; RESUME=%s nohup bash ~/camp/run-%s.sh > /dev/null 2>&1 < /dev/null &" % (
            self.done_file(job), "--resume" if resume else "", job.id)
        r = self.ssh(env, cmd, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("launch: " + r.stderr[-300:])

    def done_file(self, job) -> str:
        if job.kind == "sweep":
            return "~/camp/sweep.done"
        return "~/runs/%s.done" % self.state["jobs"][job.id]["conductor_run"]

    def write_record(self, job, js, env, frozen, extra: dict | None = None, name: str | None = None):
        """The job's reproducibility record, archived with its results (engine commit + tree hash, dataset
        manifest hash, ServiceSoftwareVersion, CH tag, AZ ID, loader setting)."""
        rec = {"campaign": self.spec.name, "spec": os.path.relpath(self.spec.path, self.src), "spec_hash": self.spec.hash,
               "job": job.id, "kind": job.kind, "scored": job.scored, "plan": job.plan, "round_index": job.round,
               "stack": env["run_id"], "account_key": js["account"], "code_tree_hash": js.get("code_hash"),
               "code_commit": self.bind.get("commit") if js.get("code_hash") == treehash(str(self.src))[0] else None,
               "dataset": self.spec.doc["dataset"],
               "service_software": (js.get("guards") or {}).get("service_software"),
               "ch_tag": env["ch"].get("tag"), "az_id": env.get("az_id"), "loader_setting": frozen,
               "conductor_run": js.get("conductor_run"), "attempt": int(js.get("attempt") or 1),
               "aborted_attempts": js.get("aborted") or [], "written": iso(), **(extra or {})}
        last = (js.get("aborted") or [None])[-1]
        if isinstance(last, dict) and last.get("auto"):        # D-196: this attempt follows an automatic restart
            rec["attempt_note"] = "attempt %d after an automatic restart: %s" % (rec["attempt"],
                                                                                 str(last.get("reason") or "")[:400])
        name = name or job.id
        p = self.home / "stacks" / env["run_id"] / ("record-%s.json" % name)
        p.write_text(json.dumps(rec, indent=1, default=str))
        self.scp_to(env, str(p), "camp/record-%s.json" % name)
        js["record"] = rec

    def poll_run(self, job, js, env):
        run = js["run"]
        js["guards"] = g = self.guards(js["account"], env, None)
        if not g["ok"] and (g["update_in_window"] or any(p.startswith("G-01") for p in g["problems"])):
            if job.kind != "sweep":
                self.ssh(env, "touch ~/runs/%s/STOP" % js["conductor_run"])
            self.set_phase(job.id, "halted", "scoring halted: " + "; ".join(g["problems"]))
            self.event(job.id, "scoring_halted", "%s: %s" % (run, "; ".join(g["problems"])), "alert")
            return
        if job.kind == "sweep":
            r = self.ssh(env, "cat ~/camp/sweep.done 2>/dev/null; cat ~/camp/sweep.rc 2>/dev/null; "
                              "tail -n 3 ~/camp/sweep.log 2>/dev/null; ls ~/camp/sweep 2>/dev/null | tr '\\n' ' '")
            if r.returncode != 0:
                return self.count_unreachable(job, js)
            js["unreachable"] = 0
            js["progress"] = r.stdout[-800:]
            if "EXIT=" not in r.stdout:
                return
            return self.finish_sweep(job, js, env)
        cr = js["conductor_run"]
        r = self.ssh(env, "cat ~/runs/%s.done 2>/dev/null; echo ---; cat ~/runs/%s/state.json 2>/dev/null; "
                          "echo ---; pgrep -f 'run-%s.sh' > /dev/null && echo ALIVE; echo ---; "
                          "cat ~/runs/%s/progress.json 2>/dev/null; echo; echo ---; "
                          "grep -h '\"kind\": \"unit_end\"' ~/runs/%s/events.jsonl 2>/dev/null | tail -n 400"
                          % (cr, cr, job.id, cr, cr))
        if r.returncode != 0:
            return self.count_unreachable(job, js)
        js["unreachable"] = 0
        done, sj, alive, pj, ue = (r.stdout.split("---\n") + ["", "", "", "", ""])[:5]
        self.record_unit_ends(js, cr, ue)
        try:
            pg = json.loads(pj) if pj.strip() else None
        except ValueError:
            pg = None
        # D-79: the conductor's progress.json (step label, offered rate, OK and error counts, interim p99 of the
        # running unit), for Mission Control's running line
        js["progress"] = {k: pg.get(k) for k in ("written_at", "state", "step", "unit", "units_running", "counters",
                                                  "counters_source", "budget_s", "eta_unit_at", "eta_basis",
                                                  "unit_started_at", "interim", "memory")} \
            if isinstance(pg, dict) else None
        self.memory_guard(job, js)
        st = None
        try:
            st = json.loads(sj) if sj.strip() else None
        except ValueError:
            pass
        if st:
            js["conductor"] = summarize_conductor(st)
            # the publisher's units_status contract: the engine's own per-unit records, newer than the archived events
            js["units_status"] = round_units_status(st, js.get("conductor_run"))
        if js.get("repost"):
            # D-80: switch to the spec's post-plan once the running unit of the current post-plan has ended
            if "EXIT=" not in done and "ALIVE" in alive:
                return
            return self.repost(job, js, env, st)
        if "EXIT=" not in done:
            if "ALIVE" not in alive and st is not None:
                return self.conductor_stopped(job, js, env, st, "conductor process gone without a done file")
            return
        if st and st.get("state") in ("archived", "reported"):
            if st.get("report_error") and js.get("report_error") != st["report_error"]:
                # the run is complete but has no report: say so instead of showing a plain done
                js["report_error"] = st["report_error"]
                self.event(job.id, "report_failed", "%s: the run report was not built: %s" % (
                    js.get("conductor_run"), str(st["report_error"])[:300]))
            if job.post_plan and not js.get("post"):
                return self.post_plan_gate(job, js, env)
            if js.get("post"):
                js["post"].update(ended=iso(), state=st.get("state"))
                self.event(job.id, "post_plan_finished", "%s: post-plan %s %s" % (
                    js["run"], js["post"]["run"], st.get("state")))
            js["archive"] = self.start_archive(job, js, env)
            self.set_phase(job.id, "archiving", "conductor %s" % st.get("state"))
            return
        return self.conductor_stopped(job, js, env, st or {}, "conductor ended: %s" % done.strip())

    def post_plan_gate(self, job, js, env):
        """D-79: before the post-plan starts, optionally wait for the operator signal `params.post_plan_signal`
        (`<name>` or `<name>@<tag>`), then, with `params.post_plan_code`, install the engine's current code tree on
        both clients (code only: the loaded data and the datasets stay) and check its tree hash there. The job stays
        `running` meanwhile; its stack is not touched otherwise."""
        sig = job.params.get("post_plan_signal")
        if sig and not self.signal_given(sig):
            note = "main plan done; the post-plan waits for the operator signal %s" % sig
            if js.get("note") != note:
                js["note"] = note
                self.event(job.id, "post_plan_waiting", "%s: %s" % (js["run"], note))
            return
        if job.params.get("post_plan_code"):
            tb, h, n = self.code_tarball()
            pc = js.get("post_code") or {}
            if pc.get("hash") != h:
                cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
                sp = self.home / "stacks" / js["run"] / "code.sh"
                sp.write_text(CODE_SCRIPT.format(tb=tb.name, hash=h, tag=h[:16], cli_b=cli_b))
                self.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/code-%s.done" % h[:16])
                for local, remote_p in ((str(tb), "camp/" + tb.name), (str(sp), "camp/code.sh")):
                    r = self.scp_to(env, local, remote_p)
                    if r.returncode != 0:
                        raise RuntimeError("scp %s: %s" % (local, r.stderr[-300:]))
                self.ssh(env, "nohup bash ~/camp/code.sh > /dev/null 2>&1 < /dev/null &", timeout=30)
                js["post_code"] = {"hash": h, "files": n, "started": iso()}
                js["note"] = "installing code %s on both clients for the post-plan" % h[:12]
                self.event(job.id, "post_plan_code", "%s: code %s installing on both clients" % (js["run"], h[:12]))
                return
            r = self.ssh(env, "cat ~/camp/code-%s.done 2>/dev/null" % h[:16])
            if "CODE=fail" in r.stdout:
                self.set_phase(job.id, "halted", "post-plan code install: " + r.stdout[-400:])
                self.event(job.id, "halted", "%s: post-plan code install failed: %s" % (js["run"], r.stdout[-300:]),
                           "alert")
                return
            if "CODE=ok" not in r.stdout:
                return
            js["post_code"]["done"] = iso()
            js["code_hash"] = h
        return self.start_post_plan(job, js, env)

    def request_repost(self, job, js, sig):
        """D-80, signal `repost-<job>@<tag>`: the post-plan running now is replaced by the spec's post-plan (a
        changed `post_plan`). The running conductor gets a STOP file, so it halts before its next unit (the unit
        running now ends normally); the job then runs the new post-plan on the same load, through the usual gate
        (signal and code install). Only for a job that runs a post-plan other than the spec's."""
        post = js.get("post") or {}
        if js.get("phase") not in ("running", "halted") or not post.get("run") or post.get("plan") == job.post_plan:
            self.event(job.id, "repost_ignored", "%s: %s ignored (phase %s, post-plan %s, spec %s)" % (
                js.get("run"), sig, js.get("phase"), post.get("plan"), job.post_plan), "warn")
            return
        env = self.stack_env(js["run"], job)
        self.ssh(env, "touch ~/runs/%s/STOP" % post["run"], timeout=30)
        if js["phase"] == "halted":
            # the earlier post-plan halted (its units failed under the old rule): the job runs again for the new one
            self.set_phase(job.id, "running", "post-plan %s halted; replaced by %s" % (post["run"], job.post_plan))
        js["repost"] = {"signal": sig, "requested": iso(), "from_run": post["run"], "from_plan": post.get("plan"),
                        "to_plan": job.post_plan}
        js["note"] = "post-plan %s stops after its running unit; then %s" % (post.get("plan"), job.post_plan)
        self.event(job.id, "repost", "%s: %s: STOP written for %s; %s runs next on the same load" % (
            js["run"], sig, post["run"], job.post_plan))

    def repost(self, job, js, env, st):
        rp = js["repost"]
        if not rp.get("stopped"):
            post = js["post"]
            rp.update(stopped=iso(), state=(st or {}).get("state"))
            marker = json.dumps({"superseded": True, "label": "superseded (D-80)", "by_plan": job.post_plan,
                                 "at": iso(), "reason": "the post-plan was replaced (%s)" % rp["signal"]})
            self.ssh(env, "echo %s > ~/runs/%s/SUPERSEDED.json" % (shlex.quote(marker), post["run"]))
            post.update(ended=iso(), state=(st or {}).get("state"), superseded="D-80")
            js.setdefault("post_history", []).append(post)
            js["post"] = None
            js["conductor_run"] = js.get("main_conductor_run") or js["conductor_run"]
            js["conductor"] = js.get("main_conductor") or js.get("conductor")
            self.event(job.id, "post_plan_superseded", "%s: post-plan %s (%s) stopped and labelled superseded" % (
                js["run"], post["run"], post.get("plan")))
        return self.post_plan_gate(job, js, env)

    def start_post_plan(self, job, js, env):
        """The job's plan has finished: run its post-plan (D-71) as a second conductor run on the same stack and
        load (`--reuse-load`, the round's results through `--results-from`), then archive and tear down as usual.
        The job stays `running`; the conductor fields now follow the post-plan run. A replaced post-plan (D-80)
        runs as `<main>-tp<n>`."""
        main = js["conductor_run"]
        n = len(js.get("post_history") or [])
        cr = "%s-tp" % main if not n else "%s-tp%d" % (main, n + 1)
        js.pop("repost", None)
        sel = "--round-index %d" % job.round if job.round else ""
        body = ("$PY -m obench.cli run --plan ../%s %s --reuse-load --results-from %s --env ~/run/env-run.json "
                "--run-id %s --runs ~/runs $RESUME >> ~/runs/%s.log 2>&1" % (job.post_plan, sel, main, cr, cr))
        script = RUN_WRAPPER.format(body=body, done="~/runs/%s.done" % cr)
        sp = self.home / "stacks" / js["run"] / ("run-%s.sh" % job.id)
        sp.write_text(script)
        r = self.scp_to(env, str(sp), "camp/run-%s.sh" % job.id)
        if r.returncode != 0:
            raise RuntimeError("scp post-plan script: " + r.stderr[-300:])
        js["post"] = {"plan": job.post_plan, "run": cr, "after": main, "started": iso()}
        js["main_conductor_run"] = main
        js["main_conductor"] = js.get("conductor")
        js["conductor_run"] = cr
        js["resumes"] = 0
        self.launch(env, job, resume=False)
        self.event(job.id, "post_plan_started", "%s: %s finished; post-plan %s started as %s" % (
            js["run"], main, job.post_plan, cr))

    @staticmethod
    def record_unit_ends(js, cr, text):
        """The last `unit_end` event of every unit of conductor run `cr`, from its events.jsonl. The conductor
        writes a step's unit results to state.json only when the whole step ends, so a unit that failed while the
        other system's unit of the same step still runs (or before the conductor was killed) is known only here.
        Kept per conductor run (main and post-plan) in `unit_ends`, for the campaign status."""
        if not cr or not text.strip():
            return
        ends = (js.setdefault("unit_ends", {})).setdefault(cr, {})
        for line in text.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("kind") != "unit_end" or not e.get("unit"):
                continue
            old = ends.get(e["unit"])
            if old and str(old.get("ts") or "") > str(e.get("ts") or ""):
                continue
            ends[e["unit"]] = {"status": e.get("status"), "gates_failed": e.get("gates_failed") or [],
                               "ts": e.get("ts")}

    def memory_guard(self, job, js):
        """D-110: the conductor's memory reading from its progress.json. An alert when its resident size crosses the
        guard's limit (once per crossing); the last reading is kept as the job's `memory` (an OOM record uses it)."""
        from .. import memguard
        mem = (js.get("progress") or {}).get("memory")
        if not isinstance(mem, dict):
            return
        js["memory"] = dict(mem, conductor_run=js.get("conductor_run"))
        over = bool(mem.get("over"))
        if over and not js.get("mem_over"):
            self.event(job.id, "memory", "%s: %s; the kernel kills the conductor when the host runs out of memory" % (
                js.get("conductor_run"), memguard.line(mem)), "alert")
        js["mem_over"] = over

    def oom_stop(self, job, js, st, why) -> bool:
        """D-110: a conductor that ended with EXIT=137 (SIGKILL, in practice the kernel's OOM killer) is recorded in
        `ooms` with the time, its running units and the last memory reading, and raises an alert. A second EXIT=137
        of the same unit in the same conductor run halts the job at once with reason "out of memory": resuming it
        would repeat the kill. -> True when the job halted here."""
        m = re.search(r"EXIT=(\d+)", str(why))
        if not m or int(m.group(1)) != 137:
            return False
        pg = js.get("progress") or {}
        units = [u for u in (pg.get("units_running") or [pg.get("unit")]) if u]
        mem = js.get("memory") if (js.get("memory") or {}).get("conductor_run") == js.get("conductor_run") else None
        mem = mem or {}
        rec = {"conductor_run": js.get("conductor_run"), "at": iso(), "exit": 137, "units": units,
               "step": (st or {}).get("current") or pg.get("step"), "rss_mb": mem.get("rss_mb"),
               "mem_total_mb": mem.get("mem_total_mb"), "mem_available_mb": mem.get("mem_available_mb"),
               "peak_rss_mb": mem.get("peak_rss_mb"), "sample_at": mem.get("at")}
        prior = [o for o in js.get("ooms") or [] if o.get("conductor_run") == rec["conductor_run"] and (
            set(o.get("units") or []) & set(units) if units else o.get("step") == rec["step"])]
        js.setdefault("ooms", []).append(rec)
        what = ", ".join(units) or rec["step"] or "-"
        sample = ("last memory reading %s MB of %s MB at %s" % (rec["rss_mb"], rec["mem_total_mb"], rec["sample_at"])
                  if rec["rss_mb"] is not None else "no memory reading")
        self.event(job.id, "oom", "%s: conductor killed (EXIT=137, out of memory) during %s; %s" % (
            rec["conductor_run"], what, sample), "alert")
        if not prior:
            return False
        self.set_phase(job.id, "halted", "out of memory: the conductor was killed twice (EXIT=137) during %s; "
                                         "not resumed (a resume repeats the kill)" % what)
        self.event(job.id, "halted", "%s halted: out of memory twice during %s (%s)" % (
            js.get("run"), what, sample), "alert")
        return True

    def conductor_stopped(self, job, js, env, st, why):
        if self.oom_stop(job, js, st, why):
            return
        h = st.get("halted") or {}
        gate_states = ("qual_failed", "compat_blocked", "blocked_answers", "preflight_failed")
        reason = "%s; state %s; %s" % (why, st.get("state"), h.get("reason"))
        if isinstance(h.get("load_stop"), dict) and self.load_stop_restart(job, js, h, reason):
            return
        if st.get("state") in gate_states or "G-01" in str(h.get("reason")):
            self.set_phase(job.id, "halted", reason)
            self.event(job.id, "halted", "%s: gate decision, not resumed: %s" % (js["run"], reason), "alert")
            return
        if st.get("state") == "halted" and FAILED_UNITS_HALT.match(str(h.get("reason") or "").strip()) and \
                not self.bind.get("resume_failed_units_halt"):
            # a resume does not rerun the failed units (the conductor recounts them and skips their steps), so the
            # halt rule fires again after the next step whatever it does: halt now and name the recovery
            units = ", ".join((js.get("conductor") or {}).get("failed_units") or []) or "see the run's state"
            self.set_phase(job.id, "halted", "%s; failed: %s; not resumed: a resume does not rerun failed units "
                                            "(rerun-%s@<tag> reruns them, then resumes)" % (reason, units, job.id))
            self.event(job.id, "halted", "%s halted on failed units, not resumed: %s (failed: %s)" % (
                js["run"], reason, units), "alert")
            return
        if js["resumes"] >= int(self.bind.get("auto_resumes", 1)):
            self.set_phase(job.id, "halted", "second halt: " + reason)
            self.event(job.id, "halted", "%s halted a second time: %s" % (js["run"], reason), "alert")
            return
        js["resumes"] += 1
        # Every automatic resume of every conductor run of the job, for the campaign status (`resumes` is reset
        # when the post-plan starts, and the engine's event list is capped)
        js.setdefault("auto_resumes", []).append({"conductor_run": js.get("conductor_run"), "at": iso(),
                                                 "reason": str(reason)[:300]})
        self.event(job.id, "auto_resume", "%s: one automatic resume after: %s" % (js["run"], reason), "warn")
        self.stop_leftovers(job, env, js.get("conductor_run"))
        self.launch(env, job, resume=True)

    def auto_restart_limit(self, job) -> int:
        """D-196: automatic restarts per job after a load that stopped on an OS-OPT outcome no client could resolve:
        the job's `params.auto_restart_load_stops`, else the spec's, else the bindings', default 1; 0 turns them off."""
        for src in (job.params or {}, self.spec.doc, self.bind):
            if src.get("auto_restart_load_stops") is not None:
                return max(0, int(src["auto_restart_load_stops"]))
        return 1

    def load_stop_restart(self, job, js, h, reason) -> bool:
        """D-196: a conductor that halted because a load stopped on an OS-OPT outcome no client could resolve (D-195:
        items or a bulk answered 5xx or without a usable answer) is restarted once, as `restart-<job>@<tag>` does it
        (the attempt is archived, its targets dropped, attempt n+1 starts). Never for a ClickHouse insert, and never
        while the job is held. A second such stop, or one past the limit, halts with the reason and the recovery.
        -> True when this decided the job's phase."""
        ls = h["load_stop"]
        if not ls.get("os_side") or job.kind not in ("round", "tuned_round", "repro"):
            return False
        done = [a for a in js.get("aborted") or [] if isinstance(a, dict) and a.get("auto")]
        limit = self.auto_restart_limit(job)
        hist = "; ".join("attempt %s: %s" % (a.get("n"), str(a.get("reason") or "")[:200])
                         for a in js.get("aborted") or [] if isinstance(a, dict)) or "none before"
        if len(done) >= limit:
            if not limit:
                return False                     # turned off: the gate decision as before
            note = "%s; not restarted: the automatic restart was used (%d of %d; attempts: %s); restart-%s@<tag> " \
                   "restarts it" % (reason, len(done), limit, hist, job.id)
            self.set_phase(job.id, "halted", note)
            self.event(job.id, "halted", "%s: the load stopped again after an automatic restart, not restarted: %s "
                       "(restart-%s@<tag> restarts it)" % (js["run"], ls["text"], job.id), "alert")
            return True
        held = self.hold_of(job.id)
        if held:
            self.set_phase(job.id, "halted", "%s; not restarted automatically: the job is held (%s)" % (
                reason, held.get("reason")))
            self.event(job.id, "halted", "%s: %s; held, so not restarted automatically" % (js["run"], ls["text"]),
                       "alert")
            return True
        n = len(js.get("aborted") or []) + 1
        sig = "auto-restart-%s@%d" % (job.id, n)
        why = "automatic restart %d of %d: %s" % (len(done) + 1, limit, ls["text"])
        self.event(job.id, "auto_restart", "%s: %s; attempt %s (%s) is archived and attempt %d starts; attempts "
                   "before: %s" % (js["run"], why, js.get("attempt") or 1, js.get("conductor_run"), n + 1, hist),
                   "alert")
        try:
            self.begin_restart(job, js, sig, reason=why, auto=True)
        except Exception as e:  # noqa: BLE001  the restart could not start: halt with both reasons
            self.set_phase(job.id, "halted", "%s; the automatic restart could not start: %s" % (reason, str(e)[:300]))
            self.event(job.id, "halted", "%s: automatic restart failed to start: %s" % (js["run"], str(e)[:300]),
                       "alert")
            return True
        js.setdefault("restarts_done", []).append(sig)
        return True

    def stop_leftovers(self, job, env, cr):
        """Before a resume, end every process on both clients whose arguments name the stopped conductor run `cr`
        (driver workers, a unit run on client B), so the resumed step does not run beside the stopped run's queries
        (D-97). Alerts `leftovers` when one survives SIGKILL or the script fails."""
        if not cr:
            return
        cli_b = env["clients"][1]["private_dns"] if len(env.get("clients") or []) > 1 else ""
        r = self.ssh(env, LEFTOVER_SCRIPT.format(cr=cr, cli_b=cli_b), timeout=90)
        if r.returncode != 0 or "LEFT=" in r.stdout:
            out = (r.stdout + r.stderr).strip()[-300:] or "rc=%d" % r.returncode
            self.event(job.id, "leftovers", "%s: processes of %s may still run before the resume: %s" % (
                self.state["jobs"][job.id].get("run"), cr, out), "alert")

    def finish_sweep(self, job, js, env):
        run = js["run"]
        d = self.home / "stacks" / run / "sweep"
        d.mkdir(parents=True, exist_ok=True)
        frozen, ev = {}, {}
        for s in job.params.get("systems", ["os", "ch"]):
            name = "sweep-%s%s.json" % (s, "-pb" if (s == "os" and job.params.get("prebuilt")) else "")
            r = self.scp_from(env, "camp/sweep/" + name, str(d / name))
            if r.returncode != 0:
                continue
            res = json.loads((d / name).read_text())
            ev[s] = res
            if res.get("setting"):
                frozen[s] = res["setting"] | {"rule": res["rule"], "client_cpu_bound": res.get("client_cpu_bound"),
                                              "best_at_edge_after_extend": res.get("best_at_edge_after_extend")}
        js["sweep"] = {s: {"best": v.get("best"), "setting": v.get("setting"), "steps": v.get("steps")}
                       for s, v in ev.items()}
        missing = [s for s in job.params.get("systems", ["os", "ch"]) if s not in frozen]
        if missing:
            self.set_phase(job.id, "halted", "no setting passed the rule for %s" % missing)
            self.event(job.id, "halted", "sweep on %s: no setting passed the rule for %s" % (run, missing), "alert")
            return
        frozen["frozen_at"] = iso()
        frozen["evidence"] = "runs/%s/sweep/" % run
        self.state["frozen"][job.id] = frozen
        (self.home / "state" / ("frozen-%s.json" % job.id)).write_text(json.dumps({"frozen": frozen,
                                                                                    "sweeps": ev}, indent=1))
        txt = []
        if "os" in frozen:
            txt.append("OS-OPT %s bulks in flight, %s MB%s" % (frozen["os"]["conc"], frozen["os"]["bulk_mb"],
                                                              ", pre-built bodies" if frozen["os"].get("prebuilt")
                                                              else ""))
        if "ch" in frozen:
            txt.append("CH %s inserts in flight" % frozen["ch"]["conc"])
        self.event(job.id, "setting_frozen", "loader setting frozen: " + "; ".join(txt))
        js["archive"] = self.start_archive(job, js, env)
        self.set_phase(job.id, "archiving")

    def start_archive(self, job, js, env) -> dict:
        """Mirror the stack's archive prefix to the central campaign prefix (S3 to S3, from the controller)."""
        run = js["run"]
        a = self.acct(js["account"])
        src = "s3://%s/runs/%s/" % (a["data_bucket"], run)
        dst = "%s%s/" % (self.bind["mirror"], run)
        prof = ("--profile %s" % a["profile"]) if a.get("profile") else ""
        rec = self.home / "stacks" / run
        # the pre-built OS-OPT bulk bodies under runs/<stack>/prebuilt/ are load inputs (tens of GB), not results:
        # never copied (D-83, the controller's disk filled with them)
        ex = ARCHIVE_EXCLUDE
        cmd = "aws %s s3 sync %s %s --only-show-errors %s && aws s3 sync %s %srecords/ --only-show-errors " \
              "--exclude '*' --include 'record-*.json' --include 'sweep/*' --include 'env.json'" % (
                  prof, src, dst, ex, rec, dst)
        if a.get("profile"):
            # cross account: read with the account's role into a local copy, upload with the home role, then remove
            # the local copy (it is a staging area, not a result store)
            tmp = self.home / "mirror" / run
            cmd = "mkdir -p %s && aws %s s3 sync %s %s --only-show-errors %s && aws s3 sync %s %s --only-show-errors " \
                  "%s && aws s3 sync %s %srecords/ --only-show-errors --exclude '*' --include 'record-*.json' " \
                  "--include 'sweep/*' && rm -r %s" % (tmp, prof, src, tmp, ex, tmp, dst, ex, rec, dst, tmp)
        return self.bg("archive-%s-%s" % (run, job.id), cmd)

    # ------------------------------------------------------------------ publish
    def publish(self):
        self._last_upload = now()
        st = self.bind.get("status_s3")
        if not st:
            return
        for f in ("campaign-status.json", "index.html", "audit.json"):
            p = self.home / "www" / f
            if p.exists():
                subprocess.run(["aws", "s3", "cp", str(p), st + f, "--only-show-errors", "--sse", "AES256"],
                               capture_output=True, timeout=120)
        subprocess.run(["aws", "s3", "cp", str(self.state_path), st + "campaign-state.json", "--only-show-errors",
                        "--sse", "AES256"], capture_output=True, timeout=120)


def stack_rate(env: dict) -> float:
    p = env.get("prices") or {}
    if env["os"].get("external"):      # D-171: the external domain is not billed to this account
        p = dict(p, os_node=0, os_master=0)
    return (env["os"]["count"] * p.get("os_node", 0) + ((env["os"].get("masters") or {}).get("count", 0)) *
            p.get("os_master", 0) + env["ch"]["count"] * p.get("ch_node", 0) +
            len(env.get("clients") or []) * p.get("client", 0))


def summarize_conductor(st: dict) -> dict:
    steps = st.get("steps", [])
    done = [s for s in steps if s["status"] in ("done", "skipped", "invalid")]
    failed = [u["unit"] for s in steps for u in (s.get("units_result") or []) if u["status"] in ("failed", "invalid")]
    rounds = {}
    for s in steps:
        r = rounds.setdefault(str(s["round"]), [0, 0])
        r[1] += len(s.get("units") or [])
        if s in done:
            r[0] += len(s.get("units") or [])
    return {"state": st.get("state"), "current": st.get("current"), "halted": st.get("halted"), "rounds": rounds,
            "steps_done": len(done), "steps": len(steps),
            "units_done": sum(len(s.get("units") or []) for s in done),
            "units": sum(len(s.get("units") or []) for s in steps), "failed_units": failed,
            "fault_count": st.get("failed_units"), "not_counted": st.get("not_counted") or [],
            "first_start": min((s["started"] for s in steps if s.get("started")), default=None),
            # When the last finished step ended (the measured projection counts time up to it, not to now)
            "last_step_end": max((s["ended"] for s in done if s.get("ended")), default=None)}


def round_units_status(st: dict, conductor_run: str | None) -> list:
    """Per-unit records of a round's conductor from its state.json, for the job status (`units_status`, read by the
    Mission Control publisher at each engine poll): every unit of a finished step with its status and blocking
    gates. The conductor writes a step's unit results when the step ends, so a finished step's units are given the
    step's start and end (a unit rerun by `obench rerun` gets its rerun time as its end). Units of the running step
    are left out: the publisher marks them from the engine's `current` step. The publisher prefers its archived
    events for a unit whenever they are as new as this record."""
    out = []
    for s in st.get("steps") or []:
        if not s.get("ended"):
            continue
        res = {r.get("unit"): r for r in s.get("units_result") or [] if isinstance(r, dict) and r.get("unit")}
        rerun_at = {r.get("unit"): r.get("at") for r in s.get("reruns") or [] if isinstance(r, dict)}
        for u in s.get("units") or []:
            r = res.get(u)
            if r is None or not r.get("status") or r["status"] == "not_run":
                continue                 # D-195: a unit not run after a load stop is shown as not started
            out.append({"unit": u, "conductor_run": conductor_run, "status": r["status"],
                        "started_at": None if u in rerun_at else s.get("started"),
                        "ended_at": rerun_at.get(u) or s["ended"], "gates_failed": r.get("gates_failed") or [],
                        "error": r.get("error"), "step": s.get("key")})
    return out


ARCHIVE_EXCLUDE = "--exclude '*/prebuilt/*' --exclude 'prebuilt/*'"
# D-171: where the clients keep an external OpenSearch domain's credentials file (mode 600, outside ~/run)
EXTERNAL_AUTH_CLIENT = "/home/ubuntu/.obench/os-basic-auth.json"
INTRA_OPTS = ("-i /opt/obench/keys/intra -o StrictHostKeyChecking=accept-new "
              "-o UserKnownHostsFile=/opt/obench/keys/known_hosts -o ConnectTimeout=10")

PREP_SCRIPT = """#!/bin/bash
# Campaign preparation on client A (written by the campaign engine): code tree, dataset fetch + SHA-256 check,
# run env, copy to client B, tree hash check on both clients. Done file ~/camp/prep.done (PREP=ok|fail).
set -uo pipefail
PY=/opt/obench/venv/bin/python
B={cli_b}
O="{intra}"
fail() {{ echo "PREP=fail $*" > ~/camp/prep.done; exit 1; }}
{{
mkdir -p ~/obench.new ~/run && rm -rf ~/obench.new/* && tar -xzf ~/camp/{tb} -C ~/obench.new || fail untar
rsync -a --delete ~/obench.new/ ~/obench/ || fail rsync-local
HA=$(python3 ~/obench/tools/treehash.py ~/obench | cut -d' ' -f1)
[ "$HA" = "{hash}" ] || fail "tree hash cli-a $HA != {hash}"
cd ~/obench/harness
$PY -m obench.env pull --run-id {run} --bucket {bucket} --out ~/run/env.json || fail env-pull
sudo mkdir -p /opt/obench/data && sudo chown ubuntu:ubuntu /opt/obench/data
t0=$(date +%s)
$PY -m obench.prepare --env ~/run/env.json --out ~/run/env-run.json --dest /opt/obench/data {tiers} || fail "dataset fetch/verify"
echo "fetch seconds=$(( $(date +%s) - t0 ))"
for TP in {pins}; do
  M=$(sha256sum /opt/obench/data/${{TP%%=*}}/manifest.json | cut -d' ' -f1)
  [ "$M" = "${{TP#*=}}" ] || fail "manifest sha256 of ${{TP%%=*}} $M != pinned"
done
$PY - <<'P'
import json, os
p = os.path.expanduser("~/run/env-run.json")
e = json.load(open(p))
e["gates_passed"] = {{"G-16": False}}
e["g16_detail"] = "REBOOT_NODE fails on the tested OS-OPT build; no cold test (D-43)"
json.dump(e, open(p, "w"), indent=1, sort_keys=True)
P
if [ -n "$B" ]; then
  rsync -a --delete --exclude __pycache__ -e "ssh $O" ~/obench/ ubuntu@$B:obench/ || fail push-code
  rsync -a -e "ssh $O" ~/run/ ubuntu@$B:run/ || fail push-env
  ssh $O ubuntu@$B "sudo mkdir -p /opt/obench/data && sudo chown ubuntu:ubuntu /opt/obench/data" || fail mkdir-b
  rsync -a --delete -e "ssh $O" /opt/obench/data/ ubuntu@$B:/opt/obench/data/ || fail push-data
  HB=$(ssh $O ubuntu@$B "python3 /home/ubuntu/obench/tools/treehash.py /home/ubuntu/obench" | cut -d' ' -f1)
  [ "$HB" = "{hash}" ] || fail "tree hash cli-b $HB != {hash}"
  for TP in {pins}; do
    MB=$(ssh $O ubuntu@$B "sha256sum /opt/obench/data/${{TP%%=*}}/manifest.json" | cut -d' ' -f1)
    [ "$MB" = "${{TP#*=}}" ] || fail "cli-b manifest of ${{TP%%=*}} $MB"
  done
fi
echo "PREP=ok code $HA" > ~/camp/prep.done
}} >> ~/camp/prep.log 2>&1
""".replace("{intra}", INTRA_OPTS)

ABORT_SCRIPT = r"""#!/bin/bash
# Written by the campaign engine (restart of job {job}, attempt {cr}): stop the conductor, stop its loaders on both
# clients, archive the run folder with the reason, drop the attempt's load targets. Done file ~/camp/abort-{job}-{n}.done
set -uo pipefail
PY=/opt/obench/venv/bin/python
B={cli_b}
O="{intra}"
CR={cr}
fail() {{ echo "ABORT=fail $*" > ~/camp/abort-{job}-{n}.done; exit 1; }}
kill_groups() {{    # every process group that has a process whose arguments name the attempt
  for p in $(pgrep -f -- "$CR"); do
    g=$(ps -o pgid= -p "$p" | tr -d ' '); [ -n "$g" ] && [ "$g" != "$(ps -o pgid= -p $$ | tr -d ' ')" ] && kill -"$1" -- -"$g" 2>/dev/null
  done
  pkill -"$1" -f "camp/run-{job}.sh" 2>/dev/null
}}
{{
date -u +%FT%TZ
[ -d ~/runs/$CR ] && touch ~/runs/$CR/STOP
for i in $(seq 1 {wait_s}); do pgrep -f -- "--run-id $CR" > /dev/null || pgrep -f "camp/run-{job}.sh" > /dev/null || break; sleep 1; done
kill_groups TERM; sleep 10; kill_groups KILL
if [ -n "$B" ]; then
  # the bracket keeps the pattern from matching the remote shell that runs the loop
  PAT="[${{CR:0:1}}]${{CR:1}}"
  ssh $O ubuntu@$B "for s in TERM KILL; do for p in \$(pgrep -f -- '$PAT'); do g=\$(ps -o pgid= -p \$p | tr -d ' '); [ -n \"\$g\" ] && kill -\$s -- -\$g 2>/dev/null; done; sleep 10; done; true" || fail "stop loaders on client B"
  ssh $O ubuntu@$B "pgrep -f -- '$PAT'" && fail "client B still runs processes of $CR"
  rsync -a --update -e "ssh $O" ubuntu@$B:runs/$CR/ ~/runs/$CR/ 2>/dev/null
fi
pgrep -f -- "--run-id $CR" && fail "conductor of $CR still running"
mkdir -p ~/runs/$CR
cp ~/camp/abort-{job}-{n}.json ~/runs/$CR/ABORTED.json || fail "reason file"
cp ~/runs/$CR.log ~/runs/$CR/conductor.log 2>/dev/null
cd ~/camp && rm -rf abort-code-{n} && mkdir abort-code-{n} && tar -xzf ~/camp/{tb} -C abort-code-{n} || fail "untar code"
cd ~/camp/abort-code-{n}/harness      # the current code tree: the stack may still hold an older one
rm -f ~/runs/$CR/.archive-state.json
$PY -m obench.archive ~/runs/$CR {archive} || fail archive
$PY -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id $CR --round {round}{systems} --out ~/runs/$CR.dropped.json || fail "drop targets"
mv ~/runs/$CR ~/runs/$CR.aborted-{n}
echo "ABORT=ok archived {archive}" > ~/camp/abort-{job}-{n}.done
}} >> ~/camp/abort-{job}-{n}.log 2>&1
""".replace("{intra}", INTRA_OPTS)

# Run on client A before an automatic resume. The trailing `/` and `( |$)` keep `<cr>-tp` and `<cr>-a2` out; the
# brackets keep the patterns from matching the shells that carry them. Ingest stream senders name no run (they are
# `multiprocessing.spawn` children) and are not matched: they end through their own parent-death guard (D-111).
LEFTOVER_SCRIPT = r"""P='[/]runs/{cr}/|[-]-run-id {cr}( |$)'
B={cli_b}
for s in TERM KILL; do
  pkill -$s -f -- "$P"
  [ -n "$B" ] && ssh {intra} ubuntu@$B "pkill -$s -f -- '$P'"
  sleep 5
done
pgrep -f -- "$P" > /dev/null && echo LEFT=client-a
[ -z "$B" ] || ssh {intra} ubuntu@$B "pgrep -f -- '$P' > /dev/null && echo LEFT=client-b; true"
true
""".replace("{intra}", INTRA_OPTS)

CODE_SCRIPT = """#!/bin/bash
# Code-only install on both clients (written by the campaign engine before a post-plan, D-79): untar the code tree,
# check its tree hash on client A, copy it to client B and check it there. Data and run env stay. Done file
# ~/camp/code-{tag}.done (CODE=ok|fail).
set -uo pipefail
B={cli_b}
O="{intra}"
D=~/camp/code-{tag}.done
fail() {{ echo "CODE=fail $*" > $D; exit 1; }}
{{
date -u +%FT%TZ
mkdir -p ~/obench.new && rm -rf ~/obench.new/* && tar -xzf ~/camp/{tb} -C ~/obench.new || fail untar
rsync -a --delete --exclude __pycache__ ~/obench.new/ ~/obench/ || fail rsync-local
HA=$(python3 ~/obench/tools/treehash.py ~/obench | cut -d' ' -f1)
[ "$HA" = "{hash}" ] || fail "tree hash cli-a $HA != {hash}"
if [ -n "$B" ]; then
  rsync -a --delete --exclude __pycache__ -e "ssh $O" ~/obench/ ubuntu@$B:obench/ || fail push-code
  HB=$(ssh $O ubuntu@$B "python3 /home/ubuntu/obench/tools/treehash.py /home/ubuntu/obench" | cut -d' ' -f1)
  [ "$HB" = "{hash}" ] || fail "tree hash cli-b $HB != {hash}"
fi
echo "CODE=ok code $HA" > $D
}} >> ~/camp/code.log 2>&1
""".replace("{intra}", INTRA_OPTS)

RUN_WRAPPER = """#!/bin/bash
# Written by the campaign engine. Started with RESUME="" or RESUME=--resume.
PY=/opt/obench/venv/bin/python
cd ~/obench/harness
{body}
echo "EXIT=$?" > {done}
"""


def run_engine(spec, bindings, once=False, poll_s=60):
    Engine(spec, bindings).run(once=once, poll_s=poll_s)

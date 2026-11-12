# SPDX-License-Identifier: Apache-2.0
"""Campaign engine: job state machines over stacks, polled every `poll_s` seconds; all state in one JSON file
(local, mirrored to S3 after every change) so a restarted engine continues where it was.

Stack job phases (sweep, round, tuned_round, repro, experiment):
    pending -> queued (no capacity) -> deploying -> waiting_ready -> checking -> preparing -> ready
    -> running -> archiving -> tearing_down -> done
    halted (needs an operator: second failure, guard violation, G-01 mismatch), failed_deploy
    Operator `restart-<job>@<tag>` (round, tuned_round, repro; halted or running, D-68): aborting (STOP, then the
    conductor and its loaders are stopped, the attempt's run folder is archived under `aborted-<n>/` with the reason,
    its load targets are dropped on both engines) -> preparing (current code tree) -> ready -> running as a new
    conductor run `<run>-<job>-a<n+1>`; every aborted attempt is listed in the job record.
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

Code tree: the engine hashes the code tree it ships to the clients (bindings `src`) with that tree's own
tools/treehash.py, the rule the client hosts run, so `src` must contain tools/ (deploy/oneclick.py ships the files of
`git ls-files`, which include it); without it the engine stops at start.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import tarfile
import time
from pathlib import Path

from .guards import GuardsMixin
from .helpers import iso, now, parse_iso, stack_rate, summarize_conductor, treehash  # noqa: F401  (engine API)
from .postplan import CODE_SCRIPT, PostPlanMixin  # noqa: F401
from .restart import ABORT_SCRIPT, RestartMixin  # noqa: F401
from .scripts import ARCHIVE_EXCLUDE, INTRA_OPTS, PREP_SCRIPT, RUN_WRAPPER  # noqa: F401
from .spec import load_bindings, load_spec
from .tune import TuneMixin
from .vocab import HOLD_PASSES, RESTARTABLE, TERMINAL, restart_phases

STACK_VCPU = {"headline": 112, "smoke": 28, "dev": 8}     # EC2 vCPU per stack: CH hosts + 2 clients (OS-OPT is managed)


class Engine(GuardsMixin, TuneMixin, RestartMixin, PostPlanMixin):
    """The campaign engine (the guards, tune, restart and post-plan parts are in their own modules)."""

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
            st["jobs"].setdefault(j.id, {"phase": "pending", "kind": j.kind, "stack": j.stack, "history": [],
                                         "retries": 0, "resumes": 0})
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

    def stack_env_path(self, run: str) -> Path:
        return self.home / "stacks" / run / "env.json"

    def stack_env(self, run: str) -> dict | None:
        p = self.stack_env_path(run)
        if not p.exists():
            for sb in self.bind["stacks"].values():          # a leased stack: its owner's env, copied once
                if sb.get("run_id") == run and sb.get("env_from") and Path(sb["env_from"]).exists():
                    import shutil
                    p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy(sb["env_from"], p)
                    kh = Path(sb["env_from"]).parent / "known_hosts"
                    if kh.exists():
                        shutil.copy(kh, p.parent / "known_hosts")
        if not p.exists():
            return None
        e = json.loads(p.read_text())
        e["ssh"]["key_file"] = str(Path(self.bind["key_dir"]) / ("obench-%s.pem" % e["run_id"]))
        return e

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
            if once or (not persistent and all(self.state["jobs"][j.id]["phase"] in TERMINAL
                                               for j in self.spec.jobs)):
                self.save(upload=True)
                return
            time.sleep(max(5.0, poll_s - (now() - t0)))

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
            if js["phase"] not in restart_phases(job.kind):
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
        env = self.stack_env(run)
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


    # ------------------------------------------------------------------ stack jobs
    def deploy_cmd(self, acct_key, run, env_p) -> str:
        a = self.acct(acct_key)
        ttl = self.bind.get("ttl") or iso(now() + 4 * 86400)
        cidrs = " ".join("--ssh-cidr %s" % c for c in self.bind["ssh_cidrs"])
        prof = ("--profile %s" % a["profile"]) if a.get("profile") else ""
        return ("%s -m obench.env deploy --topology %s --run-id %s --env %s %s --bucket %s --data-bucket %s "
                "--subnet %s %s --ttl %s --key-dir %s && %s -m obench.env wait --env %s %s" % (
                    self.py(), self.spec.doc.get("topology", "headline"), run, env_p, prof, a["bucket"],
                    a["data_bucket"], a["subnet"], cidrs, ttl, self.bind["key_dir"], self.py(), env_p, prof))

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
            if sb.get("existing") and env_p.exists():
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
        env = self.stack_env(run)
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
            js["prep"] = self.start_prepare(job, js, self.stack_env(run))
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
        """Every tier of the spec has `_READY` in the job's data bucket, and the samples are there."""
        a = self.acct(js["account"])
        missing = []
        for t, pfx in self.spec.doc["dataset"]["tiers"].items():
            r = self.aws(js["account"]).exists("s3api", "head-object", "--bucket", a["data_bucket"], "--key",
                                               pfx.rstrip("/") + "/" + self.spec.doc["dataset"].get(
                                                   "ready_marker", "_READY"))
            if not r:
                missing.append(t)
        if missing:
            js["note"] = "waiting for dataset %s in %s (_READY)" % (",".join(missing), a["data_bucket"])
            return False
        return self.samples_ready(job, js)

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


    # ------------------------------------------------------------------ code and data on the clients
    def code_tarball(self) -> tuple:
        h, n = treehash(str(self.src))
        tb = self.home / "state" / ("code-%s.tgz" % h[:16])
        if not tb.exists():
            with tarfile.open(tb, "w:gz") as t:
                for d in ("harness", "infra", "plans", "queries", "schemas", "tools", "generator", "README.md"):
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
        tiers = " ".join("--tier %s=%s" % (t, p) for t, p in ds["tiers"].items())
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        pins = dict(ds.get("pins") or {ds["tier"]: ds["manifest_sha256"]})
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
        self.ssh(env, "nohup bash ~/camp/prep.sh > /dev/null 2>&1 < /dev/null &", timeout=30)
        return {"started": iso(), "code_hash": h}

    def prebuilt_binding(self, acct_key) -> dict:
        """{tier: {bucket, prefix, sha256}} of the pre-built OS-OPT bulk sets in this account's data bucket."""
        out = {}
        for tier, pb in (self.spec.doc["dataset"].get("prebuilt") or {}).items():
            out[tier] = {"bucket": self.acct(acct_key)["data_bucket"], "prefix": pb["prefix"],
                         "sha256": pb.get("manifest_sha256")}
        return out

    def write_run_env(self, env, extra: dict) -> None:
        """Merge `extra` into ~/run/env-run.json on client A and copy it to client B."""
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        pyc = ("import json,sys; p='/home/ubuntu/run/env-run.json'; e=json.load(open(p)); "
               "e.update(json.loads(sys.argv[1])); json.dump(e, open(p,'w'), indent=1, sort_keys=True)")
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
            loader = self.loader_env(job, frozen)
            extra = {"loader": loader, "datasets_prebuilt": self.prebuilt_binding(js["account"]), "campaign": {"name": self.spec.name, "job": job.id, "kind": job.kind,
                                                    "scored": job.scored, "round_index": job.round,
                                                    "spec_hash": self.spec.hash, "code_hash": js.get("code_hash"),
                                                    "loader_from": job.loader_from}}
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
                          "cat ~/runs/%s/progress.json 2>/dev/null" % (cr, cr, job.id, cr))
        if r.returncode != 0:
            return self.count_unreachable(job, js)
        js["unreachable"] = 0
        done, sj, alive, pj = (r.stdout.split("---\n") + ["", "", "", ""])[:4]
        try:
            pg = json.loads(pj) if pj.strip() else None
        except ValueError:
            pg = None
        # D-79: the conductor's progress.json (step label, offered rate, OK and error counts, interim p99 of the
        # running unit), for Mission Control's running line
        js["progress"] = {k: pg.get(k) for k in ("written_at", "state", "step", "unit", "units_running", "counters",
                                                  "counters_source", "budget_s", "eta_unit_at", "interim")} \
            if isinstance(pg, dict) else None
        st = None
        try:
            st = json.loads(sj) if sj.strip() else None
        except ValueError:
            pass
        if st:
            js["conductor"] = summarize_conductor(st)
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


    def conductor_stopped(self, job, js, env, st, why):
        h = st.get("halted") or {}
        gate_states = ("qual_failed", "compat_blocked", "blocked_answers", "preflight_failed")
        reason = "%s; state %s; %s" % (why, st.get("state"), h.get("reason"))
        if st.get("state") in gate_states or "G-01" in str(h.get("reason")):
            self.set_phase(job.id, "halted", reason)
            self.event(job.id, "halted", "%s: gate decision, not resumed: %s" % (js["run"], reason), "alert")
            return
        if js["resumes"] >= int(self.bind.get("auto_resumes", 1)):
            self.set_phase(job.id, "halted", "second halt: " + reason)
            self.event(job.id, "halted", "%s halted a second time: %s" % (js["run"], reason), "alert")
            return
        js["resumes"] += 1
        self.event(job.id, "auto_resume", "%s: one automatic resume after: %s" % (js["run"], reason), "warn")
        self.launch(env, job, resume=True)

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


def run_engine(spec, bindings, once=False, poll_s=60):
    Engine(spec, bindings).run(once=once, poll_s=poll_s)

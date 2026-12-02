# SPDX-License-Identifier: Apache-2.0
"""Engine rerun support: recover a halted round on its loaded data.

Operator signal `rerun-<job>@<tag>` (written by `obench campaign rerun <job> <unit,...> --reason TEXT`, its body a
JSON object {units, reason}): for a job that is `halted`, or `running` with no conductor process alive (between
steps), or (D-362) `done` with failed units, whose clients are idle (CPU under IDLE_CPU_PCT on both, no obench run or rerun process), the engine

1. writes a rerun script to client A that runs `obench rerun <run> <unit> --reason ...` for every unit and records
   each unit's exit code in a done file. Units of different engines run at the same time (each on its own client, as
   in its step); units of the same engine (two OS-OPT units, or ClickHouse units of both schemas) run one after
   another in the order given, as the conductor's lanes run them (D-187), so no two of them load one engine at once. When the
   engine's code tree differs from the one on the clients (a fix installed in the engine's `src`), the script first
   installs the engine's tree on both clients through the engine's code-only install (CODE_SCRIPT: untar, tree hash
   on client A, copy to client B, tree hash there; data and run env stay), so the reruns and the resumed conductor
   run the fixed code on the loaded data. A failed install ends the rerun with `CODE=fail` and the job halted. The
   binding `rerun_refresh_code: false` keeps the clients' code;
2. moves the job to `rerunning` and polls the units' attempts (state, start, end) into `js["rerun"]`;
3. when every rerun unit's current attempt ended `done`, resumes the conductor with `--resume` through the job's own
   run script (the halt counter is recounted from the attempts there: units fixed by a rerun drop out, results of a
   test such as a D-77 failure or a knee search without a knee are counted apart) and moves the job to `running`;
   when a rerun unit did not end `done`, the job goes back to `halted` with the reason, and nothing is resumed.

D-437: a signal body may carry `loader_override` ({key: value}, the keys in conductor.LOADER_OVERRIDE: the
OpenSearch bulk re-send cap per client; D-446: the OpenSearch bulk size and index settings of the indices the load
creates, obench.loadoverride) for OpenSearch load units only: each rerun's `obench rerun` gets it as
`--loader-override`, the load runs with it, and the job's rerun record, the unit attempt and the load result
(loader_setting) keep it. Any other key or unit is refused.

D-373: a signal whose body has `remeasure: true` (`obench campaign rerun --remeasure`) and names TC-STO-01 units only
is also accepted for a job that ended `done` with no failed unit: storage is measured again on the loaded data (for
example once OpenSearch's merges after the load are over), the conductor is resumed and the job ends again, and its
report is built again; the earlier attempt is kept as superseded with the reason.

A request that does not meet these conditions is refused with the reason (event `rerun_refused`) and changes nothing.
Every unit's attempts are kept in `js["attempt_history"]` (attempt, status, start, end, reason)."""
from __future__ import annotations

import json
import re
import shlex

IDLE_CPU_PCT = 10.0
REMEASURE = re.compile(r"^r\d+-TC-STO-01-(os|ch|cs)$")     # D-373: the units a --remeasure rerun may name
RERUN_PHASE = "rerunning"

PROBE = r'''
import json, os, sys, time
run, units, n = sys.argv[1], sys.argv[2].split(","), sys.argv[3]
def cpu():
    def r():
        v = [int(x) for x in open('/proc/stat').readline().split()[1:]]
        return sum(v), v[3] + v[4]
    a = r(); time.sleep(2); b = r()
    return round(100 * (1 - (b[1] - a[1]) / max(1, b[0] - a[0])), 1)
out = {"units": {}}
OPTS = ["-i", "/opt/obench/keys/intra", "-o", "StrictHostKeyChecking=accept-new", "-o",
        "UserKnownHostsFile=/opt/obench/keys/known_hosts", "-o", "ConnectTimeout=10"]
def client_b():
    try:
        e = json.load(open(os.path.expanduser("~/run/env-run.json")))
        return (e.get("clients") or [{}, {}])[1].get("private_dns")
    except Exception:
        return None
def live_of(u, k):
    # The rerun unit's live counters (<attempt>/live.json), here or on client B where the unit runs there
    p = os.path.expanduser("~/runs/%s/%s/a%s/live.json" % (run, u, k))
    try:
        return json.load(open(p))
    except Exception:
        pass
    b = client_b()
    if not b:
        return None
    import subprocess
    try:
        t = subprocess.run(["ssh", *OPTS, "ubuntu@%s" % b, "cat %s" % p], capture_output=True, text=True,
                           timeout=20).stdout
        return json.loads(t) if t.strip() else None
    except Exception:
        return None
for u in units:
    try:
        m = json.load(open(os.path.expanduser("~/runs/%s/%s/manifest.json" % (run, u))))
        a = (m.get("attempts") or [{}])[-1]
        out["units"][u] = {k: a.get(k) for k in ("attempt", "status", "started", "ended", "gates_failed", "error")}
        out["units"][u]["history"] = [{k: x.get(k) for k in ("attempt", "status", "started", "ended")} |
                                      {"reason": (x.get("superseded") or {}).get("reason")}
                                      for x in m.get("attempts") or []]
        if a.get("status") == "running" and a.get("attempt"):
            out["units"][u]["live"] = live_of(u, a["attempt"])
    except Exception as e:
        out["units"][u] = {"error": "%s: %s" % (type(e).__name__, e)}
d = os.path.expanduser("~/camp/rerun-%s.done" % n)
out["done"] = open(d).read() if os.path.exists(d) else None
if "--idle" in sys.argv:
    out["cpu_a"] = cpu()
    import subprocess
    out["busy"] = subprocess.run(["pgrep", "-f", "[o]bench.cli (run|rerun)"], capture_output=True).returncode == 0
    try:
        e = json.load(open(os.path.expanduser("~/run/env-run.json")))
        b = (e.get("clients") or [{}, {}])[1].get("private_dns")
        o = ["-i", "/opt/obench/keys/intra", "-o", "StrictHostKeyChecking=accept-new", "-o",
             "UserKnownHostsFile=/opt/obench/keys/known_hosts", "-o", "ConnectTimeout=10"]
        t = subprocess.run(["ssh", *o, "ubuntu@%s" % b, "head -1 /proc/stat; sleep 2; head -1 /proc/stat; "
                            "pgrep -f '[o]bench' | wc -l"], capture_output=True, text=True, timeout=40).stdout
        l1, l2 = [[int(x) for x in ln.split()[1:]] for ln in t.splitlines()[:2]]
        out["cpu_b"] = round(100 * (1 - (l2[3] + l2[4] - l1[3] - l1[4]) / max(1, sum(l2) - sum(l1))), 1)
    except Exception as ex:
        out["cpu_b"] = None
        out["cpu_b_error"] = str(ex)[:200]
print(json.dumps(out))
'''

SCRIPT = """#!/bin/bash
# Written by the campaign engine (rerun {n} of {job}): the units rerun at the same time on the loaded data.
PY=/opt/obench/venv/bin/python
D=~/camp/rerun-{n}.done
rm -f $D
{code}cd ~/obench/harness
{lines}
wait
echo "END" >> $D
"""
CODE = """bash ~/camp/code-rerun-{n}.sh
if ! grep -q '^CODE=ok' ~/camp/code-{tag}.done 2>/dev/null; then
  echo "CODE=fail $(cat ~/camp/code-{tag}.done 2>/dev/null)" >> $D; echo "END" >> $D; exit 1
fi
"""
LINE = ("($PY -m obench.cli rerun {run} {unit} --env ~/run/env-run.json --runs ~/runs --reason {reason}{ov} "
        ">> ~/runs/rerun-{n}-{unit}.log 2>&1; echo \"{unit} rc=$?\" >> $D) &")
STEP = ("$PY -m obench.cli rerun {run} {unit} --env ~/run/env-run.json --runs ~/runs --reason {reason}{ov} "
        ">> ~/runs/rerun-{n}-{unit}.log 2>&1; echo \"{unit} rc=$?\" >> $D")


def lines(run: str, units: list, reason: str, n: int, override: dict | None = None) -> str:
    """The script lines of one rerun (D-187): one background lane per engine of the units' systems (os; ch for both
    ClickHouse schemas), the lane's units one after another in the order given. A lane of one unit is the single
    background line it always was."""
    from ..systems import engine
    # D-437: a load-setting override (signal body `loader_override`) goes to every rerun unit's obench rerun
    ov = (" --loader-override %s" % shlex.quote(json.dumps(override, sort_keys=True, separators=(",", ":")))) \
        if override else ""
    lanes = {}
    for u in units:
        lanes.setdefault(engine(u.rsplit("-", 1)[1]), []).append(u)
    out = []
    for us in lanes.values():
        if len(us) == 1:
            out.append(LINE.format(run=run, unit=us[0], reason=reason, n=n, ov=ov))
        else:
            out.append("(%s) &" % "; ".join(STEP.format(run=run, unit=u, reason=reason, n=n, ov=ov) for u in us))
    return "\n".join(out)


def _probe(eng, env, run, units, n, idle=False):
    cmd = "/opt/obench/venv/bin/python -c %s %s %s %s%s" % (shlex.quote(PROBE), run, ",".join(units), n,
                                                           " --idle" if idle else "")
    r = eng.ssh(env, cmd, timeout=90)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except ValueError:
        return None


def request(eng, job, js, sig) -> bool:
    """A `rerun-<job>@<tag>` signal: start the reruns, or refuse with the reason. -> True when started."""
    p = eng.home / "signals" / sig
    try:
        body = json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        body = {}
    units = [u for u in (body.get("units") or []) if isinstance(u, str) and u.startswith("r")]
    reason = str(body.get("reason") or "")[:300]

    def refuse(why):
        eng.event(job.id, "rerun_refused", "%s: %s refused: %s" % (js.get("run"), sig, why), "warn")
        js.setdefault("reruns_refused", []).append({"signal": sig, "why": why, "at": _iso()})
        return False
    if job.kind not in ("round", "tuned_round", "repro"):
        return refuse("job kind %s has no conductor run to recover" % job.kind)
    if not units or not reason:
        return refuse("the signal names no units or no reason")
    override = body.get("loader_override")             # D-437: load settings for these reruns only
    if override is not None:
        from ..conductor import check_loader_override
        try:
            override = check_loader_override(override)
        except ValueError as e:
            return refuse(str(e))
        if not all(re.match(r"^r\d+-TC-ING-01-os$", u) for u in units):
            return refuse("loader_override applies to OpenSearch load units (r<round>-TC-ING-01-os) only")
    if js.get("phase") == "done":
        # D-362: a job that ended done with failed units (fewer than the halt threshold) is recovered the same way;
        # its report is then built again from the job set the rerun changes
        from .campreport import failed_units
        if not failed_units(js) and not (body.get("remeasure") is True and all(REMEASURE.match(u) for u in units)):
            return refuse("phase done with no failed unit (nothing to recover; --remeasure reruns TC-STO-01 units "
                          "only)")
    elif js.get("phase") not in ("halted", "running") or not js.get("conductor_run"):
        return refuse("phase %s (a halted job, or one between steps)" % js.get("phase"))
    if not js.get("conductor_run"):
        return refuse("phase %s with no conductor run" % js.get("phase"))
    env = eng.stack_env(js["run"], job)
    if env is None:
        return refuse("no env for stack %s" % js.get("run"))
    cr = js["conductor_run"]
    n = len(js.get("reruns") or []) + 1
    pr = _probe(eng, env, cr, units, n, idle=True)
    if pr is None:
        return refuse("client A not reachable")
    if js.get("phase") == "running" and pr.get("busy"):
        return refuse("a conductor runs on the stack (only between steps)")
    if pr.get("busy"):
        return refuse("an obench run or rerun process is still running on client A")
    cb = pr.get("cpu_b") if len(env.get("clients") or []) > 1 else 0.0
    if pr.get("cpu_a") is None or cb is None or pr["cpu_a"] >= IDLE_CPU_PCT or cb >= IDLE_CPU_PCT:
        return refuse("clients not idle (CPU client A %s%%, client B %s%%, limit %s%%)" % (
            pr.get("cpu_a"), cb, IDLE_CPU_PCT))
    bad = [u for u, v in (pr.get("units") or {}).items() if v.get("error") and not v.get("status")]
    if bad:
        return refuse("unit(s) not in run %s: %s" % (cr, ", ".join(bad)))
    code, install = "", None
    if eng.bind.get("rerun_refresh_code", True):
        tb, h, nfiles = eng.code_tarball()
        if h != js.get("code_hash"):
            from .engine import CODE_SCRIPT
            cli_b = env["clients"][1]["private_dns"] if len(env.get("clients") or []) > 1 else ""
            cs = eng.home / "stacks" / js["run"] / ("code-rerun-%s-%d.sh" % (job.id, n))
            cs.write_text(CODE_SCRIPT.format(tb=tb.name, hash=h, tag=h[:16], cli_b=cli_b))
            eng.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/code-%s.done" % h[:16])
            for local, remote in ((str(tb), "camp/" + tb.name), (str(cs), "camp/code-rerun-%d.sh" % n)):
                r = eng.scp_to(env, local, remote)
                if r.returncode != 0:
                    return refuse("copy of the code tree failed: %s" % r.stderr[-200:])
            code = CODE.format(n=n, tag=h[:16])
            install = {"hash": h, "files": nfiles, "was": js.get("code_hash")}
    if any(k.startswith("os_gen") and (env.get(k) or {}).get("domain") for k in env):     # D-415, D-452
        # D-415: the shared run env names this job's domain before its units run again (a job of the same stack may
        # have written the other domain's record since)
        try:
            eng.write_run_env(env, {"os": dict(env["os"])})
        except RuntimeError as e:
            return refuse("run env update failed: %s" % str(e)[-200:])
    script = SCRIPT.format(n=n, job=job.id, code=code, lines=lines(cr, units, shlex.quote(reason), n, override))
    sp = eng.home / "stacks" / js["run"] / ("rerun-%s-%d.sh" % (job.id, n))
    sp.write_text(script)
    r = eng.scp_to(env, str(sp), "camp/rerun-%d.sh" % n)
    if r.returncode != 0:
        return refuse("copy of the rerun script failed: %s" % r.stderr[-200:])
    eng.ssh(env, "nohup bash ~/camp/rerun-%d.sh > /dev/null 2>&1 < /dev/null &" % n, timeout=30)
    rec = {"n": n, "signal": sig, "reason": reason, "requested": _iso(), "from_phase": js["phase"],
           "units": [{"unit": u, "state": "running", "started_at": _iso(),
                      "attempt": None} for u in units], "resume": None, **({"code": install} if install else {}),
           **({"loader_override": override} if override else {})}
    js.setdefault("reruns", []).append({"n": n, "signal": sig, "units": units, "reason": reason, "at": _iso(),
                                        **({"loader_override": override} if override else {})})
    js["rerun"] = rec
    eng.set_phase(job.id, RERUN_PHASE, "rerun %d: %s (%s)" % (n, ", ".join(units), reason))
    eng.event(job.id, "rerun_started", "%s: rerun %d of %s on the loaded data%s%s: %s" % (
        js["run"], n, ", ".join(units), (", code %s installed on both clients first (was %s)" % (
            install["hash"][:12], str(install["was"])[:12])) if install else "",
        (", load settings for this rerun: %s (D-437)" % json.dumps(override, sort_keys=True)) if override else "",
        reason))
    return True


def poll(eng, job, js):
    """A job in `rerunning`: follow the units; when all ended, resume the conductor or go back to halted."""
    rec = js["rerun"]
    env = eng.stack_env(js["run"], job)
    pr = _probe(eng, env, js["conductor_run"], [u["unit"] for u in rec["units"]], rec["n"])
    if pr is None:
        rec["reachable"] = False
        return
    rec["reachable"], rec["last_seen"] = True, _iso()
    hist = js.setdefault("attempt_history", {})
    for u in rec["units"]:
        v = (pr.get("units") or {}).get(u["unit"]) or {}
        if v.get("attempt"):
            u["attempt"] = "a%s" % v["attempt"]
        u.update(state=v.get("status") or u["state"], started_at=v.get("started") or u["started_at"],
                 ended_at=v.get("ended"), gates_failed=v.get("gates_failed"))
        if v.get("history"):
            hist[u["unit"]] = v["history"]
    rerun_progress(js, rec, pr)
    done = pr.get("done") or ""
    if "END" not in done:
        return
    rec["ended"] = _iso()
    js["progress"] = None             # the rerun's live counters end with it; the resumed conductor writes its own
    fail = next((ln for ln in done.splitlines() if ln.startswith("CODE=fail")), None)
    if fail:
        rec["resume"] = {"result": "no", "at": _iso(), "note": fail[:400]}
        eng.set_phase(job.id, "halted", "rerun %d: code install failed: %s" % (rec["n"], fail[:300]))
        eng.event(job.id, "rerun_failed", "%s: rerun %d: code install failed, no unit ran: %s" % (
            js["run"], rec["n"], fail[:300]), "alert")
        return
    if rec.get("code"):
        js["code_hash"] = rec["code"]["hash"]          # the clients now hold the engine's tree
    rcs = {ln.split()[0]: ln.split("rc=")[-1] for ln in done.splitlines() if " rc=" in ln}
    bad = [u for u in rec["units"] if u["state"] != "done" or rcs.get(u["unit"]) not in ("0", None)]
    if bad:
        why = "; ".join("%s %s %s" % (u["unit"], u.get("attempt"), u["state"]) +
                        (" gates %s" % u["gates_failed"] if u.get("gates_failed") else "") for u in bad)
        rec["resume"] = {"result": "no", "at": _iso(), "note": why}
        eng.set_phase(job.id, "halted", "rerun %d did not pass: %s" % (rec["n"], why))
        eng.event(job.id, "rerun_failed", "%s: rerun %d did not pass: %s; the job stays halted" % (
            js["run"], rec["n"], why), "alert")
        return
    js["resumes"] = 0
    eng.launch(env, job, resume=True)
    rec["resume"] = {"result": "yes", "at": _iso()}
    eng.set_phase(job.id, "running", "rerun %d passed; conductor resumed" % rec["n"])
    eng.event(job.id, "rerun_resumed", "%s: rerun %d passed (%s); conductor resumed with --resume" % (
        js["run"], rec["n"], ", ".join(u["unit"] for u in rec["units"])))


def rerun_progress(js, rec, pr):
    """While units are rerun, the job's progress (Mission Control's running line, `progress_live`) is the
    rerun units' live counters, not the last conductor attempt's. Each rerun unit writes <attempt>/live.json
    (obench.unitlive.LiveWriter); the probe reads it. The progress has the shape of the conductor's progress.json
    (its unit is the first running rerun unit; every running one is in units_running)."""
    from ..unitlive import empty
    live = {u["unit"]: ((pr.get("units") or {}).get(u["unit"]) or {}).get("live") for u in rec["units"]}
    running = [u for u in rec["units"] if u.get("state") == "running"]
    for u in rec["units"]:
        u["live"] = live.get(u["unit"]) if u.get("state") == "running" else None
    if not running:
        js["progress"] = None
        return
    first = next((u for u in running if live.get(u["unit"])), running[0])
    d = live.get(first["unit"]) or {}
    js["progress"] = {"written_at": d.get("written_at"), "state": RERUN_PHASE, "step": None, "unit": first["unit"],
                      "units_running": [u["unit"] for u in running], "counters": {k: d.get(k) for k in empty()},
                      "counters_source": "rerun %s live.json" % rec.get("n") if d else None,
                      "unit_started_at": first.get("started_at"), "budget_s": None, "eta_unit_at": None,
                      "eta_basis": None, "interim": True, "rerun": rec.get("n"),
                      "conductor_run": js.get("conductor_run")}


def _iso():
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

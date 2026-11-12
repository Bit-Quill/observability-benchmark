# SPDX-License-Identifier: Apache-2.0
"""Quick mode in the campaign engine (D-73): a `quick` job runs a short plan on several tiers at once over leased
stacks.

- **Leases.** `params.stacks` names logical stacks of the bindings. A stack with `lease: always` is leased when the
  job starts; one with `lease: signal` when the signal `lease-<stack>@<tag>` arrives (`unlease-<stack>@<tag>` ends
  it). The lease is written to the campaign registry, so the stack's own campaign does nothing on it. The quick job
  never deploys, changes or tears down a leased stack: it installs the current code tree and the tiers' data on the
  clients, loads into its own target names (`obench-*-q-<tier>`, `obench_q_<tier>`) and drops them after each run.
- **Partitions.** Per tier the plan's tests are split into `groups_per_tier` groups packed by time budget. Each group
  is closed under the tests it reads results from (a sweep's capacity from TC-SER-01, the under-ingest rate from
  TC-ING-01 and TC-CON-01, ...): those run again in the group. Stack qualification (TC-ENV-*, TC-CAL-01, COMPAT)
  runs in the first group of each tier. Groups of all tiers form one queue, tiers interleaved, so XS and S run at
  the same time on different stacks. A stack runs one group at a time, each as one conductor run
  (`obench run --plan P --tier T --round-index 1 --only ...`), which loads the tier first.
- **Reports.** When the queue is empty and every group has ended, one report per tier merges the groups' units,
  recording the stack and conductor run of each unit, with links to each run's own report.
- **Polls.** One ssh call per stack and poll (`obench.campaign.quicksum`).
- **Own stacks** (`params.deploy: true`, campaigns/quick-fresh.yaml). The job deploys each stack of `params.stacks`
  itself (the spec's topology, placed by free vCPU like a round job), runs the groups on them, and after the report
  tears every one down and verifies it gone (`teardown: true`, the default). A fresh environment needs no other
  campaign's stacks.
"""
from __future__ import annotations

import json
import shlex
import sys
import time

from . import registry
from .vocab import REPORT_BUDGET_S
from ..redact import scrub

PY = "/opt/obench/venv/bin/python"
STACK_TYPES = ("qualify", "calibrate", "compat")


def _iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def _parse(s):
    import datetime as dt
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------------ partitions
def tier_budget(t, tier) -> float:
    b = (t.params or {}).get("budget_s") or 60
    if isinstance(b, dict):
        b = b.get(tier) or max(b.values())
    return float(b)


def deps_of(plan) -> dict:
    """test id -> test ids whose results it reads (from `*_from`, `capacity.from`, `then_sweep`), plus storage on
    its load."""
    ids = {t.id for t in plan.tests}
    out = {}
    for t in plan.tests:
        d = set()
        for k, v in (t.params or {}).items():
            if k.endswith("_from") and v in ids:
                d.add(v)
            if k == "then_sweep" and v in ids:
                d.add(v)
            if k == "capacity" and isinstance(v, dict) and v.get("from") in ids:
                d.add(v["from"])
        if t.type == "storage":
            d.update(x.id for x in plan.tests if x.type == "ingest")
        out[t.id] = d
    return out


def closure(tid, deps) -> set:
    out, todo = set(), [tid]
    while todo:
        x = todo.pop()
        if x in out:
            continue
        out.add(x)
        todo += list(deps.get(x) or ())
    return out


def partitions(plan, tiers: list, groups: int, qualify_once: bool = False) -> list:
    """[{id, tier, tests (plan order), budget_s}]: per tier `groups` groups packed by budget (largest first into
    the cheapest group, counting only tests not already in it)."""
    deps = deps_of(plan)
    order = [t.id for t in plan.tests]
    kinds = {t.id: t.type for t in plan.tests}
    out = []
    for tier in tiers:
        budget = {t.id: tier_budget(t, tier) for t in plan.tests}
        tests = [t for t in plan.tests if t.enabled and not t.optional and
                 tier in ((t.params or {}).get("quick_tiers") or [tier])]
        stack_t = [t.id for t in tests if kinds[t.id] in STACK_TYPES and
                   not (qualify_once and kinds[t.id] == "qualify" and tier != tiers[0])]
        work = [t.id for t in tests if kinds[t.id] not in STACK_TYPES]
        bins = [set(stack_t)] + [set() for _ in range(max(1, groups) - 1)]

        def cost(b):
            return sum(budget[x] for x in b)
        for tid in sorted(work, key=lambda x: -sum(budget[y] for y in closure(x, deps))):
            need = closure(tid, deps)
            best = min(range(len(bins)), key=lambda k: (cost(bins[k] | need), k))
            bins[best] |= need
        for k, b in enumerate(bins):
            if not b:
                continue
            out.append({"id": "%s-g%d" % (tier.lower(), k), "tier": tier, "tests": [x for x in order if x in b],
                        "budget_s": cost(b)})
    # interleave the tiers: XS and S start at the same time when two stacks are free
    by = {}
    for p in out:
        by.setdefault(p["tier"], []).append(p)
    q = []
    while any(by.values()):
        for t in tiers:
            if by.get(t):
                q.append(by[t].pop(0))
    return q


def target_names(tier: str) -> dict:
    t = tier.lower()
    return {"load": "q-" + t, "os_logs": "obench-logs-q-" + t, "os_spans": "obench-spans-q-" + t,
            "os_qlogs": "obench-qlogs-q-" + t, "clickhouse_database": "obench_q_" + t}


# ------------------------------------------------------------------ the job
def _signal_on(eng, prefix: str, off_prefix: str) -> bool:
    on = [t for n, t in eng.state["signals"].items() if n.startswith(prefix + "@")]
    off = [t for n, t in eng.state["signals"].items() if n.startswith(off_prefix + "@")]
    return bool(on) and (not off or max(on) > max(off))


def step_quick(eng, job, js):
    p = job.params
    js.setdefault("stacks", {})
    js.setdefault("parts", {})
    js.setdefault("queue", [])
    from ..cli import load_plan
    plan, _ = load_plan(str(eng.src / job.plan))
    if js["phase"] == "pending":
        sig = p.get("start_signal")
        if sig and not _signal_on(eng, sig, "stop-" + sig):
            js["note"] = "waiting for the start signal %s" % sig
            return
        js["queue"] = partitions(plan, list(p.get("tiers") or ["XS"]), int(p.get("groups_per_tier", 2)),
                                 bool(p.get("qualify_once")))
        js["started"] = js["run_started"] = _iso()
        js["quotas"] = {}
        for ak in eng.bind["accounts"]:
            try:
                js["quotas"][ak] = {k: v for k, v in eng.capacity(ak).items() if k != "t"}
            except Exception as e:  # noqa: BLE001
                js["quotas"][ak] = {"error": str(e)[:200]}
        eng.set_phase(job.id, "running", "%d groups over %s" % (len(js["queue"]), ",".join(p.get("tiers") or [])))
        eng.event(job.id, "job_started", "quick run: %d groups (%s), plan %s" % (
            len(js["queue"]), ", ".join("%s %ds" % (x["id"], x["budget_s"]) for x in js["queue"]), job.plan))
    if p.get("deploy"):
        own = _own_stacks(eng, job, js, p)
        if js["phase"] == "tearing_down":
            return _teardown_own(eng, job, js)
        if not own:
            return
    # leases
    for lg in (p.get("stacks") or []) if not p.get("deploy") else []:
        sb = eng.bind["stacks"].get(lg)
        if not sb:
            continue
        st = js["stacks"].setdefault(lg, {"run": sb["run_id"], "account": sb["account"], "state": "unleased"})
        want = sb.get("lease") == "always" or _signal_on(eng, "lease-" + lg, "unlease-" + lg)
        if want and st["state"] == "unleased":
            le = registry.lease(eng, sb["run_id"], sb["account"])
            st.update(state="new", leased_since=le["since"])
            eng.event(job.id, "lease", "stack %s (%s) leased to %s" % (lg, sb["run_id"], eng.spec.name))
        elif not want and st["state"] in ("new", "idle", "failed"):
            registry.unlease(eng, sb["run_id"])
            st["state"] = "unleased"
            eng.event(job.id, "unlease", "stack %s (%s) returned" % (lg, sb["run_id"]))
    if js["phase"] == "reporting":
        return step_report(eng, job, js)
    if js["phase"] != "running":
        return
    if not js.get("report") or js["report"].get("state") in ("ready", "failed"):
        js["report"] = {"state": "waiting", "step": None, "started": None, "ended": None, "error": None,
                        "budget_s": report_budget(p), "files": []}
    for lg, st in js["stacks"].items():
        if st["state"] in ("unleased", "failed", "undeployed", "deploying", "gone", "tearing_down", "teardown_failed"):
            continue
        try:
            _step_stack(eng, job, js, lg, st, p)
        except Exception as e:  # noqa: BLE001  one stack's error never stops the others
            st["last_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
            eng.log("quick %s %s" % (lg, st["last_error"]))
    running = [x for x in js["parts"].values() if x["state"] in ("running", "launching")]
    if not js["queue"] and not running and js["parts"]:
        finish(eng, job, js, plan)


def _own_stacks(eng, job, js, p) -> bool:
    """Deploy the job's own stacks (params.deploy). True when every stack is deployed (or failed to): the groups can
    run on the ones that are up."""
    if js["phase"] not in ("running", "reporting"):
        return True
    from .engine import STACK_VCPU
    all_up = True
    for lg in p.get("stacks") or []:
        sb = eng.bind["stacks"].get(lg)
        if not sb:
            continue
        st = js["stacks"].setdefault(lg, {"run": sb["run_id"], "account": sb.get("account"), "state": "undeployed",
                                          "own": True})
        env_p = eng.stack_env_path(st["run"])
        if st["state"] == "undeployed":
            all_up = False
            need = STACK_VCPU.get(eng.spec.doc.get("topology", "smoke"), 36)
            ak = None
            for k in ([sb["account"]] if sb.get("account") else list(sb.get("prefer") or eng.bind["accounts"])):
                try:
                    if eng.capacity(k)["free"] - eng.reserved(k) >= need:
                        ak = k
                        break
                except Exception as e:  # noqa: BLE001  unknown capacity places nothing this poll
                    st["note"] = "capacity unknown: %s" % str(e)[:200]
            if not ak:
                st["note"] = st.get("note") or "waiting for %d free vCPU" % need
                continue
            env_p.parent.mkdir(parents=True, exist_ok=True)
            st.update(account=ak, state="deploying", deploy_started=_iso(),
                      deploy=eng.bg("deploy-%s-q%d" % (st["run"], int(time.time())),
                                    eng.deploy_cmd(ak, st["run"], env_p)))
            eng.state.setdefault("deploying", {})[st["run"]] = {"account": ak, "vcpu": need, "since": _iso()}
            eng.event(job.id, "stack_deploying", "%s: deploying %s (%s topology) in account %s" % (
                lg, st["run"], eng.spec.doc.get("topology"), ak))
        elif st["state"] == "deploying":
            all_up = False
            rc = eng.bg_rc(st["deploy"])
            if rc is None:
                continue
            (eng.state.get("deploying") or {}).pop(st["run"], None)
            if rc == 0:
                eng.record_stack(st["run"], st["account"])
                st.update(state="new", deployed=_iso())
                eng.event(job.id, "stack_deployed", "%s: %s deployed and ready" % (lg, st["run"]))
            else:
                st.update(state="failed", last_error="deploy rc=%s: %s" % (rc, eng.bg_tail(st["deploy"], 400)))
                eng.event(job.id, "quick_stack_failed", "%s: deploy failed: %s" % (lg, st["last_error"]), "alert")
    if all(st.get("state") == "failed" for st in js["stacks"].values()) and js["stacks"]:
        eng.set_phase(job.id, "tearing_down", "every stack failed to deploy")
    return True


def _teardown_own(eng, job, js):
    """Tear down and verify every stack the job deployed; then done (or halted with what is left)."""
    pending = False
    for lg, st in js["stacks"].items():
        if not st.get("own") or st.get("state") in ("gone", "undeployed"):
            continue
        env_p = eng.stack_env_path(st["run"])
        if st.get("state") != "tearing_down":
            if not env_p.exists():
                st["state"] = "gone"
                continue
            st.update(state="tearing_down", teardown=eng.bg("teardown-%s-q%d" % (st["run"], int(time.time())),
                                                            eng.teardown_cmd(st["account"], env_p, st["run"])))
            pending = True
            continue
        rc = eng.bg_rc(st["teardown"])
        if rc is None:
            pending = True
            continue
        if rc == 0:
            st.update(state="gone", torn_down=_iso())
            eng.state["stacks"].pop(st["run"], None)
            eng.event(job.id, "stack_gone", "%s: %s torn down and verified empty" % (lg, st["run"]))
        else:
            st.update(state="teardown_failed", last_error="teardown/verify rc=%s: %s" % (
                rc, eng.bg_tail(st["teardown"], 400)))
            eng.event(job.id, "halted", "%s: %s not verified empty: %s" % (lg, st["run"], st["last_error"]), "alert")
    if pending:
        return
    left = [lg for lg, st in js["stacks"].items() if st.get("own") and st.get("state") != "gone" and
            st.get("state") != "undeployed"]
    js["ended"] = js.get("ended") or _iso()
    if left:
        eng.set_phase(job.id, "halted", "stacks not verified empty: %s" % ", ".join(left))
    else:
        eng.set_phase(job.id, "done", "quick run finished; report %s; every stack torn down and verified empty"
                      % ((js.get("report") or {}).get("state")))
        eng.event(job.id, "job_finished", "quick run on its own stacks finished; stacks verified empty")
    eng.save(upload=True)


def _step_stack(eng, job, js, lg, st, p):
    env = eng.stack_env(st["run"])
    if env is None:
        st["note"] = "no stack env"
        return
    if st["state"] == "new":
        if not eng.datasets_ready(job, st):
            st["note"] = st.get("note") or "waiting for the data"
            return
        st["prep"] = eng.start_prepare(job, st, env)
        st["state"] = "preparing"
        return
    if st["state"] == "preparing":
        r = eng.ssh(env, "cat ~/camp/prep.done 2>/dev/null; tail -c 400 ~/camp/prep.log 2>/dev/null", timeout=60)
        if "PREP=ok" in r.stdout:
            st["state"] = "idle"
            st["prepared"] = _iso()
            datascan(eng, job, lg, st, env)
        elif "PREP=fail" in r.stdout:
            st["state"] = "failed"
            st["last_error"] = r.stdout[-400:]
            eng.event(job.id, "quick_stack_failed", "%s: prepare failed: %s" % (lg, r.stdout[-200:]), "alert")
        return
    if st["state"] == "idle":
        if not js["queue"]:
            return
        part = js["queue"].pop(0)
        return _launch(eng, job, js, lg, st, env, part, p)
    if st["state"] == "running":
        return _poll(eng, job, js, lg, st, env)


def datascan(eng, job, lg, st, env):
    """Scan the OS indexes and CH tables loaded on the stack for capture-host identity (obench.campaign.datascan,
    D-72); a target holding old data raises an alert. The known account ids travel in a file, never on a command
    line."""
    import os
    kf = eng.home / "stacks" / st["run"] / "known-accounts.txt"
    kf.parent.mkdir(parents=True, exist_ok=True)
    kf.write_text("\n".join(eng_accounts(eng)) + "\n")
    os.chmod(kf, 0o600)
    try:
        r = eng.scp_to(env, str(kf), "camp/known-accounts.txt")
        if r.returncode != 0:
            raise RuntimeError("scp: " + r.stderr[-200:])
        r = eng.ssh(env, "cd ~/obench/harness && %s -m obench.campaign.datascan --env ~/run/env-run.json "
                         "--known-file ~/camp/known-accounts.txt; rm -f ~/camp/known-accounts.txt" % PY, timeout=300)
        v = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001  the scan never stops the quick run
        st["datascan"] = {"at": _iso(), "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        return
    st["datascan"] = {"at": v.get("at"), "old": v.get("old") or [], "errors": v.get("errors") or [],
                      "os_indexes": len([k for k in v.get("os") or {} if not k.startswith("_")]),
                      "ch_tables": len([k for k in v.get("ch") or {} if not k.startswith("_")])}
    if v.get("old"):
        eng.event(job.id, "old_data", "%s (%s): targets with capture-host identity: %s" % (
            lg, st["run"], ", ".join(v["old"])), "alert")


def _launch(eng, job, js, lg, st, env, part, p):
    prev = sum(len(r.get("parts") or {}) for r in js.get("previous_runs") or [])
    js["seq"] = n = max(int(js.get("seq") or 0), len(js["parts"]) + prev) + 1   # run ids never repeat
    cr = "q%s-%s-%s-%d" % (eng.spec.name.replace("-", "")[-6:], part["id"], lg.lower(), n)
    lo = dict(p.get("loader") or {"os_procs": 96, "ch_procs": 12, "bulk_mb": 10})
    lo["concurrent_targets"] = True
    eng.write_run_env(env, {"round_targets": {"1": target_names(part["tier"])}, "loader": lo, "tuning": {},
                            "campaign": {"name": eng.spec.name, "job": job.id, "kind": "quick", "scored": False,
                                         "partition": part["id"], "tier": part["tier"], "stack": lg,
                                         "spec_hash": eng.spec.hash, "code_hash": st.get("code_hash")}})
    extra = (" --query %s" % shlex.quote(part["query"])) if part.get("query") else ""
    extra += " --reuse-load" if part.get("reuse_load") else ""
    body = ("CR=%s\n$PY -m obench.cli run --plan ../%s --tier %s --round-index 1 --only %s%s --env "
            "~/run/env-run.json --run-id $CR --runs ~/runs >> ~/runs/$CR.log 2>&1\nRC=$?\n"
            "$PY -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id $CR --round 1 "
            "--out ~/runs/$CR.dropped.json >> ~/runs/$CR.log 2>&1\n(exit $RC)" % (
                cr, job.plan, part["tier"], ",".join(part["tests"]), extra))
    from .engine import RUN_WRAPPER
    name = "quick-%d" % n
    sp = eng.home / "stacks" / st["run"] / ("run-%s.sh" % name)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(RUN_WRAPPER.format(body=body, done="~/runs/%s.done" % cr))
    r = eng.scp_to(env, str(sp), "camp/run-%s.sh" % name)
    if r.returncode != 0:
        js["queue"].insert(0, part)
        raise RuntimeError("scp run script: " + r.stderr[-300:])
    eng.launch_script(env, name, "~/runs/%s.done" % cr, resume=False)
    rec = dict(part, stack=lg, stack_run=st["run"], account=st["account"], conductor_run=cr, state="running",
               started=_iso(), n=n)
    js["parts"][cr] = rec
    st.update(state="running", current=cr)
    eng.event(job.id, "partition_started", "%s on %s (%s): %s, budget %ds" % (
        part["id"], lg, st["run"], cr, part["budget_s"]))


def _poll(eng, job, js, lg, st, env):
    cr = st["current"]
    rec = js["parts"][cr]
    r = eng.ssh(env, "cd ~/obench/harness && %s -m obench.campaign.quicksum ~/runs/%s" % (PY, cr), timeout=90)
    if r.returncode != 0:
        st["unreachable"] = st.get("unreachable", 0) + 1
        rec["observed_ok"] = False
        return
    st["unreachable"] = 0
    try:
        v = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return
    rec.update(observed_at=v.get("observed_at"), conductor=v.get("conductor"), progress=v.get("progress"),
               units_status=v.get("units_status"), units=v.get("units"), run_state=v.get("state"),
               halted=v.get("halted"))
    limit = 3 * float(rec["budget_s"]) + 900
    if not v.get("done") and time.time() - _parse(rec["started"]) > limit and not rec.get("stop_sent"):
        eng.ssh(env, "touch ~/runs/%s/STOP" % cr)
        rec["stop_sent"] = _iso()
        eng.event(job.id, "partition_overtime", "%s over %ds: STOP written" % (cr, limit), "alert")
    if not v.get("done"):
        return
    a = eng.acct(st["account"])
    rec.update(state="ended", ended=_iso(), exit=v["done"], report=v.get("report"),
               report_s3="s3://%s/runs/%s/conductor/%s/report/index.html" % (a["data_bucket"], st["run"], cr))
    st.update(state="idle", current=None)
    bad = [u["unit"] for u in v.get("units") or [] if u["status"] not in ("done", "skipped")]
    eng.event(job.id, "partition_finished", "%s on %s ended (%s, run state %s), %d units, not done: %s" % (
        rec["id"], lg, v["done"], v.get("state"), len(v.get("units") or []), ", ".join(bad) or "none"),
        "warn" if bad else "info")


# Notes shown with every quick report and on the dashboard: expected quick-mode readings that are not failures
QUICK_NOTES = [
    "Sweeps, holds and peaks labelled 'not saturated' are expected in quick mode: their steps stop at a fixed "
    "300 req/s top step, well below what either system serves, so no step above the reading reaches a limit. "
    "SAT-PROBE (tier S) shows where each system saturates. These readings are not scored and are not failures.",
    "TC-CON-05 steps marked invalid by the ingest rule (achieved ingest more than the tolerance below its target) are "
    "results, not harness errors, when the level's ingest shortfall is attributed to the system (every in-flight bulk "
    "slot busy, sender CPU under 70%, failure mode F30). The unit stays done; its read rate counts only the valid "
    "steps.",
]


def finish(eng, job, js, plan):
    reports = {}
    for tier in sorted({x["tier"] for x in js["parts"].values()}):
        parts = [x for x in js["parts"].values() if x["tier"] == tier]
        units = []
        for x in sorted(parts, key=lambda x: x["n"]):
            for u in x.get("units") or []:
                units.append(dict(u, stack=x["stack"], stack_run=x["stack_run"], conductor_run=x["conductor_run"],
                                  partition=x["id"]))
        t0 = min(_parse(x["started"]) for x in parts)
        t1 = max(_parse(x["ended"]) for x in parts if x.get("ended"))
        rep = {"campaign": eng.spec.name, "tier": tier, "stamp": "QUICK MODE: functional check, not for comparison",
               "plan": job.plan, "started": _iso(t0), "ended": _iso(t1), "wall_s": round(t1 - t0),
               "partitions": [{k: x.get(k) for k in ("id", "stack", "stack_run", "conductor_run", "tests", "budget_s",
                                                     "started", "ended", "exit", "run_state", "report_s3")}
                              for x in parts],
               "units": units, "counts": {}, "not_applicable": plan.doc.get("quick_na") or {}, "notes": QUICK_NOTES}
        for u in units:
            rep["counts"][u["status"]] = rep["counts"].get(u["status"], 0) + 1
        d = eng.home / "www"
        rep = scrub(rep, eng_accounts(eng))
        (d / ("quick-%s.json" % tier)).write_text(json.dumps(rep, indent=1, default=str))
        old = d / ("quick-%s.html" % tier)          # the old status table: never shown in place of the report
        if old.exists():
            old.unlink()
        reports[tier] = {"json": "quick-%s.json" % tier, "html": None, "counts": rep["counts"],
                         "wall_s": rep["wall_s"], "runs": [x["report_s3"] for x in rep["partitions"]]}
    js["reports"] = reports
    js["ended"] = _iso()
    eng.event(job.id, "job_finished", "quick run finished: " + "; ".join(
        "%s %s in %ds" % (t, r["counts"], r["wall_s"]) for t, r in reports.items()))
    st3 = eng.bind.get("status_s3")
    if st3:
        import subprocess
        for t in reports:
            f = "quick-%s.json" % t
            subprocess.run(["aws", "s3", "cp", str(eng.home / "www" / f), st3 + f, "--only-show-errors",
                            "--sse", "AES256"], capture_output=True, timeout=120)
            subprocess.run(["aws", "s3", "rm", st3 + "quick-%s.html" % t, "--only-show-errors"],
                           capture_output=True, timeout=120)
    start_report(eng, job, js, plan)
    eng.save(upload=True)


# ------------------------------------------------------------------ the merged full report (tracked step)


def report_budget(p) -> int:
    return int((p or {}).get("report_budget_s") or REPORT_BUDGET_S)


def eng_accounts(eng) -> list:
    out = []
    for a in (eng.bind.get("accounts") or {}).values():
        v = str((a or {}).get("account_id") or (a or {}).get("id") or "")
        if len(v) == 12 and v.isdigit():
            out.append(v)
    for b in (eng.bind.get("stacks") or {}).values():
        v = str((b or {}).get("account_id") or "")
        if len(v) == 12 and v.isdigit():
            out.append(v)
    import re
    for a in (eng.bind.get("accounts") or {}).values():
        for k in ("bucket", "data_bucket", "role_arn", "role"):
            m = re.search(r"(?<![0-9])([0-9]{12})(?![0-9])", str((a or {}).get(k) or ""))
            if m:
                out.append(m.group(1))
    return sorted(set(out))


def run_label(js) -> str:
    return "run-%d" % (len(js.get("previous_runs") or []) + 1)


def start_report(eng, job, js, plan):
    """Write the task file and start obench.campaign.quickreport detached; the job is `reporting` until the
    report is ready or failed."""
    label = run_label(js)
    work = eng.home / "quick-report" / label
    if work.exists():
        import shutil
        shutil.rmtree(work)
    work.mkdir(parents=True)
    tiers = {}
    for x in sorted(js["parts"].values(), key=lambda x: x["n"]):
        if x.get("state") != "ended":
            continue
        env = eng.stack_env(x["stack_run"])
        g = {"id": x["id"], "stack": x["stack"], "conductor_run": x["conductor_run"], "started": x.get("started"),
             "ended": x.get("ended"), "exit": x.get("exit")}
        if env is not None:
            g.update(ssh_args=eng.ssh_args(env), host=eng.host_a(env))
        tiers.setdefault(x["tier"], []).append(g)
    task = {"www": str(eng.home / "www"), "work": str(work), "run_label": label, "known": eng_accounts(eng),
            "plan": str(eng.src / job.plan), "plan_order": [t.id for t in plan.tests],
            "status_s3": eng.bind.get("status_s3"), "keep": int(job.params.get("report_keep", 5)), "tiers": tiers}
    (work / "task.json").write_text(json.dumps(task, indent=1))
    cmd = ["nice", "-n", "10", eng.bind.get("python") or sys.executable, "-m", "obench.campaign.quickreport",
           str(work / "task.json")]
    launch = getattr(eng, "launch_report", None) or _launch_report
    pid = launch(cmd, str(eng.src / "harness"), str(work / "build.log"))
    js["report"] = {"state": "building", "step": "merging", "started": _iso(), "ended": None, "error": None,
                    "budget_s": report_budget(job.params), "files": [], "run": label, "pid": pid,
                    "work": str(work)}
    eng.set_phase(job.id, "reporting", "building the merged report (%s)" % label)
    eng.event(job.id, "report_started", "merged report %s: %d tier(s), budget %ds" % (
        label, len(tiers), js["report"]["budget_s"]))


def _launch_report(cmd, cwd, log_path) -> int:
    import subprocess
    with open(log_path, "w") as log:
        pr = subprocess.Popen(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True)
    return pr.pid


def _pid_alive(pid) -> bool:
    import os
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    try:
        with open("/proc/%d/stat" % int(pid)) as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def step_report(eng, job, js):
    rp = js.get("report") or {}
    prog = {}
    try:
        with open(str(rp.get("work")) + "/progress.json") as f:
            prog = json.load(f)
    except (OSError, ValueError, TypeError):
        pass
    for k in ("step", "files", "error"):
        if prog.get(k) is not None:
            rp[k] = prog[k]
    state = prog.get("state") or "building"
    if state == "building":
        over = time.time() - _parse(rp["started"]) > float(rp.get("budget_s") or REPORT_BUDGET_S)
        dead = not _pid_alive(rp.get("pid"))
        if over or dead:
            if over and not dead:
                import os
                import signal
                try:
                    os.killpg(int(rp["pid"]), signal.SIGTERM)
                except (OSError, TypeError, ValueError):
                    pass
            state = "failed"
            rp["error"] = ("over its budget of %ss in step %s" % (rp.get("budget_s"), rp.get("step")) if over else
                           "the report builder exited without a result in step %s" % rp.get("step"))
    if state == "building":
        js["report"] = rp
        return
    rp.update(state=state, ended=prog.get("ended") or _iso())
    rp.pop("pid", None)
    js["report"] = rp
    own_down = bool(job.params.get("deploy")) and job.teardown
    if state == "ready":
        for t, r in (js.get("reports") or {}).items():
            r["html"] = "quick-%s/index.html" % t
            r["run_copy"] = "runs/%s/quick-%s/index.html" % (rp.get("run"), t)
        eng.set_phase(job.id, "tearing_down" if own_down else "done", "quick run finished; merged report ready")
        eng.event(job.id, "report_ready", "merged report %s: %s" % (rp.get("run"), ", ".join(
            "%s %d bytes" % (f["path"], f["bytes"]) for f in rp.get("files") or [] if f["path"].endswith(".html"))))
    else:
        eng.set_phase(job.id, "tearing_down" if own_down else "done", "quick run finished; merged report FAILED")
        eng.event(job.id, "report_failed", "merged report %s failed in step %s: %s" % (
            rp.get("run"), rp.get("step"), rp.get("error")), "alert")
    eng.save(upload=True)


def reset(eng, job, js) -> int:
    """A new quick run of a finished job (`start-campaign`): the last run's groups and reports move to `previous_runs`."""
    js.setdefault("previous_runs", []).append({"started": js.get("started"), "ended": js.get("ended"),
                                         "reports": js.get("reports"), "report": js.get("report"),
                                         "parts": {k: {x: v.get(x) for x in ("id", "tier", "stack", "state", "exit",
                                                                             "report_s3")}
                                                   for k, v in (js.get("parts") or {}).items()}})
    for k in ("parts", "queue", "reports", "report", "ended", "started", "run_started"):
        js.pop(k, None)
    for st in (js.get("stacks") or {}).values():
        if st.get("own") and st.get("state") in ("gone", "failed", "teardown_failed"):
            st["state"] = "undeployed" if st.get("state") == "gone" else st["state"]   # deployed again
        elif st.get("state") in ("idle", "failed"):
            st["state"] = "new"                      # install the current code tree again
    eng.set_phase(job.id, "pending", "new quick run requested")
    return len(js["previous_runs"])


def queue_test(eng, job, js, plan, tier: str, only: list, query: str | None = None,
               reuse_load: bool = False) -> dict:
    """A single-test rerun (`run-test`): one group at the front of the queue, with the tests the asked ones read
    results from; the job runs again. The tier is loaded again unless `reuse_load` (targets are dropped after
    every run)."""
    deps = deps_of(plan)
    need = set()
    for t in only:
        need |= closure(t, deps)
    tests = [t.id for t in plan.tests if t.id in need]
    budget = sum(tier_budget(t, tier) for t in plan.tests if t.id in need)
    part = {"id": "%s-rerun%d" % (tier.lower(), len(js.get("parts") or {}) + 1), "tier": tier, "tests": tests,
            "budget_s": budget, "query": query, "reuse_load": reuse_load}
    js.setdefault("queue", []).insert(0, part)
    if js["phase"] == "done":
        eng.set_phase(job.id, "running", "run-test %s on %s" % (",".join(only), tier))
    return part

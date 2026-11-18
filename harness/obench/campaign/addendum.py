# SPDX-License-Identifier: Apache-2.0
"""Job kind `addendum` (D-124): a second plan on the kept, loaded stack of a finished job, without a deploy, a load or
a teardown.

    {id, kind: addendum, stack: <the logical stack of a kept job>, after: <that job>, plan, round, estimate_h, params}

Phases: pending -> installing -> running -> archiving -> done; halted; aborting (restart); rejected (the stack is
gone). An addendum starts when `after` is done with its stack kept and up, `params.run_signal` (when set) is given
and no other job of that stack is unfinished (an earlier addendum of the stack in spec order, any other kind). It
refuses with an event, never an exception, while the stack is down, leased to another campaign, or busy. It installs
the engine's current code tree on both clients and checks its tree hash there (as a post-plan with
`post_plan_code` does), then runs

    obench.cli run --plan ../<plan> --round-index N --reuse-load --results-from <after's main run>
        --run-id <after's main run>-<job id>

which is polled, halted and resumed like a round (Engine.poll_run). It is archived like a round (the stack's archive
prefix to the campaign mirror) and never tears down: the stack stays kept. `restart-<job>@<tag>` (halted or running)
stops the conductor and its processes on both clients, archives the attempt under `aborted-<n>/` and runs the
addendum again as `<run>-a<n+1>` with the current code tree; unlike a round's restart it drops nothing (the round's
load stays, and the addendum's own TC-CS-01 builds its tables again).
"""
from __future__ import annotations

import json

KIND = "addendum"
FINISHED = ("done", "failed_deploy", "rejected")


def after_job(eng, job):
    return eng.spec.job(job.after)


def main_run(eng, job) -> str | None:
    """The main conductor run of the `after` job (a post-plan run is not it)."""
    from .campreport import job_runs
    a = after_job(eng, job)
    return job_runs(eng, a, eng.state["jobs"].get(a.id) or {})["main"]


def conductor_run_id(eng, job, js) -> str:
    base = "%s-%s" % (main_run(eng, job), job.id.replace("_", "-"))
    n = int(js.get("attempt") or 1)
    return base if n <= 1 else "%s-a%d" % (base, n)


def blockers(eng, job) -> list:
    """Other jobs of the same logical stack that are not finished: any job that is not an addendum (the `after` job
    itself is done by then), and the addenda before this one in spec order. Later addenda wait for this one."""
    out = []
    ids = [j.id for j in eng.spec.jobs]
    for j in eng.spec.jobs:
        if j.id == job.id or j.stack != job.stack:
            continue
        if j.kind == KIND and ids.index(j.id) > ids.index(job.id):
            continue
        ph = (eng.state["jobs"].get(j.id) or {}).get("phase")
        if ph not in FINISHED:
            out.append("%s (%s)" % (j.id, ph))
    return out


def _refuse(eng, job, js, why: str, level: str = "warn") -> None:
    """Not started now: the reason is the job's note, and one event per distinct reason."""
    js["note"] = why
    if js.get("refused") != why:
        js["refused"] = why
        eng.event(job.id, "addendum_refused", "%s: %s" % (job.id, why), level)


def ready_to_start(eng, job, js) -> bool:
    a = after_job(eng, job)
    ajs = eng.state["jobs"].get(a.id) or {}
    ph = ajs.get("phase")
    if ph in ("failed_deploy", "rejected"):
        eng.set_phase(job.id, "rejected", "%s ended %s: no stack to run on" % (a.id, ph))
        eng.event(job.id, "addendum_refused", "%s: %s ended %s, no stack to run on" % (job.id, a.id, ph), "alert")
        return False
    if ph != "done":
        js["note"] = "waits for %s (%s)" % (a.id, ph)
        return False
    run = ajs.get("run")
    if a.teardown or not run:
        eng.set_phase(job.id, "rejected", "%s does not keep its stack (teardown)" % a.id)
        eng.event(job.id, "addendum_refused", "%s: %s tore its stack down; nothing to run on" % (job.id, a.id), "alert")
        return False
    if (eng.state["stacks"].get(run) or {}).get("down"):
        eng.set_phase(job.id, "rejected", "stack %s is down" % run)
        eng.event(job.id, "addendum_refused", "%s: stack %s of %s is down" % (job.id, run, a.id), "alert")
        return False
    lease = eng.leased_away(job)
    if lease:
        _refuse(eng, job, js, "stack %s leased to %s since %s" % (lease["stack"], lease["leased_to"], lease["since"]))
        return False
    busy = blockers(eng, job)
    if busy:
        _refuse(eng, job, js, "stack %s busy: %s" % (run, ", ".join(busy)))
        return False
    sig = job.params.get("run_signal")
    if sig and not eng.signal_given(sig):
        js["note"] = "waiting for the operator signal %s (or %s@<tag>)" % (sig, sig)
        return False
    if eng.stack_env(run) is None:
        _refuse(eng, job, js, "stack %s has no env file on the controller" % run)
        return False
    if not main_run(eng, job):
        _refuse(eng, job, js, "%s has no conductor run to read results from" % a.id)
        return False
    js["run"] = run
    js["account"] = ajs.get("account")
    js.pop("refused", None)
    return True


def start_install(eng, job, js, env) -> None:
    from .engine import CODE_SCRIPT
    tb, h, n = eng.code_tarball()
    cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
    sp = eng.home / "stacks" / js["run"] / ("code-%s.sh" % job.id)
    sp.write_text(CODE_SCRIPT.format(tb=tb.name, hash=h, tag=h[:16], cli_b=cli_b))
    eng.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/code-%s.done" % h[:16])
    for local, remote_p in ((str(tb), "camp/" + tb.name), (str(sp), "camp/code-%s.sh" % job.id)):
        r = eng.scp_to(env, local, remote_p)
        if r.returncode != 0:
            raise RuntimeError("scp %s: %s" % (local, r.stderr[-300:]))
    eng.ssh(env, "nohup bash ~/camp/code-%s.sh > /dev/null 2>&1 < /dev/null &" % job.id, timeout=30)
    js["install"] = {"hash": h, "files": n, "started": eng_iso()}
    js["started"] = js.get("started") or eng_iso()
    eng.set_phase(job.id, "installing", "code %s on both clients" % h[:12])
    eng.event(job.id, "job_started", "%s: addendum on kept stack %s after %s; code %s installing on both clients" % (
        job.id, js["run"], job.after, h[:12]))


def eng_iso():
    from .engine import iso
    return iso()


def poll_install(eng, job, js, env) -> None:
    h = js["install"]["hash"]
    r = eng.ssh(env, "cat ~/camp/code-%s.done 2>/dev/null" % h[:16])
    if r.returncode != 0:
        return eng.count_unreachable(job, js)
    if "CODE=fail" in r.stdout:
        eng.set_phase(job.id, "halted", "code install: " + r.stdout[-400:])
        eng.event(job.id, "halted", "%s: code install failed: %s" % (js["run"], r.stdout[-300:]), "alert")
        return
    if "CODE=ok" not in r.stdout:
        return
    js["install"]["done"] = eng_iso()
    js["code_hash"] = h
    start_run(eng, job, js, env)


def start_run(eng, job, js, env) -> None:
    from .engine import RUN_WRAPPER
    main = main_run(eng, job)
    cr = conductor_run_id(eng, job, js)
    js["conductor_run"] = cr
    js["results_from"] = main
    sel = "--round-index %d" % job.round if job.round else ""
    body = ("$PY -m obench.cli run --plan ../%s %s --reuse-load --results-from %s --env ~/run/env-run.json "
            "--run-id %s --runs ~/runs $RESUME >> ~/runs/%s.log 2>&1" % (job.plan, sel, main, cr, cr))
    script = RUN_WRAPPER.format(body=body, done="~/runs/%s.done" % cr)
    sp = eng.home / "stacks" / js["run"] / ("run-%s.sh" % job.id)
    sp.write_text(script)
    r = eng.scp_to(env, str(sp), "camp/run-%s.sh" % job.id)
    if r.returncode != 0:
        raise RuntimeError("scp run script: " + r.stderr[-300:])
    eng.write_record(job, js, env, None, extra={"after": job.after, "results_from": main, "addendum": True})
    js["resumes"] = 0
    eng.launch(env, job, resume=False)
    js["run_started"] = eng_iso()
    eng.set_phase(job.id, "running", "%s on %s (results from %s)" % (cr, js["run"], main))
    eng.event(job.id, "run_started", "addendum %s started on %s as %s, results from %s" % (job.id, js["run"], cr, main))


def step_addendum(eng, job, js) -> None:
    """One engine poll of an addendum job."""
    rs_done = js.setdefault("restarts_done", [])
    for sig in sorted(eng.state["signals"]):
        if not sig.startswith("restart-%s@" % job.id) or sig in rs_done:
            continue
        if js["phase"] not in ("halted", "running"):
            if js.get("restart_ignored") != sig:
                js["restart_ignored"] = sig
                eng.event(job.id, "restart_ignored", "%s: %s ignored (phase %s; an addendum restarts when halted or "
                                                     "running)" % (js.get("run"), sig, js["phase"]), "warn")
            break
        begin_restart(eng, job, js, sig)
        rs_done.append(sig)
        break
    h = eng.hold_of(job.id)
    if h:
        if js.get("held") != h:
            js["held"] = h
            eng.event(job.id, "held", "%s held: %s" % (job.id, h["reason"]))
        if js["phase"] not in ("running", "archiving", "aborting", "installing"):
            js["note"] = "held: %s" % h["reason"]
            return
    elif js.pop("held", None):
        if str(js.get("note") or "").startswith("held: "):
            js["note"] = ""
        eng.event(job.id, "released", "%s released" % job.id)
    ph = js["phase"]
    if ph in ("done", "halted", "rejected"):
        return
    if ph == "pending":
        if not ready_to_start(eng, job, js):
            return
        js["note"] = ""
        return start_install(eng, job, js, eng.stack_env(js["run"]))
    env = eng.stack_env(js["run"])
    if ph == "installing":
        return poll_install(eng, job, js, env)
    if ph == "running":
        return eng.poll_run(job, js, env)
    if ph == "aborting":
        return poll_abort(eng, job, js, env)
    if ph == "archiving":
        rc = eng.bg_rc(js["archive"])
        if rc is None:
            return
        if rc != 0:
            js["archive_retries"] = js.get("archive_retries", 0) + 1
            if js["archive_retries"] <= 2:
                js["archive"] = eng.start_archive(job, js, env)
                return
            eng.set_phase(job.id, "halted", "archive failed: " + eng.bg_tail(js["archive"], 400))
            eng.event(job.id, "halted", "%s: archive mirror failed" % job.id, "alert")
            return
        js["ended"] = eng_iso()
        eng.set_phase(job.id, "done", "archived; stack kept")
        eng.event(job.id, "job_finished", "addendum %s finished and archived on %s (stack kept)" % (job.id, js["run"]))


ABORT_DROP_LINE = ("$PY -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id $CR --round {round} "
                   "--out ~/runs/$CR.dropped.json || fail \"drop targets\"\n")


def abort_script() -> str:
    """The round's restart script without the target drop: an addendum's attempt loaded nothing (the round's load
    stays for the next attempt)."""
    from .engine import ABORT_SCRIPT
    if ABORT_DROP_LINE not in ABORT_SCRIPT:
        raise RuntimeError("the restart script changed: its target-drop line is not where the addendum expects it")
    return ABORT_SCRIPT.replace(ABORT_DROP_LINE, "")


def begin_restart(eng, job, js, sig) -> None:
    run = js["run"]
    if not js.get("conductor_run"):
        js["retries"] = js["errors"] = 0
        eng.set_phase(job.id, "pending", "restart (%s): no conductor ran in this attempt" % sig)
        eng.event(job.id, "restart", "%s: %s; no conductor ran, starting again" % (run, sig), "warn")
        return
    n = len(js.get("aborted") or []) + 1
    env = eng.stack_env(run)
    cr = js["conductor_run"]
    a = eng.acct(js["account"])
    info = {"n": n, "conductor_run": cr, "signal": sig, "from_phase": js["phase"], "requested": eng_iso(),
            "reason": "operator signal %s while %s" % (sig, js["phase"]), "conductor": js.get("conductor"),
            "archive": "s3://%s/runs/%s/aborted-%d/%s/" % (a["data_bucket"], run, n, cr)}
    cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
    tb, _h, _n = eng.code_tarball()
    script = abort_script().format(job=job.id, n=n, cr=cr, cli_b=cli_b, round=int(job.round or 1), tb=tb.name,
                                   wait_s=int(eng.bind.get("restart_stop_wait_s", 120)), archive=info["archive"])
    sp = eng.home / "stacks" / run / ("abort-%s-%d.sh" % (job.id, n))
    sp.write_text(script)
    rj = eng.home / "stacks" / run / ("abort-%s-%d.json" % (job.id, n))
    rj.write_text(json.dumps(info, indent=1, default=str))
    eng.ssh(env, "mkdir -p ~/camp && rm -f ~/camp/abort-%s-%d.done" % (job.id, n))
    for local, remote in ((str(tb), "camp/" + tb.name), (str(sp), "camp/abort-%s-%d.sh" % (job.id, n)),
                          (str(rj), "camp/abort-%s-%d.json" % (job.id, n))):
        r = eng.scp_to(env, local, remote)
        if r.returncode != 0:
            raise RuntimeError("scp %s: %s" % (local, r.stderr[-300:]))
    r = eng.ssh(env, "nohup bash ~/camp/abort-%s-%d.sh > /dev/null 2>&1 < /dev/null &" % (job.id, n), timeout=30)
    if r.returncode != 0:
        raise RuntimeError("abort start: " + r.stderr[-300:])
    js["restart"] = info
    eng.set_phase(job.id, "aborting", "restart %d requested (%s)" % (n, sig))
    eng.event(job.id, "restart", "%s: restart requested by %s; stopping addendum attempt %s" % (run, sig, cr), "warn")


def poll_abort(eng, job, js, env) -> None:
    from .engine import now, parse_iso
    info = js["restart"]
    r = eng.ssh(env, "cat ~/camp/abort-%s-%d.done 2>/dev/null; tail -c 800 ~/camp/abort-%s-%d.log 2>/dev/null" % (
        job.id, info["n"], job.id, info["n"]))
    if r.returncode != 0:
        return eng.count_unreachable(job, js)
    out = r.stdout
    if "ABORT=ok" in out:
        info.update(ended=eng_iso(), log_tail=out[-600:])
        js.setdefault("aborted", []).append(info)
        js["attempt"] = info["n"] + 1
        for k in ("conductor_run", "conductor", "run_started", "halt_reported", "restart", "unreachable", "install"):
            js.pop(k, None)
        js["resumes"] = js["retries"] = js["errors"] = 0
        eng.set_phase(job.id, "pending", "attempt %d: current code tree, then the addendum again" % js["attempt"])
        eng.event(job.id, "restart_prepared", "%s: attempt %s archived to %s; starting attempt %d" % (
            js["run"], info["conductor_run"], info["archive"], js["attempt"]))
        return
    if "ABORT=fail" in out:
        info.update(ended=eng_iso(), log_tail=out[-600:])
        eng.set_phase(job.id, "halted", "restart failed: " + out[-300:])
        eng.event(job.id, "halted", "%s: restart failed: %s" % (js["run"], out[-300:]), "alert")
        return
    if now() - parse_iso(info["requested"]) > float(eng.bind.get("restart_timeout_s", 3600)):
        eng.set_phase(job.id, "halted", "restart did not finish within the timeout")
        eng.event(job.id, "halted", "%s: restart did not finish: %s" % (js["run"], out[-300:]), "alert")

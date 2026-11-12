# SPDX-License-Identifier: Apache-2.0
"""The tune job (Engine methods): T1 trials, one per candidate slot, and the selection by the plan's rule."""
from __future__ import annotations

import json

from .helpers import iso, now, parse_iso, summarize_conductor, treehash
from .scripts import RUN_WRAPPER
from .vocab import CONDUCTOR_GATE_STOPS, TERMINAL


class TuneMixin:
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
        env = self.stack_env(run)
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
            "os_qlogs": "obench-qlogs-tune", "clickhouse_database": "obench_tune"}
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
            gate = state in CONDUCTOR_GATE_STOPS
            if not gate and js.get("trial_resumes", 0) < int(self.bind.get("auto_resumes", 1)):
                js["trial_resumes"] = js.get("trial_resumes", 0) + 1
                self.event(job.id, "auto_resume", "%s slot %d: one automatic resume (state %s, %s)" % (
                    run, t["slot"], state, (st or {}).get("halted")), "warn")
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

    def reset_tune(self, js):
        """A restarted tune job starts over: preflight and every trial again, on the current data and code."""
        for k in ("trials", "current_trial", "preflight", "trial", "candidates", "selection", "trial_resumes",
                  "conductor_run", "conductor", "prep", "prep_result", "guard_alerted", "note"):
            js.pop(k, None)

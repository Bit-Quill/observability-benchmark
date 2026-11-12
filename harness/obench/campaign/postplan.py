# SPDX-License-Identifier: Apache-2.0
"""Post-plans (Engine methods): the gate before a round's post-plan, reposts, and the post-plan's start."""
from __future__ import annotations

import json
import shlex

from .helpers import iso
from .scripts import INTRA_OPTS, RUN_WRAPPER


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


class PostPlanMixin:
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
        env = self.stack_env(js["run"])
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

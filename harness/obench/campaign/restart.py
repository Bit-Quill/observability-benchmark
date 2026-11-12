# SPDX-License-Identifier: Apache-2.0
"""Restarts (Engine methods): abort the running attempt on its stack, archive it with the reason, start over."""
from __future__ import annotations

import json

from .helpers import iso, now, parse_iso
from .scripts import INTRA_OPTS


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
$PY -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id $CR --round {round} --out ~/runs/$CR.dropped.json || fail "drop targets"
mv ~/runs/$CR ~/runs/$CR.aborted-{n}
echo "ABORT=ok archived {archive}" > ~/camp/abort-{job}-{n}.done
}} >> ~/camp/abort-{job}-{n}.log 2>&1
""".replace("{intra}", INTRA_OPTS)


class RestartMixin:
    # ------------------------------------------------------------------ restart a round (operator signal, D-68)
    def begin_restart(self, job, js, sig):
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
        reason = "operator signal %s while %s%s" % (sig, js["phase"], (" (%s)" % last.get("note")) if
                                                    js["phase"] == "halted" and last.get("note") else "")
        env = self.stack_env(run)
        cr = js.get("conductor_run") or self.conductor_run_id(job, run)
        a = self.acct(js["account"])
        info = {"n": n, "conductor_run": cr, "signal": sig, "reason": reason[:1500], "from_phase": js["phase"],
                "conductor": js.get("conductor"), "requested": iso(),
                "archive": "s3://%s/runs/%s/aborted-%d/%s/" % (a["data_bucket"], run, n, cr)}
        cli_b = env["clients"][1]["private_dns"] if len(env["clients"]) > 1 else ""
        tb, _h, _n = self.code_tarball()
        script = ABORT_SCRIPT.format(job=job.id, n=n, cr=cr, cli_b=cli_b, round=int(job.round or 1), tb=tb.name,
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
        self.set_phase(job.id, "aborting", "restart %d requested (%s)" % (n, sig))
        self.event(job.id, "restart", "%s: restart requested by %s; aborting attempt %s (%s)" % (
            run, sig, cr, reason[:300]), "warn")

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

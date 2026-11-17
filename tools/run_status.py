#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compact, read-only status of a campaign or of one conductor run, for an operator or a coding agent.

    tools/run_status.py campaign [STATUS_JSON] [--stale-s 600] [--wait S] [--poll S]
    tools/run_status.py run RUN_DIR
    tools/run_status.py units STACK_RUN [--run RUN_ID] [--home /opt/obench-campaign]

campaign  one line per job of the engine's status file (default /opt/obench-campaign/www/campaign-status.json):
          phase, units done/total, failed units, current unit, ETA, note, last error and guard problems, the
          conductor's memory reading, the failed units of every conductor run of the job (main and post-plan), its
          automatic resumes and out-of-memory kills, then the newest alerts. Run it on the controller.
run       one line per unit of a conductor run folder (~/runs/<run id>/ on client A): the current attempt's status,
          result status, every gate that did not pass, the error, and how many attempts there are.
units     on the controller: `run` on client A of a stack (env, key and known_hosts from the engine's stack folder),
          for the newest run folder there or --run RUN_ID. One ssh call.

The last line is STATE=<running|attention|done>. Exit codes: 0 running, 1 attention (a halted, rejected or
unverified job, failed units, a failed current attempt, a status file older than --stale-s, a conductor over its
memory guard or killed out of memory, or a new alert), 2 the
input could not be read, 3 done (every job done, or the run archived). With --wait S, `campaign` re-reads the file
every --poll S seconds and returns as soon as the state is not `running` or S seconds have passed, so one call
waits for the next thing that needs a look. Python 3.9+, standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import time

HOME = "/opt/obench-campaign"
ATTENTION_PHASES = ("halted", "rejected", "failed_deploy", "teardown_unverified")
BAD_ATTEMPT = ("failed", "invalid", "error")
HALT_STATES = ("halted", "qual_failed", "compat_blocked", "blocked_answers")
EXIT = {"running": 0, "attention": 1, "done": 3}


def _read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _age_s(iso, now):
    try:
        t = dt.datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None
    return int(now - t)


def _short(x, n=160):
    s = " ".join(str(x).split())
    return s if len(s) <= n else s[:n - 3] + "..."


def memory_line(m):
    """The conductor's memory reading (D-110): resident size of the host's memory, available memory, peak."""
    gb = (lambda v: "%.1f GB" % (float(v) / 1024.0) if v is not None else "-")
    out = "conductor %s of %s" % (gb(m.get("rss_mb")), gb(m.get("mem_total_mb")))
    if m.get("rss_fraction") is not None:
        out += " (%.0f%%)" % (100 * float(m["rss_fraction"]))
    out += ", %s available, peak %s, at %s" % (gb(m.get("mem_available_mb")), gb(m.get("peak_rss_mb")),
                                              m.get("at") or "-")
    if m.get("over"):
        out += ", OVER the %.0f%% guard" % (100 * float(m.get("limit_fraction") or 0.8))
    return out


def campaign_lines(doc, now, stale_s=600, seen_alert=None):
    """Lines describing a campaign-status.json document and its state (running, attention or done)."""
    age = _age_s(doc.get("checked"), now)
    eta = doc.get("campaign_eta") or {}
    lines = ["campaign %s checked %s (%s s ago) spend $%s eta %s" % (
        doc.get("campaign"), doc.get("checked"), "?" if age is None else age, doc.get("spend_usd"),
        eta.get("eta_utc") or eta.get("eta") or "-")]
    attention, jobs = [], doc.get("jobs") or []
    for j in jobs:
        units = "%s/%s" % (j.get("units_done"), j.get("units")) if j.get("units") else "-"
        failed = j.get("failed_units") or []
        lines.append("job %s %s units %s failed %s current %s eta %s note %s" % (
            j.get("id"), j.get("phase"), units, ",".join(failed) or "-", j.get("current") or "-",
            j.get("eta_utc") or "-", _short(j.get("note") or "-", 120)))
        if j.get("last_error"):
            lines.append("  last_error %s" % _short(j["last_error"], 300))
        if j.get("guard_problems"):
            lines.append("  guards %s" % _short("; ".join(j["guard_problems"]), 300))
        # The failed units of every conductor run of the job (main and post-plan), resumes and OOM kills
        for x in j.get("run_failures") or []:
            lines.append("  run %s (%s) unit %s %s%s%s" % (
                x.get("conductor_run"), x.get("role"), x.get("unit"), x.get("status"),
                (" gates " + ",".join(x["gates_failed"])) if x.get("gates_failed") else "",
                (" at " + x["at"]) if x.get("at") else ""))
        for x in j.get("auto_resumes") or []:
            lines.append("  auto_resume %s %s: %s" % (x.get("at"), x.get("conductor_run"), _short(x.get("reason"), 160)))
        for x in j.get("ooms") or []:
            lines.append("  oom %s %s during %s (last reading %s MB of %s MB at %s)" % (
                x.get("at"), x.get("conductor_run"), ",".join(x.get("units") or []) or x.get("step") or "-",
                x.get("rss_mb"), x.get("mem_total_mb"), x.get("sample_at") or "-"))
        if j.get("ooms") and j.get("phase") != "done":
            attention.append("job %s: conductor killed out of memory %d time(s)" % (j.get("id"), len(j["ooms"])))
        mem = j.get("memory") or (j.get("progress") or {}).get("memory")
        if isinstance(mem, dict) and mem.get("rss_mb") is not None and j.get("phase") == "running":
            lines.append("  memory %s" % memory_line(mem))
            if mem.get("over"):
                attention.append("job %s: conductor memory over its guard" % j.get("id"))
        if j.get("phase") in ATTENTION_PHASES:
            attention.append("job %s is %s" % (j.get("id"), j.get("phase")))
        if failed:
            attention.append("job %s has failed units" % j.get("id"))
    alerts = doc.get("alerts") or []
    for a in alerts[-3:]:
        lines.append("alert %s %s %s: %s" % (a.get("t"), a.get("job"), a.get("kind"), _short(a.get("text"), 200)))
    if seen_alert is not None and any((a.get("id") or 0) > seen_alert for a in alerts):
        attention.append("new alert")
    all_done = bool(jobs) and all(j.get("phase") == "done" for j in jobs)
    if age is not None and age > stale_s and not all_done:
        attention.append("status file is %d s old (engine stopped or controller disk full?)" % age)
    if attention:
        state = "attention"
        lines.append("attention: " + "; ".join(attention))
    elif all_done:
        state = "done"
    else:
        state = "running"
    return lines, state


def run_lines(run_dir):
    """Lines describing a conductor run folder and its state."""
    run_dir = run_dir.rstrip("/")
    lines, attention = [], []
    st = {}
    if os.path.isfile(os.path.join(run_dir, "state.json")):
        st = _read(os.path.join(run_dir, "state.json"))
    done_marker = run_dir + ".done"
    marker = open(done_marker, encoding="utf-8").read().strip() if os.path.isfile(done_marker) else ""
    halted = st.get("halted") or {}
    lines.append("run %s state %s current %s failed_units %s%s%s" % (
        os.path.basename(run_dir), st.get("state", "-"), st.get("current") or "-", st.get("failed_units", "-"),
        (" halted: %s at %s" % (halted.get("reason"), halted.get("step"))) if halted else "",
        (" done-file %s" % _short(marker, 60)) if marker else ""))
    if st.get("report_error"):
        lines.append("  report_error %s" % _short(st["report_error"], 300))
        attention.append("report not built")
    if st.get("state") in HALT_STATES:
        attention.append("run is %s" % st["state"])
    units = sorted(d for d in os.listdir(run_dir)
                   if d.startswith("r") and os.path.isfile(os.path.join(run_dir, d, "manifest.json")))
    for u in units:
        m = _read(os.path.join(run_dir, u, "manifest.json"))
        atts = m.get("attempts") or []
        if not atts:
            lines.append("%-26s no attempt" % u)
            continue
        k = m.get("current") or len(atts)
        a = atts[k - 1] if 0 < k <= len(atts) else atts[-1]
        gates = []
        gp = os.path.join(run_dir, u, "a%d" % k, "gates.json")
        if os.path.isfile(gp):
            try:
                gl = _read(gp)
            except ValueError:
                gl = []
            gates = ["%s:%s" % (g.get("gate"), g.get("status")) for g in (gl if isinstance(gl, list) else [])
                     if g.get("status") not in ("pass", "n/a")]
        lines.append("%-26s a%d/%d %-8s %-8s %s%s%s" % (
            u, k, len(atts), a.get("status"), a.get("result_status") or "-", ",".join(gates) or "gates ok",
            (" error: " + _short(a["error"])) if a.get("error") else "", " superseded" if a.get("superseded") else ""))
        if a.get("status") in BAD_ATTEMPT and not a.get("superseded"):
            attention.append("%s %s" % (u, a.get("status")))
    if attention:
        state = "attention"
        lines.append("attention: " + "; ".join(attention))
    elif st.get("state") == "archived":
        state = "done"
    else:
        state = "running"
    return lines, state


def newest_run(runs_dir):
    """The newest conductor run folder under runs_dir (one with a state.json; aborted copies excluded)."""
    c = [d for d in glob.glob(os.path.join(runs_dir, "*", "state.json")) if ".aborted-" not in d]
    return os.path.dirname(max(c, key=os.path.getmtime)) if c else None


def units_remote(stack, run_id, home=HOME):
    """`run` on client A of a stack, from the controller."""
    sd = os.path.join(home, "stacks", stack)
    env = _read(os.path.join(sd, "env.json"))
    ip = env["clients"][0]["public_ip"]
    target = ("runs/%s" % run_id) if run_id else "--newest runs"
    cmd = ["ssh", "-F", "/dev/null", "-i", os.path.join(home, "keys", "obench-%s.pem" % stack),
           "-o", "ConnectTimeout=10", "-o", "UserKnownHostsFile=%s" % os.path.join(sd, "known_hosts"),
           "ubuntu@" + ip, "python3 obench/tools/run_status.py run %s" % target]
    return subprocess.run(cmd, check=False).returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="run_status.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("campaign")
    c.add_argument("status", nargs="?", default=os.path.join(HOME, "www", "campaign-status.json"))
    c.add_argument("--stale-s", type=int, default=600, help="status file age that counts as attention")
    c.add_argument("--wait", type=int, default=0, help="return when the state is not running, or after this many s")
    c.add_argument("--poll", type=int, default=60)
    r = sub.add_parser("run")
    r.add_argument("run_dir")
    r.add_argument("--newest", action="store_true", help="run_dir is a runs folder: use its newest run")
    u = sub.add_parser("units")
    u.add_argument("stack")
    u.add_argument("--run")
    u.add_argument("--home", default=HOME)
    a = ap.parse_args(argv)
    if a.cmd == "units":
        return units_remote(a.stack, a.run, a.home)
    if a.cmd == "run":
        d = newest_run(a.run_dir) if a.newest else a.run_dir
        if not d or not os.path.isdir(d):
            print("no run folder in %s\nSTATE=unreadable" % a.run_dir)
            return 2
        lines, state = run_lines(d)
        print("\n".join(lines + ["STATE=" + state]))
        return EXIT[state]
    deadline, seen = time.time() + a.wait, None
    while True:
        try:
            doc = _read(a.status)
        except (OSError, ValueError) as e:
            print("cannot read %s: %s\nSTATE=unreadable" % (a.status, e))
            return 2
        if seen is None:
            seen = max([x.get("id") or 0 for x in doc.get("alerts") or []] or [0])
            lines, state = campaign_lines(doc, time.time(), a.stale_s)
        else:
            lines, state = campaign_lines(doc, time.time(), a.stale_s, seen)
        if state != "running" or time.time() + a.poll > deadline:
            print("\n".join(lines + ["STATE=" + state]))
            return EXIT[state]
        time.sleep(a.poll)


if __name__ == "__main__":
    sys.exit(main())

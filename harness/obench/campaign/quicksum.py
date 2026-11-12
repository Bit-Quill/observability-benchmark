# SPDX-License-Identifier: Apache-2.0
"""Compact view of one conductor run for the campaign engine (D-73), printed as one JSON line; run on client A by
the engine's single ssh call per stack and poll.

    python -m obench.campaign.quicksum RUNS_DIR/RUN_ID

{run, exists, state, current, halted, alive, done (the wrapper's done file), progress (progress.json verbatim),
 units: [{unit, test, system, status, started, ended, duration_s, attempts, gates_failed, error}],
 units_status (the shared status rule over the run's events), report (path of the built report or null)}
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys


def _ts(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def alive(run_id: str) -> bool:
    me = str(os.getpid())
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == me:
            continue
        try:
            cmd = open("/proc/%s/cmdline" % pid, "rb").read().split(b"\0")
        except OSError:
            continue
        if b"obench.cli" in cmd and run_id.encode() in cmd and b"run" in cmd:
            return True
    return False


def _json(p, default=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def summary(run_dir: str, now: float | None = None) -> dict:
    import time
    now = now or time.time()
    run_id = os.path.basename(run_dir.rstrip("/"))
    out = {"run": run_id, "exists": os.path.isdir(run_dir), "alive": alive(run_id), "observed_at":
           time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    done = None
    try:
        done = open(run_dir.rstrip("/") + ".done").read().strip()
    except OSError:
        pass
    out["done"] = done
    st = _json(os.path.join(run_dir, "state.json"), {}) or {}
    out.update(state=st.get("state"), current=st.get("current"), halted=st.get("halted"))
    prog = _json(os.path.join(run_dir, "progress.json"))
    out["progress"] = prog
    units, order = [], []
    for rec in st.get("steps") or []:
        for u in rec.get("units") or []:
            order.append(u)
            um = _json(os.path.join(run_dir, u, "manifest.json"), {}) or {}
            at = (um.get("attempts") or [{}])[-1] if um.get("attempts") else {}
            t0, t1 = _ts(at.get("started")), _ts(at.get("ended"))
            units.append({"unit": u, "test": rec.get("test"), "step": rec.get("key"), "system": u.rsplit("-", 1)[1],
                          "status": at.get("status") or "pending", "started": at.get("started"),
                          "ended": at.get("ended"), "duration_s": round(t1 - t0, 1) if t0 and t1 else None,
                          "attempts": len(um.get("attempts") or []), "gates_failed": at.get("gates_failed") or [],
                          "error": (str(at.get("error"))[:400] if at.get("error") else None)})
    out["units"] = units
    events = []
    try:
        with open(os.path.join(run_dir, "events.jsonl")) as f:
            for line in f:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    try:
        from .status import unit_states
        ended = bool(done) or st.get("state") in ("archived", "reported", "halted", "qual_failed", "compat_blocked",
                                                  "blocked_answers", "preflight_failed")
        cond = {"alive": out["alive"], "heartbeat_at": (prog or {}).get("written_at") if out["alive"] else
                (prog or {}).get("written_at"), "ended": ended,
                "reason": (st.get("halted") or {}).get("reason") if st.get("halted") else None,
                "ended_at": (prog or {}).get("written_at")}
        out["conductor"] = cond
        out["units_status"] = unit_states(order, events, cond, now, poll_s=30.0)
    except Exception as e:  # noqa: BLE001
        out["units_status_error"] = str(e)[:300]
    rp = os.path.join(run_dir, "report", "index.html")
    out["report"] = rp if os.path.exists(rp) else None
    return out


def main(argv=None) -> int:
    a = (argv if argv is not None else sys.argv[1:])
    print(json.dumps(summary(os.path.expanduser(a[0])), default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

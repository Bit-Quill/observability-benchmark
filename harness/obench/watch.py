# SPDX-License-Identifier: Apache-2.0
"""obench watch: an unattended watcher with no LLM in the loop. It polls a run directory (optionally syncing it
first from an S3 prefix with the operator's aws CLI), rebuilds the live page, writes watch-status.json and exits:

    0  the run finished (archived / reported)
    3  the run halted or was blocked, or a unit failed a blocking gate
    2  --timeout reached while the run was still going
    4  the run directory could not be read
A script cron can run `obench watch <run> --once` and notify only on a non-zero exit or on completion."""
from __future__ import annotations

import os
import subprocess
import sys
import time

from .rundir import read_json, write_json

DONE = ("archived", "reported")
STOPPED = ("halted", "qual_failed", "compat_blocked", "blocked_answers", "preflight_failed")


def sync(s3_uri: str, run_path: str) -> dict:
    argv = ["aws", "s3", "sync", s3_uri.rstrip("/") + "/", run_path.rstrip("/") + "/", "--only-show-errors"]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=600)
        return {"ok": p.returncode == 0, "detail": (p.stderr or "")[-300:]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)}


def check(run_path: str) -> dict:
    st = read_json(os.path.join(run_path, "state.json"))
    if not st:
        return {"code": 4, "state": None, "reason": "no state.json"}
    failed = []
    for s in st.get("steps", []):
        for u in s.get("units_result") or []:
            if u.get("gates_failed"):
                failed.append("%s: %s" % (u["unit"], ",".join(u["gates_failed"])))
    state = st.get("state")
    done = sum(1 for s in st.get("steps", []) if s["status"] in ("done", "skipped", "invalid"))
    out = {"state": state, "current": st.get("current"), "steps_done": done, "steps": len(st.get("steps", [])),
           "failed_units": st.get("failed_units", 0), "gate_failures": failed, "halted": st.get("halted"),
           "updated": st.get("updated")}
    if state in DONE:
        out["code"] = 3 if failed else 0
    elif state in STOPPED:
        out["code"] = 3
    else:
        out["code"] = 3 if failed else None
    return out


def main(run_path: str, s3: str | None = None, interval: float = 60.0, timeout: float = 0.0, once: bool = False) -> int:
    t0 = time.time()
    while True:
        sy = sync(s3, run_path) if s3 else None
        res = check(run_path)
        if sy is not None:
            res["sync"] = sy
        if res.get("state") is not None:
            try:
                from .live import page
                res["live"] = page.build(run_path)
            except Exception as e:  # noqa: BLE001
                res["live_error"] = str(e)
        res["checked"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        code = res.get("code")
        if code is None and (once or (timeout and time.time() - t0 >= timeout)):
            code = 2 if not once else 1
            res["code"] = code
        if os.path.isdir(run_path):
            write_json(os.path.join(run_path, "watch-status.json"), res)
        if code is not None:
            sys.stdout.write("%s %s\n" % (res.get("state"), code))
            return 2 if (once and code == 1) else code
        time.sleep(max(1.0, interval))

# SPDX-License-Identifier: Apache-2.0
"""`obench campaign ...` command line (see obench.campaign)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench campaign")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--spec", required=True)
    r.add_argument("--bindings", required=True)
    r.add_argument("--once", action="store_true")
    r.add_argument("--poll-s", type=float, default=60)
    s = sub.add_parser("status")
    s.add_argument("--bindings", required=True)
    g = sub.add_parser("signal")
    g.add_argument("--bindings", required=True)
    g.add_argument("name")
    g.add_argument("--reason", default="", help="text stored with the signal (shown for hold-<job>@<tag>)")
    rr = sub.add_parser("rerun", help="rerun failed units of a halted job on its loaded data, then resume it")
    rr.add_argument("--bindings", required=True)
    rr.add_argument("job")
    rr.add_argument("units", help="comma-separated units ending in -os, -ch, -cs or -both, "
                    "e.g. r2-TC-DSH-01-os,r2-TC-DSH-01-cs")
    rr.add_argument("--reason", required=True, help="why (kept with the replaced attempts)")
    rr.add_argument("--tag", default=None, help="signal tag (default: the current UTC time)")
    rp = sub.add_parser("report", help="build the merged report of an ended campaign again (D-113)")
    rp.add_argument("--bindings", required=True)
    rp.add_argument("--force", action="store_true", help="also while some job has not ended (a partial report)")
    rp.add_argument("--tag", default=None, help="signal tag (default: the current UTC time)")
    p = sub.add_parser("plan")
    p.add_argument("--spec", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        from .engine import run_engine
        run_engine(a.spec, a.bindings, once=a.once, poll_s=a.poll_s)
        return 0
    if a.cmd == "plan":
        from .spec import load_spec
        sp = load_spec(a.spec)
        for j in sp.jobs:
            print("%-10s %-12s stack=%-4s plan=%s round=%s needs=%s run_needs=%s loader_from=%s scored=%s" % (
                j.id, j.kind, j.stack, j.plan, j.round, ",".join(j.needs) or "-", ",".join(j.run_needs) or "-",
                j.loader_from or "-", j.scored))
        return 0
    if a.cmd == "report":
        from .campreport import request
        return request(a.bindings, force=a.force, tag=a.tag)
    from .spec import load_bindings
    b = load_bindings(a.bindings)
    home = Path(b["home"])
    if a.cmd == "status":
        p = home / "www" / "campaign-status.json"
        print(p.read_text() if p.exists() else "{}")
        return 0
    if a.cmd == "signal":
        d = home / "signals"
        d.mkdir(parents=True, exist_ok=True)
        (d / a.name).write_text(a.reason)
        print(json.dumps({"signal": a.name, "path": str(d / a.name)}))
        return 0
    if a.cmd == "rerun":
        import re
        import time
        from .status import UNIT_SYSTEMS
        units = [u.strip() for u in a.units.split(",") if u.strip()]
        # a unit id ends in its system (status.UNIT_SYSTEMS): a ClickStack unit (-cs) is rerun like a -ch unit
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$", a.job) or not units or not all(
                re.match(r"^r\d+-[A-Z][A-Z0-9-]*-(%s)$" % UNIT_SYSTEMS, u) for u in units):
            sys.stderr.write("obench campaign rerun: give a job id and units like r1-TC-MIX-01-os or "
                             "r1-TC-MIX-01-cs (suffix -os, -ch, -cs or -both)\n")
            return 2
        tag = a.tag or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        d = home / "signals"
        d.mkdir(parents=True, exist_ok=True)
        name = "rerun-%s@%s" % (a.job, tag)
        tmp = d / (".%s.tmp" % name)
        tmp.write_text(json.dumps({"units": units, "reason": a.reason[:300]}))
        tmp.replace(d / name)
        print(json.dumps({"signal": name, "path": str(d / name), "units": units}))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())

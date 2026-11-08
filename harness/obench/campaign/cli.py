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
    return 2


if __name__ == "__main__":
    sys.exit(main())

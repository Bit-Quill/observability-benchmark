# SPDX-License-Identifier: Apache-2.0
"""Drop what an aborted conductor attempt left on both engines (campaign `restart-<job>@<tag>`, D-68).

    python -m obench.campaign.dropattempt --env ~/run/env-run.json --run-id <old conductor run> --round N [--out F]

Drops the round's load targets (OS-OPT indexes, the ClickHouse database; `--systems os`: the OpenSearch indexes only,
D-415) and the volume-scaling targets (suffixes `scl`, `scl2`) under the names the aborted attempt used, so the next
attempt starts from empty engines and its row identity check (G-03) compares against its own load only. A target that
does not exist is not an error.
"""
from __future__ import annotations

import argparse
import json
import sys

from ..context import targets_for

SUFFIXES = (None, "scl", "scl2")


def names_of(env: dict, run_id: str, round_no: int) -> list:
    out, seen = [], set()
    for sfx in SUFFIXES:
        t = targets_for(env, round_no, sfx, run_id)
        k = json.dumps(t, sort_keys=True)
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out


def drop(env: dict, run_id: str, round_no: int, systems: str = "all") -> dict:
    from ..loaders.ch_insert import ChLoader
    from ..loaders.os_bulk import OsLoader
    res = []
    for t in names_of(env, run_id, round_no):
        e = dict(env, targets=t, run_id=run_id, round=round_no)
        r = {"targets": t, "os": [], "ch": None, "cs": None}
        for tgt in ("logs", "spans"):
            d = OsLoader().drop(e, tgt)
            if d["status"] not in (200, 404):
                raise RuntimeError("drop %s: HTTP %s" % (d["index"], d["status"]))
            r["os"].append(d)
        if systems == "all":
            r["ch"] = ChLoader("ch").drop(e)        # a database an earlier run created (no new run creates it)
            r["cs"] = ChLoader("cs").drop(e)
        res.append(r)
    return {"run_id": run_id, "round": round_no, "dropped": res}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-dropattempt")
    ap.add_argument("--env", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--round", type=int, required=True)
    ap.add_argument("--systems", choices=("all", "os"), default="all")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    env = json.load(open(a.env))
    env["_path"] = a.env
    r = drop(env, a.run_id, a.round, a.systems)
    txt = json.dumps(r, indent=1, default=str)
    if a.out:
        open(a.out, "w").write(txt)
    print(txt)
    return 0


if __name__ == "__main__":
    sys.exit(main())

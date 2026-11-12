# SPDX-License-Identifier: Apache-2.0
"""Merge several conductor runs of one tier into one run directory, so the final report renderer
(obench.report.build) draws one full report from all of them (quick mode, D-73).

    python -m obench.report.merge --out DIR --tier S --plan plans/quick.yaml \\
        --group ID:STACK:RUN_DIR [--group ...] [--known-account ID ...]

- Units: every unit of every run. A unit present in several runs (a test another group ran again to read its
  results) is taken from the first run, in the order given, where it ended `done`; failing that, the first where it
  ended at all. The other copies are listed in `merged.json` under `origins.<unit>.also`.
- state.json: the steps of all runs in plan order, one per step key, with the units chosen.
- events.jsonl: all runs' events by time, each with its group.
- run.json, versions.lock.json and env.redacted.json from the first run; run.json's plan points at `--plan`.
  Every JSON file copied goes through obench.redact.scrub, so no account id reaches the merged directory.
- merged.json: {tier, groups: [{id, stack, conductor_run, started, ended, exit, units}], origins: {unit: {test,
  status, stack, conductor_run, group, also}}}.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from ..redact import scrub
from ..rundir import read_json, read_jsonl, write_json

from ..campaign.vocab import FINAL as ENDED      # a unit's final status


def _status(run_dir: str, unit: str) -> str:
    m = read_json(os.path.join(run_dir, unit, "manifest.json"), {}) or {}
    a = m.get("attempts") or []
    return (a[-1].get("status") if a else None) or "pending"


def _copy_tree(src: str, dst: str, known) -> None:
    """Copy a unit directory; JSON files are scrubbed of account ids, other files copied as they are."""
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for f in files:
            s, d = os.path.join(root, f), os.path.join(dst, rel, f)
            if f.endswith(".json"):
                try:
                    with open(s) as fh:
                        obj = json.load(fh)
                except (OSError, ValueError):
                    shutil.copy2(s, d)
                    continue
                with open(d, "w") as fh:
                    json.dump(scrub(obj, known), fh, indent=1, default=str)
            elif f.endswith(".jsonl") or f.endswith(".txt") or f.endswith(".log") or f.endswith(".md"):
                with open(s, errors="replace") as fh:
                    txt = fh.read()
                from ..redact import scrub_str
                with open(d, "w") as fh:
                    fh.write(scrub_str(txt, known))
            else:
                shutil.copy2(s, d)


def _reannotate(unit_dir: str) -> None:
    """The saturation evidence (D-75) evaluated again with this tree's rule, as the renderer evaluates the gates
    again: the copy in the merged report follows the current rule; the unit's own result.json is unchanged."""
    from .. import saturation
    um = read_json(os.path.join(unit_dir, "manifest.json"), {}) or {}
    cur = um.get("current") or len(um.get("attempts") or [])
    ad = os.path.join(unit_dir, "a%d" % cur) if cur else None
    if not ad or not os.path.isdir(ad):
        return
    man = read_json(os.path.join(ad, "manifest.json"), {}) or {}
    if man.get("type") not in saturation.SAT_TYPES or man.get("system") not in ("os", "ch"):
        return
    res = read_json(os.path.join(ad, "result.json"))
    if not isinstance(res, dict):
        return
    try:
        res = saturation.annotate(ad, man["system"], res)
        res["saturation_rule"] = "re-evaluated at merge"
        write_json(os.path.join(ad, "result.json"), res)
    except Exception:  # noqa: BLE001  the unit's own evidence stays
        pass


def merge(out: str, tier: str, groups: list, plan_path: str | None = None, plan_order: list | None = None,
          known=()) -> dict:
    """groups: [{id, stack, conductor_run, run_dir, started?, ended?, exit?}] in priority order."""
    known = tuple(known)
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out)
    groups = [g for g in groups if os.path.isdir(g["run_dir"])]
    if not groups:
        raise FileNotFoundError("no run directory to merge")
    first = groups[0]["run_dir"]
    for f in ("run.json", "versions.lock.json", "env.redacted.json"):
        obj = read_json(os.path.join(first, f))
        if obj is None:
            continue
        if f == "run.json":
            if plan_path:
                obj["plan"] = plan_path
            obj["run_id"] = os.path.basename(out.rstrip("/"))
            obj["merged_from"] = [g["conductor_run"] for g in groups]
            obj.pop("env_path", None)
        write_json(os.path.join(out, f), scrub(obj, known))
    # choose each unit's source
    origins, src_of = {}, {}
    for g in groups:
        st = read_json(os.path.join(g["run_dir"], "state.json"), {}) or {}
        g["_state"] = st
        g["units"] = []
        for step in st.get("steps") or []:
            for u in step.get("units") or []:
                g["units"].append(u)
                s = _status(g["run_dir"], u)
                rec = {"group": g["id"], "stack": g.get("stack"), "conductor_run": g.get("conductor_run"), "status": s}
                cur = src_of.get(u)
                better = cur is None or (s == "done" and cur["status"] != "done") or (
                    cur["status"] not in ENDED and s in ENDED)
                if better:
                    if cur is not None:
                        origins[u].setdefault("also", []).append({k: v for k, v in cur.items() if k != "run_dir"})
                    src_of[u] = dict(rec, run_dir=g["run_dir"])
                    origins[u] = dict(rec, test=step.get("test"), also=(origins.get(u) or {}).get("also", []))
                else:
                    origins[u].setdefault("also", []).append(rec)
    for u, s in src_of.items():
        _copy_tree(os.path.join(s["run_dir"], u), os.path.join(out, u), known)
        _reannotate(os.path.join(out, u))
    # run-level evidence directories (compat/ baselines, env/ audit): the first group's copy of each
    for g in groups:
        for n in sorted(os.listdir(g["run_dir"])):
            p = os.path.join(g["run_dir"], n)
            if os.path.isdir(p) and n not in src_of and n != "report" and not os.path.exists(os.path.join(out, n)):
                _copy_tree(p, os.path.join(out, n), known)
    # steps in plan order, one per key
    steps, seen = [], {}
    for g in groups:
        for step in g["_state"].get("steps") or []:
            k = step.get("key")
            if k in seen:
                continue
            step = dict(step, group=g["id"])
            seen[k] = step
            steps.append(step)
    if plan_order:
        idx = {t: i for i, t in enumerate(plan_order)}
        steps.sort(key=lambda x: (int(x.get("round") or 0), idx.get(x.get("test"), len(idx))))
    states = [g["_state"].get("state") for g in groups]
    state = {"run_id": os.path.basename(out.rstrip("/")), "plan": groups[0]["_state"].get("plan"),
             "state": "reported" if all(s in ("archived", "reported") for s in states) else
             next((s for s in states if s not in ("archived", "reported")), "reported"),
             "failed_units": sum(int(g["_state"].get("failed_units") or 0) for g in groups),
             "halted": next((g["_state"]["halted"] for g in groups if g["_state"].get("halted")), None),
             "steps": steps, "merged_from": [g["conductor_run"] for g in groups],
             "archive_enabled": groups[0]["_state"].get("archive_enabled"),
             # per step, the archive record of the group the step was taken from (G-09)
             "archive": {x["key"]: (next(g for g in groups if g["id"] == x["group"])["_state"].get("archive") or {})
                         .get(x["key"]) for x in steps
                         if (next(g for g in groups if g["id"] == x["group"])["_state"].get("archive") or {})
                         .get(x["key"])}}
    write_json(os.path.join(out, "state.json"), scrub(state, known))
    ev = []
    for g in groups:
        for e in read_jsonl(os.path.join(g["run_dir"], "events.jsonl")):
            ev.append(dict(e, group=g["id"]))
    ev.sort(key=lambda e: str(e.get("ts") or ""))      # conductor events carry `ts` (rundir)
    with open(os.path.join(out, "events.jsonl"), "w") as f:
        for e in ev:
            f.write(json.dumps(scrub(e, known), default=str) + "\n")
    merged = {"tier": tier, "groups": [{k: g.get(k) for k in ("id", "stack", "conductor_run", "started", "ended",
                                                               "exit", "units")} for g in groups],
              "origins": origins}
    write_json(os.path.join(out, "merged.json"), scrub(merged, known))
    return merged


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.report.merge")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tier", required=True)
    ap.add_argument("--plan")
    ap.add_argument("--group", action="append", default=[], help="ID:STACK:RUN_DIR")
    ap.add_argument("--known-account", action="append", default=[])
    ap.add_argument("--report", help="build the report into this directory")
    a = ap.parse_args(argv)
    groups = []
    for x in a.group:
        gid, stack, rd = x.split(":", 2)
        groups.append({"id": gid, "stack": stack, "conductor_run": os.path.basename(rd.rstrip("/")), "run_dir": rd})
    m = merge(a.out, a.tier, groups, a.plan, known=a.known_account)
    print(json.dumps({"units": len(m["origins"]), "groups": len(m["groups"])}))
    if a.report:
        from .build import build
        print(build(a.out, a.report, known_accounts=a.known_account))
    return 0


if __name__ == "__main__":
    sys.exit(main())

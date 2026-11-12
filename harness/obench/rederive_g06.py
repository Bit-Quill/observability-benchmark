# SPDX-License-Identifier: Apache-2.0
"""Re-derive the G-06 verdict of open-loop units offline from their saved records (D-85, D-87, D-89); no request
runs and nothing in the run folders changes.

    python -m obench.rederive_g06 --out OVERLAY.json [--base H30_OVERLAY.json | --d77] RUN_DIR [RUN_DIR ...]

Every attempt of every open-loop unit whose G-06 failed at run time is judged again with the current gate
(obench.gates.g06): the client CPU of the unit's own clients (D-85), a dashboard refresh burst judged by its first
send (D-87), and on a unit with a concurrent ingest stream the query driver's CPU, the client host's CPU minus the
ingest senders' measured CPU (D-89). The other gates stay as recorded. The unit's status is re-derived from its
current attempt: done when no blocking gate fails any more and the result is not a failure; a D-77 failure stays
unless the H-30 overlay given with --base re-derived it. The overlay records the engine's status beside the
re-derived one with the rules that changed it; a reader shows the re-derived status with that label. Records of the
base overlay are carried over, so one file holds every offline verdict; with --d77 the base is re-derived from the
run folders by this code (obench.rederive_d77: H-30, and D-90 for the holds), as the merged report does."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import gates as gates_mod
from .gates import OPEN_LOOP

RULES = {"D-85": "G-06 judges the CPU of the clients the unit used",
         "D-87": "G-06 judges each dashboard refresh burst by its first send",
         "D-89": "G-06 judges the query driver's CPU: the client host's CPU minus the ingest senders' measured CPU",
         "D-90": "a hold whose source sweep has no knee is not applicable and does not fail the unit; a hold "
                 "inherits its source sweep's re-derived verdict; a hold held below its knee is judged by the windows "
                 "of the step above it",
         "D-91": "a peak whose ramp stopped as a client limit only because of driver pauses (no send and no answer "
                 "while requests fell due; lag under the limit outside them) is not measured and does not fail the "
                 "unit"}
BAD_RESULT = ("error", "fail", "blocked")


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _gates(ad):
    g = _rj(os.path.join(ad, "gates.json"))
    return g if isinstance(g, list) else (g or {}).get("gates") or []


def _rules_used(new, man):
    v = new.get("values") or {}
    out = []
    if v.get("lag_judged"):
        out.append("D-87")
    if v.get("cpu_judged"):
        out.append("D-89")
    if not out:
        out.append("D-85")
    return out


def judge_attempt(ad, man_unit_attempt, att):
    """{attempt, engine_g06, g06, gates_failed (re-derived), status_hint, values} of one attempt, or None when its
    G-06 did not fail at run time (nothing to re-derive)."""
    man = _rj(os.path.join(ad, "manifest.json")) or {}
    if man.get("type") not in OPEN_LOOP:
        return None
    old = {x.get("gate"): x for x in _gates(ad)}
    og = old.get("G-06") or {}
    if og.get("status") != "fail":
        return None
    new = gates_mod.g06(ad, man, None)
    if new is None:
        return None
    blocking = [k for k in (att.get("gates_failed") or []) if k != "G-06"]
    if new.get("status") == "fail":
        blocking.append("G-06")
    v = new.get("values") or {}
    return {"attempt": att.get("attempt"), "engine_g06": {"status": og.get("status"), "detail": og.get("detail"),
                                                          "client_cpu_p95": (og.get("values") or {}).get(
                                                              "client_cpu_p95"),
                                                          "lag_p99_ms": (og.get("values") or {}).get("lag_p99_ms")},
            "g06": {"status": new.get("status"), "detail": new.get("detail"), "client_cpu_p95": v.get("client_cpu_p95"),
                    "lag_p99_ms": v.get("lag_p99_ms"), "host_cpu_p95": v.get("host_cpu_p95"),
                    "loader_cpu_pct": v.get("loader_cpu_pct"), "burst_spread_p99_ms": v.get("burst_spread_p99_ms"),
                    "cpu_clients": v.get("cpu_clients")},
            "gates_failed": sorted(set(blocking)), "rules": _rules_used(new, man)}


def rederive(run_dirs: list, base: dict | None = None) -> dict:
    out = {"rule": "; ".join("%s: %s" % kv for kv in RULES.items()), "label": "re-derived",
           "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "units": {}, "changed": [],
           "runs": [os.path.basename(d.rstrip("/")) for d in run_dirs], "base": (base or {}).get("built")}
    for k, r in ((base or {}).get("units") or {}).items():
        out["units"][k] = dict(r, rules=r.get("rules") or ["H-30"], tag=r.get("tag") or "re-derived (H-30)")
        if r.get("changed"):
            out["changed"].append(k)
    for d in run_dirs:
        rid = os.path.basename(d.rstrip("/"))
        for u in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            top = _rj(os.path.join(d, u, "manifest.json"))
            if not isinstance(top, dict) or not u.startswith("r"):
                continue
            atts = top.get("attempts") or []
            cur = top.get("current") or (atts[-1].get("attempt") if atts else None)
            per = []
            for a in atts:
                j = judge_attempt(os.path.join(d, u, "a%s" % a.get("attempt")), None, a)
                if j:
                    per.append(dict(j, engine_status=a.get("status"), current=a.get("attempt") == cur))
            curj = next((x for x in per if x["current"]), None)
            if not curj:
                continue
            att = next(a for a in atts if a.get("attempt") == cur)
            res = _rj(os.path.join(d, u, "a%s" % cur, "result.json")) or {}
            key = "%s/%s" % (rid, u)
            prev = out["units"].get(key) or {}
            d77 = prev.get("d77") if prev else ((res.get("d77") or {}).get("reasons") if (res.get("d77") or {}).get(
                "failed") else [])
            if d77:
                status = "failed"
            elif curj["gates_failed"] or str(att.get("result_status") or res.get("status")) in BAD_RESULT:
                status = "invalid"
            else:
                status = "done"
            base_rules = (prev.get("rules") or []) if prev.get("changed") else []
            rules = base_rules + [x for x in curj["rules"] if x not in base_rules]
            rec = dict(prev, run=rid, unit=u, test=att.get("test"), system=att.get("system"), round=att.get("round"),
                       attempt=cur, engine_status=att.get("status"), status=status, d77=d77 or [],
                       g06=curj["g06"], engine_g06=curj["engine_g06"], gates_failed=curj["gates_failed"],
                       attempts=[{k: x[k] for k in ("attempt", "engine_status", "gates_failed", "current")}
                                 | {"g06": x["g06"]["status"]} for x in per],
                       max_users_at_target=res.get("max_users_at_target"), rules=rules,
                       tag="re-derived (%s)" % ", ".join(rules))
            rec["changed"] = rec["status"] != rec["engine_status"]
            out["units"][key] = rec
            if rec["changed"] and key not in out["changed"]:
                out["changed"].append(key)
            elif not rec["changed"] and key in out["changed"]:
                out["changed"].remove(key)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m obench.rederive_g06", description=__doc__.split("\n\n")[0])
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--out", required=True, help="overlay file to write (never inside a run folder)")
    ap.add_argument("--base", help="the H-30 overlay whose records are carried over")
    ap.add_argument("--d77", action="store_true",
                    help="re-derive the D-77 verdicts (H-30, D-90) from the run folders with this code first and carry "
                         "those records over instead of --base (one overlay with every rule, as the merged report "
                         "builds it)")
    a = ap.parse_args(argv)
    out = os.path.abspath(a.out)
    for d in a.runs:
        if out.startswith(os.path.abspath(d).rstrip("/") + "/"):
            sys.exit("refusing to write the overlay inside a run folder: %s" % out)
    if a.d77:
        from . import rederive_d77
        base = rederive_d77.rederive(a.runs)
    else:
        base = _rj(a.base) if a.base else None
    ov = rederive(a.runs, base)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ov, f, indent=1, sort_keys=True, default=str)
    os.replace(tmp, out)
    print(json.dumps({"changed": ov["changed"], "units": len(ov["units"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

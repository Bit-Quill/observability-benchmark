# SPDX-License-Identifier: Apache-2.0
"""Windowed literal pools (D-98), derived from the generator model, not from a scan of the data.

Every element carries the interval in which the query that uses it can find rows:
  pods_alive           the pods of the busiest replicas of the top services, each with its life (from, to), from the
                       pod lifetime model (`Plan._variants`: log-normal lifetimes per replica slot); S10 picks pods
                       whose whole life covers its window
  error_services       services with log records of severity >= ERROR (17): the services whose seed records carry
                       that severity (the whole dataset), and the incident services in their incident's interval
                       (error bursts and crash loops, whose bodies need not contain the word "error")
  error_span_services  services with spans of status Error: the seed's services with Error spans, and the incident
                       services that mark spans as errors (status_message), in their interval
  frontend_routes      http.route values of the frontend's request (server) spans, which have non-zero durations
                       (the root spans' routes are health checks of duration 0)

    python -m obgen.windowed --seed-dir seed/v3/u200 --tier M --seed 42 --out pools-windowed.json

The output is a separate document: a dataset's own pools.json stays unchanged, and the harness adds these keys to it
(env.json datasets.<tier>.pools_overlay). `obgen check` writes the same keys into pools.json of a new dataset.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter

import numpy as np

from .gen import SEV_ERROR, TIERS, Plan

TOP_SERVICES = 7          # services with >= 1% of records (pools.json services_top)
REPLICAS_PER_SERVICE = 3  # the busiest replicas (replica 0 takes 1/sqrt(R) of a service's records)
N_ROUTES = 8


def _ts(epoch_s: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(epoch_s)))


def pods_alive(plan: Plan, services: list, replicas: int = REPLICAS_PER_SERVICE) -> list:
    """[{value, from, to, service, replica}] for every generation of the busiest replicas of `services` (version index
    0, the release every pod runs outside the bad-release incident). The crash-loop slot is left out: its pod names
    change every restart."""
    S, R = plan.seed_obj, plan.tier.replicas
    start_s, end_s = plan.start_ns // 10**9, plan.end_ns // 10**9
    out = []
    for svc in services:
        if svc not in S.svc_index:
            continue
        for r in range(min(replicas, R)):
            slot = S.svc_index[svc] * R + r
            if slot == plan.crash_slot:
                continue
            first = plan.slot_first[slot]
            nxt = plan.slot_first[slot + 1] if slot + 1 < len(plan.slot_first) else len(plan.bnd_keys)
            keys = plan.bnd_keys[first:nxt]
            bounds = [None] + [int(k - slot * plan.BIG - plan.OFF_S) for k in keys[1:]]
            for g in range(len(keys)):
                a = start_s - 2 * 86400 if bounds[g] is None else start_s + bounds[g]
                b = start_s + bounds[g + 1] if g + 1 < len(keys) else end_s + 2 * 86400
                if b <= start_s or a >= end_s:
                    continue
                var = (plan.gen_base[slot] + g) * plan.nv + 0
                out.append({"value": plan.var_pod[int(var)].as_py(), "from": _ts(max(a, start_s)),
                            "to": _ts(min(b, end_s)), "service": svc, "replica": r})
    out.sort(key=lambda e: (e["from"], e["value"]))
    return out


def _incident_interval(plan: Plan, inc: dict) -> tuple:
    end_s = plan.end_ns // 10**9
    return end_s + int(inc["from_s"]), end_s + int(inc["to_s"])


def error_services(plan: Plan) -> list:
    S = plan.seed_obj
    start_s, end_s = plan.start_ns // 10**9, plan.end_ns // 10**9
    seed = Counter()
    for t in (S.logs_linked, S.logs_sa):
        sev = t["severity_number"].to_numpy(zero_copy_only=False)
        for s, v in zip(t["service_name"].to_pylist(), sev):
            if v is not None and int(v) >= SEV_ERROR:
                seed[s] += 1
    out = [{"value": s, "from": _ts(start_s), "to": _ts(end_s), "why": "seed records with severity >= ERROR"}
           for s in sorted(seed)]
    for inc in plan.incidents:
        if "error_pct" in inc or "restart_every_s" in inc:
            a, b = _incident_interval(plan, inc)
            out.append({"value": inc["service"], "from": _ts(a), "to": _ts(b), "why": inc["id"]})
    return out


def error_span_services(plan: Plan) -> list:
    S = plan.seed_obj
    start_s, end_s = plan.start_ns // 10**9, plan.end_ns // 10**9
    st = S.spans["status_code"].to_pylist()
    seed = sorted({s for s, x in zip(S.spans["service_name"].to_pylist(), st) if x == "Error"})
    out = [{"value": s, "from": _ts(start_s), "to": _ts(end_s), "why": "seed spans with status Error"} for s in seed]
    for inc in plan.incidents:
        if "error_pct" in inc and inc.get("status_message"):
            a, b = _incident_interval(plan, inc)
            out.append({"value": inc["service"], "from": _ts(a), "to": _ts(b), "why": inc["id"]})
    return out


def frontend_routes(plan: Plan, n: int = N_ROUTES) -> list:
    """The frontend's request routes with the most server spans in the seed, static assets left out."""
    S = plan.seed_obj
    svc = np.array(S.spans["service_name"].to_pylist(), dtype=object)
    kind = np.array(S.spans["span_kind"].to_pylist(), dtype=object)
    route = S.span_http_route.to_pylist()
    c, nz = Counter(), Counter()
    for i in np.nonzero((svc == "frontend") & (kind == "Server"))[0]:
        r = route[i]
        if r is None or r.startswith(("/_next/", "/icons/", "/images/")) or "." in r.rsplit("/", 1)[-1]:
            continue
        c[r] += 1
        nz[r] += int(S.span_dur[i] > 0)
    top = sorted((r for r in c if nz[r] == c[r]), key=lambda r: (-c[r], r))[:n]
    return [{"value": r, "seed_spans": c[r]} for r in top]


def build(plan: Plan, services_top: list | None = None) -> dict:
    if services_top is None:
        svc_rows = Counter(plan.seed_obj.logs_linked["service_name"].to_pylist())
        services_top = [s for s, _ in svc_rows.most_common(TOP_SERVICES)]
    return {"pods_alive": pods_alive(plan, services_top), "error_services": error_services(plan),
            "error_span_services": error_span_services(plan), "frontend_routes": frontend_routes(plan)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m obgen.windowed")
    ap.add_argument("--seed-dir", required=True)
    ap.add_argument("--tier", default="M")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--services-from", help="pools.json whose services_top lists the services (default: the seed's)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    plan = Plan(a.seed_dir, TIERS[a.tier], a.seed)
    svcs = None
    if a.services_from:
        with open(a.services_from) as f:
            svcs = [x["value"] if isinstance(x, dict) else x for x in json.load(f)["services_top"]]
    doc = build(plan, svcs)
    doc["_meta"] = {"generator": "obgen.windowed", "tier": a.tier, "seed": a.seed,
                    "derived_from": "generator model (pod lifetimes, incidents, seed severities and span status); "
                                    "not a scan of the data"}
    with open(a.out, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    print(json.dumps({k: len(v) for k, v in doc.items() if k != "_meta"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

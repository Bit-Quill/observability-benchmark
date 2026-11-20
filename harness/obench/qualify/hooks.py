# SPDX-License-Identifier: Apache-2.0
"""Per-unit hook gates on real engines (called by the conductor before and after every unit).

  G-04 cluster health   OS: green, every primary started, the expected data node count, nothing relocating or
                        unassigned; CH: every node answers, and at phase start `system.merges` and unfinished
                        mutations are empty. Before a unit the check waits up to `settle_s` for a running merge or a
                        yellow cluster to settle. After a phase (`after`, `probe-after`) CH merges and mutations are
                        recorded as `background` but are not problems (a finished insert or a system log table
                        merges in the background); a node that does not answer still fails (D-68).
  G-05 host parity (CH) the audit of every CH host equals the first audit of this run on the parity fields
  G-08 no restart       process start times (OS JVM start per node name, CH server start per host), in seconds
                        rounded down to 10 s so the reading is stable between two calls
  G-14 OS-OPT settings  the effective values of the recorded settings; pass when recorded, fail when a value changed
                        since the first unit of the same round (the service defaults cannot be changed by customers),
                        and fail when a setting the benchmark pins (schemas/opensearch/cluster-settings.json, applied
                        at prepare time: search.concurrent.max_slice_count) does not have its pinned value
"""
from __future__ import annotations

import json
import time
from pathlib import Path

G14_SETTINGS = ("analytics.shard_bucket_oversampling_factor", "plugins.ppl.join.subsearch_maxout",
                "plugins.query.size_limit", "search.concurrent.max_slice_count")


def pinned_os_settings() -> dict:
    """The persistent cluster settings the benchmark sets (schemas/opensearch/cluster-settings.json)."""
    from ..env import REPO
    return dict(json.loads((REPO / "schemas" / "opensearch" / "cluster-settings.json").read_text())["persistent"])


def _run_dir(out_dir: str) -> Path:
    # out_dir is <runs>/<run>/<unit>/a<k>
    return Path(out_dir).resolve().parent.parent


def os_health(env: dict) -> dict:
    from ..backends.ppl import os_http
    code, h = os_http(env).json("GET", "/_cluster/health?timeout=5s")
    want = int(env["os"].get("count", 3))
    problems = []
    if code != 200:
        problems.append(f"health http {code}")
    else:
        if h.get("status") != "green":
            problems.append(f"status {h.get('status')}")
        if int(h.get("number_of_data_nodes", 0)) != want:
            problems.append(f"data nodes {h.get('number_of_data_nodes')} != {want}")
        for k in ("relocating_shards", "initializing_shards", "unassigned_shards"):
            if int(h.get(k, 0)):
                problems.append(f"{k} {h.get(k)}")
    if isinstance(h, dict) and isinstance(h.get("cluster_name"), str):
        h["cluster_name"] = h["cluster_name"].split(":", 1)[-1]   # "<account>:<domain>" -> the domain name only
    return {"problems": problems, "health": h}


def is_after(phase: str) -> bool:
    return phase == "after" or phase.endswith("-after")


def ch_health(env: dict, after: bool = False) -> dict:
    from ..backends.chhttp import ChHttp
    c = ChHttp(env)
    problems, nodes, background = [], {}, []
    for host in c.hosts:
        try:
            r = c.query("SELECT (SELECT count() FROM system.merges), (SELECT count() FROM system.mutations "
                        "WHERE NOT is_done), uptime()", host=host)
            m, mu, up = r["rows"][0]
            nodes[host] = {"merges": int(m), "mutations": int(mu), "uptime_s": int(up)}
            if int(m) or int(mu):
                (background if after else problems).append(f"{host}: {m} merges, {mu} mutations running")
        except Exception as e:  # noqa: BLE001
            nodes[host] = {"error": str(e)[:300]}
            problems.append(f"{host}: no answer")
    return {"problems": problems, "nodes": nodes, "background": background}


def g04(env: dict, system: str, phase: str, settle_s: float = 600.0) -> dict:
    after = is_after(phase)
    fn = os_health if system == "os" else (lambda e: ch_health(e, after=after))
    t0 = time.time()
    r = fn(env)
    # before a unit, wait for background work (merges, shard recovery) to finish; never mask an unreachable node
    while phase == "before" and r["problems"] and time.time() - t0 < settle_s and \
            not any("no answer" in p or "http" in p for p in r["problems"]):
        time.sleep(5)
        r = fn(env)
    r.update(gate="G-04", system=system, phase=phase, waited_s=round(time.time() - t0, 1),
             status="pass" if not r["problems"] else "fail", detail="; ".join(r["problems"]))
    return r


def start_times(env: dict, system: str) -> dict:
    out = {}
    if system == "os":
        from ..backends.ppl import os_http
        code, j = os_http(env).json("GET", "/_nodes/stats/jvm")
        for nid, n in (j.get("nodes") or {}).items():
            jv = n.get("jvm") or {}
            if "data" not in (n.get("roles") or ["data"]):
                continue
            start = (int(jv.get("timestamp", 0)) - int(jv.get("uptime_in_millis", 0))) // 1000
            out[n.get("name", nid)] = start
    else:
        from ..backends.chhttp import ChHttp
        c = ChHttp(env)
        for host in c.hosts:
            r = c.query("SELECT toUnixTimestamp(now()) - uptime()", host=host)
            out[host] = int(r["rows"][0][0])
    return out


def g08(env: dict, system: str, phase: str) -> dict:
    st = start_times(env, system)
    return {"gate": "G-08", "system": system, "phase": phase, "status": "pass" if st else "fail",
            "start_times": st, "detail": "" if st else "no start times read"}


def g05(env: dict, out_dir: str) -> dict:
    from . import hosts
    with_audits = {}
    for h in env["ch"]["hosts"]:
        with_audits[h["name"]] = hosts.probe(env, h["private_dns"], "audit")
    base_p = _run_dir(out_dir) / "env" / "qualified-audit.json"
    cur = {n: {f: a.get(f) for f in hosts.PARITY_FIELDS} for n, a in with_audits.items()}
    if not base_p.exists():
        base_p.parent.mkdir(parents=True, exist_ok=True)
        base_p.write_text(json.dumps(cur, indent=1, sort_keys=True))
        return {"gate": "G-05", "status": "pass", "detail": "first audit of the run stored as the qualified audit",
                "audit": cur}
    base = json.loads(base_p.read_text())
    diffs = [{"host": n, "field": f, "qualified": (base.get(n) or {}).get(f), "now": v}
             for n, a in cur.items() for f, v in a.items() if (base.get(n) or {}).get(f) != v]
    return {"gate": "G-05", "status": "fail" if diffs else "pass", "diffs": diffs, "audit": cur,
            "detail": "; ".join(f"{d['host']} {d['field']}" for d in diffs)}


def g14(env: dict, out_dir: str) -> dict:
    from ..backends.ppl import os_http
    code, j = os_http(env).json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")
    got = {}
    for k in G14_SETTINGS:
        for sec in ("transient", "persistent", "defaults"):
            if k in (j.get(sec) or {}):
                got[k] = {"value": j[sec][k], "from": sec}
                break
    base_p = _run_dir(out_dir) / "compat" / f"g14-baseline-r{env.get('round', 0)}.json"
    problems = []
    if G14_SETTINGS[0] not in got:
        problems.append(f"{G14_SETTINGS[0]} not readable (http {code})")
    pinned = pinned_os_settings()
    # D-171: on an external domain that refused the PUT at prepare time, the pinned setting's effective value is the
    # result: recorded, not a problem (a change during the round still is one, below)
    refused = bool(env["os"].get("external") and (env.get("os_cluster_settings") or {}).get("refused_on_external"))
    not_applied = []
    for k, v in pinned.items():
        if k not in got:
            problems.append(f"{k} not readable (pinned {v})")
        elif str(got[k]["value"]) != str(v) or got[k]["from"] != "persistent":
            (not_applied if refused else problems).append(
                f"{k} = {got[k]['value']} ({got[k]['from']}), pinned {v} (persistent)")
    if base_p.exists():
        base = json.loads(base_p.read_text())
        for k, v in got.items():
            if k in base and base[k]["value"] != v["value"]:
                problems.append(f"{k} changed {base[k]['value']} -> {v['value']} during round {env.get('round')}")
    elif got:
        base_p.parent.mkdir(parents=True, exist_ok=True)
        base_p.write_text(json.dumps(got, indent=1, sort_keys=True))
    return {"gate": "G-14", "pass": not problems, "status": "fail" if problems else "pass", "recorded": got,
            "detail": "; ".join(problems) or "recorded: " + ", ".join(f"{k}={v['value']}" for k, v in got.items()),
            "pinned": pinned, **({"not_applied_external": not_applied} if not_applied else {}),
            "note": "record gate: the service defaults are used and recorded (customers cannot change them); the "
                    "pinned settings must hold their pinned value"}


def run_hook(env: dict, gate: str, system: str, params: dict, out_dir: str) -> dict:
    phase = (params or {}).get("phase", "before")
    if gate == "G-04":
        return g04(env, system, phase, float((params or {}).get("settle_s", env.get("health_settle_s", 600))))
    if gate == "G-08":
        return g08(env, system, phase)
    if gate == "G-05":
        return g05(env, out_dir)
    if gate == "G-14":
        return g14(env, out_dir)
    raise KeyError(gate)


# SPDX-License-Identifier: Apache-2.0
"""Cold cycles (ColdCycler contract) and the G-16 evidence.

OS-OPT: `StartDomainMaintenance REBOOT_NODE` for every data node, one at a time; after each, wait until the
maintenance is COMPLETED and the cluster is green with every shard started and all data nodes present. JVM uptimes
from `_nodes/stats/jvm` before and after show whether each node process restarted. This needs index replicas >= 1
(with 0 replicas the service's pre-validation refuses the reboot because each node holds the only copy of its shards).

ClickHouse: EC2 reboot of every node at once; `clickhouse-server` comes back under systemd. `uptime()` and
`OSMemoryCached` before and after show the process restart and the emptied page cache.
"""
from __future__ import annotations

import json
import time
from pathlib import Path


def _os_uptimes(http) -> dict:
    code, j = http.json("GET", "/_nodes/stats/jvm", timeout_s=10)
    return {nid: {"name": n.get("name"), "uptime_ms": n.get("jvm", {}).get("uptime_in_millis")}
            for nid, n in ((j or {}).get("nodes") or {}).items()}


def _os_ready(http, n_data: int) -> tuple:
    code, h = http.json("GET", "/_cluster/health?timeout=10s", timeout_s=20)
    if code != 200:
        return False, {"status": code}
    ok = (h.get("status") == "green" and h.get("number_of_data_nodes") == n_data and
          not h.get("relocating_shards") and not h.get("initializing_shards") and not h.get("unassigned_shards"))
    return ok, {k: h.get(k) for k in ("status", "number_of_nodes", "number_of_data_nodes", "active_shards",
                                      "relocating_shards", "initializing_shards", "unassigned_shards")}


def os_cycle(env: dict, timeout_node_s: int = 3600) -> dict:
    if env["os"].get("external"):
        # D-171: a node restart needs the domain's maintenance API, which only its owner has
        return {"system": "os", "na": True, "data_nodes": int(env["os"].get("count") or 0), "restarted": {},
                "steps": [], "total_s": 0.0, "g16_pass": False,
                "reason": "n/a: external OpenSearch domain, not in this account (no REBOOT_NODE)"}
    import boto3

    from .backends.ppl import os_http
    es = boto3.client("opensearch", region_name=env["region"])
    dom = env["os"]["domain"]
    http = os_http(env)
    n_data = int(env["os"]["count"])
    nodes = [n for n in es.describe_domain_nodes(DomainName=dom)["DomainNodesStatusList"]
             if n.get("NodeType") == "Data"]
    t_start = time.time()
    before = _os_uptimes(http)
    steps = []
    for k, n in enumerate(nodes):
        nid = n["NodeId"]
        if steps and (steps[-1].get("error") or steps[-1].get("maint_status") != "COMPLETED"):
            # a failed maintenance blocks further node operations on the domain ("Another operation is in progress
            # or failed for this domain or node"), so the remaining nodes are recorded as not attempted
            steps += [{"node_id": x["NodeId"], "not_attempted": "previous node maintenance did not complete"}
                      for x in nodes[k:]]
            break
        s = {"node_id": nid, "t_request": time.time()}
        try:
            m = es.start_domain_maintenance(DomainName=dom, Action="REBOOT_NODE", NodeId=nid)
            s["maintenance_id"] = mid = m["MaintenanceId"]
        except Exception as e:  # validation errors are G-16 evidence, not crashes
            s["error"] = str(e)[:1000]
            steps.append(s)
            continue
        end = time.time() + timeout_node_s
        status = None
        while time.time() < end:
            st = es.get_domain_maintenance_status(DomainName=dom, MaintenanceId=mid)
            status = st.get("Status")
            s["maint_status_message"] = st.get("StatusMessage")
            if status in ("COMPLETED", "FAILED", "TIMED_OUT"):
                break
            time.sleep(10)
        s["maint_status"] = status
        s["t_maint_done"] = time.time()
        ready, health = False, {}
        while time.time() < end:
            try:
                ready, health = _os_ready(http, n_data)
            except Exception as e:   # endpoint can drop while a node restarts
                health = {"error": str(e)[:200]}
            if ready:
                break
            time.sleep(5)
        s.update({"ready": ready, "health": health, "t_ready": time.time(),
                  "cycle_s": round(time.time() - s["t_request"], 1)})
        s["uptimes_after"] = _os_uptimes(http)
        steps.append(s)
    after = _os_uptimes(http)
    total = time.time() - t_start
    restarted = {nid: (u["uptime_ms"] is not None and u["uptime_ms"] < total * 1000) for nid, u in after.items()}
    return {"system": "os", "domain": dom, "data_nodes": len(nodes), "steps": steps, "uptimes_before": before,
            "uptimes_after": after, "restarted": restarted, "total_s": round(total, 1),
            "g16_pass": bool(nodes) and all(s.get("maint_status") == "COMPLETED" and s.get("ready") for s in steps)
            and len(after) == n_data and all(restarted.values())}


def _ch_state(h, host):
    r = h.query("SELECT uptime(), (SELECT value FROM system.asynchronous_metrics WHERE metric = 'OSMemoryCached')",
                host=host, timeout_s=10)
    up, cached = r["rows"][0]
    return {"uptime_s": up, "os_memory_cached": cached}


def ch_cycle(env: dict, timeout_s: int = 1200) -> dict:
    import boto3

    from .backends.chhttp import ChHttp
    h = ChHttp(env)
    ec2 = boto3.client("ec2", region_name=env["region"])
    hosts = env["ch"]["hosts"]
    before = {x["name"]: _ch_state(h, x["private_dns"]) for x in hosts}
    t0 = time.time()
    ec2.reboot_instances(InstanceIds=[x["instance_id"] for x in hosts])
    time.sleep(20)
    after, ready_t = {}, {}
    end = time.time() + timeout_s
    while time.time() < end and len(after) < len(hosts):
        for x in hosts:
            if x["name"] in after:
                continue
            try:
                s = _ch_state(h, x["private_dns"])
            except Exception:
                continue
            if s["uptime_s"] < time.time() - t0:
                after[x["name"]] = s
                ready_t[x["name"]] = round(time.time() - t0, 1)
        time.sleep(3)
    ok = len(after) == len(hosts) and all(
        after[n]["uptime_s"] < before[n]["uptime_s"] and after[n]["os_memory_cached"] < before[n]["os_memory_cached"]
        for n in after)
    return {"system": "ch", "before": before, "after": after, "ready_after_s": ready_t,
            "total_s": round(time.time() - t0, 1), "g16_pass": ok}


def contract(r: dict) -> dict:
    """Add the ColdCycler contract fields that the cold driver (`drivers/serial.run_cold`) reads to a cycle record:
    `uptime_reset` (every node process restarted) and `cache_dropped` (the page cache emptied; None where it cannot
    be observed, as on OS-OPT)."""
    if r.get("system") == "os":
        restarted = r.get("restarted") or {}
        up = bool(restarted) and len(restarted) == int(r.get("data_nodes") or 0) and all(restarted.values())
        cache = None
    else:
        before, after = r.get("before") or {}, r.get("after") or {}
        up = bool(before) and set(after) == set(before) and all(
            after[n]["uptime_s"] < before[n]["uptime_s"] for n in after)
        cache = up and all(after[n]["os_memory_cached"] < before[n]["os_memory_cached"] for n in after)
    return dict(r, uptime_reset=up, cache_dropped=cache)


class EngColdCycler:
    def cycle(self, env: dict, system: str, out_dir: str) -> dict:
        r = contract(os_cycle(env) if system == "os" else ch_cycle(env))
        d = Path(out_dir) / "cold"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"cycle-{system}-{int(time.time())}.json").write_text(json.dumps(r, indent=1, default=str))
        return r


def make_cycler(env: dict) -> EngColdCycler:
    return EngColdCycler()

# SPDX-License-Identifier: Apache-2.0
"""Compatibility gates and the T0 OS-OPT settings.

  configure_os_t0  persistent cluster settings of the T0 baseline (exact distributed top-N)
  g01              versions as pinned; no OS-OPT service update pending or in progress
  g11              every non-default ClickHouse setting in use, and every setting the harness sends, is Production tier
  g14              T0 OS-OPT settings read back
  os_facts         `GET /`, `_nodes/os,jvm,process`, `_cluster/settings?include_defaults` (recorded per run)
"""
from __future__ import annotations

import json
import time
from pathlib import Path

# T0 uses the service defaults on OS-OPT: the service refuses `analytics.shard_bucket_oversampling_factor` and
# `plugins.ppl.join.subsearch_maxout` in `PUT _cluster/settings` (HTTP 401), so G-14 records the effective values
# instead (qualify/hooks.py). Extra settings can still be passed explicitly.
T0_OS_SETTINGS: dict = {}
HARNESS_CH_SETTINGS = ("async_insert", "distributed_foreground_insert", "max_execution_time",
                       "output_format_json_quote_64bit_integers", "default_format",
                       "use_query_condition_cache")     # TC-SER-04 turns it off for its unit (D-94)


def _w(out_dir, name, obj):
    d = Path(out_dir) / "compat"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(obj, indent=1, default=str))
    return obj


def configure_os_t0(env: dict, out_dir: str, extra: dict | None = None) -> dict:
    from ..backends.ppl import os_http
    s = {**T0_OS_SETTINGS, **(extra or {})}
    if not s:
        return _w(out_dir, "os-t0-settings", {"status": None, "settings": {}, "ok": True, "note": "service defaults"})
    code, j = os_http(env).json("PUT", "/_cluster/settings", {"persistent": s})
    return _w(out_dir, "os-t0-settings", {"status": code, "settings": s, "response": j, "ok": code == 200})


def g14(env: dict, out_dir: str, expected: dict | None = None) -> dict:
    from ..backends.ppl import os_http
    exp = expected or T0_OS_SETTINGS or {"analytics.shard_bucket_oversampling_factor": None}
    code, j = os_http(env).json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")
    got = {}
    for k in exp:
        for sec in ("transient", "persistent", "defaults"):
            if k in (j.get(sec) or {}):
                got[k] = {"value": j[sec][k], "from": sec}
                break
    ok = all(k in got and (v is None or float(got[k]["value"]) == float(v)) for k, v in exp.items())
    return _w(out_dir, "g14", {"gate": "G-14", "pass": ok, "expected": exp, "got": got})


# D-271: the build identity GET / answers, recorded by G-01 for every OS-OPT system
OS_BUILD_FIELDS = (("os_build_hash", "build_hash"), ("os_build_date", "build_date"), ("os_lucene_version", "lucene_version"))


def external_version(env: dict, root: dict, code: int) -> tuple:
    """D-171, G-01 of an external domain (not in this account, so no describe-domain): `GET /` gives version.number
    and the build hash, compared with the pin `os.version_pin` (the spec's pins.os_version, e.g. 3.9 or 3.9.0: the
    reported number must equal it or start with it followed by a dot). Only the number is checked: the build hash is
    recorded as the domain reports it (an external domain may report "unknown"). -> (current, problems)."""
    v = (root.get("version") or {}) if isinstance(root, dict) else {}
    cur = {"os_engine_version": "OpenSearch_%s" % v.get("number") if v.get("number") else None,
           "os_service_software": None, "os_version_number": v.get("number"),
           "os_build_hash": v.get("build_hash"), "os_distribution": v.get("distribution"),
           # D-271: the build's date and Lucene version, as GET / answers them, for the reports' identity rows
           "os_build_date": v.get("build_date"), "os_lucene_version": v.get("lucene_version")}
    pin = str(env["os"].get("version_pin") or "")
    problems = []
    if code != 200 or not v.get("number"):
        problems.append("GET / http %s: no version.number" % code)
    elif not pin:
        problems.append("no os version pin (pins.os_version) for the external domain")
    elif not (v["number"] == pin or v["number"].startswith(pin + ".")):
        problems.append("OpenSearch version %s, not the pinned %s" % (v["number"], pin))
    return cur, problems


ROLE_LETTERS = {"c": "cold", "d": "data", "f": "frozen", "h": "hot", "i": "ingest", "l": "ml", "m": "cluster_manager",
                "r": "remote_cluster_client", "s": "search", "t": "transform", "v": "voting_only", "w": "warm"}
NODES_PATH = "/_cat/nodes?format=json&h=name,node.role,heap.max,version"


def domain_nodes(http, now=None) -> dict:
    """D-205: an external domain's nodes as it answers `GET _cat/nodes` with the run's own login: per node its
    name, roles (the letters spelled out), maximum heap and version, with the UTC time read. No address is
    requested. The owner's declared instance type is kept apart; this is what the domain reports of itself."""
    import datetime as _dt
    t = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        code, j = http.json("GET", NODES_PATH)
    except Exception as e:            # the identity block says why instead of failing the gate
        return {"read_at": t, "status": None, "error": type(e).__name__, "count": None, "nodes": None}
    if code != 200 or not isinstance(j, list):
        return {"read_at": t, "status": code, "count": None, "nodes": None}
    nodes = []
    for n in j:
        if not isinstance(n, dict):
            continue
        letters = str(n.get("node.role") or "")
        nodes.append({"name": n.get("name"), "roles": [ROLE_LETTERS.get(c, c) for c in letters if c != "-"],
                      "heap_max": n.get("heap.max"), "version": n.get("version")})
    nodes.sort(key=lambda x: str(x.get("name")))
    return {"read_at": t, "status": code, "count": len(nodes), "nodes": nodes}


def g01(env: dict, out_dir: str, lock: dict | None = None, system: str | None = None) -> dict:
    import boto3

    from ..backends.chhttp import ChHttp
    from ..backends.ppl import os_http
    if env["os"].get("external"):
        ds = {}
    else:
        ds = boto3.client("opensearch", region_name=env["region"]).describe_domain(
            DomainName=env["os"]["domain"])["DomainStatus"]
    sso = ds.get("ServiceSoftwareOptions", {})
    code, root = os_http(env).json("GET", "/")
    h = ChHttp(env)
    ch = {}
    for host in h.hosts:
        r = h.query("SELECT version(), (SELECT value FROM system.build_options WHERE name = 'GIT_HASH')", host=host)
        ch[host] = {"version": r["rows"][0][0], "git_hash": r["rows"][0][1]}
    cur = {"os_engine_version": ds.get("EngineVersion"), "os_service_software": sso.get("CurrentVersion"),
           "os_version_number": (root.get("version") or {}).get("number"),
           **({k: (root.get("version") or {}).get(f) for k, f in OS_BUILD_FIELDS} if isinstance(root, dict) else {}),
           "ch_versions": sorted({v["version"] for v in ch.values()}),
           "ch_git_hashes": sorted({v["git_hash"] for v in ch.values()})}
    problems = []
    os_side = system in (None, "os", "both")    # a CH unit is not affected by OS-OPT domain processing
    if env["os"].get("external"):
        ext, p = external_version(env, root, code)
        cur.update(ext)
        if os_side:
            problems += p
    if os_side and ds.get("Processing"):
        problems.append("domain processing")
    if os_side and sso.get("UpdateStatus") in ("PENDING_UPDATE", "IN_PROGRESS"):
        problems.append(f"service update {sso.get('UpdateStatus')}")
    if len(cur["ch_versions"]) != 1 or cur["ch_versions"][0] != env["ch"]["version"]:
        problems.append(f"ClickHouse versions {cur['ch_versions']} != {env['ch']['version']}")
    if lock:
        for k, v in lock.items():
            if k in cur and cur[k] != v:
                problems.append(f"{k}: {cur[k]} != lock {v}")
    rec = {"gate": "G-01", "pass": not problems, "problems": problems, "current": cur, "service_software": sso,
           "ch_nodes": ch,
           # D-188: what identifies the domain, for the reports' identity block (an external domain's ARN is
           # derived from its cluster name `<account>:<domain name>`)
           "os_identity": {"cluster_name": (root or {}).get("cluster_name") if isinstance(root, dict) else None,
                           "arn": ds.get("ARN")}}
    if not env["os"].get("external"):
        from .osinfo import domain_config
        # D-275: the configuration describe-domain gives, read at every G-01 of our own domain
        rec["os_identity"]["config"] = dict(domain_config(ds), read_at=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                                      time.gmtime()))
    if env["os"].get("external"):
        rec["os_identity"]["nodes"] = domain_nodes(os_http(env))      # D-205: the topology the domain reports
        rec["note"] = ("external OpenSearch domain (D-171): versions from GET / against pins.os_version; no "
                       "describe-domain (the domain is not in this account), so no service software or update state")
    return _w(out_dir, "g01", rec)


def g11(env: dict, out_dir: str) -> dict:
    from ..backends.chhttp import ChHttp
    h = ChHttp(env)
    nodes = {}
    bad = []
    names_sql = ", ".join(f"'{n}'" for n in HARNESS_CH_SETTINGS)
    for host in h.hosts:
        changed = h.query("SELECT name, value, toString(tier) FROM system.settings WHERE changed",
                          host=host)["rows"]
        mt = h.query("SELECT name, value, toString(tier) FROM system.merge_tree_settings WHERE changed",
                     host=host)["rows"]
        used = h.query(f"SELECT name, value, toString(tier) FROM system.settings WHERE name IN ({names_sql})",
                       host=host)["rows"]
        nodes[host] = {"settings_changed": changed, "merge_tree_changed": mt, "harness_settings": used}
        for name, value, tier in changed + mt + used:
            if tier != "Production" or name.startswith(("allow_experimental_", "allow_beta_")):
                bad.append({"host": host, "name": name, "value": value, "tier": tier})
        found = {r[0] for r in used}
        nodes[host]["not_settings"] = [n for n in HARNESS_CH_SETTINGS if n not in found]
    return _w(out_dir, "g11", {"gate": "G-11", "pass": not bad, "violations": bad, "nodes": nodes,
                               "note": "names in not_settings are HTTP interface parameters, not server settings"})


def os_facts(env: dict, out_dir: str) -> dict:
    from ..backends.ppl import os_http
    http = os_http(env)
    out = {}
    for name, path in (("root", "/"), ("nodes", "/_nodes/os,jvm,process"),
                       ("settings", "/_cluster/settings?include_defaults=true&flat_settings=true"),
                       ("cat_nodes", "/_cat/nodes?format=json&h=id,name,node.role,heap.max,ram.max,cpu,uptime")):
        code, j = http.json("GET", path)
        out[name] = {"status": code, "body": j}
    return _w(out_dir, "os-facts", out)

# SPDX-License-Identifier: Apache-2.0
"""D-120: the OS-OPT domain and its indices as they actually are once loaded, for the report.

`capture` reads, read-only, after the OS-OPT load of a round:
- the domain record (`describe-domain`): ARN, engine and service software, data and master nodes, storage,
  encryption, TLS policy, advanced options and software-update options;
- per loaded index: the `_cat/indices` row (docs, primaries, replicas, store bytes), the explicit index settings
  (`_settings`, no defaults) and the mapping (`_mapping`), exactly as the domain returns them.

The record is written as `os-indices.json` in the load unit's attempt folder. Account ids are replaced by
`<account>` (obench.redact) before it is written, so the ARN keeps the region and domain name only.
`python -m obench.qualify.osinfo --env env.json --out os-indices.json` takes the same capture on a kept stack."""
from __future__ import annotations

import argparse
import json
import os
import time

# per-index setting keys that differ on every index and say nothing about its configuration
VOLATILE = ("uuid", "creation_date", "provided_name", "version")


def _domain(ds: dict) -> dict:
    cc, ebs = ds.get("ClusterConfig") or {}, ds.get("EBSOptions") or {}
    dep, su = ds.get("DomainEndpointOptions") or {}, ds.get("SoftwareUpdateOptions") or {}
    return {"arn": ds.get("ARN"), "domain_name": ds.get("DomainName"), "engine_version": ds.get("EngineVersion"),
            "service_software": (ds.get("ServiceSoftwareOptions") or {}).get("CurrentVersion"),
            "data_nodes": {"instance_type": cc.get("InstanceType"), "count": cc.get("InstanceCount")},
            "masters": ({"instance_type": cc.get("DedicatedMasterType"), "count": cc.get("DedicatedMasterCount")}
                        if cc.get("DedicatedMasterEnabled") else None),
            "zone_awareness": cc.get("ZoneAwarenessEnabled"), "multi_az_standby": cc.get("MultiAZWithStandbyEnabled"),
            "warm": cc.get("WarmEnabled"),
            "ebs": {"type": ebs.get("VolumeType"), "gb": ebs.get("VolumeSize"), "iops": ebs.get("Iops"),
                    "throughput": ebs.get("Throughput")},
            "encryption_at_rest": (ds.get("EncryptionAtRestOptions") or {}).get("Enabled"),
            "node_to_node_encryption": (ds.get("NodeToNodeEncryptionOptions") or {}).get("Enabled"),
            "enforce_https": dep.get("EnforceHTTPS"), "tls_policy": dep.get("TLSSecurityPolicy"),
            "fine_grained_access": (ds.get("AdvancedSecurityOptions") or {}).get("Enabled"),
            "advanced_options": ds.get("AdvancedOptions") or {},
            "auto_software_update": su.get("AutoSoftwareUpdateEnabled"),
            "blue_green_latest_software": su.get("UseLatestServiceSoftwareForBlueGreen"),
            "vpc_availability_zones": (ds.get("VPCOptions") or {}).get("AvailabilityZones")}


def build(ds: dict, cat: list, settings: dict, mappings: dict, indices: list) -> dict:
    """The record from the raw responses (pure: the tests call it with fixtures)."""
    rows = {r.get("index"): r for r in cat or []}
    out = {}
    for ix in indices:
        st = ((settings.get(ix) or {}).get("settings") or {}).get("index") or {}
        r = rows.get(ix) or {}
        out[ix] = {"docs": _int(r.get("docs.count")), "primaries": _int(r.get("pri")),
                   "replicas": _int(r.get("rep")), "store_bytes": _int(r.get("store.size")),
                   "health": r.get("health"),
                   "settings": {k: v for k, v in st.items() if k not in VOLATILE},
                   "mapping": (mappings.get(ix) or {}).get("mappings") or {},
                   "missing": ix not in rows}
    return {"captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "domain": _domain(ds),
            "indices": out}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def capture(env: dict, indices: list, out_path: str | None = None, note: str | None = None) -> dict:
    import boto3

    from ..backends.ppl import os_http
    from ..env import env_accounts
    from ..redact import scrub
    if env["os"].get("external"):
        ds = {}                          # D-171: not in this account; the record says what was declared instead
    else:
        ds = boto3.client("opensearch", region_name=env["region"]).describe_domain(
            DomainName=env["os"]["domain"])["DomainStatus"]
    h = os_http(env)
    names = ",".join(indices)
    _, cat = h.json("GET", "/_cat/indices/%s?format=json&bytes=b" % names)
    _, st = h.json("GET", "/%s/_settings" % names)
    _, mp = h.json("GET", "/%s/_mapping" % names)
    rec = scrub(build(ds, cat if isinstance(cat, list) else [], st if isinstance(st, dict) else {},
                      mp if isinstance(mp, dict) else {}, indices), env_accounts(env))
    if env["os"].get("external"):
        rec["domain"] = {"external": True, "declared": dict(env["os"].get("declared") or {}),
                         "data_nodes": {"instance_type": env["os"].get("instance_type"),
                                        "count": env["os"].get("count")},
                         "note": "declared by the domain owner, not verified (external domain, D-171)"}
    if note:
        rec["note"] = note
    if out_path:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=1, sort_keys=True)
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--indices", help="comma-separated; default: every obench index of this round")
    ap.add_argument("--note", help="when or why the capture was taken, shown in the report (e.g. after the round)")
    a = ap.parse_args(argv)
    with open(a.env, encoding="utf-8") as f:
        env = json.load(f)
    if a.indices:
        ix = a.indices.split(",")
    else:
        from ..env import names
        n = names(env)
        ix = [n[k] for k in ("os_logs", "os_spans") if n.get(k)]
    capture(env, ix, a.out, a.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

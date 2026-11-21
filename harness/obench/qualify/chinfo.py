# SPDX-License-Identifier: Apache-2.0
"""D-125: the ClickHouse servers and their tables as they actually are once loaded, for the report.

`capture` reads, read-only, after the ClickHouse load and G-03 of a round, on every node:
- `version()` and `serverTimezone()`;
- for every table of every non-system database: `SHOW CREATE TABLE`, its `system.tables` row (engine, partition,
  sorting and primary key, rows, bytes), its `system.columns` rows (name, type, default kind and expression, codec)
  and its `system.data_skipping_indices` rows (name, type, expression, granularity);
- the cluster definitions of `system.clusters` as shard and replica counts only (no host names or addresses);
- the `changed` rows of `system.settings`, `system.merge_tree_settings` and `system.server_settings`, with their
  tier where the table has one.
It then checks that every node has the same DDL, columns and indexes for each table, counts the distinct pod names
of every Distributed table that has a materialized pod column (D-125 (3), the loaded data rather than the generator's
pool), and reads the Arrow schema of every canonical Parquet file of the dataset (column, type, nullable; footers
only).

The record is written as `ch-tables.json` in the CH load unit's attempt folder. Nodes are numbered (node 1, 2, 3 in
the env's host order); host names and addresses are replaced (obench.redact) before it is written; account ids are kept (D-191).
`python -m obench.qualify.chinfo --env env.json --out ch-tables.json` takes the same capture on a kept stack.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time

SYSTEM_DBS = ("system", "INFORMATION_SCHEMA", "information_schema")
# session settings the capture's own HTTP request sets (obench.backends.chhttp.ChHttp.query): not server
# configuration; listed, and marked as such
REQUEST_SETTINGS = ("default_format", "output_format_json_quote_64bit_integers", "database")
# server settings ClickHouse computes at start-up from the host (max_server_memory_usage = RAM x
# max_server_memory_usage_to_ram_ratio): they differ by a fraction of a percent between nodes of one instance type
# and are not configuration; shown per node, left out of the identity check
HOST_DERIVED = ("max_server_memory_usage",)
SETTING_KEYS = ("settings_changed", "merge_tree_settings_changed", "server_settings_changed")
_NOT_SYS = "database NOT IN (%s)" % ", ".join("'%s'" % d for d in SYSTEM_DBS)
# optional columns, read only where the server has them
OPTIONAL = {"settings": ("tier",), "merge_tree_settings": ("tier",), "server_settings": ("tier",),
            "data_skipping_indices": ("type_full",)}


POD_COLUMNS = ("__otel_materialized_k8s.pod.name", "__hdx_materialized_k8s.pod.name")

def _q(table, cols, where="", order=""):
    return "SELECT %s FROM system.%s%s%s" % (", ".join(cols), table, " WHERE " + where if where else "",
                                             " ORDER BY " + order if order else "")


def node_queries(have: dict) -> dict:
    """The per-node queries; `have` = {system table: set of its optional columns present on this server}."""
    def opt(t):
        return [c for c in OPTIONAL.get(t, ()) if c in (have.get(t) or ())]
    return {
        "ident": "SELECT version(), serverTimezone()",
        "tables": _q("tables", ["database", "name", "engine", "partition_key", "sorting_key", "primary_key",
                                "total_rows", "total_bytes"], _NOT_SYS + " AND NOT is_temporary", "database, name"),
        "columns": _q("columns", ["database", "table", "name", "type", "default_kind", "default_expression",
                                  "compression_codec"], _NOT_SYS, "database, table, position"),
        "indices": _q("data_skipping_indices", ["database", "table", "name", "type", "expr", "granularity"]
                      + opt("data_skipping_indices"), _NOT_SYS, "database, table, name"),
        "clusters": _q("clusters", ["cluster", "shard_num", "replica_num"], "", "cluster, shard_num, replica_num"),
        "settings": _q("settings", ["name", "value"] + opt("settings"), "changed", "name"),
        "merge_tree_settings": _q("merge_tree_settings", ["name", "value"] + opt("merge_tree_settings"),
                                  "changed", "name"),
        "server_settings": _q("server_settings", ["name", "value"] + opt("server_settings"), "changed", "name"),
    }


HAVE_SQL = ("SELECT table, name FROM system.columns WHERE database = 'system' AND table IN (%s) AND name IN (%s)" % (
    ", ".join("'%s'" % t for t in OPTIONAL), ", ".join("'%s'" % c for c in {c for v in OPTIONAL.values() for c in v})))


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _settings(cols_rows):
    cols, rows = cols_rows or ([], [])
    out = []
    for r in rows or []:
        d = dict(zip(cols, r))
        e = {"name": d.get("name"), "value": d.get("value")}
        if "tier" in d:
            e["tier"] = d["tier"]
        if d.get("name") in REQUEST_SETTINGS:
            e["set_by"] = "capture request"
        out.append(e)
    return out


def _sig(t: dict) -> str:
    return json.dumps({k: t.get(k) for k in ("create", "engine", "partition_key", "sorting_key", "primary_key",
                                             "columns", "indices")}, sort_keys=True)


def configured(rows) -> list:
    """Changed-setting rows without the host-derived ones."""
    return [r for r in rows or [] if r.get("name") not in HOST_DERIVED]


def settings_same(nodes) -> bool:
    return len({json.dumps([configured(n.get(k)) for k in SETTING_KEYS], sort_keys=True) for n in nodes}) <= 1


def host_derived(nodes) -> dict:
    """{setting: [value per node]} of the host-derived settings."""
    out = {}
    for n in nodes:
        for k in SETTING_KEYS:
            for r in n.get(k) or []:
                if r.get("name") in HOST_DERIVED:
                    out.setdefault(r["name"], []).append(r.get("value"))
    return out


def build(raw_nodes: list, pods: dict | None = None, parquet: dict | None = None) -> dict:
    """The record from the raw per-node responses (pure: the tests call it with fixtures).

    raw_nodes[i] = {"ident": [[version, tz]], "tables": rows, "columns": rows, "indices": (cols, rows),
                    "clusters": rows, "settings": (cols, rows), "merge_tree_settings": (cols, rows),
                    "server_settings": (cols, rows), "create": {"db.table": text}}"""
    nodes, per_node_tables = [], []
    for i, rn in enumerate(raw_nodes, 1):
        ident = (rn.get("ident") or [[None, None]])[0]
        tables = {}
        for r in rn.get("tables") or []:
            db, name, eng, pk, sk, prk, rows, byts = (list(r) + [None] * 8)[:8]
            tables["%s.%s" % (db, name)] = {"database": db, "table": name, "engine": eng, "partition_key": pk,
                                            "sorting_key": sk, "primary_key": prk, "total_rows": _int(rows),
                                            "total_bytes": _int(byts), "columns": [], "indices": []}
        for r in rn.get("columns") or []:
            db, t, name, typ, dk, de, codec = (list(r) + [None] * 7)[:7]
            tt = tables.get("%s.%s" % (db, t))
            if tt is not None:
                tt["columns"].append({"name": name, "type": typ, "default_kind": dk or "",
                                      "default_expression": de or "", "codec": codec or ""})
        icols, irows = rn.get("indices") or ([], [])
        for r in irows or []:
            d = dict(zip(icols, r))
            tt = tables.get("%s.%s" % (d.get("database"), d.get("table")))
            if tt is not None:
                tt["indices"].append({"name": d.get("name"), "type": d.get("type_full") or d.get("type"),
                                      "expr": d.get("expr"), "granularity": _int(d.get("granularity"))})
        for k, txt in (rn.get("create") or {}).items():
            if k in tables:
                tables[k]["create"] = txt
        cl = {}
        for c, s, r in [(list(x) + [None] * 3)[:3] for x in rn.get("clusters") or []]:
            e = cl.setdefault(c, {"shards": set(), "replicas": {}})
            e["shards"].add(_int(s))
            e["replicas"][_int(s)] = max(e["replicas"].get(_int(s), 0), _int(r) or 0)
        clusters = {c: {"shards": len(v["shards"]), "replicas_per_shard": sorted(set(v["replicas"].values()))}
                    for c, v in cl.items()}
        node = {"node": i, "version": ident[0], "timezone": ident[1], "clusters": clusters,
                "settings_changed": _settings(rn.get("settings")),
                "merge_tree_settings_changed": _settings(rn.get("merge_tree_settings")),
                "server_settings_changed": _settings(rn.get("server_settings")),
                "ddl_sha256": {k: hashlib.sha256(_sig(v).encode()).hexdigest() for k, v in sorted(tables.items())}}
        nodes.append(node)
        per_node_tables.append(tables)
    out_tables = {}
    names = sorted({k for t in per_node_tables for k in t})
    for k in names:
        have = [(i, t[k]) for i, t in enumerate(per_node_tables, 1) if k in t]
        first = have[0][1]
        sig0 = _sig(first)
        rec = {kk: vv for kk, vv in first.items() if kk not in ("total_rows", "total_bytes")}
        rec["nodes"] = [i for i, _ in have]
        rec["missing_on"] = [i for i in range(1, len(per_node_tables) + 1) if k not in per_node_tables[i - 1]]
        rec["differs_on"] = [i for i, t in have if _sig(t) != sig0]
        rec["same_on_all_nodes"] = not rec["missing_on"] and not rec["differs_on"]
        rec["rows_per_node"] = [t.get("total_rows") for _, t in have]
        rec["bytes_per_node"] = [t.get("total_bytes") for _, t in have]
        rows = [r for r in rec["rows_per_node"] if r is not None]
        byts = [b for b in rec["bytes_per_node"] if b is not None]
        rec["total_rows"] = sum(rows) if rows else None
        rec["total_bytes"] = sum(byts) if byts else None
        out_tables[k] = rec

    def same(key):
        return len({json.dumps(n.get(key), sort_keys=True) for n in nodes}) <= 1
    return {"captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "nodes": nodes,
            "tables": out_tables,
            "identity": {"version": same("version"), "timezone": same("timezone"), "clusters": same("clusters"),
                         "settings": settings_same(nodes),
                         "tables": all(t["same_on_all_nodes"] for t in out_tables.values())},
            "pods": dict(pods or {}), "parquet": parquet or {}}


# ------------------------------------------------------------------ the dataset's canonical Parquet schema

def parquet_schema(files_by_signal: dict) -> dict:
    """{signal: {"files", "columns": [[name, Arrow type, nullable]], "same_in_all_files", "differs": [file]}} from
    the Parquet footers (no data read)."""
    import pyarrow.parquet as pq
    out = {}
    for sig, files in sorted(files_by_signal.items()):
        first, differs = None, []
        for f in files:
            s = pq.read_schema(f)
            cols = [[fl.name, str(fl.type), bool(fl.nullable)] for fl in s]
            if first is None:
                first = cols
            elif cols != first:
                differs.append(os.path.basename(f))
        out[sig] = {"files": len(files), "columns": first or [], "same_in_all_files": not differs,
                    "differs": differs}
    return out


def dataset_parquet(env: dict, tier: str | None = None) -> dict:
    from ..context import dataset, files_for
    tier = tier or next(iter(env.get("datasets") or {}), None)
    ds = dataset(env, tier)
    rec = parquet_schema({s: files_for(ds, s) for s in ("logs", "spans")})
    return {"tier": tier, "signals": rec}


# ------------------------------------------------------------------ live capture

def pod_counts(h, tables: dict) -> dict:
    """Distinct pod names per Distributed table that has a materialized pod column (the exporter's
    `__otel_materialized_k8s.pod.name`, ClickStack's `__hdx_materialized_k8s.pod.name`): the data as loaded, over
    every shard."""
    out = {}
    for k, t in sorted(tables.items()):
        pc = next((c["name"] for c in t.get("columns") or [] if c["name"] in POD_COLUMNS), None)
        if t.get("engine") == "Distributed" and pc:
            r = h.query("SELECT uniqExact(`%s`) FROM `%s`.`%s`" % (pc, t["database"], t["table"]),
                        timeout_s=900)
            out[k] = _int(r["rows"][0][0])
    return out


def raw_node(h, host) -> dict:
    have = {}
    for t, c in h.query(HAVE_SQL, host=host)["rows"]:
        have.setdefault(t, set()).add(c)
    qs = node_queries(have)
    rn = {}
    for k, sql in qs.items():
        r = h.query(sql, host=host, timeout_s=300)
        rn[k] = (r["columns"], r["rows"]) if k in ("indices", "settings", "merge_tree_settings",
                                                   "server_settings") else r["rows"]
    rn["create"] = {}
    for r in rn["tables"]:
        db, name = r[0], r[1]
        rn["create"]["%s.%s" % (db, name)] = h.query("SHOW CREATE TABLE `%s`.`%s`" % (db, name),
                                                     host=host)["rows"][0][0]
    return rn


def capture(env: dict, out_path: str | None = None, note: str | None = None, tier: str | None = None,
            http=None) -> dict:
    from ..backends.chhttp import ChHttp
    from ..env import env_accounts
    from ..redact import scrub, scrub_addresses
    h = http or ChHttp(env)
    raws = [raw_node(h, host) for host in h.hosts]
    rec = build(raws)
    try:
        rec["pods"] = pod_counts(h, rec["tables"])
    except Exception as e:  # noqa: BLE001 - the counts are evidence only
        rec["pods_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
    try:
        rec["parquet"] = dataset_parquet(env, tier)
    except Exception as e:  # noqa: BLE001 - a kept stack may no longer hold its dataset files
        rec["parquet"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:300])}
    rec["nodes_count"] = len(h.hosts)
    hosts = list(h.hosts) + [x.get(k) for x in (env.get("ch") or {}).get("hosts") or [] for k in
                             ("private_dns", "private_ip", "public_ip", "public_dns", "instance_id") if x.get(k)]
    rec = scrub_addresses(scrub(rec, env_accounts(env)), hosts, keep_keys=("version",))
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
    ap.add_argument("--tier", help="dataset tier whose Parquet schema to read; default: the env's first")
    ap.add_argument("--note", help="when or why the capture was taken, shown in the report (e.g. after the round)")
    a = ap.parse_args(argv)
    with open(a.env, encoding="utf-8") as f:
        env = json.load(f)
    capture(env, a.out, a.note, a.tier)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


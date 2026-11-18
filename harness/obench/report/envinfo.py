# SPDX-License-Identifier: Apache-2.0
"""Systems, hardware and data of a run, for the run and campaign reports (D-117).

Every number comes from the run folder or the repository, never from memory:

- versions: the G-01 records (`compat/g01-baseline.json`, the COMPAT units' `compat/g01.json`): the OS-OPT engine
  version, its service software build and version number, every ClickHouse node's version and git hash;
- hardware: `env.redacted.json` (instance types and counts, volumes, dedicated masters, replicas, region, AZ ID,
  AMI, topology, list prices) and TC-ENV-01's host audit (CPU model, vCPU, memory, kernel, OS per host);
- data: `dataset-summary.json` in the run folder. When it is missing, the summary is made from the tier's
  dataset manifest and check (the local copy the env names, else the run's data bucket) and saved there, so a
  report built later reads the same file;
- schema: the ClickHouse DDL and OS-OPT index files under schemas/ with the hashes the run recorded.
"""
from __future__ import annotations

import glob
import json
import os
import re
from html import escape

from .html import fmt, table

SUMMARY = "dataset-summary.json"
# published AWS specs of the instance types without a host audit (OS-OPT nodes are managed: no shell)
INSTANCE_SPECS = {"or2.4xlarge.search": (16, 128), "or2.8xlarge.search": (32, 256), "or2.2xlarge.search": (8, 64),
                  "m7g.large.search": (2, 8), "m7g.xlarge.search": (4, 16), "r8g.4xlarge": (16, 128),
                  "c7g.8xlarge": (32, 64), "c7g.4xlarge": (16, 32)}


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _latest_attempt(unit_dir):
    a = sorted(glob.glob(os.path.join(unit_dir, "a*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
    return a[-1] if a else None


def _unit(run_path, suffix):
    d = sorted(glob.glob(os.path.join(run_path, "*-" + suffix)))
    return _latest_attempt(d[0]) if d else None


def versions(run_path) -> dict:
    out = dict(_rj(os.path.join(run_path, "compat", "g01-baseline.json"), {}) or {})
    nodes = {}
    for s in ("os", "ch"):
        a = _unit(run_path, "COMPAT-" + s)
        g = _rj(os.path.join(a, "compat", "g01.json"), {}) if a else {}
        out.update({k: v for k, v in ((g or {}).get("current") or {}).items() if v})
        nodes.update((g or {}).get("ch_nodes") or {})
    out["ch_nodes"] = len(nodes)
    return out


def audits(run_path) -> dict:
    a = _unit(run_path, "TC-ENV-01-ch")
    r = _rj(os.path.join(a, "result.json"), {}) if a else {}
    return ((r or {}).get("evidence") or {}).get("audits") or {}


def _host_line(itype, hosts):
    """vCPU, memory, CPU, kernel and OS of hosts of one instance type, from the audit when there is one."""
    if hosts:
        h = hosts[0]
        return ("%s vCPU, %.0f GiB, %s %s (%s threads/core, %s NUMA)" % (
            h.get("nproc"), (h.get("mem_total_kb") or 0) / 1048576.0, h.get("vendor") or "", h.get("cpu_model") or "",
            h.get("threads_per_core"), h.get("numa_nodes")), "%s, kernel %s" % (h.get("os"), h.get("kernel")))
    spec = INSTANCE_SPECS.get(itype)
    return (("%d vCPU, %d GiB (AWS published)" % spec) if spec else "n/a", "managed by the service")


def hardware_rows(env, aud) -> list:
    rows = []
    o, c = env.get("os") or {}, env.get("ch") or {}
    by_type = {}
    for name, h in aud.items():
        by_type.setdefault(h.get("instance_type"), []).append(h)
    if o:
        e = o.get("ebs") or {}
        cpu, osline = _host_line(o.get("instance_type"), [])
        rows.append(["OS-OPT data nodes", "%s x %s" % (o.get("count"), o.get("instance_type")), cpu,
                     "EBS gp3 %s GB, %s IOPS, %s MiB/s per node" % (e.get("gb"), e.get("iops"), e.get("throughput")),
                     "%s; replicas %s; engine mode %s; use case %s" % (osline, o.get("replicas"), o.get("engine_mode"),
                                                                       o.get("use_case"))])
        ms = o.get("masters") or {}
        if ms:
            cpu, _ = _host_line(ms.get("instance_type"), [])
            rows.append(["OS-OPT dedicated masters", "%s x %s" % (ms.get("count"), ms.get("instance_type")), cpu, "-",
                         "cluster manager only, no data"])
    if c:
        d = c.get("data") or {}
        cpu, osline = _host_line(c.get("instance_type"), by_type.get(c.get("instance_type")))
        rows.append(["ClickHouse nodes", "%s x %s" % (c.get("count"), c.get("instance_type")), cpu,
                     "EBS gp3 %s GB, %s IOPS, %s MiB/s data volume per node; root %s GB" % (
                         d.get("gb"), d.get("iops"), d.get("throughput"), c.get("root_gb")),
                     "%s; one shard per node, no replicas" % osline])
    cl = env.get("clients") or []
    if cl:
        it = cl[0].get("instance_type")
        cpu, osline = _host_line(it, by_type.get(it))
        cs = env.get("client_spec") or {}
        rows.append(["Load clients", "%d x %s" % (len(cl), it), cpu, "root %s GB" % cs.get("root_gb", "n/a"),
                     "%s; drive both systems" % osline])
    return rows


# ------------------------------------------------------------------ dataset

def _manifest_sources(env, tier):
    d = (env.get("datasets") or {}).get(tier) or {}
    local = d.get("manifest")
    root = os.path.dirname(local) if local else None
    s3 = d.get("s3")
    bucket = os.environ.get("OBENCH_DATASET_BUCKET") or env.get("data_bucket") or env.get("bucket")
    if bucket and "<" in bucket:            # redacted in env.redacted.json: only the override can name it
        bucket = None
    return root, (bucket, s3) if bucket and s3 else None


def _fetch(env, tier):
    """(manifest, check) of a tier: the local copy, else the data bucket; (None, None) when neither is readable."""
    root, s3 = _manifest_sources(env, tier)
    if root and os.path.exists(os.path.join(root, "manifest.json")):
        return _rj(os.path.join(root, "manifest.json")), _rj(os.path.join(root, "check.json"), {})
    if not s3:
        return None, None
    try:
        import boto3
        cl = boto3.client("s3", region_name=env.get("region") or "us-west-2")
        out = []
        for name in ("manifest.json", "check.json"):
            try:
                out.append(json.loads(cl.get_object(Bucket=s3[0], Key=s3[1].rstrip("/") + "/" + name)["Body"].read()))
            except Exception:  # noqa: BLE001  the check file is optional
                out.append({} if name == "check.json" else None)
        return out[0], out[1]
    except Exception:  # noqa: BLE001  no credentials or no boto3: the report says the summary is missing
        return None, None


def summarize(man, chk, sha=None) -> dict:
    files = man.get("files") or []
    by = {}
    for f in files:
        b = by.setdefault(f.get("signal"), {"files": 0, "bytes": 0, "rows": 0})
        b["files"] += 1
        b["bytes"] += int(f.get("bytes") or 0)
        b["rows"] += int(f.get("rows") or 0)
    t = man.get("tier") or {}
    pods = man.get("pods") or {}
    return {"tier": t.get("name"), "seed": man.get("seed"), "generator": man.get("generator"),
            "generator_version": man.get("version"), "manifest_sha256": sha,
            "window": {"start_ns": (man.get("window") or {}).get("start_ns"), "end": (man.get("window") or {}).get("end"),
                       "days": t.get("days")},
            "rows": man.get("rows") or {}, "parquet": by,
            "shape": {"users": t.get("users"), "nodes": t.get("nodes"), "replicas_per_service": t.get("replicas"),
                      "pod_names_total": pods.get("pod_names_total"), "rows_per_file": t.get("rows_per_file"),
                      "incidents": len(man.get("incidents") or []),
                      "planted_text_rows": sum((man.get("planted") or {}).get("rows_planted") or [])},
            "log_formats": (man.get("formats") or {}).get("share") or (chk or {}).get("format_share") or {},
            "cardinality": (chk or {}).get("cardinality") or {},
            "regions": (chk or {}).get("cluster_region") or {},
            "severity": (chk or {}).get("severity_text") or {},
            "timestamps": man.get("timestamps") or {}, "row_order": man.get("row_order"),
            "check_ok": (chk or {}).get("ok")}


def datasets(run_path, env, lock) -> dict:
    """{tier: summary} for the tiers this run loaded (versions.lock.json `datasets`), cached in the run folder."""
    p = os.path.join(run_path, SUMMARY)
    cached = _rj(p, {}) or {}
    want = list((lock.get("datasets") or {}).keys()) or list((env.get("datasets") or {}).keys())[:1]
    changed = False
    for tier in want:
        if tier in cached:
            continue
        man, chk = _fetch(env, tier)
        if man:
            cached[tier] = summarize(man, chk, ((lock.get("datasets") or {}).get(tier) or {}).get("sha256"))
            changed = True
    if changed:
        try:
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                json.dump(cached, f, indent=1, sort_keys=True)
            os.replace(p + ".tmp", p)
        except OSError:
            pass
    return cached


def _gb(b):
    return "%.2f GB" % (b / 1e9) if b else "n/a"


def dataset_html(ds: dict) -> str:
    if not ds:
        return '<p class="note">Dataset summary missing: neither the manifest nor the run\'s data bucket was readable ' \
               'when this report was built.</p>'
    out = []
    for tier, d in sorted(ds.items()):
        rows, pq, sh = d.get("rows") or {}, d.get("parquet") or {}, d.get("shape") or {}
        w = d.get("window") or {}
        tb = sum(v.get("bytes", 0) for v in pq.values())
        sig = []
        for s in ("logs", "spans"):
            v = pq.get(s) or {}
            n = rows.get(s) or v.get("rows")
            sig.append([s, n, v.get("files"), _gb(v.get("bytes")),
                        "%.0f" % (v["bytes"] / n) if n and v.get("bytes") else "n/a"])
        out.append("<h3>Tier %s</h3>" % escape(str(tier)) + table(["", ""], [
            ["generator", "%s %s, seed %s" % (escape(str(d.get("generator"))), escape(str(d.get("generator_version"))),
                                              d.get("seed"))],
            ["manifest sha256", "<code>%s</code>" % escape(str(d.get("manifest_sha256") or "n/a"))],
            ["time span", "%s days, ending %s (UTC)" % (w.get("days"), escape(str(w.get("end"))))],
            ["canonical Parquet", "%s in %s files" % (_gb(tb), sum(v.get("files", 0) for v in pq.values()))],
            ["other row counts", ", ".join("%s %s" % (k, fmt(v)) for k, v in rows.items() if k not in ("logs", "spans"))],
            ["shape", "%s simulated users, %s nodes, %s replicas per service, %s pod names, %s planted incidents, "
                      "%s rows with planted search text" % (fmt(sh.get("users")), sh.get("nodes"),
                                                            sh.get("replicas_per_service"), fmt(sh.get("pod_names_total")),
                                                            sh.get("incidents"), fmt(sh.get("planted_text_rows")))],
            ["log body formats", ", ".join("%s %.1f%%" % (k, 100 * v) for k, v in (d.get("log_formats") or {}).items())],
            ["regions", ", ".join("%s %s" % (k, fmt(v)) for k, v in sorted((d.get("regions") or {}).items()))],
            ["pod cardinality", escape(json.dumps(d.get("cardinality") or {}, sort_keys=True))],
            ["timestamps", escape("; ".join("%s: %s" % kv for kv in (d.get("timestamps") or {}).items()))],
            ["generator check", "pass" if d.get("check_ok") else "n/a"]])
            + table(["signal", "rows", "files", "Parquet size", "Parquet bytes per row"], sig))
    return "".join(out)


# ------------------------------------------------------------------ schema

def _ch_table(sql):
    """(columns [(name, type)], indexes, {ENGINE =, PARTITION BY, ORDER BY, SETTINGS}) of one CREATE TABLE file."""
    sql = "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))
    c = sql.find("CREATE TABLE")
    e = sql.find("ENGINE", c)
    body = sql[sql.find("(", c) + 1: sql.rfind(")", c, e)]
    cols, idx = [], []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line:
            continue
        if line.startswith("INDEX "):
            idx.append(line[6:])
        else:
            m = re.match(r"(\w+)\s+(.+?)(\s+CODEC\(.*\))?$", line)
            if m:
                cols.append((m.group(1), m.group(2)))
    tail = sql[e:]
    keys = {k: ((re.search(re.escape(k) + r"\s+(.+)", tail) or [None, ""])[1] or "").strip().rstrip(";")
            for k in ("ENGINE =", "PARTITION BY", "ORDER BY", "SETTINGS")}
    return cols, idx, keys


def schema_html(repo_root, lock) -> str:
    out = []
    hashes = ((lock.get("ch_schema") or {}).get("files")) or {}
    for name in ("otel_logs.sql", "otel_spans.sql"):
        p = os.path.join(repo_root, "schemas", "clickhouse", name)
        try:
            sql = open(p, encoding="utf-8").read()
        except OSError:
            continue
        cols, idx, keys = _ch_table(sql)
        out.append("<h3>ClickHouse %s</h3><p class=\"note\">%d columns; engine %s; partition %s; order by %s; %s. "
                   "Recorded hash %s.</p>" % (escape(name[:-4]), len(cols), escape(keys["ENGINE ="]),
                                              escape(keys["PARTITION BY"]), escape(keys["ORDER BY"]),
                                              escape(keys["SETTINGS"] or "default settings"),
                                              escape(str(hashes.get(name, "n/a"))[:12]))
                   + table(["column", "type"], [[escape(a), escape(b)] for a, b in cols])
                   + (table(["data-skipping / text index"], [[escape(i)] for i in idx]) if idx else ""))
    for name in ("obench-logs-index.json", "obench-spans-index.json"):
        d = _rj(os.path.join(repo_root, "schemas", "opensearch", name))
        if not d:
            continue
        st = (d.get("settings") or {}).get("index", d.get("settings") or {})
        props = (d.get("mappings") or {}).get("properties") or {}
        flat = []

        def walk(pr, pre=""):
            for k, v in sorted(pr.items()):
                if "properties" in v:
                    walk(v["properties"], pre + k + ".")
                else:
                    flat.append([escape(pre + k), escape(str(v.get("type", "object"))) + (
                        " (%s)" % escape(", ".join(sorted(v["fields"]))) if v.get("fields") else "")])
        walk(props)
        out.append("<h3>OS-OPT %s</h3><p class=\"note\">%d fields; index settings %s.</p>" % (
            escape(name[:-11]), len(flat), escape(json.dumps(st, sort_keys=True)[:600])) + table(["field", "type"], flat))
    return "".join(out)


# ------------------------------------------------------------------ sections

def collect(run_path) -> dict:
    env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
    lock = _rj(os.path.join(run_path, "versions.lock.json"), {}) or {}
    return {"path": run_path, "id": os.path.basename(run_path.rstrip("/")), "env": env, "lock": lock,
            "versions": versions(run_path), "audits": audits(run_path), "datasets": datasets(run_path, env, lock)}


def versions_rows(info) -> list:
    v, env = info["versions"], info["env"]
    o, c = env.get("os") or {}, env.get("ch") or {}
    return [["OS-OPT", "Amazon OpenSearch Service, %s (version number %s), service software <b>%s</b>, %s engine"
             % (escape(str(v.get("os_engine_version") or o.get("engine_version"))), escape(str(v.get("os_version_number"))),
                escape(str(v.get("os_service_software") or (o.get("service_software") or {}).get("CurrentVersion"))),
                escape(str(o.get("engine_mode") or "")))],
            ["ClickHouse", "<b>%s</b> (%s, git %s), open source, the same on all %s nodes" % (
                escape(", ".join(v.get("ch_versions") or [str(c.get("version"))])), escape(str(c.get("tag"))),
                escape(", ".join(h[:12] for h in v.get("ch_git_hashes") or [])), v.get("ch_nodes") or c.get("count"))]]


def placement_rows(info) -> list:
    env = info["env"]
    p = env.get("prices") or {}
    return [["region / AZ ID", "%s / %s" % (escape(str(env.get("region"))), escape(str(env.get("az_id"))))],
            ["topology", escape(str(env.get("topology")))],
            ["host image", "%s (%s)" % (escape(str(env.get("ami"))), escape(str(
                next(iter(info["audits"].values()), {}).get("os") or "n/a")))],
            ["list price $/h", "OS-OPT %s, ClickHouse %s, clients %s" % (
                p.get("os"), p.get("ch"), "%.2f" % (2 * p["client"]) if p.get("client") else "n/a")]]


def run_section(run_path, repo_root) -> str:
    """The run report's section: versions, hardware, placement, data and schema of this run."""
    info = collect(run_path)
    return (table(["system", "version"], versions_rows(info))
            + "<h3>Hardware</h3>" + table(["role", "instances", "CPU and memory", "storage", "notes"],
                                          hardware_rows(info["env"], info["audits"]))
            + table(["", ""], placement_rows(info))
            + "<h3>Data</h3>" + dataset_html(info["datasets"])
            + "<h3>Schema</h3>" + schema_html(repo_root, info["lock"]))


def campaign_section(run_paths, repo_root) -> tuple:
    """(html, doc) for the merged report: versions and hardware per round (they must match; a difference is shown),
    then the data and schema once."""
    infos = [collect(p) for p in run_paths]
    if not infos:
        return "", {}
    vr, hw, pl = [], [], []
    for i in infos:
        for r in versions_rows(i):
            vr.append([escape(i["id"])] + r)
        for r in hardware_rows(i["env"], i["audits"]):
            hw.append([escape(i["id"]), escape(str(i["env"].get("az_id")))] + r)
    same_v = len({json.dumps({k: i["versions"].get(k) for k in ("os_service_software", "ch_versions", "ch_git_hashes")},
                             sort_keys=True) for i in infos}) == 1
    ds = {}
    for i in infos:
        for t, d in i["datasets"].items():
            ds.setdefault(t, d)
    html = ('<p class="note">%s</p>' % ("Every round ran the same OS-OPT service software and the same ClickHouse "
                                       "build." if same_v else "<b>The rounds ran different versions</b>: see below.")
            + table(["round run", "system", "version"], vr)
            + "<h3>Hardware per round</h3>" + table(["round run", "AZ ID", "role", "instances", "CPU and memory",
                                                     "storage", "notes"], hw)
            + table(["", ""], placement_rows(infos[0]))
            + "<h3>Data</h3>" + dataset_html(ds)
            + "<h3>Schema</h3>" + schema_html(repo_root, infos[0]["lock"]))
    doc = {"versions": {i["id"]: i["versions"] for i in infos}, "same_versions": same_v, "datasets": ds,
           "hardware": {i["id"]: {k: i["env"].get(k) for k in ("os", "ch", "clients", "topology", "region", "az_id",
                                                                "ami", "client_spec")} for i in infos}}
    return html, doc

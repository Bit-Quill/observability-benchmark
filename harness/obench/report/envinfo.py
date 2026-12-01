# SPDX-License-Identifier: Apache-2.0
"""Systems, hardware and data of a run, for the run and campaign reports (D-117).

Every number comes from the run folder or the repository, never from memory:

- versions: the G-01 records (`compat/g01-baseline.json`, the COMPAT units' `compat/g01.json`): the OS-OPT engine
  version, its service software build and version number, every ClickHouse node's version and git hash;
- hardware: `env.redacted.json` (instance types and counts, volumes, dedicated masters, replicas, region, AZ ID,
  AMI, topology, list prices) and TC-ENV-01's host audit (CPU model, vCPU, memory, kernel, OS per host);
- EC2 hosts (merged report only): each ClickHouse node's and load client's instance id, instance ARN (account
  masked), type, AZ and AZ ID from the run's env (`ch.hosts`, `clients`, `resources.instances`);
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

from . import clustersettings, osident, shardplacement
from .html import fmt, status_span, table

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


MANAGED = "managed by the service"          # OS-OPT domain nodes only: no shell, no host audit
EXTERNAL_DECLARED = "declared by the domain owner, not verified"     # D-171 (report.extos.DECLARED)
SELF_MANAGED = "self-managed EC2"           # ClickHouse nodes and load clients: instances the stack launched


def _host_line(itype, hosts, kind=MANAGED):
    """(vCPU, memory and CPU; notes) of hosts of one instance type: the CPU from the audit when there is one, else
    the published spec; the notes start with `kind` (MANAGED or SELF_MANAGED), then the audited OS and kernel."""
    if hosts:
        h = hosts[0]
        return ("%s vCPU, %.0f GiB, %s %s (%s threads/core, %s NUMA)" % (
            h.get("nproc"), (h.get("mem_total_kb") or 0) / 1048576.0, h.get("vendor") or "", h.get("cpu_model") or "",
            h.get("threads_per_core"), h.get("numa_nodes")), "%s, %s, kernel %s" % (kind, h.get("os"), h.get("kernel")))
    spec = INSTANCE_SPECS.get(itype)
    return (("%d vCPU, %d GiB (AWS published)" % spec) if spec else "n/a", kind)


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
                                                                       o.get("use_case"))
                     if not o.get("external") else
                     "external domain (D-171): %s; index replicas %s" % (EXTERNAL_DECLARED, o.get("replicas"))])
        ms = o.get("masters") or {}
        if ms:
            cpu, _ = _host_line(ms.get("instance_type"), [])
            rows.append(["OS-OPT dedicated masters", "%s x %s" % (ms.get("count"), ms.get("instance_type")), cpu, "-",
                         "%s; cluster manager only, no data" % (MANAGED if not o.get("external")
                                                                else EXTERNAL_DECLARED)])
    if c:
        d = c.get("data") or {}
        cpu, osline = _host_line(c.get("instance_type"), by_type.get(c.get("instance_type")), SELF_MANAGED)
        rows.append(["ClickHouse nodes", "%s x %s" % (c.get("count"), c.get("instance_type")), cpu,
                     "EBS gp3 %s GB, %s IOPS, %s MiB/s data volume per node; root %s GB" % (
                         d.get("gb"), d.get("iops"), d.get("throughput"), c.get("root_gb")),
                     "%s; one shard per node, no replicas" % osline])
    cl = env.get("clients") or []
    if cl:
        it = cl[0].get("instance_type")
        cpu, osline = _host_line(it, by_type.get(it), SELF_MANAGED)
        cs = env.get("client_spec") or {}
        rows.append(["Load clients", "%d x %s" % (len(cl), it), cpu, "root %s GB" % cs.get("root_gb", "n/a"),
                     "%s; drive both systems" % osline])
    return rows


# ------------------------------------------------------------------ the self-managed EC2 hosts of a run

# The per-host table of the merged report sits between these two markers. obench.mc.publish (EC2_OPEN, EC2_CLOSE)
# keeps the instance ids and the instance ARNs inside the one marked block and nowhere else (the account is kept, D-191).
EC2_OPEN, EC2_CLOSE = "<!--obench:ec2-hosts-->", "<!--/obench:ec2-hosts-->"
NOT_RECORDED = "not recorded"
_IID = re.compile(r"i-[0-9a-f]{8,17}")
_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d")
EC2_HEAD = ["round run", "role", "instance id", "instance ARN", "instance type", "AZ", "AZ ID"]
EC2_NOTE = ('<p class="note">The self-managed EC2 hosts of each round run (the OS-OPT domain nodes are managed by the '
            'service and have no instance of their own), as the run recorded them in its env: the ClickHouse nodes '
            '(<code>ch.hosts</code>) and the load clients (<code>clients</code>), each checked against the stack\'s '
            'launched instances (<code>resources.instances</code>). The account in the ARN is the one the env '
            'records (<code>&lt;account&gt;</code> where it records none). Addresses and host names are not shown.</p>')


def instance_arn(region, iid, account=None):
    """arn:<partition>:ec2:<region>:<account>:instance/<id>, with the env's account (D-191; `<account>` when the env
    records no valid one); None without a valid id."""
    acct = str(account) if re.fullmatch(r"\d{12}", str(account or "")) and str(account) != "000000000000" else \
        "<account>"
    if not (isinstance(iid, str) and _IID.fullmatch(iid) and isinstance(region, str) and _REGION.fullmatch(region)):
        return None
    part = "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"
    return "arn:%s:ec2:%s:%s:instance/%s" % (part, region, acct, iid)


def ec2_hosts(env) -> list:
    """One record per self-managed EC2 host of a run's env, ClickHouse nodes first, then the load clients: {role,
    instance_id, arn, instance_type, az, az_id}. instance_id and arn are None when the env records no valid id for the
    host, or one its `resources.instances` does not list. No address and no host name."""
    region, az, azid = env.get("region"), env.get("az"), env.get("az_id")
    c, cs = env.get("ch") or {}, env.get("client_spec") or {}
    launched = set((env.get("resources") or {}).get("instances") or [])
    chs = [h for h in c.get("hosts") or [] if isinstance(h, dict)] or [{}] * int(c.get("count") or 0)
    cls = [h for h in env.get("clients") or [] if isinstance(h, dict)] or [{}] * int(cs.get("count") or 0)
    out = []
    for label, hosts, itype in ((lambda k: "ClickHouse node %d" % (k + 1), chs, c.get("instance_type")),
                                (lambda k: "client %s" % chr(65 + k), cls, cs.get("instance_type"))):
        for k, h in enumerate(hosts):
            iid = h.get("instance_id")
            ok = isinstance(iid, str) and _IID.fullmatch(iid) and (not launched or iid in launched)
            out.append({"role": label(k), "instance_id": iid if ok else None,
                        "arn": instance_arn(region, iid, env.get("account")) if ok else None,
                        "instance_type": h.get("instance_type") or itype, "az": az, "az_id": azid})
    return out


def ec2_rows(rid, hosts) -> list:
    if not hosts:
        return [[escape(str(rid)), "ClickHouse nodes and load clients", NOT_RECORDED, NOT_RECORDED, "n/a", "n/a",
                 "n/a"]]
    return [[escape(str(rid)), escape(h["role"]),
             "<code>%s</code>" % escape(h["instance_id"]) if h.get("instance_id") else NOT_RECORDED,
             "<code>%s</code>" % escape(h["arn"]) if h.get("arn") else NOT_RECORDED,
             escape(str(h.get("instance_type") or "n/a")), escape(str(h.get("az") or "n/a")),
             escape(str(h.get("az_id") or "n/a"))] for h in hosts]


def ec2_html(rows) -> str:
    """The per-host table between the publisher's markers (merged report only)."""
    return "<h4>Self-managed EC2 hosts per round</h4>" + EC2_NOTE + EC2_OPEN + table(EC2_HEAD, rows) + EC2_CLOSE


# ------------------------------------------------------------------ dataset

def _manifest_sources(env, tier):
    # D-309: a W2 run's dataset is listed under `datasets_w2`
    d = (env.get("datasets_w2" if env.get("workload") == "w2" else "datasets") or {}).get(tier) or {}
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
    if man.get("workload") == "w2":       # D-309: the W2 table: rows, files and its own shape counts
        sh = man.get("shape") or {}
        return {"workload": "w2", "tier": t.get("name"), "seed": man.get("seed"), "generator": man.get("generator"),
                "generator_version": man.get("version"), "manifest_sha256": sha,
                "window": {"start_ns": (man.get("window") or {}).get("start_ns"),
                           "end": (man.get("window") or {}).get("end"), "days": t.get("days")},
                "rows": man.get("rows") or {}, "parquet": by,
                "shape": {k: sh.get(k) for k in ("apps", "namespaces", "pods", "nodes", "clients", "users",
                                                 "traces", "trace_rows")}}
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
            "check_ok": (chk or {}).get("ok"), "checksums": man.get("checksums") or {}}


def datasets(run_path, env, lock) -> dict:
    """{tier: summary} for the tiers this run loaded (versions.lock.json `datasets`), cached in the run folder."""
    p = os.path.join(run_path, SUMMARY)
    cached = _rj(p, {}) or {}
    want = list((lock.get("datasets") or {}).keys()) or list((env.get("datasets") or {}).keys())[:1]
    changed = False
    for tier in want:
        if tier in cached and "checksums" in cached[tier]:
            continue
        man, chk = _fetch(env, tier)       # also refreshes a summary saved before it kept the manifest checksums
        if man:
            cached[tier] = summarize(man, chk, ((lock.get("datasets") or {}).get(tier) or {}).get("sha256"))
            changed = True
    from .schemas import ch_live
    cap = ch_live(run_path)
    for tier in want:          # D-125: the Parquet schema and the loaded pod names, from the CH capture
        d = cached.get(tier)
        if d is None or not cap.get("nodes"):
            continue
        pq = (cap.get("parquet") or {}).get("signals")
        if pq and (cap.get("parquet") or {}).get("tier") in (None, tier) and d.get("parquet_schema") != pq:
            d["parquet_schema"] = pq
            changed = True
        lp = loaded_pods(cap)
        if lp and d.get("loaded_pods") != lp:
            d["loaded_pods"] = lp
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


def _hash(h):
    if not h:
        return "n/a"
    from .schemas import hash_html
    return hash_html(h)


def _pods_text(by_round: dict) -> str:
    """Distinct K8sPodName per loaded table, measured after the load (ch-tables.json, D-125); one line per round
    when the rounds differ."""
    vals = {r: v for r, v in by_round.items() if v}
    if not vals:
        return "not measured (no live ClickHouse capture)"
    def one(v):
        return ", ".join("%s %s" % (k, fmt(n)) for k, n in sorted(v.items()))
    if len({json.dumps(v, sort_keys=True) for v in vals.values()}) == 1:
        v = next(iter(vals.values()))
        return one(v) + (" (the same in every round with a capture)" if len(vals) > 1 or None not in vals else "")
    return "; ".join("%s: %s" % (escape(str(r)), one(v)) for r, v in sorted(vals.items()))


def loaded_pods(rec: dict) -> dict:
    """{logs|spans: distinct pod names} from a ch-tables.json record: the loader's Distributed tables."""
    out = {}
    for k, n in ((rec or {}).get("pods") or {}).items():
        t = k.split(".", 1)[-1]
        sig = {"otel_logs": "logs", "otel_spans": "spans"}.get(t)
        if sig and n is not None and not k.split(".", 1)[0].endswith("_cs"):
            out[sig] = n
    return out


def dataset_html(ds: dict, pods_by_round: dict | None = None) -> str:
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
            ["manifest", _hash(d.get("manifest_sha256"))],
            ["time span", "%s days, ending %s (UTC)" % (w.get("days"), escape(str(w.get("end"))))],
            ["canonical Parquet", "%s in %s files" % (_gb(tb), sum(v.get("files", 0) for v in pq.values()))],
            ["other row counts", ", ".join("%s %s" % (k, fmt(v)) for k, v in rows.items() if k not in ("logs", "spans"))],
            ["shape", "%s simulated users, %s nodes, %s replicas per service, %s planted incidents, "
                      "%s rows with planted search text" % (fmt(sh.get("users")), sh.get("nodes"),
                                                            sh.get("replicas_per_service"), sh.get("incidents"),
                                                            fmt(sh.get("planted_text_rows")))],
            # D-125: the generator's pool of pod names is a setting; the loaded tables hold fewer distinct ones
            ["pod name pool (generator setting)", fmt(sh.get("pod_names_total"))],
            ["distinct pod names in the loaded tables", _pods_text(pods_by_round if pods_by_round is not None
                                                                     else {None: d.get("loaded_pods") or {}})],
            ["log body formats", ", ".join("%s %.1f%%" % (k, 100 * v) for k, v in (d.get("log_formats") or {}).items())],
            ["regions", ", ".join("%s %s" % (k, fmt(v)) for k, v in sorted((d.get("regions") or {}).items()))],
            ["pod cardinality", escape(json.dumps(d.get("cardinality") or {}, sort_keys=True))],
            ["timestamps", escape("; ".join("%s: %s" % kv for kv in (d.get("timestamps") or {}).items()))],
            ["generator check", "pass" if d.get("check_ok") else "n/a"]])
            + table(["signal", "rows", "files", "Parquet size", "Parquet bytes per row"], sig))
    return "".join(out)


# ------------------------------------------------------------------ schema

def _ch_table(sql):
    """(columns [(name, type)], indexes, {ENGINE =, PARTITION BY, ORDER BY, SETTINGS}) of one CREATE TABLE statement:
    backticked names, COMMENT and CODEC clauses and Nested columns (one entry, its fields in the type) included."""
    from ..clickstack.ddl import _split_top
    sql = "\n".join(ln for ln in sql.splitlines() if not ln.strip().startswith("--"))
    c = sql.find("CREATE TABLE")
    i = sql.find("(", c)
    depth, q, j = 0, None, i
    for j in range(i, len(sql)):
        ch = sql[j]
        if q:
            q = None if ch == q else q
        elif ch in "'`":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
    cols, idx = [], []
    for it in _split_top(sql[i + 1:j]):
        it = " ".join(it.split())
        if it.startswith("INDEX "):
            idx.append(it[6:])
            continue
        m = re.match(r"(`[^`]+`|[\w.]+)\s+(.+)$", it)
        if m:
            typ = re.split(r"\s+(?:COMMENT\s+'|CODEC\()", m.group(2))[0].strip()
            cols.append((m.group(1).strip("`"), typ))
    tail = sql[j + 1:]
    keys = {k: ((re.search(re.escape(k) + r"\s+(.+)", tail) or [None, ""])[1] or "").strip().rstrip(";")
            for k in ("ENGINE =", "PARTITION BY", "ORDER BY", "SETTINGS")}
    return cols, idx, keys


# Why the CH and OS-OPT layouts look different although they hold the same rows (D-15, D-29, D-38, D-88, D-100,
# D-102, D-103). Shown above the schema tables so a reader does not take the naming and type differences for a
# difference in the data.
SCHEMA_WHY = (
    '<h4>Why the schemas look different</h4>'
    '<p class="note">OS-OPT and ClickHouse hold the same rows: the row check after every load (G-03) compares each '
    'system with the dataset. Each schema is used as published (the OS-OPT index bodies, ClickStack\'s tables; a run '
    'recorded with the OpenTelemetry Collector exporter\'s tables shows those as well); the loaders place every '
    'value where that schema keeps it.</p>')


def _os_props(d):
    props = (d.get("mappings") or {}).get("properties") or {}
    flat = []

    def walk(pr, pre=""):
        for k, v in sorted(pr.items()):
            if "properties" in v:
                if v.get("type"):
                    flat.append((pre + k, v["type"]))
                walk(v["properties"], pre + k + ".")
            else:
                t = str(v.get("type", "object"))
                if v.get("low_cardinality"):
                    t += " (low_cardinality)"
                if v.get("fields"):
                    t += " (subfields %s)" % ", ".join(sorted(v["fields"]))
                flat.append((pre + k, t))
    walk(props)
    return flat


_CHECK = {"rows": "rows", "trace_ids": "distinct trace ids", "ts_min_ms": "first timestamp (ms)",
          "ts_max_ms": "last timestamp (ms)", "duration_mod_p": "sum(duration mod p)", "logtype": "rows with logtype",
          "access_lines": "access lines (body prefix)",
          "http_status": "rows with http_status",
          "user_id": "rows with a user id", "http_route": "rows with an HTTP route", "groups": "row count per group"}


def _load_check(run_path, system):
    from .model import ch_unit
    a = _unit(run_path, ch_unit("TC-ING-01-" + system) if system == "ch" else "TC-ING-01-" + system)
    return (_rj(os.path.join(a, "load-check.json"), {}) or {}).get("targets") or {} if a else {}


def identity_rows(run_path, ds=None, rnd=None) -> list:
    """G-03 side by side: per signal and check, the value expected from the dataset's Parquet files, the value each
    system read after its load (ClickHouse: the schema of the current comparison), and whether they agree. Empty
    when the run has no load-check records."""
    ch, os_ = _load_check(run_path, "ch"), _load_check(run_path, "os")
    if not ch and not os_:
        return []
    rows = []
    for t in [t for t in ("logs", "spans") if t in ch or t in os_]:
        exp = (ch.get(t) or os_.get(t) or {}).get("expected") or {}
        ce, oe = (ch.get(t) or {}).get("engine") or {}, (os_.get(t) or {}).get("engine") or {}
        for k in [k for k in _CHECK if k in (exp.get("totals") or {}) or k == "groups"]:
            if k == "groups":
                ev, cv, ov = len(exp.get("groups") or {}), ce.get("groups"), oe.get("groups")
                okc = cv is not None and cv == exp.get("groups")
                oko = ov is not None and ov == exp.get("groups")
                cv = len(cv) if cv is not None else None
                ov = len(ov) if ov is not None else None
            else:
                ev = (exp.get("totals") or {}).get(k)
                cv, ov = (ce.get("totals") or {}).get(k), (oe.get("totals") or {}).get(k)
                okc, oko = cv == ev, ov == ev
            ok = (okc or t not in ch) and (oko or t not in os_)
            rows.append(([escape(str(rnd))] if rnd is not None else []) + [
                escape(t), _CHECK[k] + (" (groups)" if k == "groups" else ""), fmt(ev), fmt(cv), fmt(ov),
                status_span("match" if ok else "mismatch")])
    return rows


IDENTITY_NOTE = (
    '<p class="note">After each load, each system is read for what its rows add up to, per signal: the row count per '
    '(service, day, severity number) of the logs and per (service, day, status code) of the spans, and the totals '
    'below; p = 1,000,003. The expected values come from the dataset\'s Parquet files. Gate G-03 passes only when '
    'every value of every system equals them. A lost, duplicated or misplaced row changes a group count; a value '
    'placed in the wrong map key changes its count. The tables have no row id, so this replaces the row-id checksums '
    'of earlier runs.</p>')


def identity_html(rows, merged=False) -> str:
    if not rows:
        return '<p class="note">No load-check records in this run (G-03 values not shown).</p>'
    q = ""
    try:
        from .. import rowcheck
        from .model import ch_system
        cs = ch_system()
        stm = [rowcheck.ch_sql("<db>", cs, sig) for sig in ("logs", "spans")]
        ppl = [rowcheck.os_ppl("<index>", sig) for sig in ("logs", "spans")]
        q = "<details><summary>Exact queries</summary><pre>%s</pre><pre>%s</pre></details>" % (
            escape("\n".join(x["groups"] + "\n" + x["totals"] for x in stm)),
            escape("\n".join(x["groups"] + "\n" + x["totals"] + "\n" + x["trace_ids"] for x in ppl)))
    except Exception:                       # the report can be built without the loader dependencies
        pass
    bad = sum(1 for r in rows if "mismatch" in r[-1])
    head = ["round run"] if merged else []
    return ('<p><b>%s</b></p>' % ("All %d values match on both systems and the dataset." % len(rows) if not bad
                                  else "%d of %d values differ." % (bad, len(rows)))
            + IDENTITY_NOTE + table(head + ["data", "check", "expected", "CH", "OS-OPT", ""], rows) + q)


def schema_html(repo_root, lock, run_path=None) -> str:
    """The target schemas side by side (report.targetmap): every OS-OPT field beside the ClickHouse column or map key
    of the current comparison's schema, then the ClickHouse columns no OS-OPT field corresponds to. With a run, the
    OS-OPT fields are the ones its load's mapping check (G-22) recorded; else the listed fields and the dynamic
    templates of the schema files."""
    from . import targetmap
    from .model import ch_system
    from ..systems import NAME as SYS_NAME
    cs = ch_system()
    out = [SCHEMA_WHY, targetmap.differences()]
    rec = targetmap.recorded_fields(run_path) if run_path else {}
    for sig, idx in (("logs", "obench-logs"), ("spans", "obench-spans")):
        try:
            rows = targetmap.pairs(sig, cs, rec.get(sig))
        except Exception as e:  # noqa: BLE001  shown instead of the table
            out.append('<p class="note">%s: %s</p>' % (escape(sig), escape(str(e)[:200])))
            continue
        out.append("<h4>%s</h4>" % ("Logs" if sig == "logs" else "Spans") + table(
            ["OS-OPT %s field" % idx, "type", "%s column" % SYS_NAME[cs], "type", ""],
            [["<code>%s</code>" % escape(a), escape(b), "<code>%s</code>" % escape(c), escape(d), escape(e)]
             for a, b, c, d, e in rows]))
    return "".join(out)


# ------------------------------------------------------------------ D-120: the live OS-OPT domain and indices

def os_live(run_path) -> dict:
    """The os-indices.json the OS-OPT load unit captured ({} when the run predates D-120 or the capture failed), with
    the run's index layout (`layout`, run_layout) its indices are compared against."""
    a = _unit(run_path, "TC-ING-01-os")
    rec = (_rj(os.path.join(a, "os-indices.json"), {}) or {}) if a else {}
    if rec:
        rec["layout"] = run_layout(run_path)
        env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
        if (env.get("os_logs_layout") or {}).get("layout") in ("daily", "ch-exact", "ch-exact-np", "ch-exact-gen"):
            rec["logs_layout"] = env["os_logs_layout"]                                       # D-299, D-367, D-375
        if (env.get("os_spans_layout") or {}).get("layout") in ("improved", "improved-np", "improved-gen"):
            rec["spans_layout"] = env["os_spans_layout"]                                     # D-382
        if env.get("workload") == "w2":                                                      # D-400
            from .. import caches
            rec["w2"] = {"create_settings": caches.create_settings(env)}
        st = settled_store(run_path)
        if st:
            rec["settled_store"] = st
    return rec


LOAD_END = "at the end of the load, before background merges finished"


def settled_store(run_path) -> dict:
    """H-73: {index: {bytes, read_at, settled}} of the run's TC-STO-01 OS-OPT reading (obench.loaders.sizes), the
    settled store; {} when the run has none (os-indices.json is read when the load ends, before merges finish)."""
    out = {}
    for d in sorted(glob.glob(os.path.join(str(run_path), "r*-TC-STO-01-os"))):
        a = _latest_attempt(d)
        res = (_rj(os.path.join(a, "result.json"), {}) or {}) if a else {}
        if res.get("checks") is None:           # an earlier TC-STO-01 record: no settled reading to show
            continue
        for t, v in (res.get("targets") or {}).items():
            if v.get("index") and v.get("bytes") is not None:
                out[v["index"]] = {"bytes": v["bytes"], "read_at": res.get("read_at"), "settled": v.get("settled")}
    return out


def _store_cell(rec, ix, d) -> str:
    """The store of one index: the TC-STO-01 reading when the run has one, the load-end reading beside it only
    where it differs; else the load-end reading, labelled."""
    le = d.get("store_bytes")
    st = (rec.get("settled_store") or {}).get(ix)
    if st:
        out = "%s (TC-STO-01, read %s%s)" % (_gb(st["bytes"]), st.get("read_at") or "",
                                             "" if st.get("settled") else ", not settled")
        if le is not None and le != st["bytes"]:
            out += "; %s %s" % (_gb(le), LOAD_END)
        return escape(out)
    return escape("%s %s" % (_gb(le), LOAD_END)) if le is not None else "n/a"


def run_layout(run_path) -> str | None:
    """The OS-OPT index layout a run created its indices with (D-164): the one the load unit's pre-load check
    recorded, else the run env's (osmapping.env_layout: `os_attr_layout`, or its datasets' manifests); None when the
    run records neither."""
    from .. import osmapping
    a = _unit(run_path, "TC-ING-01-os")
    pre = _rj(os.path.join(a, "preload-check.json"), {}) if a else {}
    if (pre or {}).get("layout") in osmapping.LAYOUTS:
        return pre["layout"]
    env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
    try:
        lay = osmapping.env_layout(env)
    except RuntimeError:
        return None
    return lay if lay in osmapping.LAYOUTS else None


def _flat(d, pre=""):
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict):
            out.update(_flat(v, pre + k + "."))
        else:
            out[pre + k] = v
    return out


def _template_name(index, layout="typed"):
    """The repo index file (under schemas/opensearch) an index of `layout` was created from (D-164)."""
    return ("legacy/" if layout == "legacy" else "") + re.sub(r"-r\d+$", "", index) + "-index.json"


def _fields(mapping) -> dict:
    """{dotted field path: its mapping parameters}, the same for a dotted name and for nested `properties`."""
    out = {}

    def walk(props, pre):
        for k, v in (props or {}).items():
            p = pre + k
            if not isinstance(v, dict):
                continue
            params = {a: b for a, b in v.items() if a != "properties"}
            if params:
                out[p] = params
            walk(v.get("properties"), p + ".")
    walk((mapping or {}).get("properties"), "")
    return out


def _setting_keys(st) -> dict:
    return {re.sub(r"^index\.", "", k): v for k, v in _flat(st or {}).items()}


def _same(a, b) -> bool:
    return str(a).lower() == str(b).lower() if not isinstance(a, (list, dict)) else (
        json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True))


def _is_spans_index(index, spans) -> bool:
    """D-382: the index is the run's Improved spans index: the layout's name, else the run's spans name."""
    if spans.get("name"):
        return index == spans["name"]
    return re.sub(r"-r\d+$", "", index) == "obench-spans"


def _w2_diff(index, live, repo_root, w2, lock) -> dict:
    """D-400: the W2 index against the body TC-ING-01 sent: w2schema.os_body() with the run's cache policy; a run
    that recorded another sha256 for the W2 file gets `other_version`, as a W1 index does (D-248, D-251)."""
    import hashlib
    from .. import w2schema
    d = w2schema.os_body()
    d["settings"].update((w2 or {}).get("create_settings") or {})
    rel = "w2/obench-w2-index.json"
    rec = ((lock or {}).get("schema_files") or {}).get("opensearch/" + rel)
    other = rec if rec and hashlib.sha256(w2schema.os_file_text().encode("utf-8")).hexdigest() != rec else None
    ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
    changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
    return _diff_rest(d, live, "w2", rel, changed, sorted(k for k in ls if k not in ts), other)


def template_diff(index, live, repo_root, layout, lock=None, daily=None, spans=None, w2=None) -> dict:
    """Live index against the repo index file it was created from: the file of the run's index layout (`typed` or
    `legacy`, D-164; no file, `template` None, when the layout is unknown). settings_changed / mapping_diff: what the
    file sets with another value live, or that is missing live (key -> (file, live)). settings_added / mapping_added:
    what the service set on its own, for the record. `lock` (the run's versions.lock.json): when the run recorded
    another sha256 for the file than this tree's (D-248, D-251), `other_version` holds the recorded hash and the
    differences are against this tree's file, not the one the index was created from."""
    if w2 is not None and re.match(r"^obench-w2-", index):
        return _w2_diff(index, live, repo_root, w2, lock)                  # D-400: the W2 index of a W2 run
    if layout not in ("typed", "legacy"):
        return {"template": None, "layout": layout}
    if spans and _is_spans_index(index, spans):
        # D-382: the Improved (or improved-np) spans index against its own file
        from .. import osspans
        d = osspans.body(index, spans["layout"])
        ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
        changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
        return _diff_rest(d, live, layout, osspans.index_file(spans["layout"]), changed,
                          sorted(k for k in ls if k not in ts), None)
    fp = os.path.join(repo_root, "schemas", "opensearch", _template_name(index, layout))
    d = _rj(fp)
    if daily and daily.get("layout") in ("ch-exact", "ch-exact-np", "ch-exact-gen"):
        # D-367, D-375: the ch-exact logs index against its own file
        from .. import oslayout
        if index == daily.get("name"):
            d = oslayout.chexact_body(index, daily["layout"])
            ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
            changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
            return _diff_rest(d, live, layout, oslayout.index_file(daily["layout"]), changed,
                              sorted(k for k in ls if k not in ts), None)
    elif daily and daily.get("name"):
        # D-299: a day index against the template's body, the write index against its own (oslayout)
        from .. import oslayout
        lg, e = daily["name"], {"os_attr_layout": layout}
        if index == oslayout.object_names(lg)["write"]:
            d = dict(oslayout.daily_index_body(e, lg), settings=oslayout.write_index_settings(e, lg))
            label = "daily/obench-logs-ch-exact-write.json over the template"
        elif oslayout.is_day_index(index, lg):
            d, label = oslayout.daily_index_body(e, lg), "daily/obench-logs-ch-exact-template.json"
        else:
            label = None
        if label:
            fp = os.path.join(repo_root, "schemas", "opensearch", _template_name("obench-logs", layout))
            ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
            changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
            return _diff_rest(d, live, layout, label, changed, sorted(k for k in ls if k not in ts), None)
    if not d:
        return {"template": None, "layout": layout}
    rec = ((lock or {}).get("schema_files") or {}).get("opensearch/" + _template_name(index, layout))
    other = None
    if rec:
        import hashlib
        with open(fp, "rb") as f:
            other = rec if hashlib.sha256(f.read()).hexdigest() != rec else None
    ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
    changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
    added = sorted(k for k in ls if k not in ts)
    return _diff_rest(d, live, layout, _template_name(index, layout), changed, added, other)


def _templated(d, path, params) -> bool:
    """D-394, D-402: a live field the file does not list that its dynamic templates map as G-22 reads them: the type
    G-22's rule gives the path (the string template's keyword, D-164), the parameters of that template, and the
    `index` and `doc_values` defaults the template leaves out (oscomposite.field_default_problems)."""
    from .. import oscomposite, osmapping
    want = osmapping.rule(path, d)
    if want is None or str(want) != str(params.get("type")):
        return False
    rule = osmapping._template_params(path, d) or {}
    if not all(_same(v, params.get(k)) for k, v in rule.items()):
        return False
    return not oscomposite.field_default_problems(path, rule, params)


def _diff_rest(d, live, layout, name, changed, added, other) -> dict:
    tf, lf = _fields(d.get("mappings")), _fields(live.get("mapping"))
    mdiff, madd = {}, []
    templated = 0
    for f in sorted(set(tf) | set(lf)):
        a, b = tf.get(f), lf.get(f)
        if a is None and b is not None and _templated(d, f, b):
            templated += 1                       # D-394: added by a dynamic template of the file, as G-22 allows
            continue
        if a is None or b is None:
            mdiff[f] = (a, b)
            continue
        for p, v in a.items():
            if p == "type" and v == "object" and b.get(p) is None:
                continue                         # D-394: a live object node leaves its type implicit
            if p in ("index", "doc_values") and str(v).lower() == "true" and b.get(p) is None:
                continue                         # D-399: the live mapping leaves a true default out, as G-22 reads it
            if not _same(v, b.get(p)):
                mdiff["%s.%s" % (f, p)] = (v, b.get(p))
        madd += ["%s.%s=%s" % (f, p, json.dumps(v)) for p, v in b.items() if p not in a]
    tl = {k: v for k, v in (d.get("mappings") or {}).items() if k != "properties"}
    ll = {k: v for k, v in (live.get("mapping") or {}).items() if k != "properties"}
    for k in set(tl) | set(ll):
        if not _same(tl.get(k), ll.get(k)):
            mdiff[k] = (tl.get(k), ll.get(k))
    out = {"template": name, "layout": layout, "settings_changed": changed,
           "settings_added": added, "mapping_diff": mdiff, "mapping_added": madd}
    if templated:
        out["mapping_templated"] = templated
    if other:
        out["other_version"] = other
    return out


def _yn(v):
    return "n/a" if v is None else ("yes" if v else "no")


def domain_rows(dom: dict) -> list:
    if dom.get("external"):        # D-171: not described (not in this account); what its owner declared
        return [["external OpenSearch domain", escape(str(dom.get("note") or EXTERNAL_DECLARED))]] + [
            [escape(str(k).replace("_", " ")), escape(str(v))] for k, v in (dom.get("declared") or {}).items()]
    dn, m, e = dom.get("data_nodes") or {}, dom.get("masters") or {}, dom.get("ebs") or {}
    return [["domain ARN", "<code>%s</code>" % escape(str(dom.get("arn")))],
            ["engine / service software", "%s / <b>%s</b>" % (escape(str(dom.get("engine_version"))),
                                                               escape(str(dom.get("service_software"))))],
            ["data nodes", "%s x %s" % (dn.get("count"), escape(str(dn.get("instance_type"))))],
            ["dedicated masters", "%s x %s" % (m.get("count"), escape(str(m.get("instance_type")))) if m else "none"],
            ["storage per data node", "%s %s GB, %s IOPS, %s MiB/s" % (escape(str(e.get("type"))), e.get("gb"),
                                                                       e.get("iops"), e.get("throughput"))],
            ["zone awareness / Multi-AZ standby / warm", "%s / %s / %s" % (
                _yn(dom.get("zone_awareness")), _yn(dom.get("multi_az_standby")), _yn(dom.get("warm")))],
            ["encryption at rest / node to node", "%s / %s" % (_yn(dom.get("encryption_at_rest")),
                                                               _yn(dom.get("node_to_node_encryption")))],
            ["HTTPS / TLS policy", "%s / %s" % (_yn(dom.get("enforce_https")), escape(str(dom.get("tls_policy"))))],
            ["fine-grained access control", _yn(dom.get("fine_grained_access"))],
            ["advanced options", "<code>%s</code>" % escape(json.dumps(dom.get("advanced_options") or {},
                                                                        sort_keys=True))],
            ["automatic software update / blue-green on latest", "%s / %s" % (
                _yn(dom.get("auto_software_update")), _yn(dom.get("blue_green_latest_software")))]]


def _side(v):
    """D-290: one side of a settings or mapping mismatch: "absent" where that side has no such entry (never None)."""
    return "absent" if v is None else v


def _live_index_rows(rec, repo_root, rnd=None, lock=None):
    rows, diffs = [], {}
    for ix, d in sorted((rec.get("indices") or {}).items()):
        st = d.get("settings") or {}
        srt = st.get("sort") or {}
        td = template_diff(ix, d, repo_root, rec.get("layout"), lock, rec.get("logs_layout"),
                           rec.get("spans_layout"), rec.get("w2"))                      # the run's layouts
        diffs[ix] = td
        same = td.get("template") and not td["settings_changed"] and not td["mapping_diff"]
        if td.get("other_version"):       # D-248, D-251: created from another version of the file; no mismatch is claimed
            rows.append(([escape(str(rnd))] if rnd is not None else []) + [
                "<code>%s</code>" % escape(ix), fmt(d.get("docs")), "%s / %s" % (d.get("primaries"), d.get("replicas")),
                _store_cell(rec, ix, d),
                escape(", ".join("%s %s" % x for x in zip(srt.get("field") or [], srt.get("order") or [])) or "none"),
                escape(str((st.get("composite") or {}).get("primary_data_format") or "n/a")),
                len((d.get("mapping") or {}).get("properties") or {}),
                (status_span("mismatch") + " " if td["mapping_diff"] else "") +   # the mappings did not change
                escape("created from another version of %s (sha256 %s recorded)%s" % (
                    td["template"], td["other_version"][:12], (": against this tree's file, " + "; ".join(
                        ["%s: file %s, live %s" % (k, _side(a), _side(b))
                         for k, (a, b) in td["settings_changed"].items()]
                        + ["mapping %s: file %s, live %s" % (k, _side(a), _side(b)) for k, (a, b) in
                           list(td["mapping_diff"].items())[:5]])) if not same else ""))])
            continue
        rows.append(([escape(str(rnd))] if rnd is not None else []) + [
            "<code>%s</code>" % escape(ix), fmt(d.get("docs")), "%s / %s" % (d.get("primaries"), d.get("replicas")),
            _store_cell(rec, ix, d),
            escape(", ".join("%s %s" % x for x in zip(srt.get("field") or [], srt.get("order") or [])) or "none"),
            escape(str((st.get("composite") or {}).get("primary_data_format") or "n/a")),
            len((d.get("mapping") or {}).get("properties") or {}),
            status_span("match" if same else "mismatch") + (
                "" if same else " " + escape("; ".join(
                    ["%s: file %s, live %s" % (k, _side(a), _side(b))
                     for k, (a, b) in td.get("settings_changed", {}).items()]
                    + ["mapping %s: file %s, live %s" % (k, _side(a), _side(b)) for k, (a, b) in
                       list(td.get("mapping_diff", {}).items())[:5]]) or (
                    "no template file" if td.get("layout") else "the run records no index layout")))])
    return rows, diffs


LIVE_NOTE = ('<p class="note">Read from the domain right after the OS-OPT load of the round (<code>describe-domain'
             '</code>, <code>_cat/indices</code>, <code>_settings</code>, <code>_mapping</code>). The ARN is shown as '
             'recorded (runs recorded before D-191 show <code>&lt;account&gt;</code>). "template" compares each live index with the repo file it '
             'was created from: every setting and mapping field the file sets must be live with the same value. '
             'Settings the service adds on its own (data format, remote store, replication type) are listed under '
             'each index, not counted as a difference.</p>')
LIVE_HEAD = ["index", "docs", "primaries / replicas", "store", "index sort", "primary format", "top-level fields",
             "template"]


def _live_raw(rec, diffs):
    out = []
    for ix, d in sorted((rec.get("indices") or {}).items()):
        added = (diffs.get(ix) or {}).get("settings_added") or []
        # D-274: the placement check's own setting, set only on an index whose shards were uneven at creation
        mine = [k for k in added if k.endswith("routing.allocation.total_shards_per_node")]
        added = [k for k in added if k not in mine]
        madd = (diffs.get(ix) or {}).get("mapping_added") or []
        who = ("not in this tree's file (the index was created from another version of it)"
               if (diffs.get(ix) or {}).get("other_version") else "the service added")
        out.append("<h4>%s</h4><p class=\"note\">Settings %s: %s.%s Mapping parameters %s: %s.</p><pre>%s</pre>"
                   "<pre>%s</pre>" % (
            escape(ix), who, escape(", ".join(added) or "none"),
            (" Set by the shard placement check (D-274): %s." % escape(", ".join(mine))) if mine else "", who,
            escape(", ".join(madd) or "none"),
            escape("settings = " + json.dumps(d.get("settings") or {}, indent=1, sort_keys=True)),
            escape("mapping = " + json.dumps(d.get("mapping") or {}, indent=1, sort_keys=True))))
    return ("<details><summary><b>Live index settings and mappings</b> (as the domain returned them)</summary>"
            + "".join(out) + "</details>")


def os_live_html(rec, repo_root, lock=None) -> str:
    if not rec or not rec.get("domain"):
        return ('<p class="note">No live OS-OPT capture in this run%s (runs before D-120 have none).</p>'
                % ((": " + escape(str(rec.get("error")))) if rec and rec.get("error") else ""))
    rows, diffs = _live_index_rows(rec, repo_root, lock=lock)
    return (LIVE_NOTE + table(["", ""], domain_rows(rec["domain"])) + table(LIVE_HEAD, rows)
            + _live_raw(rec, diffs) + _captured(rec))


def _captured(rec, rid=None):
    return '<p class="note">%sCaptured %s%s.</p>' % (escape(rid) + ": " if rid else "", escape(str(rec.get("captured_at"))),
                                                    ", " + escape(str(rec["note"])) if rec.get("note") else "")


def _live_sig(rec):
    """What must match across rounds: the domain configuration without its name and ARN, and each index's settings
    and mapping without the round suffix of its name."""
    dom = {k: v for k, v in (rec.get("domain") or {}).items() if k not in ("arn", "domain_name",
                                                                          "vpc_availability_zones")}
    ix = {re.sub(r"-r\d+$", "", k): {"settings": v.get("settings"), "mapping": v.get("mapping")}
          for k, v in (rec.get("indices") or {}).items()}
    return json.dumps({"domain": dom, "indices": ix}, sort_keys=True)


def capture_rows(have: list) -> list:
    """The capture table's row of each round: run, domain ARN, service software, AZ. D-260: a value the capture
    holds none of (an external domain's ARN and service software) reads "not recorded", not "None"."""
    def rec(v, code=False):
        return "not recorded" if v is None else ("<code>%s</code>" % escape(str(v)) if code else escape(str(v)))
    return [[escape(rid), rec(r["domain"].get("arn"), True), rec(r["domain"].get("service_software")),
             escape(", ".join(r["domain"].get("vpc_availability_zones") or []))] for rid, r in have]


def os_live_campaign_html(infos, repo_root) -> str:
    recs = [(i["id"], os_live(i["path"])) for i in infos]
    locks = {i["id"]: _rj(os.path.join(i["path"], "versions.lock.json"), {}) or {} for i in infos}
    have = [(rid, r) for rid, r in recs if r.get("domain")]
    if not have:
        return os_live_html({}, repo_root)
    sigs = {_live_sig(r) for _, r in have}
    note = ("Every round with a capture (%d of %d) had the same domain configuration and the same index settings and "
            "mappings." % (len(have), len(recs)) if len(sigs) == 1
            else "<b>The rounds' domains or indices differ</b>: compare the rows below.")
    drows = capture_rows(have)
    drows += [[escape(rid), "not captured", "", ""] for rid, r in recs if not r.get("domain")]
    irows = []
    for rid, r in have:
        irows += _live_index_rows(r, repo_root, rid, lock=locks.get(rid))[0]
    _, diffs = _live_index_rows(have[0][1], repo_root, lock=locks.get(have[0][0]))
    return (LIVE_NOTE + '<p><b>%s</b></p>' % note
            + table(["round run", "domain ARN", "service software", "AZ"], drows)
            + "<h4>Domain configuration (%s)</h4>" % escape(have[0][0]) + table(["", ""], domain_rows(have[0][1]["domain"]))
            + table(["round run"] + LIVE_HEAD, irows) + _live_raw(have[0][1], diffs)
            + "".join(_captured(r, rid) for rid, r in have))


# ------------------------------------------------------------------ sections

def collect(run_path) -> dict:
    env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
    lock = _rj(os.path.join(run_path, "versions.lock.json"), {}) or {}
    v = versions(run_path)
    return {"path": run_path, "id": os.path.basename(run_path.rstrip("/")), "env": env, "lock": lock,
            "versions": v, "audits": audits(run_path), "datasets": datasets(run_path, env, lock),
            "identity": osident.identity(run_path, env, v),                       # D-188
            "cluster_settings": clustersettings.run_record(run_path),             # D-271
            "shard_placement": shardplacement.run_record(run_path),              # D-274
            "logs_layout": _logs_layout(run_path),                               # D-299
            "caches": _caches(run_path)}                                         # D-317


def _caches(run_path):
    from .caches import run_record
    return run_record(run_path)


def _logs_layout(run_path):
    from .logslayout import run_record
    return run_record(run_path)


def versions_rows(info) -> list:
    v, env = info["versions"], info["env"]
    o, c = env.get("os") or {}, env.get("ch") or {}
    if o.get("external"):
        osrow = ["OS-OPT", "external OpenSearch domain (D-171), version number <b>%s</b>, build %s (GET /); pinned %s; "
                 "service software and update state not readable (the domain is not in this account)" % (
                     escape(str(v.get("os_version_number"))), escape(str(v.get("os_build_hash") or "n/a")[:12]),
                     escape(str(o.get("version_pin")))) ]
    else:
        osrow = None
    from ..swupdate import report_note
    ssw = v.get("os_service_software") or (o.get("service_software") or {}).get("CurrentVersion")
    return [osrow or ["OS-OPT", "Amazon OpenSearch Service, %s (version number %s), service software <b>%s</b>%s, %s "
                      "engine" % (escape(str(v.get("os_engine_version") or o.get("engine_version"))),
                                  escape(str(v.get("os_version_number"))), escape(str(ssw)),
                                  escape(report_note(o, ssw)),                     # D-344: an update of the domain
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
    return (osident.html({info["id"]: info["identity"]})
            + table(["system", "version"], versions_rows(info))
            + "<h3>Hardware</h3>" + table(["role", "instances", "CPU and memory", "storage", "notes"],
                                          hardware_rows(info["env"], info["audits"]))
            + table(["", ""], placement_rows(info))
            + "<h3>Data</h3>" + dataset_html(info["datasets"])
            + _layout_html({info["id"]: info.get("logs_layout")})
            + _caches_html({info["id"]: info.get("caches")})
            + '<p class="note">The schemas, the G-03 row check and the live tables and indices are in the section '
            '<a href="#schemas">Schemas</a>.</p>')


def _caches_html(recs: dict) -> str:
    """D-317: the cache block ("" for runs before it)."""
    from .caches import html as chtml
    body = chtml(recs)
    return ("<h3>Caches</h3>" + body) if body else ""


def _layout_html(recs: dict) -> str:
    """D-299: the OpenSearch logs layout block ("" for runs before it)."""
    from .logslayout import html as lhtml
    body = lhtml({k: v for k, v in recs.items() if v})
    return ("<h3>OpenSearch logs layout</h3>" + body) if body else ""


def campaign_section(run_paths, repo_root) -> tuple:
    """(html, doc) for the merged report: versions and hardware per round (they must match; a difference is shown),
    then the data and schema once."""
    infos = [collect(p) for p in run_paths]
    if not infos:
        return "", {}
    vr, hw, ec2 = [], [], []
    hosts = {i["id"]: ec2_hosts(i["env"]) for i in infos}
    for i in infos:
        for r in versions_rows(i):
            vr.append([escape(i["id"])] + r)
        for r in hardware_rows(i["env"], i["audits"]):
            hw.append([escape(i["id"]), escape(str(i["env"].get("az_id")))] + r)
        ec2 += ec2_rows(i["id"], hosts[i["id"]])
    same_v = len({json.dumps({k: i["versions"].get(k) for k in ("os_service_software", "ch_versions", "ch_git_hashes")},
                             sort_keys=True) for i in infos}) == 1
    ds = {}
    for i in infos:
        for t, d in i["datasets"].items():
            ds.setdefault(t, d)
    html = (osident.html({i["id"]: i["identity"] for i in infos}, "<h3>Identity per round</h3>")     # D-188
            + '<p class="note">%s</p>' % ("Every round ran the same OS-OPT service software and the same ClickHouse "
                                       "build." if same_v else "<b>The rounds ran different versions</b>: see below.")
            + table(["round run", "system", "version"], vr)
            + "<h3>Hardware per round</h3>" + table(["round run", "AZ ID", "role", "instances", "CPU and memory",
                                                     "storage", "notes"], hw)
            + ec2_html(ec2)
            + table(["", ""], placement_rows(infos[0]))
            + "<h3>Data</h3>" + dataset_html(ds, {i["id"]: (i["datasets"].get(t) or {}).get("loaded_pods") or {}
                                                  for i in infos for t in list(i["datasets"])[:1]})
            + _layout_html({i["id"]: i.get("logs_layout") for i in infos})
            + _caches_html({i["id"]: i.get("caches") for i in infos})
            + '<p class="note">The schemas, the G-03 row check and the live tables and indices are in the section '
            '<a href="#schemas">Schemas</a>.</p>')
    doc = {"versions": {i["id"]: i["versions"] for i in infos}, "same_versions": same_v, "datasets": ds,
           "hardware": {i["id"]: {k: i["env"].get(k) for k in ("os", "ch", "clients", "topology", "region", "az_id",
                                                                "ami", "client_spec")} for i in infos},
           "os_live": {i["id"]: os_live(i["path"]) for i in infos},
           "ec2_hosts": hosts, "os_identity": {i["id"]: i["identity"] for i in infos},
           "os_cluster_settings": {i["id"]: i["cluster_settings"] for i in infos},              # D-271
           "os_shard_placement": {i["id"]: i["shard_placement"] for i in infos}}                # D-274
    lay = {i["id"]: i["logs_layout"] for i in infos if i.get("logs_layout")}
    if lay:
        doc["os_logs_layout"] = lay                                                            # D-299
    cc = {i["id"]: i["caches"] for i in infos if i.get("caches")}
    if cc:
        doc["caches"] = cc                                                                     # D-317
    return html, doc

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
            # D-125 (P0-18): the generator's pool of pod names is a setting; the loaded tables hold fewer distinct ones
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


# Why the CH and OS-OPT layouts look different although they hold the same rows (D-15, D-29, D-38, D-88, D-100,
# D-102, D-103). Shown above the schema tables so a reader does not take the naming and type differences for a
# difference in the data.
SCHEMA_WHY = (
    '<h4>Why the two schemas look different</h4>'
    '<p class="note">Both systems hold the same rows with the same values: every ClickHouse column has exactly one '
    'OS-OPT field, and gate G-03 checks after every load that both hold the row count and the content checksums of '
    'the dataset manifest. What differs is how each product names, types and indexes those values. Each side uses '
    'the layout its own documentation recommends for OpenTelemetry data, with the smallest changes needed to run the '
    'same queries on both.</p><ul class="note">'
    '<li><b>Field names.</b> ClickHouse uses the column names of the OpenTelemetry Collector ClickHouse exporter '
    '(<code>ServiceName</code>, <code>Timestamp</code>), the layout its users get by default (D-15, D-88). OS-OPT '
    'uses the AWS-documented OTel index templates, whose fields are dotted (<code>service.name</code>). On the build '
    'under test an index sort on a dotted field failed primaries during bulk load, so the same template settings '
    'are used with underscore names (<code>service_name</code>) (D-15). The verbatim AWS templates are re-tested '
    'every run (G-15). Only the names differ; the table below maps each column to its field.</li>'
    '<li><b>Types.</b> The two type systems have no common vocabulary. Each value gets the type that holds it '
    'exactly on its side (same precision, same range); the "why" column of the mapping table gives the reason per '
    'pair. Timestamps are nanosecond on both (D-29).</li>'
    '<li><b>Field count.</b> Both tables have the same number of top-level columns and fields: 23 for logs and 24 '
    'for spans. Span events are one ClickHouse column (<code>Events</code>, an array of tuples with time, name and '
    'attributes) and one OS-OPT <code>nested</code> object (<code>events</code>) with the same three subfields. '
    'The OS-OPT table lists those three subfields under <code>events</code>.</li>'
    '<li><b>Sort order and partitions.</b> Both sort the logs by service, then time (CH <code>ORDER BY</code>, '
    'OS-OPT <code>index.sort</code>), because most queries filter one service over a time range (D-88). The time '
    'direction differs (CH ascending, OS-OPT descending as in the AWS template); it changes only the on-disk order. '
    'ClickHouse also partitions by day; an OpenSearch index has no partitions, and it skips data by the index sort '
    'and its per-segment time ranges instead.</li>'
    '<li><b>Indexes.</b> OS-OPT indexes every field without being asked (an inverted index, plus column values for '
    'aggregations); <code>body</code> is a <code>text</code> field, split into words. ClickHouse indexes only the '
    'sort key and the indexes listed under each table: a word index on <code>lower(Body)</code> and on trace ids and '
    'attribute maps, as the exporter creates them on ClickHouse 26.2 and later (D-88). Full-text queries on both '
    'sides read an index; gate G-19 checks this for ClickHouse before every timed run. No Parquet bloom filter on '
    'OS-OPT: the Optimized engine does not support it (D-102).</li>'
    '<li><b>Attribute maps.</b> CH <code>Map</code> columns and OS-OPT <code>flat_object</code> fields hold the same '
    'key-value attributes. No timed query filters, groups or sorts on them; queries use the promoted top-level '
    'columns, so the partial <code>flat_object</code> support on OS-OPT does not enter the timings (D-103).</li>'
    '<li><b>Two more OS-OPT log indexes.</b> The OTel Logs Benchmark Query Set (PPL) v1.2 runs as written, on the '
    'mapping it specifies (<code>obench-qlogs</code>, with <code>@timestamp</code> and dotted names, no index sort), '
    'loaded from the same logs (D-38). <code>obench-qlogs-tpl</code> is the same mapping with the AWS template\'s '
    'settings, timed as an unscored addendum (D-100). ClickHouse serves that query set from <code>otel_logs</code>.'
    '</li></ul>')

_NAME_EXCEPT = {"LogType": "logtype", "Duration": "duration_ns", "Events": "events"}


def _snake(name):
    return _NAME_EXCEPT.get(name) or re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _why_type(ch, os_t, col):
    if col == "Body":
        return ("OS-OPT splits <code>text</code> into words in its inverted index; CH stores the string as is and "
                "keeps a word index on <code>lower(Body)</code>")
    if ch.startswith("DateTime64(9"):
        return "the same nanosecond precision on both (D-29)"
    if ch.startswith("Map"):
        return "key-value attributes; no timed query reads a key (D-103)"
    if "LowCardinality" in ch and "low_cardinality" in os_t:
        return "both store a dictionary of the few distinct values; exact match only"
    if "LowCardinality" in ch:
        return ("an exact-match string on both; CH dictionary-encodes it, OS-OPT keeps a plain keyword without "
                "low_cardinality")
    if ch.startswith("String") and os_t.startswith("keyword"):
        return "an exact-value string (ids, names), matched whole and not split into words"
    if ch.startswith("Array(Tuple"):
        return "span events: one CH array column, one OS-OPT nested object with three leaf fields"
    if re.match(r"(Nullable\()?U?Int", ch):
        return (("OpenSearch has no unsigned integer types; the values fit in the signed type" if "UInt" in ch
                 else "the same signed integer range")
                + ("; every OS-OPT field may be missing, CH marks it with Nullable" if "Nullable" in ch else ""))
    if "Nullable" in ch:
        return "every OS-OPT field may be missing; CH marks it with Nullable"
    return ""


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


def _mapping_rows(cols, os_flat):
    osd = dict(os_flat)
    rows = []
    for col, typ in cols:
        f = _snake(col)
        if f in osd:
            ot = osd[f]
        else:
            leaves = sorted(k for k in osd if k.startswith(f + "."))
            ot = ", ".join("%s %s" % (k, osd[k]) for k in leaves) if leaves else ""
            f = f + ".*" if leaves else "(none)"
        rows.append([escape(col), escape(typ), escape(f), escape(ot), _why_type(typ, ot, col)])
    return rows


def _name_rule(col, f, leaves):
    if leaves:
        return "one object, same subfields"
    if col in _NAME_EXCEPT:
        return "renamed"
    return "snake_case"


def _sbs(cols, os_flat, chn, osn):
    """Side-by-side table: each CH column on the left, its OS-OPT field on the right, the pairing in the middle.
    Returns (html, matched, only_ch, only_os)."""
    osd = dict(os_flat)
    top = [k for k, _ in os_flat if "." not in k]
    used, rows = set(), []
    for col, typ, f, ot, why in _mapping_rows(cols, os_flat):
        base = f[:-2] if f.endswith(".*") else f
        ok = f != "(none)"
        if ok:
            used.add(base)
        subs = sorted(k for k in osd if k.startswith(base + "."))
        leaves = f.endswith(".*") or bool(subs)
        if subs and f in osd:
            ot = "%s<br>%s" % (ot, "<br>".join("<code>%s</code> %s" % (escape(k), escape(osd[k])) for k in subs))
        rows.append('<tr><td><code>%s</code></td><td>%s</td><td class="pair">%s<br><span class="note">%s</span></td>'
                    '<td><code>%s</code></td><td>%s</td><td class="note">%s</td></tr>' % (
                        col, typ, status_span("match" if ok else "mismatch"),
                        _name_rule(col, base, leaves) if ok else "no field", base if ok else "(none)", ot or "",
                        why))
    only_os = [k for k in top if k not in used]
    for k in only_os:
        rows.append('<tr><td>(none)</td><td></td><td class="pair">%s</td><td><code>%s</code></td><td>%s</td>'
                    '<td></td></tr>' % (status_span("mismatch"), escape(k), escape(osd[k])))
    matched = len(used)
    only_ch = len(cols) - matched
    head = ('<table class="sbs"><tr><th colspan="2" class="ch">ClickHouse <code>%s</code></th><th></th>'
            '<th colspan="2" class="os">OS-OPT <code>%s</code></th><th></th></tr>'
            '<tr><th>column</th><th>type</th><th class="pair">pair</th><th>field</th><th>type</th>'
            '<th>why the types differ</th></tr>' % (escape(chn), escape(osn)))
    return head + "".join(rows) + "</table>", matched, only_ch, len(only_os)


def _layout_rows(ch_keys, ch_idx, os_doc, os_flat, ncols):
    st = os_doc.get("settings") or {}
    st = st.get("index", st) if isinstance(st.get("index"), dict) else st
    fld = st.get("index.sort.field") or st.get("sort.field") or []
    order = st.get("index.sort.order") or st.get("sort.order") or []
    sort = ", ".join("%s %s" % (f, o) for f, o in zip(fld, order + [""] * len(fld))) or "none"
    body = dict(os_flat).get("body")
    text_ch = ["%s on %s" % tuple(i.split(" ")[:2]) for i in ch_idx if "body" in i.split(" TYPE")[0].lower()]
    top = sum(1 for k, _ in os_flat if "." not in k)
    rows = [["top-level columns / fields", "%d" % ncols, "%d" % top,
             status_span("match" if ncols == top else "mismatch")],
            ["sort key", "<code>%s</code>" % escape(ch_keys.get("ORDER BY") or ""), "<code>%s</code>" % escape(sort),
             "same keys; time direction may differ (on-disk order only)"],
            ["partitions", "<code>%s</code>" % escape(ch_keys.get("PARTITION BY") or "none"),
             "none (an index has no partitions)", "OS-OPT skips data by index sort and segment time ranges"]]
    if text_ch or body:
        rows.append(["full-text index on body", escape("; ".join(text_ch)) or "none",
                     "<code>body</code> %s" % escape(body) if body else "n/a", "both read an index (G-19 checks CH)"])
    return rows


_CHECK = {"count": "rows", "sum_rid_mod_p": "sum(row_id mod p)", "sum_rid7919_mod_p": "sum(row_id*7919 mod p)",
          "sum_body_chars": "sum(body characters)", "sum_duration_mod_p": "sum(duration mod p)"}


def _load_check(run_path, system):
    a = _unit(run_path, "TC-ING-01-" + system)
    return (_rj(os.path.join(a, "load-check.json"), {}) or {}).get("targets") or {} if a else {}


def identity_rows(run_path, ds=None, rnd=None) -> list:
    """G-03 side by side: per data set and check, the manifest value, the value each system computed itself after the
    load, and whether all three agree. Empty when the run has no load-check records."""
    ch, os_ = _load_check(run_path, "ch"), _load_check(run_path, "os")
    if not ch and not os_:
        return []
    exp_all = {}
    for d in (ds or {}).values():
        exp_all = d.get("checksums") or exp_all
    rows = []
    for t in [t for t in ("logs", "spans", "qlogs") if t in ch or t in os_]:
        sig = "spans" if t == "spans" else "logs"
        exp = exp_all.get(sig) or {}
        ce, oe = (ch.get(t) or {}).get("engine") or {}, (os_.get(t) or {}).get("engine") or {}
        for k in [k for k in _CHECK if k in ce or k in oe or k in exp]:
            cv = ce.get(k) if t in ch else None
            ov = oe.get(k)
            vals = [v for v in (cv, ov) if v is not None]
            # with the manifest value at hand each value is compared; without it the recorded G-03 verdict decides
            ok = bool(vals) and len(set(vals + ([exp[k]] if k in exp else []))) == 1 and (k in exp or all(
                (x.get(t) or {}).get("equal", True) for x in (ch, os_) if t in x))
            rows.append(([escape(str(rnd))] if rnd is not None else []) + [
                escape(t), _CHECK[k], fmt(exp.get(k)) if k in exp else "n/a",
                fmt(cv) if t in ch else '<span class="note">served from otel_logs</span>', fmt(ov),
                status_span("match" if ok else "mismatch")])
    return rows


IDENTITY_NOTE = (
    '<p class="note">After each load, each system computes these values over everything it holds, with one query of '
    'its own (CH SQL, OS-OPT PPL); p = 1,000,003. Gate G-03 passes only when both equal the dataset manifest. A lost '
    'or duplicated row changes the row count and the sums; a changed body or duration changes the last sum. '
    '<code>qlogs</code> is the extra OS-OPT index for the PPL query set, loaded from the same logs.</p>')


def identity_html(rows, merged=False) -> str:
    if not rows:
        return '<p class="note">No load-check records in this run (G-03 values not shown).</p>'
    q = ""
    try:
        from ..loaders.ch_insert import identity_sql
        from ..loaders.os_bulk import identity_ppl
        q = ("<details><summary>Exact queries</summary><pre>%s\n%s</pre><pre>%s\n%s</pre></details>" % tuple(
            escape(x) for x in (identity_sql("<db>", "logs"), identity_sql("<db>", "spans"),
                                identity_ppl("obench-logs", "logs"), identity_ppl("obench-spans", "spans"))))
    except Exception:                       # the report can be built without the loader dependencies
        pass
    bad = sum(1 for r in rows if "mismatch" in r[-1])
    head = ["round run"] if merged else []
    return ('<p><b>%s</b></p>' % ("All %d values match on both systems and the manifest." % len(rows) if not bad
                                  else "%d of %d values differ." % (bad, len(rows)))
            + IDENTITY_NOTE + table(head + ["data", "check", "manifest", "CH", "OS-OPT", ""], rows) + q)


def schema_html(repo_root, lock) -> str:
    hashes = ((lock.get("ch_schema") or {}).get("files")) or {}
    ch, osx = {}, {}
    for name in ("otel_logs.sql", "otel_spans.sql"):
        try:
            ch[name] = _ch_table(open(os.path.join(repo_root, "schemas", "clickhouse", name), encoding="utf-8").read())
        except OSError:
            pass
    for name in ("obench-logs-index.json", "obench-spans-index.json", "obench-qlogs-index.json",
                 "obench-qlogs-tpl-index.json"):
        d = _rj(os.path.join(repo_root, "schemas", "opensearch", name))
        if d:
            osx[name] = d
    summary, side = [], []
    for chn, osn in (("otel_logs.sql", "obench-logs-index.json"), ("otel_spans.sql", "obench-spans-index.json")):
        if chn in ch and osn in osx:
            cols, idx, keys = ch[chn]
            flat = _os_props(osx[osn])
            html, m, oc, oo = _sbs(cols, flat, chn[:-4], osn[:-11])
            summary.append([escape(chn[:-4]) + " / " + escape(osn[:-11]), len(cols),
                            sum(1 for k, _ in flat if "." not in k), m, oc, oo,
                            status_span("match" if not oc and not oo else "mismatch")])
            side.append("<h4>%s side by side</h4>" % ("Logs" if "logs" in chn else "Spans")
                        + table(["", "ClickHouse", "OS-OPT", ""], _layout_rows(keys, idx, osx[osn], flat, len(cols)))
                        + html)
    raw = []
    for name, (cols, idx, keys) in ch.items():
        raw.append("<h4>ClickHouse %s</h4><p class=\"note\">%d columns; engine %s; partition %s; order by %s; %s. "
                   "Recorded hash %s.</p>" % (escape(name[:-4]), len(cols), escape(keys["ENGINE ="]),
                                              escape(keys["PARTITION BY"]), escape(keys["ORDER BY"]),
                                              escape(keys["SETTINGS"] or "default settings"),
                                              escape(str(hashes.get(name, "n/a"))[:12]))
                   + table(["column", "type"], [[escape(a), escape(b)] for a, b in cols])
                   + (table(["data-skipping / text index"], [[escape(i)] for i in idx]) if idx else ""))
    for name, d in osx.items():
        st = (d.get("settings") or {}).get("index", d.get("settings") or {})
        props = _os_props(d)
        top = sum(1 for a, b in props if "." not in a)
        sub = sum(1 for a, b in props if "." in a)
        raw.append("<h4>OS-OPT %s</h4><p class=\"note\">%d top-level fields%s; index settings %s.</p>" % (
            escape(name[:-11]), top,
            (", plus %d subfields inside object fields, listed under their parent" % sub) if sub else "",
            escape(json.dumps(st, sort_keys=True)[:600])) + table(["field", "type"],
                                                                  [[escape(a), escape(b)] for a, b in props]))
    why = SCHEMA_WHY.replace("<h4>Why the two schemas look different</h4>", "", 1)
    return ('<p class="note">ClickHouse on the left, OS-OPT on the right. Every column is paired with exactly one '
            'field; a column or field without a partner would be listed and marked.</p>'
            + table(["table / index", "CH columns", "OS-OPT fields", "paired", "only CH", "only OS-OPT", ""], summary)
            + "<details><summary><b>Why the two schemas look different</b> (names, types, sort, indexes)</summary>"
            + why + "</details>" + "".join(side)
            + "<details><summary><b>Full schema files</b> (every ClickHouse table and OS-OPT index as loaded)"
            "</summary>" + "".join(raw) + "</details>")


# ------------------------------------------------------------------ D-120: the live OS-OPT domain and indices

def os_live(run_path) -> dict:
    """The os-indices.json the OS-OPT load unit captured ({} when the run predates D-120 or the capture failed)."""
    a = _unit(run_path, "TC-ING-01-os")
    return (_rj(os.path.join(a, "os-indices.json"), {}) or {}) if a else {}


def _flat(d, pre=""):
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, dict):
            out.update(_flat(v, pre + k + "."))
        else:
            out[pre + k] = v
    return out


def _template_name(index):
    return re.sub(r"-r\d+$", "", index) + "-index.json"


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


def template_diff(index, live, repo_root) -> dict:
    """Live index against the repo index file it was created from. settings_changed / mapping_diff: what the file sets
    with another value live, or that is missing live (key -> (file, live)). settings_added / mapping_added: what the
    service set on its own, for the record."""
    d = _rj(os.path.join(repo_root, "schemas", "opensearch", _template_name(index)))
    if not d:
        return {"template": None}
    ts, ls = _setting_keys(d.get("settings")), _setting_keys(live.get("settings"))
    changed = {k: (v, ls.get(k)) for k, v in ts.items() if not _same(v, ls.get(k))}
    added = sorted(k for k in ls if k not in ts)
    tf, lf = _fields(d.get("mappings")), _fields(live.get("mapping"))
    mdiff, madd = {}, []
    for f in sorted(set(tf) | set(lf)):
        a, b = tf.get(f), lf.get(f)
        if a is None or b is None:
            mdiff[f] = (a, b)
            continue
        for p, v in a.items():
            if not _same(v, b.get(p)):
                mdiff["%s.%s" % (f, p)] = (v, b.get(p))
        madd += ["%s.%s=%s" % (f, p, json.dumps(v)) for p, v in b.items() if p not in a]
    tl = {k: v for k, v in (d.get("mappings") or {}).items() if k != "properties"}
    ll = {k: v for k, v in (live.get("mapping") or {}).items() if k != "properties"}
    for k in set(tl) | set(ll):
        if not _same(tl.get(k), ll.get(k)):
            mdiff[k] = (tl.get(k), ll.get(k))
    return {"template": _template_name(index), "settings_changed": changed, "settings_added": added,
            "mapping_diff": mdiff, "mapping_added": madd}


def _yn(v):
    return "n/a" if v is None else ("yes" if v else "no")


def domain_rows(dom: dict) -> list:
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


def _live_index_rows(rec, repo_root, rnd=None):
    rows, diffs = [], {}
    for ix, d in sorted((rec.get("indices") or {}).items()):
        st = d.get("settings") or {}
        srt = st.get("sort") or {}
        td = template_diff(ix, d, repo_root)
        diffs[ix] = td
        same = td.get("template") and not td["settings_changed"] and not td["mapping_diff"]
        rows.append(([escape(str(rnd))] if rnd is not None else []) + [
            "<code>%s</code>" % escape(ix), fmt(d.get("docs")), "%s / %s" % (d.get("primaries"), d.get("replicas")),
            _gb(d.get("store_bytes")) if d.get("store_bytes") is not None else "n/a",
            escape(", ".join("%s %s" % x for x in zip(srt.get("field") or [], srt.get("order") or [])) or "none"),
            escape(str((st.get("composite") or {}).get("primary_data_format") or "n/a")),
            len((d.get("mapping") or {}).get("properties") or {}),
            status_span("match" if same else "mismatch") + (
                "" if same else " " + escape("; ".join(
                    ["%s: file %s, live %s" % (k, a, b) for k, (a, b) in td.get("settings_changed", {}).items()]
                    + ["mapping %s: file %s, live %s" % (k, a, b) for k, (a, b) in
                       list(td.get("mapping_diff", {}).items())[:5]]) or "no template file"))])
    return rows, diffs


LIVE_NOTE = ('<p class="note">Read from the domain right after the OS-OPT load of the round (<code>describe-domain'
             '</code>, <code>_cat/indices</code>, <code>_settings</code>, <code>_mapping</code>). The account id in the '
             'ARN is replaced by <code>&lt;account&gt;</code>. "template" compares each live index with the repo file it '
             'was created from: every setting and mapping field the file sets must be live with the same value. '
             'Settings the service adds on its own (data format, remote store, replication type) are listed under '
             'each index, not counted as a difference.</p>')
LIVE_HEAD = ["index", "docs", "primaries / replicas", "store", "index sort", "primary format", "top-level fields",
             "template"]


def _live_raw(rec, diffs):
    out = []
    for ix, d in sorted((rec.get("indices") or {}).items()):
        added = (diffs.get(ix) or {}).get("settings_added") or []
        madd = (diffs.get(ix) or {}).get("mapping_added") or []
        out.append("<h4>%s</h4><p class=\"note\">Settings the service added: %s. Mapping parameters the service "
                   "added: %s.</p><pre>%s</pre><pre>%s</pre>" % (
            escape(ix), escape(", ".join(added) or "none"), escape(", ".join(madd) or "none"),
            escape("settings = " + json.dumps(d.get("settings") or {}, indent=1, sort_keys=True)),
            escape("mapping = " + json.dumps(d.get("mapping") or {}, indent=1, sort_keys=True))))
    return ("<details><summary><b>Live index settings and mappings</b> (as the domain returned them)</summary>"
            + "".join(out) + "</details>")


def os_live_html(rec, repo_root) -> str:
    if not rec or not rec.get("domain"):
        return ('<p class="note">No live OS-OPT capture in this run%s (runs before D-120 have none).</p>'
                % ((": " + escape(str(rec.get("error")))) if rec and rec.get("error") else ""))
    rows, diffs = _live_index_rows(rec, repo_root)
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


def os_live_campaign_html(infos, repo_root) -> str:
    recs = [(i["id"], os_live(i["path"])) for i in infos]
    have = [(rid, r) for rid, r in recs if r.get("domain")]
    if not have:
        return os_live_html({}, repo_root)
    sigs = {_live_sig(r) for _, r in have}
    note = ("Every round with a capture (%d of %d) had the same domain configuration and the same index settings and "
            "mappings." % (len(have), len(recs)) if len(sigs) == 1
            else "<b>The rounds' domains or indices differ</b>: compare the rows below.")
    drows = [[escape(rid), "<code>%s</code>" % escape(str(r["domain"].get("arn"))),
              escape(str(r["domain"].get("service_software"))),
              escape(", ".join(r["domain"].get("vpc_availability_zones") or []))] for rid, r in have]
    drows += [[escape(rid), "not captured", "", ""] for rid, r in recs if not r.get("domain")]
    irows = []
    for rid, r in have:
        irows += _live_index_rows(r, repo_root, rid)[0]
    _, diffs = _live_index_rows(have[0][1], repo_root)
    return (LIVE_NOTE + '<p><b>%s</b></p>' % note
            + table(["round run", "domain ARN", "service software", "AZ"], drows)
            + "<h4>Domain configuration (%s)</h4>" % escape(have[0][0]) + table(["", ""], domain_rows(have[0][1]["domain"]))
            + table(["round run"] + LIVE_HEAD, irows) + _live_raw(have[0][1], diffs)
            + "".join(_captured(r, rid) for rid, r in have))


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
            + '<p class="note">The schemas, the G-03 row check and the live tables and indices are in the section '
            '<a href="#schemas">Schemas</a>.</p>')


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
            + "<h3>Data</h3>" + dataset_html(ds, {i["id"]: (i["datasets"].get(t) or {}).get("loaded_pods") or {}
                                                  for i in infos for t in list(i["datasets"])[:1]})
            + '<p class="note">The schemas, the G-03 row check and the live tables and indices are in the section '
            '<a href="#schemas">Schemas</a>.</p>')
    doc = {"versions": {i["id"]: i["versions"] for i in infos}, "same_versions": same_v, "datasets": ds,
           "hardware": {i["id"]: {k: i["env"].get(k) for k in ("os", "ch", "clients", "topology", "region", "az_id",
                                                                "ami", "client_spec")} for i in infos},
           "os_live": {i["id"]: os_live(i["path"]) for i in infos}}
    return html, doc

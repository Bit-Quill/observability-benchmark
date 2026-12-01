# SPDX-License-Identifier: Apache-2.0
"""D-125: the report section "Schemas": every schema definition of a run, as written and as live.

Shown, for the run report and (once, plus per-round differences) for the merged report:
- every schema file under schemas/ verbatim with its sha256 (and the hash the run recorded in versions.lock.json
  where it did), what it is for and which test uses it, and the G-15 re-test result of the AWS OTel templates;
- the statements the loaders send: each ClickHouse `_local` table DDL after name substitution
  (`ch_insert.local_ddl`), each Distributed table with its sharding key (`ch_insert.dist_ddl`), and each OS-OPT
  index create body (`os_bulk.index_body`);
- the live ClickHouse capture (`ch-tables.json`, obench.qualify.chinfo): a per-node identity line, the tables of
  every non-system database, a normalized element-by-element diff of the repo DDL against `SHOW CREATE TABLE`
  (what ClickHouse adds by itself is listed apart from a difference), the cluster and the changed settings; beside
  it the live OS-OPT domain and indices (D-120, obench.report.envinfo);
- the canonical Parquet schema of each dataset table (column, Arrow type, nullable), as read from the files;
- a field map generated from the loader code (never hand-written): each canonical Parquet column -> its ClickHouse
  column -> its field in each OS-OPT index, with a check that every column and field of every live schema is in it.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
from html import escape

from .. import osmapping
from .html import fmt, status_span, table

CH_CAPTURE = "ch-tables.json"
# what each repo schema file is for, and which test uses it (other files: the first comment line of the file)
PURPOSE = {
    "clickhouse/exporter/otel_logs.sql": ("the OpenTelemetry Collector ClickHouse exporter's logs table template "
                                          "v0.159.0, unmodified (`otel_logs_local` on every node)",
                                          "runs recorded with system ch only: no new run creates it (D-158)"),
    "clickhouse/exporter/otel_spans.sql": ("the exporter's traces table template v0.159.0, unmodified, under the "
                                           "table name otel_spans (`otel_spans_local` on every node)",
                                           "runs recorded with system ch only: no new run creates it (D-158)"),
    "clickhouse/clickstack/otel_logs.sql": ("ClickStack's logs table, unmodified below its header "
                                            "(`otel_logs_local` on every node)",
                                            "TC-ING-01 creates and loads it (system cs); every ClickHouse logs "
                                            "query reads it"),
    "clickhouse/clickstack/otel_traces.sql": ("ClickStack's traces table, unmodified below its header "
                                              "(`otel_traces_local` on every node)",
                                              "TC-ING-01 creates and loads it (system cs); every ClickHouse trace "
                                              "query reads it"),
    "opensearch/obench-logs-index.json": ("OS-OPT logs index (typed layout, D-164): strict record fields, the "
                                          "attribute maps as disable_objects objects with the typed attribute keys "
                                          "declared before ingest (%s) and every string key discovered at load "
                                          "through the keyword dynamic template, sorted by time, then service, both "
                                          "ascending (D-273), "
                                          "without the settings 3.7 lacks" % osmapping.typed_summary("logs"),
                                          "TC-ING-01 creates and loads it for a dataset with attribute types; every "
                                          "timed OS-OPT logs query reads it"),
    "opensearch/obench-spans-index.json": ("OS-OPT spans index (typed layout, D-164): strict span fields, the "
                                           "attribute maps as disable_objects objects with the typed attribute keys "
                                           "declared before ingest (%s) and every string key discovered at load "
                                           "through the keyword dynamic template, the span events as a nested field, "
                                           "sorted by service, then span name, then start time, ascending "
                                           "(the order of ClickStack's spans key, D-266)"
                                           % osmapping.typed_summary("spans"),
                                           "TC-ING-01 creates and loads it for a dataset with attribute types; every "
                                           "timed OS-OPT trace query reads it"),
    "opensearch/legacy/obench-logs-index.json": ("OS-OPT logs index, legacy layout (D-164): the body before typed "
                                                 "attributes (%s declared)" % osmapping.typed_summary("logs",
                                                                                                    "legacy"),
                                                 "TC-ING-01 creates it for a dataset without attribute types (seed "
                                                 "v3)"),
    "opensearch/legacy/obench-spans-index.json": ("OS-OPT spans index, legacy layout (D-164): the body before typed "
                                                  "attributes (%s declared)" % osmapping.typed_summary("spans",
                                                                                                     "legacy"),
                                                  "TC-ING-01 creates it for a dataset without attribute types (seed "
                                                  "v3)"),
    "opensearch/daily/obench-logs-ch-exact-pipeline.json": (
        "OS-OPT daily (ch-exact) logs layout (D-299, D-313): the ingest pipeline that sets each row's 5-minute bucket "
        "(ts_bucket_5m, the value of toStartOfFiveMinutes), writes the keys and key=value items of the resource, log "
        "and scope attributes into six arrays (the values ClickHouse indexes as mapKeys and *AttributeItems), and "
        "sends the row to the index of its UTC day (the value of toDate)",
        "TC-ING-01 creates it before a daily-layout logs load; the write index runs it on every row"),
    "opensearch/daily/obench-logs-ch-exact-template.json": (
        "OS-OPT daily (ch-exact) logs layout (D-313): the index template of the day indices: the ch-exact mapping "
        "(body with the ch_split_non_alpha analyzer and no keyword sub-field, index: false where ClickHouse has no "
        "index, the six attribute arrays, ts_bucket_5m), its analysis and the sort ts_bucket_5m, service, time "
        "ascending (the order of ClickStack's otel_logs key), Parquet ZSTD level 3 with a per-field ZSTD list of 100 "
        "fields (D-319); shards, replicas, codec and the composite format come from obench-logs-index.json when the "
        "index is created; the index caches follow the run's cache policy (D-317, D-321)",
        "every day index of a daily-layout run is created from it; every timed OS-OPT logs query of such a run reads "
        "the day indices through the alias"),
    "opensearch/daily/obench-logs-ch-exact-write.json": (
        "OS-OPT daily (ch-exact) logs layout (D-299, D-313): the empty write index behind the logs alias (the "
        "template's 6 shards since D-319; 1 shard before; the pipeline as its default pipeline)",
        "TC-ING-01 creates it; the loader writes to the alias, every row moves to its day's index"),
    "opensearch/chexact/obench-logs-chexact-index.json": (
        "OS-OPT ch-exact logs index (D-367): one index with the daily template's ch-exact mapping, severity.text "
        "indexed and no ts_bucket_5m; composite Parquet + Lucene, 6 shards, sort @timestamp then service_name "
        "ascending, both index caches false, ZSTD level 3 with the 100-field list; the pipeline <logs>-attrs as its "
        "default pipeline",
        "TC-ING-01 creates it for a ch-exact-layout run; every timed OS-OPT logs query of such a run reads it"),
    "opensearch/chexact/obench-logs-chexact-np-index.json": (
        "OS-OPT ch-exact-np logs index (D-375): the ch-exact index file without index.default_pipeline, so no ingest "
        "pipeline runs and the six attribute key and item arrays stay empty; attributes.session.id and (D-404) "
        "resource.attributes.service.name not indexed",
        "TC-ING-01 creates it for a ch-exact-np-layout run; every timed OS-OPT logs query of such a run reads it"),
    "opensearch/improved/obench-spans-improved-np-index.json": (
        "OS-OPT improved-np spans index (D-377): the Improved spans index file without index.default_pipeline, so no "
        "ingest pipeline runs and the four attribute key and item arrays stay empty; span_attributes.http.route "
        "index: false (D-404), no span_name.text, resource_attributes.rum.sessionId not indexed",
        "TC-ING-01 creates it for an improved-np spans run; every timed OS-OPT spans query of such a run reads it"),
    "opensearch/gen/obench-logs-gen-index.json": (
        "OS-GEN ch-exact-gen logs index (D-416): the ch-exact-np index file for a general-engine domain, derived by "
        "obench.genlayout: no composite or Parquet settings and every field indexed (index: false removed); the same "
        "fields, types, analyzer, sort, 6 shards, best_compression and caches off",
        "TC-ING-01 creates it for a ch-exact-gen-layout run; every timed OS-GEN logs query of such a run reads it"),
    "opensearch/gen/obench-spans-gen-index.json": (
        "OS-GEN improved-gen spans index (D-416): the improved-np index file for a general-engine domain, derived by "
        "obench.genlayout: no composite or Parquet settings and every field indexed (index: false removed)",
        "TC-ING-01 creates it for an improved-gen spans run; every timed OS-GEN spans query of such a run reads it"),
    "opensearch/gen/obench-w2-gen-index.json": (
        "OS-GEN W2 index (D-416): the W2 body for a general-engine domain, derived by obench.genlayout: no composite or "
        "Parquet settings and every field indexed (index: false removed); the same fields, analyzer, norms and sort",
        "TC-ING-01 creates it for a W2 run with os_w2_layout gen; every timed OS-GEN W2 query of such a run reads it"),
    "opensearch/chexact/obench-logs-chexact-pipeline.json": (
        "OS-OPT ch-exact logs layout (D-367): the ingest pipeline that writes the keys and key=value items of the "
        "resource, log and scope attributes into six arrays (the daily pipeline's attribute script, without the "
        "5-minute bucket and the day routing)",
        "TC-ING-01 creates it before the ch-exact logs index; the index runs it on every row"),
    "opensearch/otel-logs-template.json": ("the AWS-documented OTel logs index template, unmodified",
                                           "gate G-15 re-tests it on the build under test every run"),
    "opensearch/otel-traces-template.json": ("the AWS-documented OTel traces index template, unmodified",
                                             "gate G-15 re-tests it on the build under test every run"),
}


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _unit(run_path, suffix):
    from .envinfo import _unit as u
    return u(run_path, suffix)


# ------------------------------------------------------------------ schema files

GEN_PREFIX = "opensearch/gen/"           # D-416: the OS-GEN index files (obench.genlayout)


def schema_files(repo_root, workload: str = "w1", gen: bool = False) -> list:
    """Every schema file of a workload's runs: [(relative name under schemas/, path)], ClickHouse DDL then OS-OPT
    JSON, sorted. The W2 schemas (schemas/clickhouse/w2/, schemas/opensearch/w2/, D-306) belong to the W2 runs only
    (workload w2: those files and the logs index body they are built from, D-308). D-416: the OS-GEN files
    (schemas/opensearch/gen/) belong to the runs on a general-engine domain only (`gen`): the workload's OS-GEN file
    or files beside its OS-OPT files."""
    base = os.path.join(repo_root, "schemas")
    out = []
    for sub, pat in (("clickhouse", "**/*.sql"), ("opensearch", "**/*.json")):
        for p in sorted(glob.glob(os.path.join(base, sub, pat), recursive=True)):
            rel = os.path.relpath(p, base).replace(os.sep, "/")
            if rel.startswith(GEN_PREFIX):
                if gen and (rel.endswith("-w2-gen-index.json") == (workload == "w2")):
                    out.append((rel, p))
                continue
            w2 = rel.split("/")[1] == "w2"
            if (workload == "w2" and (w2 or rel == "opensearch/obench-logs-index.json")) or \
                    (workload != "w2" and not w2):
                out.append((rel, p))
    return out


def is_gen(env: dict | None) -> bool:
    """D-416: a run on a general-engine layout (its env names ch-exact-gen, improved-gen or os_w2_layout gen)."""
    e = env or {}
    return ((e.get("os_logs_layout") or {}).get("layout") == "ch-exact-gen" or
            (e.get("os_spans_layout") or {}).get("layout") == "improved-gen" or e.get("os_w2_layout") == "gen")


def lock_gen(lock) -> bool:
    """A run's versions.lock.json names OS-GEN files (D-416)."""
    return any(str(k).startswith(GEN_PREFIX) for k in ((lock or {}).get("schema_files") or {}))


def file_hashes(repo_root=None, workload: str = "w1", gen: bool = False) -> dict:
    """versions.lock.json `schema_files` (D-125): sha256 of every schema file the run's tree has."""
    if repo_root is None:
        from ..env import REPO
        repo_root = str(REPO)
    out = {}
    for name, p in schema_files(repo_root, workload, gen):
        with open(p, "rb") as f:
            out[name] = hashlib.sha256(f.read()).hexdigest()
    return out


def _recorded(lock, name):
    """The hash the run recorded for a schema file: `schema_files` (D-125), else `ch_schema.files` (D-88)."""
    sf = (lock or {}).get("schema_files") or {}
    if name in sf:
        return sf[name]
    if name.startswith("clickhouse/") and name.count("/") == 1:
        return (((lock or {}).get("ch_schema") or {}).get("files") or {}).get(name.split("/", 1)[1])
    return None


def gone_text(repo_root, locks) -> str:
    """D-270: "; the runs also recorded X (sha256 ...), which this tree no longer has" for every schema file a run's
    versions.lock.json names that the repository no longer holds (opensearch/cluster-settings.json, removed by D-270),
    else ""."""
    have = {n for n, _ in schema_files(repo_root, gen=True)} | {n for n, _ in schema_files(repo_root, "w2", True)}
    old = {}
    for lk in locks:
        for n, h in ((lk or {}).get("schema_files") or {}).items():
            if n not in have:
                old.setdefault(n, h)
    return "".join("; the run(s) also recorded <code>%s</code> (sha256 %s), which this tree no longer has%s" % (
        escape(n), escape(str(h))[:16], " (removed by D-270: no cluster setting is set)"
        if n == "opensearch/cluster-settings.json" else "") for n, h in sorted(old.items()))


def _purpose(name, text):
    if name in PURPOSE:
        return PURPOSE[name]
    first = ""
    for line in text.splitlines():
        s = line.strip().lstrip("-").strip()
        if s and not s.startswith("SPDX") and line.strip().startswith("--"):
            first = s
            break
    return (first or "schema file", "see the section of the report that uses it")


def hash_html(h):
    """A sha256 as `sha256 <hex>`, the hex in groups of 8 joined by <wbr> (a line-break hint, no character): the
    text reads and copies as one value, and no run of digits in it reads as an account id to the published-report
    filter (obench.mc.publish), which would otherwise replace it."""
    h = str(h)
    return "<code>sha256 %s</code>" % "<wbr>".join(escape(h[i:i + 8]) for i in range(0, len(h), 8))


def files_html(repo_root, lock) -> tuple:
    """(html, rows) of every schema file verbatim, with its hash and the run's recorded hash."""
    from .osengine import keep
    rows, blocks = [], []
    for name, p in schema_files(repo_root, gen=lock_gen(lock)):
        with open(p, "rb") as f:
            b = f.read()
        h = hashlib.sha256(b).hexdigest()
        rec = _recorded(lock, name)
        txt = b.decode("utf-8", "replace")
        what, used = _purpose(name, txt)
        st = "n/a" if rec is None else ("match" if rec == h else "mismatch")
        # D-417: a file's description names the engine its layout is for, also in a general-engine job's report
        rows.append([escape(name), keep(escape(what)), keep(escape(used)), hash_html(h),
                     status_span(st) if rec is not None else '<span class="note">not recorded by this run</span>'])
        blocks.append("<details><summary><code>schemas/%s</code> (%d bytes)</summary><p class=\"note\">%s</p>"
                      "<pre>%s</pre></details>" % (escape(name), len(b), hash_html(h), escape(txt)))
    note = ('<p class="note">Each file as it is in the repository tree this report was built from. "recorded" '
            'compares its sha256 with the hash the run wrote into <code>versions.lock.json</code> when it started: '
            'match means the run created its tables and indices from exactly this text. Runs before D-125 recorded '
            'only the ClickHouse files; the OS-OPT files are then checked against the live indices below.</p>')
    return note + table(["file", "what it is", "used by", "sha256", "recorded"], rows) + "".join(blocks), rows


def g15_html(run_path) -> str:
    a = _unit(run_path, "COMPAT-os")
    r = _rj(os.path.join(a, "compat", "template-retest.json"), None) if a else None
    if not r:
        return '<p class="note">No G-15 template re-test record in this run.</p>'
    rows = []
    for ix, v in sorted((r.get("indices") or {}).items()):
        ok = v.get("all_started") and v.get("ppl_count") == v.get("manifest_rows")
        rows.append([escape(re.sub(r"-g15-\d+$", "-*", ix)), v.get("template_put"), (v.get("create") or {}).get("status"),
                     fmt((v.get("load") or {}).get("docs")), fmt(v.get("manifest_rows")), fmt(v.get("ppl_count")),
                     "yes" if v.get("all_started") else "no", status_span("pass" if ok else "fail")])
    return ('<p class="note">Gate G-15 creates indices from the unmodified AWS OTel templates on the build under '
            'test, loads the small repro data set (<code>%s</code>), flushes, and checks that every shard started and '
            'that PPL counts every row. Result: <b>%s</b>. Reported, not blocking; the indices are deleted '
            'afterwards.</p>' % (escape(str(r.get("dataset"))), "pass" if r.get("templates_ok") else "fail")
            + table(["index (pattern)", "template PUT", "index create", "docs loaded", "manifest rows", "PPL count",
                     "all shards started", ""], rows))


# ------------------------------------------------------------------ DDL parsing and the normalized diff

_CLAUSES = ("ENGINE", "PARTITION BY", "PRIMARY KEY", "ORDER BY", "SAMPLE BY", "TTL", "SETTINGS", "COMMENT")


def _strip_comments(sql):
    return "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))


def _split_top(s, sep=","):
    out, depth, cur, q = [], 0, [], None
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "'\"`":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def norm(s) -> str:
    """Whitespace, backticks and the spaces around brackets, commas and `=` removed: the same text compares equal
    however it was formatted."""
    s = re.sub(r"\s+", " ", str(s or "").replace("`", "")).strip()
    return re.sub(r"\s*([(),=])\s*", r"\1", s)


def parse_ddl(sql) -> dict:
    """{name, columns: {name: definition}, column_order, indices: {name: definition}, clauses: {clause: text},
    settings: {key: value}} of one CREATE TABLE statement."""
    sql = _strip_comments(sql).strip().rstrip(";")
    m = re.match(r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\S+)\s*", sql, re.I)
    name = m.group(1).replace("`", "") if m else ""
    rest = sql[m.end():] if m else sql
    cols, order, idx = {}, [], {}
    if rest.startswith("("):
        depth = 0
        for i, ch in enumerate(rest):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0:
                break
        body, rest = rest[1:i], rest[i + 1:]
        for el in _split_top(body):
            el = el.strip()
            if not el:
                continue
            if re.match(r"INDEX\s", el, re.I):
                p = el.split(None, 2)
                idx[p[1].replace("`", "")] = norm(p[2] if len(p) > 2 else "")
            elif re.match(r"(PROJECTION|CONSTRAINT)\s", el, re.I):
                p = el.split(None, 2)
                idx["%s %s" % (p[0].upper(), p[1].replace("`", ""))] = norm(p[2] if len(p) > 2 else "")
            else:
                mm = re.match(r"(`[^`]+`|\S+)\s+(.*)$", el, re.S)
                if mm:
                    for cn, cd in _nested(mm.group(1).replace("`", ""), mm.group(2)):
                        cols[cn] = _col_norm(cd)
                        order.append(cn)
    rx = re.compile(r"\b(%s)\b\s*=?\s*" % "|".join(c.replace(" ", r"\s+") for c in _CLAUSES), re.I)
    marks = [(mm.start(), mm.end(), re.sub(r"\s+", " ", mm.group(1)).upper()) for mm in rx.finditer(rest)
             if _depth(rest, mm.start()) == 0]
    clauses = {}
    for k, (s0, e0, cl) in enumerate(marks):
        end = marks[k + 1][0] if k + 1 < len(marks) else len(rest)
        clauses.setdefault(cl, rest[e0:end].strip())
    settings = {}
    for kv in _split_top(clauses.pop("SETTINGS", "")):
        if "=" in kv:
            a, b = kv.split("=", 1)
            settings[a.strip()] = norm(b)
    return {"name": name, "columns": cols, "column_order": order, "indices": idx,
            "clauses": {k: norm(v) for k, v in clauses.items()}, "settings": settings}


def _close(s, i):
    """The index of the bracket that closes the one at s[i] (quotes respected)."""
    d, q = 0, None
    for j in range(i, len(s)):
        ch = s[j]
        if q:
            q = None if ch == q else q
        elif ch in "'\"`":
            q = ch
        else:
            d += (ch == "(") - (ch == ")")
            if d == 0:
                return j
    return len(s) - 1


def _nested(name, defn):
    """[(column, definition)]: a `Nested(a T, b U) <rest>` column as ClickHouse shows it, one `name.a Array(T)
    <rest>` column per field (flatten_nested, the server default); any other column as it is."""
    m = re.match(r"\s*Nested\s*\(", defn, re.I)
    if not m:
        return [(name, defn)]
    e = _close(defn, m.end() - 1)
    inner, rest = defn[m.end():e], defn[e + 1:]
    out = []
    for f in _split_top(inner):
        fm = re.match(r"(`[^`]+`|\S+)\s+(.*)$", f.strip(), re.S)
        if fm:
            out.append(("%s.%s" % (name, fm.group(1).replace("`", "")), "Array(%s)%s" % (fm.group(2).strip(), rest)))
    return out


_COL_PARTS = re.compile(r"\b(COMMENT|CODEC|TTL)\b", re.I)


def _col_norm(defn) -> str:
    """One column definition, normalized, with its COMMENT, CODEC and TTL parts in a fixed order (type and default
    first, then CODEC, TTL, COMMENT): SHOW CREATE TABLE writes the comment before the codec, the exporter's templates
    after it."""
    parts, s, pos = {}, defn, []
    for mm in _COL_PARTS.finditer(s):
        if _depth(s, mm.start()) == 0 and not _in_quote(s, mm.start()):
            pos.append((mm.start(), mm.group(1).upper()))
    if not pos:
        return norm(defn)
    head = s[:pos[0][0]]
    for k, (p0, kw) in enumerate(pos):
        end = pos[k + 1][0] if k + 1 < len(pos) else len(s)
        parts[kw] = s[p0:end].strip()
    return norm(" ".join([head] + [parts[k] for k in ("CODEC", "TTL", "COMMENT") if k in parts]))


def _in_quote(s, pos):
    q = None
    for ch in s[:pos]:
        if q:
            q = None if ch == q else q
        elif ch in "'\"`":
            q = ch
    return q is not None


def _depth(s, pos):
    d, q = 0, None
    for ch in s[:pos]:
        if q:
            q = None if ch == q else q
        elif ch in "'\"`":
            q = ch
        else:
            d += (ch == "(") - (ch == ")")
    return d


def _cmp(a, b):
    """(status, note) of one element: repo text a, live text b (both normalized)."""
    if a is None:
        return "added by ClickHouse", b
    if b is None:
        return "missing live", a
    if a == b:
        return "same", ""
    if b.startswith(a):
        return "added by ClickHouse", b[len(a):].strip()
    if norm(a.replace("'", "")) == norm(b.replace("'", "")):
        return "same", "quoting only"
    if re.sub(r"\(\)$", "", a) == re.sub(r"\(\)$", "", b):
        return "same", "empty brackets only"
    if _server_form(a) == _server_form(b):
        return "same", "as ClickHouse writes the expression"
    # a codec without its parameter: ClickHouse writes out the width it chose (Delta -> Delta(8) on DateTime64)
    if re.sub(r"\b(Delta|DoubleDelta|Gorilla|T64)\(\d+\)", r"\1", b) == a:
        return "added by ClickHouse", "codec parameter written out"
    return "differs", ""


def _server_form(s: str) -> str:
    """An expression as SHOW CREATE TABLE writes it: `(x) -> e` as `x -> e`, `x::T` as `CAST(x, 'T')`,
    `INTERVAL n UNIT` as `toIntervalUnit(n)` (normalized text, so the forms compare equal)."""
    s = re.sub(r"\s*(->|\+)\s*", r"\1", s)
    s = re.sub(r"\((\w+)\)->", r"\1->", s)
    s = re.sub(r"CAST\(([\w.`]+),'([^']+)'\)", r"\1::\2", s)
    return re.sub(r"\+?\s*INTERVAL (\d+) (\w+?)S?\b", lambda m: "+toInterval%s(%s)" % (m.group(2).capitalize(),
                                                                                         m.group(1)), s,
                  flags=re.I).replace("++", "+")


def ddl_diff(repo_sql, live_sql) -> list:
    """[(element, repo, live, status, note)] of a repo CREATE TABLE against the live SHOW CREATE TABLE.
    status: same; added by ClickHouse (live only, or the live text extends the repo text: a default the server
    writes out); missing live; differs."""
    a, b = parse_ddl(repo_sql), parse_ddl(live_sql)
    out = []
    order = a["column_order"] + [c for c in b["column_order"] if c not in a["columns"]]
    if a["column_order"] and b["column_order"]:
        common = [c for c in a["column_order"] if c in b["columns"]]
        live_common = [c for c in b["column_order"] if c in a["columns"]]
        out.append(("order of the columns", ", ".join(a["column_order"]), ", ".join(b["column_order"]),
                    "same" if common == live_common else "differs", ""))
    for c in order:
        out.append(("column " + c, a["columns"].get(c), b["columns"].get(c)) + _cmp(a["columns"].get(c),
                                                                                    b["columns"].get(c)))
    for k in list(a["indices"]) + [k for k in b["indices"] if k not in a["indices"]]:
        out.append(("index " + k, a["indices"].get(k), b["indices"].get(k)) + _cmp(a["indices"].get(k),
                                                                                  b["indices"].get(k)))
    for k in [c for c in _CLAUSES if c in a["clauses"] or c in b["clauses"]]:
        out.append((k, a["clauses"].get(k), b["clauses"].get(k)) + _cmp(a["clauses"].get(k), b["clauses"].get(k)))
    for k in list(a["settings"]) + [k for k in b["settings"] if k not in a["settings"]]:
        out.append(("setting " + k, a["settings"].get(k), b["settings"].get(k)) + _cmp(a["settings"].get(k),
                                                                                     b["settings"].get(k)))
    return out


def dist_check(dist_sql, live_dist, live_local) -> list:
    """The live Distributed table against `dist_ddl`: the engine (cluster, database, local table, sharding key) and
    that its columns are exactly the live local table's (`AS <local>`)."""
    rx = re.compile(r"ENGINE\s*=\s*(Distributed\(.*\))\s*$", re.I | re.S)
    a = rx.search(_strip_comments(dist_sql))
    eng_live = parse_ddl(live_dist)["clauses"].get("ENGINE")
    eng_repo = norm(a.group(1)) if a else None
    st, note = _cmp(norm((eng_repo or "").replace("'", "")) or None, norm((eng_live or "").replace("'", "")) or None)
    lc, dc = parse_ddl(live_local)["columns"], parse_ddl(live_dist)["columns"]
    same_cols = [(c, lc[c]) for c in parse_ddl(live_local)["column_order"]] == \
        [(c, dc.get(c)) for c in parse_ddl(live_dist)["column_order"]]
    return [("ENGINE", eng_repo, eng_live, st, "identifier quotes ignored" if st == "same" else note),
            ("columns", "AS the local table", "%d columns" % len(dc), "same" if same_cols else "differs",
             "identical to the live local table" if same_cols else "the column list differs from the local table")]


# ------------------------------------------------------------------ the live ClickHouse capture

def ch_live(run_path) -> dict:
    """The ch-tables.json the CH load unit captured ({} when the run predates D-125 or has no CH load)."""
    from .model import ch_unit
    a = _unit(run_path, ch_unit("TC-ING-01-ch"))
    return (_rj(os.path.join(a, CH_CAPTURE), {}) or {}) if a else {}


def _load_db(run_path, rec=None, env=None):
    """The database the run loaded: from G-03's record, else the database holding the loader's tables."""
    from .envinfo import _load_check
    for v in (_load_check(run_path, "ch") or {}).values():
        db = ((v or {}).get("engine") or {}).get("database")
        if db:
            return db
    from .model import ch_system
    for k in sorted((rec or {}).get("tables") or {}):
        if k.endswith(".otel_logs_local") and k.split(".", 1)[0].endswith("_cs") == (ch_system() == "cs"):
            return k.split(".", 1)[0]
    return None


def _v(x):
    """A version shown as v<version>: the leading v keeps a four-part build number from reading as an address."""
    return "v" + escape(str(x)) if x not in (None, "") else "n/a"


def node_rows(rec) -> list:
    rows = []
    for n in rec.get("nodes") or []:
        cl = n.get("clusters") or {}
        rows.append(["node %s" % n.get("node"), "ClickHouse %s" % _v(n.get("version")), escape(str(n.get("timezone"))),
                     escape("; ".join("%s: %s shards x %s replica(s)" % (c, v.get("shards"), ", ".join(
                         str(x) for x in v.get("replicas_per_shard") or [])) for c, v in sorted(cl.items()))),
                     len(n.get("ddl_sha256") or {})])
    return rows


def _diff_rows(diff):
    rows = []
    for el, a, b, st, note in diff:
        cls = {"same": "match", "added by ClickHouse": "pass", "missing live": "mismatch", "differs": "mismatch"}[st]
        rows.append(["<code>%s</code>" % escape(el), "<code>%s</code>" % escape(a or "") if a else "-",
                     "<code>%s</code>" % escape(b or "") if b else "-",
                     status_span(cls).replace(">%s<" % cls, ">%s<" % escape(st)), escape(note or "")])
    return rows


def _num(v):
    """A number with thousands separators (no long digit runs in the published text), or n/a."""
    return "n/a" if v is None else "{:,}".format(int(v))


def _setting_val(v):
    s = str(v)
    return _num(int(s)) if re.fullmatch(r"\d{7,}", s) else escape(s)


def _settings_table(rows, title):
    if not rows:
        return "<p class=\"note\">%s: none changed.</p>" % escape(title)
    tier = any("tier" in r for r in rows)
    body = [["<code>%s</code>" % escape(str(r.get("name"))), "<code>%s</code>" % _setting_val(r.get("value"))]
            + ([escape(str(r.get("tier", "")))] if tier else [])
            + [escape(r.get("set_by") or "server configuration")] for r in rows]
    return "<h5>%s</h5>" % escape(title) + table(["setting", "value"] + (["tier"] if tier else []) + ["set by"], body)


def _expected(env, db):
    """{table: (repo-derived SQL the loader sends)} for the loader tables of database db."""
    from ..loaders import ch_insert
    from .model import ch_system
    out = {}
    cluster = (env.get("ch") or {}).get("cluster", "obench")
    for target in ("logs", "spans"):
        t = ch_insert.table(ch_system(), target)
        try:
            out["%s.%s_local" % (db, t)] = ch_insert.local_ddl(db, target, env, ch_system())
            out["%s.%s" % (db, t)] = ch_insert.dist_ddl(db, target, cluster, ch_system())
        except Exception:  # noqa: BLE001 - a missing file shows as no expected DDL
            pass
    return out


def ch_check(rec, env, db) -> dict:
    """The verdicts the summary reports: per-node identity and the repo-vs-live diff of the loader tables."""
    exp = _expected(env, db) if db else {}
    tabs = rec.get("tables") or {}
    diffs, bad = {}, 0
    for k, sql in exp.items():
        live = (tabs.get(k) or {}).get("create")
        if live is None:
            diffs[k] = [("table", "expected", None, "missing live", "")]
            bad += 1
            continue
        if k.endswith("_local"):
            d = ddl_diff(sql, live)
        else:
            d = dist_check(sql, live, (tabs.get(k + "_local") or {}).get("create") or "")
        diffs[k] = d
        bad += sum(1 for x in d if x[3] in ("differs", "missing live"))
    from ..qualify.chinfo import settings_same
    ident = dict(rec.get("identity") or {})
    ident["settings"] = settings_same(rec.get("nodes") or [])     # re-read: older captures counted host-derived ones
    return {"diffs": diffs, "differences": bad, "added": sum(1 for d in diffs.values() for x in d
                                                              if x[3] == "added by ClickHouse"),
            "nodes_same": all(ident.get(k, False) for k in ("version", "timezone", "clusters", "settings", "tables")),
            "identity": ident}


def _table_rows(rec, rnd=None):
    rows = []
    for k, t in sorted((rec.get("tables") or {}).items()):
        rows.append(([escape(str(rnd))] if rnd is not None else []) + [
            "<code>%s</code>" % escape(k), escape(str(t.get("engine"))),
            "<code>%s</code>" % escape(t.get("partition_key") or "-"), "<code>%s</code>" % escape(t.get("sorting_key")
                                                                                              or "-"),
            len(t.get("columns") or []), len(t.get("indices") or []),
            _num(t.get("total_rows")) if t.get("total_rows") is not None else "-",
            _gb(t.get("total_bytes")), status_span("match" if t.get("same_on_all_nodes") else "mismatch")
            + ("" if t.get("same_on_all_nodes") else escape(" differs on node(s) %s, missing on %s" % (
                t.get("differs_on"), t.get("missing_on"))))])
    return rows


def _gb(b):
    return "%.3f GB" % (b / 1e9) if b else "-"


TABLE_HEAD = ["table", "engine", "partition key", "sorting key", "columns", "indexes", "rows (all nodes)",
              "bytes (all nodes)", "same on every node"]
CH_NOTE = ('<p class="note">Read from every ClickHouse node right after the CH load and G-03 of the round, '
           'read-only: <code>SHOW CREATE TABLE</code>, <code>system.tables</code>, <code>system.columns</code>, '
           '<code>system.data_skipping_indices</code>, <code>system.clusters</code> (shard and replica counts only) and '
           'the changed rows of <code>system.settings</code>, <code>system.merge_tree_settings</code> and '
           '<code>system.server_settings</code>, for every table of every non-system database. Nodes are numbered in '
           'the environment\'s host order; host names and addresses are not recorded. The diff compares the statement '
           'the loader sends (repo DDL after name substitution) with what the server returns, element by element, '
           'after removing formatting (whitespace, backticks); "added by ClickHouse" is text the server writes out '
           'that the repo statement leaves to its default.</p>')


def ch_live_html(rec, env, db, rid=None) -> str:
    if not rec or not rec.get("nodes"):
        return ('<p class="note">No live ClickHouse capture in this run%s (runs before D-125 have none; the first tier '
                'S run\'s stacks no longer exist, so no capture can be taken for it).</p>'
                % ((": " + escape(str(rec.get("error")))) if rec and rec.get("error") else ""))
    chk = ch_check(rec, env, db)
    ident = chk["identity"]
    out = [CH_NOTE, '<p><b>%s</b> %s</p>' % (
        "Every node holds the same tables, columns, indexes, cluster and changed settings." if chk["nodes_same"]
        else "The nodes differ: %s." % ", ".join(k for k, v in ident.items() if not v),
        ("The loader tables equal the repository DDL (%d element(s) written out by ClickHouse itself)." % chk["added"]
         if not chk["differences"] else "<b>%d element(s) of the loader tables differ from the repository DDL.</b>"
         % chk["differences"]) if db else "")]
    out.append(table(["node", "version", "server timezone", "cluster", "tables"], node_rows(rec)))
    out.append(table(TABLE_HEAD, _table_rows(rec)))
    for k, d in chk["diffs"].items():
        out.append("<details><summary>Repo DDL vs live: <code>%s</code> (%s)</summary>%s</details>" % (
            escape(k), "no differences" if not any(x[3] in ("differs", "missing live") for x in d) else
            "<b>differences</b>", table(["element", "repo (as sent)", "live", "", "note"], _diff_rows(d))))
    n1 = (rec.get("nodes") or [{}])[0]
    from ..qualify.chinfo import host_derived
    hd = host_derived(rec.get("nodes") or [])
    out.append("<details><summary>Changed settings (node 1; %s on every node)</summary>%s%s%s%s</details>" % (
        "the same" if ident.get("settings") else "<b>not the same</b>",
        '<p class="note">Computed by each server at start-up from its host\'s memory, so not compared between nodes: '
        '%s.</p>' % "; ".join("<code>%s</code> per node %s" % (escape(k), ", ".join(_setting_val(x) for x in v))
                              for k, v in sorted(hd.items())) if hd else "",
        _settings_table(n1.get("settings_changed"), "system.settings"),
        _settings_table(n1.get("merge_tree_settings_changed"), "system.merge_tree_settings"),
        _settings_table(n1.get("server_settings_changed"), "system.server_settings")))
    blocks = []
    for k, t in sorted((rec.get("tables") or {}).items()):
        cols = [["<code>%s</code>" % escape(c["name"]), "<code>%s</code>" % escape(c["type"]),
                 escape(("%s %s" % (c.get("default_kind"), c.get("default_expression"))).strip()),
                 "<code>%s</code>" % escape(c.get("codec") or "")] for c in t.get("columns") or []]
        ix = [["<code>%s</code>" % escape(str(i.get("name"))), "<code>%s</code>" % escape(str(i.get("type"))),
               "<code>%s</code>" % escape(str(i.get("expr"))), i.get("granularity")] for i in t.get("indices") or []]
        blocks.append("<h5>%s</h5><pre>%s</pre>%s%s" % (
            escape(k), escape(t.get("create") or ""), table(["column", "type", "default", "codec"], cols),
            table(["index", "type", "expression", "granularity"], ix) if ix else ""))
    out.append("<details><summary><b>Live tables in full</b> (<code>SHOW CREATE TABLE</code>, columns and indexes "
               "as the server returned them)</summary>%s</details>" % "".join(blocks))
    out.append('<p class="note">%sCaptured %s%s.</p>' % (escape(rid) + ": " if rid else "", escape(str(
        rec.get("captured_at"))), ", " + escape(str(rec["note"])) if rec.get("note") else ""))
    return "".join(out)


def ch_sig(rec, db=None) -> str:
    """What must match across rounds: versions, timezones, clusters, changed settings (not those the capture's request
    sets) and every table of the round's database (DDL, columns, indexes), with that database's name replaced. Other
    databases (another layout created later on a kept stack) are listed per round, not compared."""
    from ..qualify.chinfo import configured

    def strip(x):
        return re.sub(r"\bobench_r\d+", "<db>", json.dumps(x, sort_keys=True))
    nodes = [{k: n.get(k) for k in ("version", "timezone", "clusters")} | {
        k: [s for s in configured(n.get(k)) if not s.get("set_by")] for k in (
            "settings_changed", "merge_tree_settings_changed", "server_settings_changed")}
        for n in rec.get("nodes") or []]
    tabs = {re.sub(r"\bobench_r\d+", "<db>", k): {kk: t.get(kk) for kk in (
        "engine", "partition_key", "sorting_key", "primary_key", "create", "columns", "indices")}
        for k, t in (rec.get("tables") or {}).items() if db is None or k.split(".", 1)[0] == db}
    return strip({"nodes": nodes, "tables": tabs})


# ------------------------------------------------------------------ the canonical Parquet schema

def parquet_of(run_path, ds=None) -> dict:
    """{signal: {files, columns, same_in_all_files}} from the CH capture, else from the dataset summary."""
    p = (ch_live(run_path).get("parquet") or {}).get("signals")
    if p:
        return p
    for d in (ds or {}).values():
        if d.get("parquet_schema"):
            return d["parquet_schema"]
    return {}


def parquet_html(pq) -> str:
    if not pq:
        return ('<p class="note">No Parquet schema recorded for this run (runs before D-125 read it only when a live '
                'capture was backfilled).</p>')
    out = ['<p class="note">The Arrow schema of every canonical Parquet file of the dataset, read from the file '
           'footers on the client at load time (no data read). Both loaders read these files.</p>']
    for sig, v in sorted(pq.items()):
        out.append("<h5>%s: %d columns, %s files, %s</h5>" % (
            escape(sig), len(v.get("columns") or []), v.get("files"),
            "the same schema in every file" if v.get("same_in_all_files") else
            "<b>files differ: %s</b>" % escape(", ".join(v.get("differs") or []))))
        out.append(table(["column", "Arrow type", "nullable"], [["<code>%s</code>" % escape(c[0]),
                                                                  "<code>%s</code>" % escape(c[1]),
                                                                  "yes" if c[2] else "no"]
                                                                 for c in v.get("columns") or []]))
    return "".join(out)


# ------------------------------------------------------------------ the field map, generated from the loader code

def _arrow(ch_type):
    import pyarrow as pa
    t = ch_type.replace("Nullable(", "").rstrip(")") if ch_type.startswith("Nullable(") else ch_type
    if t.startswith("DateTime64"):
        return pa.timestamp("ns", tz="UTC")
    if t.startswith("Map("):
        return pa.map_(pa.string(), pa.string())
    if t.startswith("Array(Tuple"):
        return pa.list_(pa.struct([("time", pa.timestamp("ns", tz="UTC")), ("name", pa.string()),
                                   ("attributes", pa.map_(pa.string(), pa.string()))]))
    return {"UInt64": pa.uint64(), "UInt8": pa.uint8(), "Int64": pa.int64(), "Int32": pa.int32(),
            "String": pa.string()}.get(t, pa.string())


T0 = 1767225600123000000


def _value(typ, k, bump=False):
    import pyarrow as pa
    if pa.types.is_timestamp(typ):
        return T0 + k * 10**9 + (3600 * 10**9 if bump else 0)
    if pa.types.is_integer(typ):
        return 7 + k % 50 + (1 if bump else 0)
    if pa.types.is_map(typ):
        return [("key%d" % k, "v")] + ([("extra", "w")] if bump else [])
    if pa.types.is_list(typ):
        ev = {"time": T0, "name": "e", "attributes": [("a", "b")]}
        return [ev, dict(ev, name="f")] if bump else [ev]
    return "s%d" % k + ("x" if bump else "")


def loader_columns() -> dict:
    """{signal: [(canonical column, CH column, CH type)]} as the CH loader inserts them (ch_insert.PLACEMENT; the
    same placement in both ClickHouse schemas); a column the loader does not store has no CH column."""
    from ..loaders import ch_insert
    return {sig: [(s, c, t) for s, c, t in rows if c] for sig, rows in ch_insert.loader_columns().items()}


def _batch(cols, bump=None):
    import pyarrow as pa
    arrays, names = [], []
    for k, (name, typ) in enumerate(cols):
        arrays.append(pa.array([_value(typ, k, bump == name)], type=typ))
        names.append(name)
    return pa.RecordBatch.from_arrays(arrays, names=names)


def _flat_doc(d, pre=""):
    out = {}
    for k, v in d.items():
        p = pre + k
        if isinstance(v, dict) and v:
            out.update(_flat_doc(v, p + "."))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            for x in v:
                for kk, vv in _flat_doc(x, p + ".").items():
                    out.setdefault(kk, [])
                    out[kk].append(vv)
        else:
            out[p] = v
    return out


def doc_fields(layout: str) -> dict:
    """{shape: {canonical column: [document keys it changes]}}: each column's value is changed on its own in a
    one-row batch and the document keys osdocs.docs writes for the index layout `layout` (D-164) differently are
    recorded. Derived from the loader code."""
    from ..loaders import osdocs
    cols = {sig: [(s, _arrow(t)) for s, _c, t in v] for sig, v in loader_columns().items()}
    out = {}
    for shape, sig in (("logs", "logs"), ("spans", "spans")):
        base = _flat_doc(next(osdocs.docs(_batch(cols[sig]), shape, None, layout)))
        m = {}
        for name, _t in cols[sig]:
            alt = _flat_doc(next(osdocs.docs(_batch(cols[sig], name), shape, None, layout)))
            m[name] = sorted(k for k in set(base) | set(alt) if base.get(k) != alt.get(k))
        out[shape] = m
    return out


def os_targets() -> list:
    """[(target, index name, signal, document shape, repo index file)] of the OS-OPT loader (os_bulk.TARGETS)."""
    from ..loaders import os_bulk
    out = []
    for t, (_key, shape, f) in os_bulk.TARGETS.items():
        out.append((t, f[:-len("-index.json")], shape, shape, f))
    return out


def _leaf_fields(mapping) -> dict:
    from .envinfo import _fields
    f = _fields(mapping)
    return {k: v for k, v in f.items() if not any(o.startswith(k + ".") for o in f)}


def _dynamic_paths(schema_file: str) -> list:
    """The object paths of a repository index body whose keys a dynamic template maps (obench.osmapping)."""
    from .. import osmapping
    sig = next((k for k, v in osmapping.FILES.items() if v == schema_file), None)
    return osmapping.dynamic_paths(osmapping.body(sig)) if sig else []


def _dyn_owner(key, dyn):
    """`<key> (dynamic template)` for a document key below an object whose keys a template maps."""
    return ("%s (dynamic template)" % key) if any(key.startswith(d + ".") for d in dyn) else None


def _owner(key, leaves):
    """The mapping leaf a document key lands in: the key itself, or the nested field above it."""
    best = None
    for f in leaves:
        if key == f or key.startswith(f + "."):
            if best is None or len(f) > len(best):
                best = f
    return best


# Columns and fields no canonical column writes by design (report.targetmap gives the reason per row): computed by
# ClickHouse, empty in the data, or written from one key of an attribute map (the one-row probe below carries no key)
EMPTY_CH = ("ResourceSchemaUrl", "ScopeSchemaUrl", "ScopeAttributes", "EventName", "Links")
MAP_FIELD_PREFIXES = ("resource.attributes.", "attributes.", "resource_attributes.", "span_attributes.",
                      "events.attributes.")      # D-164: the spans index lists its typed attribute keys too
# fields the loader fills from an attribute map key, as the per-key fields are (D-145: the logs sort key copies
# resource.attributes.service.name)
MAP_DERIVED = ("service_name",)
OS_NOT_WRITTEN = ("observedTime", "time", "droppedAttributesCount", "instrumentationScope.droppedAttributesCount",
                  "instrumentationScope.schemaUrl", "resource.droppedAttributesCount", "resource.schemaUrl")


def _expected_unwritten_ch(col: str, typ: str) -> bool:
    return " MATERIALIZED " in " %s " % typ or " ALIAS " in " %s " % typ or col.split(".", 1)[0] in EMPTY_CH


def _expected_unwritten_os(field: str) -> bool:
    return field.startswith(MAP_FIELD_PREFIXES) or field in OS_NOT_WRITTEN or field in MAP_DERIVED


def field_map(ch_columns: dict, os_mappings: dict, parquet: dict | None = None, layout: str = "typed") -> dict:
    """The generated map and its completeness check.

    ch_columns: {table: [(name, type)]} of the loader tables (live or repo); os_mappings: {index: mapping} (live or
    repo); parquet: the canonical schema ({signal: {columns}}), when known; layout: the index layout whose documents
    are derived (the run's when it records one; the canonical columns land in the same fields in both, D-164).
    -> {"rows": {signal: [row]}, "issues": [(where, what, detail)], "indices": [index names by signal]}."""
    from ..loaders import ch_insert
    from .model import ch_system
    lc, dfields = loader_columns(), doc_fields(layout)
    tgt = os_targets()
    issues, rows = [], {}
    tname = {sig: ch_insert.table(ch_system(), sig) for sig in ("logs", "spans")}
    for sig in ("logs", "spans"):
        chcols = dict(ch_columns.get(tname[sig]) or [])
        pqcols = {c[0]: c for c in ((parquet or {}).get(sig) or {}).get("columns") or []}
        srcs = [s for s, _c, _t in lc[sig]] + [c for c in pqcols if c not in {s for s, _c, _t in lc[sig]}]
        idx = [(ix, shape, f) for _t, ix, s, shape, f in tgt if s == sig]
        sig_rows = []
        for s in srcs:
            ch = next(((c, t) for ss, c, t in lc[sig] if ss == s), None)
            row = {"column": s, "arrow": pqcols[s][1] if s in pqcols else None,
                   "nullable": pqcols[s][2] if s in pqcols else None}
            if ch is None:
                row["ch"] = None
                if s in ch_insert.NOT_STORED.get(sig, {}):
                    row["note"] = ch_insert.NOT_STORED[sig][s]
                else:
                    issues.append(("ClickHouse %s" % tname[sig], "Parquet column %s is not loaded" % s, ""))
            else:
                live_t = chcols.get(ch[0]) or ("Nested" if any(c.startswith(ch[0] + ".") for c in chcols) else None)
                row["ch"] = (ch[0], live_t or ch[1], live_t is not None)
                if chcols and live_t is None:
                    issues.append(("ClickHouse %s" % tname[sig], "loader column %s has no column in the table"
                                   % ch[0], "the insert would fail"))
            if parquet and s not in pqcols:
                issues.append(("Parquet %s" % sig, "loader column %s is not in the dataset files" % s,
                               "optional" if s in {x[0] for x in ch_insert.LOGS_OPTIONAL} else ""))
            row["os"] = {}
            for ix, shape, f in idx:
                leaves = _leaf_fields(os_mappings.get(ix) or {})
                dyn = _dynamic_paths(f)
                keys = (dfields.get(shape) or {}).get(s) or []
                row["os"][ix] = sorted({_owner(k, leaves) or _dyn_owner(k, dyn) or ("%s (not in the mapping)" % k)
                                        for k in keys})
            sig_rows.append(row)
        rows[sig] = sig_rows
        mapped_ch = {r["ch"][0] for r in sig_rows if r.get("ch")}
        for c, t in chcols.items():
            if c not in mapped_ch and c.split(".", 1)[0] not in mapped_ch and not _expected_unwritten_ch(c, t):
                issues.append(("ClickHouse %s" % tname[sig], "column %s (%s) is unmapped" % (c, t),
                               "no canonical column writes it"))
        for ix, shape, _f in idx:
            leaves = _leaf_fields(os_mappings.get(ix) or {})
            used = {f for r in sig_rows for f in r["os"].get(ix) or []}
            for f in sorted(leaves):
                if f not in used and not _expected_unwritten_os(f):
                    issues.append(("OS-OPT %s" % ix, "field %s is unmapped" % f, "no canonical column writes it"))
            for f in sorted(u for u in used if u.endswith("(not in the mapping)")):
                issues.append(("OS-OPT %s" % ix, "document key %s" % f, "dynamic field"))
    return {"rows": rows, "issues": issues,
            "indices": {sig: [ix for _t, ix, s, _sh, _f in tgt if s == sig] for sig in ("logs", "spans")}}


def _live_ch_columns(rec, db):
    out = {}
    for k, t in (rec.get("tables") or {}).items():
        if db and k.startswith(db + ".") and k.endswith("_local"):
            # the default kind with the type: a MATERIALIZED or ALIAS column is filled by ClickHouse, not the loader
            out[t["table"][:-len("_local")]] = [
                (c["name"], ("%s %s %s" % (c["type"], c.get("default_kind") or "", c.get("default_expression") or ""))
                 .strip() if c.get("default_kind") else c["type"]) for c in t.get("columns") or []]
    return out


def _repo_ch_columns(repo_root):
    from .. import chschema
    from .envinfo import _ch_table
    from .model import ch_system
    out = {}
    for sig in ("logs", "spans"):
        try:
            out[chschema.table(ch_system(), sig)] = _ch_table(chschema.local_ddl(ch_system(), "db", sig))[0]
        except (OSError, ValueError):
            pass
    return out


def _mappings(os_rec, repo_root):
    """{index name without the round suffix: mapping}: live (D-120 capture) where there is one, else the repo file."""
    out, src = {}, {}
    for _t, ix, _s, _sh, f in os_targets():
        d = _rj(os.path.join(repo_root, "schemas", "opensearch", f), {}) or {}
        out[ix], src[ix] = d.get("mappings") or {}, "repo file"
    for name, v in ((os_rec or {}).get("indices") or {}).items():
        base = re.sub(r"-r\d+$", "", name)
        if base in out and v.get("mapping"):
            out[base], src[base] = v["mapping"], "live"
    return out, src


def field_map_html(fm, ch_src, os_src) -> str:
    out = ['<p class="note">Generated from the loader code when this report was built, not written by hand: the '
           'ClickHouse column of each canonical column is the one the insert statement places it in '
           '(<code>ch_insert.PLACEMENT</code>, the same in both ClickHouse schemas); the OS-OPT field is found by '
           'changing that one column in a one-row batch and recording which document fields <code>osdocs.docs</code> '
           'then writes differently. Schemas checked: ClickHouse %s, OS-OPT %s. A dash: the schema does not store '
           'that column (its value is in a map already, or the schema has no place for it).'
           '</p>' % (escape(ch_src), escape(", ".join("%s %s" % kv for kv in sorted(os_src.items()))))]
    iss = fm["issues"]
    out.append("<p><b>%s</b></p>" % ("Complete: every column and field of every schema checked is written from a "
                                    "canonical column, and every canonical column is loaded." if not iss else
                                    "%d issue(s): see the list below the map." % len(iss)))
    for sig in ("logs", "spans"):
        ixs = fm["indices"][sig]
        rows = []
        for r in fm["rows"][sig]:
            ch = r.get("ch")
            rows.append(["<code>%s</code>" % escape(r["column"]),
                         "<code>%s</code>" % escape(r["arrow"]) if r.get("arrow") else "-",
                         ("yes" if r["nullable"] else "no") if r.get("nullable") is not None else "-",
                         ("<code>%s</code> %s" % (escape(ch[0]), escape(ch[1]))) if ch else status_span("unmapped")]
                        + [", ".join("<code>%s</code>" % escape(f) for f in r["os"].get(ix) or []) or "-"
                           for ix in ixs])
        out.append("<h5>%s</h5>" % escape(sig) + table(["canonical column", "Arrow type", "nullable",
                                                        "ClickHouse column (type)"] + ixs, rows))
    if iss:
        out.append(table(["schema", "issue", ""], [[escape(a), status_span("unmapped") + " " + escape(b), escape(c)]
                                                   for a, b, c in iss]))
    return "".join(out)


# ------------------------------------------------------------------ generated statements

def other_os_files(lock, repo_root=None) -> list:
    """D-248, D-251: the OS-OPT index files whose sha256 the run recorded differs from this tree's."""
    rec = (lock or {}).get("schema_files") or {}
    here = file_hashes(repo_root, gen=lock_gen(lock))
    return sorted(k for k, v in rec.items() if k.startswith("opensearch/obench-") and k in here and here[k] != v)


def generated_html(env, db, lock=None, repo_root=None) -> str:
    from .. import chschema
    from ..loaders import ch_insert, os_bulk
    from .model import ch_system
    cs = ch_system()
    db = db or "<db>"
    cluster = (env.get("ch") or {}).get("cluster", "obench")
    out = ['<p class="note">The statements the loaders send, generated by the loader code from the repository files '
           'with this run\'s names: on every ClickHouse node a <code>_local</code> MergeTree table and a Distributed '
           'table over the cluster (sharding key <code>%s</code>), and the OS-OPT index create bodies as written in '
           'the repository files.</p>' % escape(chschema.SHARD_KEY)]
    for target in ("logs", "spans"):
        t = ch_insert.table(cs, target)
        try:
            out.append("<details><summary>ClickHouse <code>%s.%s_local</code> and <code>%s.%s</code></summary>"
                       "<pre>%s;</pre><pre>%s;</pre></details>" % (
                           escape(db), t, escape(db), t, escape(ch_insert.local_ddl(db, target, env, cs)),
                           escape(ch_insert.dist_ddl(db, target, cluster, cs))))
        except Exception as e:  # noqa: BLE001
            out.append('<p class="note">%s: %s</p>' % (escape(target), escape(str(e)[:200])))
    rnd = re.sub(r"^obench_", "", db) if db.startswith("obench_") else "<round>"
    for target in os_bulk.TARGETS:
        try:
            body = os_bulk.index_body(env, target) if (env.get("os") or {}).get("count") else None
        except Exception:  # noqa: BLE001
            body = None
        if body is None:
            continue
        ix = os_bulk.TARGETS[target][2][:-len("-index.json")] + "-" + rnd
        out.append("<details><summary>OS-OPT <code>PUT /%s</code></summary><pre>%s</pre></details>" % (
            escape(ix), escape(json.dumps(body, indent=1, sort_keys=True))))
    oth = other_os_files(lock, repo_root) if lock else []
    if oth:
        out.append('<p class="note">This run created its OS-OPT indexes from another version of %s (the hashes it '
                   'recorded differ from this tree\'s): the bodies above are this tree\'s, and the settings the '
                   'indexes loaded with are those of the live indices above.</p>' % escape(", ".join(oth)))
    return "".join(out)


# ------------------------------------------------------------------ sections

SUMMARY = ('<p>This section shows every schema the run used in three forms: the files in the repository, the '
           'statements the loaders sent, and what the servers held after the load. It also maps every column of the '
           'canonical Parquet data to its ClickHouse column and OS-OPT field.</p>')


def _summary(items) -> str:
    return SUMMARY + "<ul>%s</ul>" % "".join("<li>%s: <b>%s</b></li>" % (escape(a), b) for a, b in items)


def _g03_text(rows):
    if not rows:
        return "no load-check records"
    bad = sum(1 for r in rows if "mismatch" in r[-1])
    return "all %d values match" % len(rows) if not bad else "%d of %d values differ" % (bad, len(rows))


def _g15_ok(run_path):
    a = _unit(run_path, "COMPAT-os")
    r = _rj(os.path.join(a, "compat", "template-retest.json"), None) if a else None
    return None if not r else bool(r.get("templates_ok"))


def _os_ok(os_rec, repo_root, lock=None):
    """True / False: the live indices carry every setting and mapping of their repository file; "other" when the run
    created an index from another version of its file (D-248, D-251: this tree's file is not the one it ran)."""
    from .envinfo import template_diff
    if not os_rec or not os_rec.get("indices"):
        return None
    for ix, d in os_rec["indices"].items():
        td = template_diff(ix, d, repo_root, os_rec.get("layout"), lock)      # the run's layout (envinfo.os_live)
        if td.get("other_version"):
            return False if td["mapping_diff"] else "other"        # the D-248/D-251 change touched settings only
        if not td.get("template") or td["settings_changed"] or td["mapping_diff"]:
            return False
    return True


def _yn(v, yes="yes", no="no"):
    return "not captured" if v is None else (yes if v else "<b>%s</b>" % no)


def _info(run_path, repo_root):
    from . import envinfo
    env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
    lock = _rj(os.path.join(run_path, "versions.lock.json"), {}) or {}
    rec = ch_live(run_path)
    db = _load_db(run_path, rec, env)
    os_rec = envinfo.os_live(run_path)
    ds = envinfo._rj(os.path.join(run_path, envinfo.SUMMARY), {}) or {}
    return {"path": run_path, "id": os.path.basename(run_path.rstrip("/")), "env": env, "lock": lock, "ch": rec,
            "db": db, "os": os_rec, "ds": ds}


def _fm(i, repo_root):
    live = _live_ch_columns(i["ch"], i["db"]) if i["ch"].get("nodes") else {}
    chc = live or _repo_ch_columns(repo_root)
    maps, src = _mappings(i["os"], repo_root)
    try:
        fm = field_map(chc, maps, parquet_of(i["path"], i["ds"]), (i["os"] or {}).get("layout") or "typed")
    except Exception as e:  # noqa: BLE001 - the loader code needs pyarrow; the rest of the section does not
        fm = {"rows": {"logs": [], "spans": []}, "indices": {"logs": [], "spans": []},
              "issues": [("field map", "not generated", "%s: %s" % (type(e).__name__, str(e)[:200]))]}
    return fm, ("live tables" if live else "repo DDL"), src


def run_section(run_path, repo_root) -> str:
    from . import envinfo
    i = _info(run_path, repo_root)
    chk = ch_check(i["ch"], i["env"], i["db"]) if i["ch"].get("nodes") else None
    fm, ch_src, os_src = _fm(i, repo_root)
    g03 = envinfo.identity_rows(run_path, i["ds"])
    files, frows = files_html(repo_root, i["lock"])
    rec_bad = sum(1 for r in frows if "mismatch" in r[-1])
    items = [
        ("repository schema files", "%d files; %s%s" % (len(frows), "every hash the run recorded matches" if not rec_bad
                                                        else "<b>%d recorded hash(es) differ</b>" % rec_bad,
                                                        gone_text(repo_root, [i["lock"]]))),
        ("every ClickHouse node holds the same tables and settings", _yn(chk and chk["nodes_same"]) if chk else
         "not captured"),
        ("live ClickHouse tables equal the repository DDL", (_yn(not chk["differences"]) + (
            " (%d element(s) written out by ClickHouse itself)" % chk["added"] if not chk["differences"] else ""))
         if chk else "not captured"),
        ("live OS-OPT indices carry every setting and mapping of their repository file", (
            "created from another version of the file (see the live indices)" if _os_ok(i["os"], repo_root, i["lock"])
            == "other" else _yn(_os_ok(i["os"], repo_root, i["lock"])))),
        ("field map complete", _yn(not fm["issues"], "yes", "%d issue(s)" % len(fm["issues"]))),
        ("same rows on both systems (G-03)", escape(_g03_text(g03))),
        ("unmodified AWS OTel templates load on the build under test (G-15)", _yn(_g15_ok(run_path), "pass", "fail")),
    ]
    return (_summary(items)
            + "<h3>Same rows on both systems (G-03)</h3>" + envinfo.identity_html(g03)
            + "<h3>Side by side</h3>" + envinfo.schema_html(repo_root, i["lock"], run_path)
            + "<h3>Field map</h3>" + field_map_html(fm, ch_src, os_src)
            + "<h3>Live ClickHouse tables</h3>" + ch_live_html(i["ch"], i["env"], i["db"])
            + "<h3>OS-OPT domain and live indices</h3>" + envinfo.os_live_html(i["os"], repo_root, i["lock"])
            + "<h3>Canonical Parquet schema</h3>" + parquet_html(parquet_of(run_path, i["ds"]))
            + "<h3>Statements the loaders send</h3>" + generated_html(i["env"], i["db"], i["lock"], repo_root)
            + "<h3>Schema files</h3>" + files
            + "<h3>G-15: the AWS OTel templates on the build under test</h3>" + g15_html(run_path))


def campaign_section(run_paths, repo_root) -> tuple:
    """(html, doc) for the merged report: whether every round had identical live schemas on each system, one copy,
    and the per-round differences."""
    from . import envinfo
    infos = [_info(p, repo_root) for p in run_paths]
    if not infos:
        return "", {}
    have = [i for i in infos if i["ch"].get("nodes")]
    sigs = {}
    for i in have:
        sigs.setdefault(ch_sig(i["ch"], i["db"]), []).append(i["id"])
    checks = {i["id"]: ch_check(i["ch"], i["env"], i["db"]) for i in have}
    os_have = [i for i in infos if (i["os"] or {}).get("domain")]
    os_same = len({envinfo._live_sig(i["os"]) for i in os_have}) <= 1 if os_have else None
    first = have[0] if have else infos[0]
    fm, ch_src, os_src = _fm(first, repo_root)
    g03 = [r for i in infos for r in envinfo.identity_rows(i["path"], i["ds"], i["id"])]
    files, frows = files_html(repo_root, first["lock"])
    rec_bad = sum(1 for i in infos for r in files_html(repo_root, i["lock"])[1] if "mismatch" in r[-1])
    ch_same = (len(sigs) == 1) if have else None
    items = [
        ("rounds with a live ClickHouse capture", "%d of %d" % (len(have), len(infos))),
        ("identical live ClickHouse schemas in every captured round", _yn(ch_same)),
        ("every node of every round holds the same tables and settings",
         _yn(all(c["nodes_same"] for c in checks.values())) if checks else "not captured"),
        ("live ClickHouse tables equal the repository DDL in every round",
         _yn(not any(c["differences"] for c in checks.values())) if checks else "not captured"),
        ("identical live OS-OPT domain configuration, index settings and mappings in every captured round",
         _yn(os_same)),
        ("repository schema files", "%d files; %s%s" % (len(frows), "every hash the rounds recorded matches"
                                                        if not rec_bad else "<b>%d recorded hash(es) differ</b>" % rec_bad,
                                                        gone_text(repo_root, [i["lock"] for i in infos]))),
        ("field map complete", _yn(not fm["issues"], "yes", "%d issue(s)" % len(fm["issues"]))),
        ("same rows on both systems (G-03)", escape(_g03_text(g03))),
        ("AWS OTel templates (G-15)", ", ".join("%s %s" % (escape(i["id"]), _yn(_g15_ok(i["path"]), "pass", "fail"))
                                               for i in infos)),
    ]
    per = []
    for i in infos:
        c = checks.get(i["id"])
        per.append([escape(i["id"]), escape(str(i["db"] or "-")),
                    ", ".join(sorted({"ClickHouse " + _v(n.get("version")) for n in i["ch"].get("nodes") or []}))
                    or "not captured",
                    _yn(c["nodes_same"]) if c else "-", (_yn(not c["differences"])) if c else "-",
                    escape(", ".join(rid for rid in next((v for v in sigs.values() if i["id"] in v), []))) or "-",
                    escape(", ".join(sorted({k.split(".", 1)[0] for k in i["ch"].get("tables") or {}} - {i["db"]})))
                    or "none",
                    escape(str(i["ch"].get("captured_at") or "-")) + (" (%s)" % escape(i["ch"]["note"])
                                                                      if i["ch"].get("note") else "")])
    diffs = ""
    if have and len(sigs) > 1:
        base = json.loads(ch_sig(have[0]["ch"], have[0]["db"]))
        drows = []
        for i in have[1:]:
            other = json.loads(ch_sig(i["ch"], i["db"]))
            for k in sorted(set(base["tables"]) | set(other["tables"])):
                if base["tables"].get(k) != other["tables"].get(k):
                    drows.append([escape(i["id"]), "<code>%s</code>" % escape(k), "table differs from %s" % escape(
                        have[0]["id"])])
            if base["nodes"] != other["nodes"]:
                drows.append([escape(i["id"]), "nodes", "version, timezone, cluster or settings differ from %s"
                              % escape(have[0]["id"])])
        diffs = "<h4>Differences between rounds</h4>" + table(["round run", "what", ""], drows)
    html = (_summary(items)
            + "<h3>Same rows on both systems (G-03)</h3>" + envinfo.identity_html(g03, merged=True)
            + "<h3>Side by side</h3>" + envinfo.schema_html(repo_root, first["lock"], first["path"])
            + "<h3>Field map</h3>" + field_map_html(fm, ch_src + (" of %s" % first["id"] if have else ""), os_src)
            + "<h3>Live ClickHouse tables</h3>"
            + table(["round run", "database", "version", "nodes identical", "equals repo DDL",
                     "rounds with this exact schema", "other databases at capture time", "captured"], per) + diffs
            + ("<h4>The live tables of %s (the same in every round%s)</h4>" % (
                escape(first["id"]), "" if ch_same else " except the differences above") if have else "")
            + ch_live_html(first["ch"], first["env"], first["db"], first["id"] if have else None)
            + "<h3>OS-OPT domain and live indices</h3>" + envinfo.os_live_campaign_html(
                [{"id": i["id"], "path": i["path"]} for i in infos], repo_root)
            + "<h3>Canonical Parquet schema</h3>" + parquet_html(parquet_of(first["path"], first["ds"]))
            + "<h3>Statements the loaders send (%s)</h3>" % escape(first["id"]) + generated_html(
                first["env"], first["db"], first["lock"], repo_root)
            + "<h3>Schema files</h3>" + files
            + "<h3>G-15: the AWS OTel templates on the build under test (%s)</h3>" % escape(first["id"])
            + g15_html(first["path"]))
    doc = {"ch_live": {i["id"]: i["ch"] for i in infos}, "ch_identical_across_rounds": ch_same,
           "os_identical_across_rounds": os_same, "field_map_issues": fm["issues"],
           "run_schema_files": run_schema_files(infos),                     # D-286: what the runs recorded
           "build_tree_schema_files": file_hashes(repo_root, gen=lock_gen(first["lock"]))}               # the tree that built this report
    return html, doc


def run_schema_files(infos) -> dict:
    """D-286: the schema files the campaign's round runs recorded (versions.lock.json `schema_files`, D-125), not those
    of the tree that builds the report: {"files": the one set when every round recorded the same (None when they
    differ or none recorded any), "agree": bool, "by_run": {run id: files or None (no such record)}, "source"}."""
    by = {i["id"]: (dict((i["lock"] or {}).get("schema_files")) if isinstance((i["lock"] or {}).get("schema_files"),
                                                                              dict) else None) for i in infos}
    got = [v for v in by.values() if v is not None]
    agree = bool(got) and len(got) == len(by) and all(v == got[0] for v in got)
    return {"files": got[0] if agree else None, "agree": agree, "by_run": by,
            "source": "versions.lock.json schema_files of each round run (D-125)"}


# SPDX-License-Identifier: Apache-2.0
"""The two ClickHouse schemas the benchmark loads and scores side by side, each compared with OS-OPT on its own.

  ch  the OpenTelemetry Collector ClickHouse exporter's tables (opentelemetry-collector-contrib v0.159.0,
      exporter/clickhouseexporter/internal/sqltemplates/logs_table.sql and traces_table.sql), kept byte for byte in
      schemas/clickhouse/exporter/ below a header. The statement sent is the template with its parameters filled
      the way the exporter fills them: database and table name, no ON CLUSTER, engine `MergeTree()`, no TTL, and the
      text indexes of ClickHouse >= 26.2 (`HasFullTextSearch`; the release under test is 26.10). Tables: otel_logs,
      otel_spans (the traces template under the table name the catalog reads).
  cs  the ClickStack tables (schemas/clickhouse/clickstack/, obench.clickstack.ddl): the seed DDL with its
      placeholders filled (TTL INTERVAL 3650 DAY). Tables: otel_logs, otel_traces.

Both: one `<table>_local` MergeTree table per node and a Distributed table of the plain name over them, sharded on
SHARD_KEY. Rows of one trace sit on one node, so a trace join (Q42, Q43) runs on each node; logs without a trace id
are spread at random. Every node runs in UTC: the tables' DateTime64(9) columns have no time zone.
"""
from __future__ import annotations

import hashlib
import re

from .catalog import REPO_ROOT
from .clickstack import ddl as csddl

SYSTEMS = ("ch", "cs")
EXPORTER_DIR = REPO_ROOT + "/schemas/clickhouse/exporter"
HEADER_END = "-- END OF HEADER\n"
TABLES = {"ch": {"logs": "otel_logs", "spans": "otel_spans"},
          "cs": {"logs": "otel_logs", "spans": "otel_traces"}}
EXPORTER_FILES = {"logs": "otel_logs.sql", "spans": "otel_spans.sql"}
EXPORTER_ENGINE = "MergeTree()"         # the exporter's default table engine (config.go tableEngineString)
SHARD_KEY = "if(TraceId = '', rand(), cityHash64(TraceId))"
LABEL = {"ch": "ClickHouse, OpenTelemetry exporter schema", "cs": "ClickHouse, ClickStack schema"}
SHORT = {"ch": "CH exporter", "cs": "ClickHouse (ClickStack)"}


def check_system(system: str) -> str:
    if system not in SYSTEMS:
        raise ValueError("not a ClickHouse schema: %r" % system)
    return system


W2 = "w2"                               # D-308: the W2 table (obench.w2schema), the same on every ClickHouse system


def database_for(names: dict, system: str, target: str) -> str:
    """The database of one target: the W2 database for `w2` (obench.w2schema), else the schema's (database())."""
    if target == W2:
        check_system(system)
        return names["w2_database"]
    return database(names, system)


def database(names: dict, system: str) -> str:
    """The database of one schema in a load's names (obench.env.names): exporter `ch_database`, ClickStack
    `cs_database`."""
    return names["cs_database" if check_system(system) == "cs" else "ch_database"]


def table(system: str, signal: str) -> str:
    if signal == W2:
        from . import w2schema
        check_system(system)
        return w2schema.TABLE
    return TABLES[check_system(system)][signal]


# ------------------------------------------------------------------ exporter template
def _exporter_file(signal: str) -> str:
    with open("%s/%s" % (EXPORTER_DIR, EXPORTER_FILES[signal]), encoding="utf-8") as f:
        return f.read()


def exporter_source(signal: str) -> str:
    """The template exactly as tagged upstream (everything below the header)."""
    txt = _exporter_file(signal)
    if HEADER_END not in txt:
        raise ValueError("%s has no header end line" % EXPORTER_FILES[signal])
    return txt.split(HEADER_END, 1)[1]


def exporter_sha256(signal: str) -> str:
    return hashlib.sha256(exporter_source(signal).encode()).hexdigest()


def exporter_header(signal: str) -> dict:
    out = {}
    for line in _exporter_file(signal).split(HEADER_END, 1)[0].splitlines():
        for key, pre in (("source_url", "-- Source: "), ("tag", "-- Tag: "), ("license", "-- License: "),
                         ("sha256", "-- sha256 of the source file: ")):
            if line.startswith(pre):
                out[key] = line[len(pre):].split(" (")[0].strip() if key == "tag" else line[len(pre):].strip()
    return out


def _go_ident(s: str) -> str:
    """text/template `ident` of the exporter's embed.go: backticks, embedded backticks escaped."""
    return "`%s`" % s.replace("`", "\\`")


def _go_quote(s: str) -> str:
    """Go fmt %q of a printable ASCII string: double quotes, with backslash and double quote escaped."""
    if not all(32 <= ord(c) < 127 for c in s):
        raise ValueError("identifier %r is not printable ASCII" % s)
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"')


def _trim_actions(t: str) -> str:
    """Apply text/template's `{{-` (trim the whitespace before the action)."""
    return re.sub(r"\s*\{\{-\s*", "{{", t)


def render_logs_template(t: str, db: str, name: str, full_text: bool = True) -> str:
    """logs_table.sql through the constructs it uses: ident, the HasFullTextSearch branch, Engine, TTL (empty) and
    ClusterString (empty). Anything else left in the text is an error (the template changed)."""
    t = _trim_actions(t)
    m = re.search(r"\{\{if \.HasFullTextSearch\}\}(.*?)\{\{else\}\}(.*?)\{\{end\}\}", t, re.S)
    if not m:
        raise ValueError("logs template: no HasFullTextSearch branch")
    t = t[:m.start()] + (m.group(1) if full_text else m.group(2)) + t[m.end():]
    for pat, val in ((r"\{\{ident \.Database\}\}", _go_ident(db)), (r"\{\{ident \.TableName\}\}", _go_ident(name)),
                     (r"\{\{\.ClusterString\}\}", ""), (r"\{\{\.Engine\}\}", EXPORTER_ENGINE), (r"\{\{\.TTL\}\}", "")):
        if not re.search(pat, t):
            raise ValueError("logs template: %s missing" % pat)
        t = re.sub(pat, lambda _m: val, t)
    if "{{" in t:
        raise ValueError("logs template keeps an action: %s" % re.findall(r"\{\{[^}]*\}\}", t))
    return t


def render_traces_template(t: str, db: str, name: str) -> str:
    """traces_table.sql through fmt.Sprintf(database, table, cluster string, engine, TTL), as renderCreateTracesTableSQL
    calls it (exporter_traces.go)."""
    args = [_go_quote(db), _go_quote(name), "", EXPORTER_ENGINE, ""]
    verbs = re.findall(r"%[qs]", t)
    if verbs != ["%q", "%q", "%s", "%s", "%s"] or "%%" in t:
        raise ValueError("traces template: unexpected verbs %s" % verbs)
    it = iter(args)
    return re.sub(r"%[qs]", lambda _m: next(it), t)


def exporter_local_ddl(db: str, signal: str) -> str:
    name = table("ch", signal) + "_local"
    src = exporter_source(signal)
    sql = render_logs_template(src, db, name) if signal == "logs" else render_traces_template(src, db, name)
    return sql.strip().rstrip(";").strip()


# ------------------------------------------------------------------ both schemas
def local_ddl(system: str, db: str, signal: str) -> str:
    """The per-node CREATE TABLE of one schema and signal."""
    if signal == W2:
        from . import w2schema
        check_system(system)
        return w2schema.local_ddl(db)
    if check_system(system) == "cs":
        return csddl.local_ddl(db, signal)
    return exporter_local_ddl(db, signal)


def dist_ddl(system: str, db: str, signal: str, cluster: str) -> str:
    if signal == W2:
        from . import w2schema
        return w2schema.dist_ddl(db, cluster)
    t = table(system, signal)
    return ("CREATE TABLE IF NOT EXISTS %s.%s AS %s.%s_local ENGINE = Distributed(%s, %s, %s_local, %s)"
            % (db, t, db, t, cluster, db, t, SHARD_KEY))


def substitutions(system: str, db: str, signal: str) -> list:
    """What obench fills in or changes in each source, with the reason (shown in the report)."""
    if check_system(system) == "cs":
        return csddl.substitutions(db, signal)
    t = table("ch", signal)
    out = [{"from": "database, table name", "to": "%s, %s_local" % (db, t),
            "reason": "one MergeTree table per node; a Distributed table %s.%s sits over them" % (db, t)},
           {"from": "cluster string", "to": "(empty)", "reason": "each node creates its own table (no ON CLUSTER)"},
           {"from": "engine", "to": EXPORTER_ENGINE, "reason": "the exporter's default engine"},
           {"from": "TTL", "to": "(empty)", "reason": "the exporter's default: no TTL"}]
    if signal == "logs":
        out.append({"from": "HasFullTextSearch", "to": "true",
                    "reason": "the exporter uses the text indexes on ClickHouse 26.2 and later"})
    return out

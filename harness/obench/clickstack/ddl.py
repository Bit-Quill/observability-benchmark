# SPDX-License-Identifier: Apache-2.0
"""The ClickStack DDL (D-124): read from schemas/clickhouse/clickstack/*.sql (the source file byte for byte below a
header), the only substitutions obench makes, and a normalized comparison of each created table's SHOW CREATE TABLE
with the substituted source, so a reader sees that nothing else changed.

Substitutions (each one is listed in the report):
  ${DATABASE}.otel_logs / ${DATABASE}.otel_traces -> <db>.otel_logs_local / <db>.otel_traces_local: one MergeTree
      table per node, as every obench ClickHouse table (a Distributed table of the source name sits over them);
  ${LOGS_TTL} / ${TRACES_TTL} -> INTERVAL 3650 DAY: ClickStack's migrate tool fills them from a duration (default
      720h = toIntervalDay(30)); the generated rows are dated 2026-01-01..08, so the default TTL would drop every
      part at its first merge. G-03c shows that no row expired.
The goose migration marker (`-- +goose Up`, a comment line) is not sent; nothing else of the text changes.
"""
from __future__ import annotations

import hashlib
import re

from ..catalog import REPO_ROOT

SRC_DIR = REPO_ROOT + "/schemas/clickhouse/clickstack"
HEADER_END = "-- END OF HEADER\n"
TTL_VALUE = "INTERVAL 3650 DAY"
REPO_URL = "https://github.com/hyperdxio/hyperdx"
# signal -> ClickStack table, repo file, TTL placeholder, the obench table it is copied from
TABLES = {"logs": {"table": "otel_logs", "file": "otel_logs.sql", "ttl": "LOGS_TTL", "obench": "otel_logs"},
          "spans": {"table": "otel_traces", "file": "otel_traces.sql", "ttl": "TRACES_TTL", "obench": "otel_spans"}}
# D-124: the Distributed table over the per-node tables never receives inserts (the copy writes each node's own
# table, so every row stays on the shard the round's load put it on); its key follows D-16 without RowId
SHARD_KEY = "if(TraceId = '', rand(), cityHash64(TraceId))"


def cs_database(db: str) -> str:
    """The ClickStack database of a load database: obench_r1 -> obench_r1_cs."""
    if not re.fullmatch(r"[a-z0-9_]+", db or ""):
        raise ValueError("bad database name %r" % db)
    return db + "_cs"


def is_ours(db: str) -> bool:
    """Only databases this addendum creates may be dropped by it: <load db>_cs and the scratch <load db>_csdev."""
    return bool(re.fullmatch(r"obench_[a-z0-9_]+_cs(dev)?", db or ""))


def _read(signal: str) -> str:
    with open("%s/%s" % (SRC_DIR, TABLES[signal]["file"]), encoding="utf-8") as f:
        return f.read()


def header(signal: str) -> dict:
    """{source_url, commit, license, sha256} from the repo file's header."""
    out = {}
    for line in _read(signal).split(HEADER_END, 1)[0].splitlines():
        for key, pre in (("source_url", "-- Source: "), ("commit", "-- Commit: "), ("license", "-- License: "),
                         ("sha256", "-- sha256 of the source file: ")):
            if line.startswith(pre):
                out[key] = line[len(pre):].split(" (")[0].strip() if key == "commit" else line[len(pre):].strip()
    return out


def source_text(signal: str) -> str:
    """The source file's text exactly as committed upstream (everything below the header)."""
    txt = _read(signal)
    if HEADER_END not in txt:
        raise ValueError("%s has no header end line" % TABLES[signal]["file"])
    return txt.split(HEADER_END, 1)[1]


def source_sha256(signal: str) -> str:
    return hashlib.sha256(source_text(signal).encode()).hexdigest()


def substitutions(db: str, signal: str) -> list:
    t = TABLES[signal]
    return [{"from": "${DATABASE}.%s" % t["table"], "to": "%s.%s_local" % (db, t["table"]),
             "reason": "one MergeTree table per node, as every obench ClickHouse table; a Distributed table named "
                       "%s.%s sits over them" % (db, t["table"])},
            {"from": "${%s}" % t["ttl"], "to": TTL_VALUE,
             "reason": "the generated rows are dated 2026-01-01..08; ClickStack's default (720h, toIntervalDay(30)) "
                       "would drop every part at its first merge. G-03c shows no row expired"}]


def local_ddl(db: str, signal: str) -> str:
    """The statement sent to every node: the source with the substitutions above, the goose marker comment left
    out. Raises when a placeholder is left (a changed source)."""
    sql = source_text(signal)
    for s in substitutions(db, signal):
        if s["from"] not in sql:
            raise ValueError("source DDL of %s has no %s" % (signal, s["from"]))
        sql = sql.replace(s["from"], s["to"])
    if "${" in sql:
        raise ValueError("source DDL of %s keeps a placeholder: %s" % (signal, re.findall(r"\$\{\w+\}", sql)))
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("-- +goose")]
    return "\n".join(lines).strip().rstrip(";").strip()


def dist_ddl(db: str, signal: str, cluster: str) -> str:
    t = TABLES[signal]["table"]
    return ("CREATE TABLE IF NOT EXISTS %s.%s AS %s.%s_local ENGINE = Distributed(%s, %s, %s_local, %s)"
            % (db, t, db, t, cluster, db, t, SHARD_KEY))


# ------------------------------------------------------------------ normalized comparison
# How ClickHouse writes a statement back (SHOW CREATE TABLE) differs from the source in form only; each rule maps the
# source form to the server's form. Both texts go through the same rules, then are compared clause by clause.
NORMALIZE = [
    ("IF NOT EXISTS dropped", r"CREATE TABLE IF NOT EXISTS", "CREATE TABLE"),
    ("Delta codec written with its byte width (8 for the 8-byte DateTime64)", r"\bDelta\s*(?=[,)])", "Delta(8)"),
    ("x::T written as CAST(x, 'T')", r"(\w+)::(Array\(Tuple\(String, String\)\))", r"CAST(\1, '\2')"),
    ("(arr) -> written as arr ->", r"\((\w+)\)\s*->", r"\1 ->"),
    ("INTERVAL n DAY written as toIntervalDay(n)", r"INTERVAL\s+(\d+)\s+DAY", r"toIntervalDay(\1)"),
    ("spaces around = made uniform", r"\s*=\s*", " = "),
]
TEXT_GRANULARITY = "100000000"


def _split_top(s: str, sep: str = ",") -> list:
    out, depth, cur, q = [], 0, [], None
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "'`":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def normalize(sql: str) -> list:
    """Clause list of a CREATE TABLE statement: the head, one entry per column and index, then ENGINE, PARTITION BY,
    ORDER BY, TTL, SETTINGS (each setting its own entry), in the normalized form."""
    s = "\n".join(ln for ln in sql.splitlines() if not ln.strip().startswith("--"))
    s = re.sub(r"\s+", " ", s).strip().rstrip(";").strip()
    for _, pat, rep in NORMALIZE:
        s = re.sub(pat, rep, s)
    i = s.index("(")
    depth, j = 0, i
    for j in range(i, len(s)):
        if s[j] == "(":
            depth += 1
        elif s[j] == ")":
            depth -= 1
            if depth == 0:
                break
    head, body, tail = s[:i].strip(), s[i + 1:j], s[j + 1:].strip()
    items = []
    for it in _split_top(body):
        it = re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", it))
        # a text index without GRANULARITY gets the type's default, which SHOW CREATE TABLE writes out
        if it.startswith("INDEX ") and " TYPE text(" in it and " GRANULARITY " not in it:
            it += " GRANULARITY " + TEXT_GRANULARITY
        items.append(it)
    parts = re.split(r"\s(?=(?:ENGINE|PARTITION BY|ORDER BY|PRIMARY KEY|TTL|SETTINGS)\b)", tail)
    clauses = []
    for p in parts:
        p = p.strip()
        if p.startswith("SETTINGS "):
            clauses += ["SETTING " + x for x in _split_top(p[len("SETTINGS "):])]
        elif p:
            clauses.append(p)
    return [head] + items + clauses


def diff(source_sql: str, show_create: str) -> list:
    """Differences between the substituted source and the server's statement, after normalization:
    [{kind: only_source|only_server|changed, source, server}]. Empty when only form differs."""
    a, b = normalize(source_sql), normalize(show_create)
    out = []
    key = lambda x: x.split(" ", 2)[1] if x.startswith(("INDEX ", "SETTING ")) else x.split(" ", 1)[0]
    ka, kb = {key(x): x for x in a}, {key(x): x for x in b}
    for k, v in ka.items():
        if k not in kb:
            out.append({"kind": "only_source", "source": v, "server": None})
        elif kb[k] != v:
            out.append({"kind": "changed", "source": v, "server": kb[k]})
    for k, v in kb.items():
        if k not in ka:
            out.append({"kind": "only_server", "source": None, "server": v})
    if not out and [key(x) for x in a] != [key(x) for x in b]:
        out.append({"kind": "order", "source": " | ".join(key(x) for x in a), "server": " | ".join(key(x) for x in b)})
    return out


def table_settings(show_create: str) -> dict:
    """The table-level SETTINGS of a CREATE statement: {name: value}."""
    return {x[len("SETTING "):].split(" = ", 1)[0]: x.split(" = ", 1)[1] for x in normalize(show_create)
            if x.startswith("SETTING ") and " = " in x}

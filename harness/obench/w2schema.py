# SPDX-License-Identifier: Apache-2.0
"""W2 schemas (the second workload, generator/obgen/w2.py) on both systems, with the same index presence.

  ClickHouse  schemas/clickhouse/w2/w2_logs.sql: `w2_logs_local` (MergeTree ORDER BY timestamp) on every node and a
              Distributed table `w2_logs` over them, sharded on SHARD_KEY. Indexes: a text index (array tokenizer:
              the whole value is one token, D-364) on trace_id, span_id and pod; a text index (splitByNonAlpha) on
              lower(message); none on container. Every OS-indexed column has an inverted index on both systems.
  OS-OPT      schemas/opensearch/w2/obench-w2-index.json: the current logs index's settings (shards, replicas,
              codec, composite Parquet + Lucene format) without its sort, plus the file's settings (sort by the
              timestamp alone, the analyzer) and mappings. Indexed: trace_id, span_id, pod (keyword) and message
              (text, analyzer w2_split); every other string a keyword with `index: false`.

Shard key: cityHash64(timestamp, pod) (D-348). A request id is shared by the lines of one hop and is empty on the
background lines, so it no longer spreads rows evenly; the nanosecond time and the pod together are close to unique
per row, so rows spread evenly over the shards and the layout is the same on every load (rand() would differ per
load); no W2 query filters on both, so the key gives no query a shard-pruning advantage. The OS-OPT index routes
documents by its own id, also evenly.

The message tokens: ClickHouse `tokens(lower(m), 'splitByNonAlpha')` lowers the ASCII letters (lower() changes no
other character) and splits on every byte that is neither an ASCII letter or digit nor a byte >= 0x80, so a
non-ASCII character is always inside a token. OS_TOKEN_SPLIT is the same set of characters (every ASCII character
but letters and digits) and the char filter lowers A-Z only; `tokens()` is the Python model of both, checked against
the live systems on generated messages (obench.w2schema.os_tokens, ch_tokens_sql).
"""
from __future__ import annotations

import copy
import json
import re

from .catalog import REPO_ROOT

CH_FILE = REPO_ROOT + "/schemas/clickhouse/w2/w2_logs.sql"
OS_FILE = REPO_ROOT + "/schemas/opensearch/w2/obench-w2-index.json"
# D-416: the W2 body for a general-engine domain (obench.genlayout), selected by env `os_w2_layout` "gen"
GEN_FILE = REPO_ROOT + "/schemas/opensearch/gen/obench-w2-gen-index.json"
LAYOUTS = ("default", "gen")
LOGS_FILE = REPO_ROOT + "/schemas/opensearch/obench-logs-index.json"
TABLE = "w2_logs"
SHARD_KEY = "cityHash64(timestamp, pod)"
INDEXED_OS = ("message", "pod", "span_id", "trace_id")
OS_TOKEN_SPLIT = r"[\u0000-\u002F\u003A-\u0040\u005B-\u0060\u007B-\u007F]+"
NAME_RX = re.compile(r"^[a-z][a-z0-9_]*$")


def database(names: dict) -> str:
    """The W2 database of a load: the exporter database name with `_w2` appended (obench.env.names)."""
    return names["ch_database"] + "_w2"


def os_index(names: dict) -> str:
    """The W2 index of a load: the logs index name with `-logs-` replaced by `-w2-` (obench-w2-r1)."""
    n = names["os_logs"]
    return n.replace("-logs-", "-w2-", 1) if "-logs-" in n else n + "-w2"


def _ident(x: str) -> str:
    if not NAME_RX.match(x):
        raise ValueError("not a plain identifier: %r" % x)
    return x


def ch_source() -> str:
    with open(CH_FILE, encoding="utf-8") as f:
        return f.read()


def local_ddl(db: str) -> str:
    """The per-node CREATE TABLE (comments removed, placeholders filled)."""
    body = "\n".join(l for l in ch_source().splitlines() if not l.startswith("--")).strip()
    return body.replace("{db}", _ident(db)).replace("{table}", TABLE + "_local").rstrip(";")


def dist_ddl(db: str, cluster: str) -> str:
    db = _ident(db)
    return ("CREATE TABLE IF NOT EXISTS %s.%s AS %s.%s_local ENGINE = Distributed(%s, %s, %s_local, %s)"
            % (db, TABLE, db, TABLE, _ident(cluster), db, TABLE, SHARD_KEY))


def os_file_text() -> str:
    """The W2 OS-OPT schema file as it is in this tree (its sha256 is the one a run records, D-383)."""
    with open(OS_FILE, encoding="utf-8") as f:
        return f.read()


def os_file() -> dict:
    with open(OS_FILE, encoding="utf-8") as f:
        return json.load(f)


def layout(env: dict | None) -> str:
    """D-416: the run's W2 index layout: `default` (the W2 file over the logs settings) or `gen`."""
    lay = str(((env or {}).get("os_w2_layout")) or "default")
    if lay not in LAYOUTS:
        raise ValueError("unknown os_w2_layout %r (one of %s)" % (lay, ", ".join(LAYOUTS)))
    return lay


def os_body(logs_body: dict | None = None, layout_: str = "default") -> dict:
    """The index body sent at create time: the logs index's settings without its sort, the W2 file's settings and
    mappings on top (the `_comment` is not sent). D-416: `layout_` gen is the committed general-engine body."""
    if layout_ == "gen":
        with open(GEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    if logs_body is None:
        with open(LOGS_FILE, encoding="utf-8") as f:
            logs_body = json.load(f)
    w = os_file()
    st = {k: copy.deepcopy(v) for k, v in (logs_body.get("settings") or {}).items() if not k.startswith("index.sort.")}
    st.update(copy.deepcopy(w["settings"]))
    return {"settings": st, "mappings": copy.deepcopy(w["mappings"])}


def tokens(s: str) -> list:
    """Model of both tokenizers: ASCII letters lowered, then the maximal runs of ASCII letters and digits and
    non-ASCII characters (every byte of a non-ASCII UTF-8 character is >= 0x80)."""
    low = "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)
    return [t for t in re.split(OS_TOKEN_SPLIT, low) if t]


def ch_tokens_sql(messages: list) -> str:
    """One SELECT that returns (i, tokens(lower(m), 'splitByNonAlpha')) for every message, inline data (no table)."""
    rows = "\n".join(json.dumps({"i": i, "m": m}, ensure_ascii=False) for i, m in enumerate(messages))
    if "$$" in rows:
        raise ValueError("a message holds $$")
    return ("SELECT i, tokens(lower(m), 'splitByNonAlpha') AS t FROM format(JSONEachRow, 'i UInt32, m String', $$\n"
            "%s\n$$) ORDER BY i" % rows)


def os_analyze_body(message: str) -> dict:
    return {"analyzer": "w2_split", "text": message}


def os_tokens(resp: dict) -> list:
    return [t["token"] for t in (resp or {}).get("tokens", [])]

# SPDX-License-Identifier: Apache-2.0
"""The OS-OPT logs layout of a run (D-299, D-313): `single` (the default: one logs index, created from
schemas/opensearch/obench-logs-index.json) or `daily` (one logs index per UTC day behind an alias, the layout of
ClickStack's `otel_logs` table: `PARTITION BY toDate(Timestamp)`, `ORDER BY (toStartOfFiveMinutes(Timestamp),
ServiceName, Timestamp)`, with the index set of that table: the "ch-exact" mapping). The spans index is the same in both
layouts.

A run selects the daily layout with env `os_logs_layout` {layout: daily, name: <logs name>}; the campaign engine
writes it from the job's `params.os_logs_layout` (`check` refuses any other key). In the daily layout `name` is the
run's logs name (obench.context.targets_for): the loader writes `_bulk` bodies to it and every query reads it, as in
the single layout. Under that name the cluster holds (schemas/opensearch/daily/, `{logs}` is the name):

  `<logs>-daily`      ingest pipeline (obench-logs-ch-exact-pipeline.json): a script sets `ts_bucket_5m` to
                      `@timestamp` rounded down to 300,000 ms (the value of `toStartOfFiveMinutes`); a second script
                      writes the keys and the `key=value` items of the resource, log and scope attributes into six
                      arrays (`resource_attr_keys`, `resource_attr_items`, `log_attr_*`, `scope_attr_*`: the values
                      ClickHouse's `mapKeys(...)` and `*AttributeItems` columns index); `date_index_name` sends the row
                      to `<logs>-yyyy.MM.dd` of its UTC day (the value of `toDate`); the loader's timestamps are
                      ISO-8601 text with nine fraction digits and `Z` (obench.loaders.osdocs.iso_ns), so the date
                      format is `strict_date_optional_time_nanos` (the processor's default format reads none of them)
  `<logs>-daily`      composable index template for `<logs>-*` (obench-logs-ch-exact-template.json, priority 100): the
                      ch-exact mapping (strict; `body` with the `ch_split_non_alpha` analyzer, no norms, no stored
                      copy and no `keyword` sub-field; `index: false` on every keyword ClickHouse does not index; the
                      six arrays as `multi_value` keywords; `ts_bucket_5m`), its analysis and sort
                      [ts_bucket_5m, service_name, @timestamp] ascending, its Parquet compression (ZSTD level 3 for
                      the whole index and a per-field ZSTD list of 100 fields, D-319); every other setting (shards, replicas,
                      codec, the composite Parquet + Lucene format, T1 settings) is the single layout's logs body's
                      (obench.loaders.os_bulk.index_body), so the two cannot drift; the alias `<logs>`
  `<logs>-write`      the write index of the alias (obench-logs-ch-exact-write.json): the template's settings (6 shards
                      since D-319), `index.default_pipeline` `<logs>-daily`; it stays empty, every row moves to its
                      day's index, which the template creates on its first row

Before D-319 the pipeline and the template were named `<logs>-ch-exact` and the write index had 1 shard; `drop` also
removes objects of those names, and a report of such a run renders from its own records.

`ensure` creates the three, `drop` removes them and every day index, `members` lists the indices behind the alias,
`align_mappings` (after the load) puts every field any of them maps into the mapping of each that lacks it,
`expand` turns a run's index names into the concrete indices the per-index checks read, `settings_check` is D-249's
check of a reused daily layout (each day index against the template, the write index against its body and empty, the
pipeline and template present and equal to the files).

D-367: `ch-exact` is a third layout: one logs index under the run's logs name, created from
schemas/opensearch/chexact/obench-logs-chexact-index.json (the daily template's ch-exact mapping with `severity.text`
indexed and without `ts_bucket_5m`, the composite format, 6 shards, sort [@timestamp, service_name] ascending, both
caches false, the template's analysis and Parquet compression), with `index.default_pipeline` `<logs>-attrs`
(obench-logs-chexact-pipeline.json: only the daily pipeline's attribute script, no bucket and no day routing). A run
selects it with env `os_logs_layout` {layout: ch-exact, name: <logs name>}. TC-ING-01 creates the pipeline before the
index; the loader writes to the index, whose default pipeline fills the six attribute arrays. The ch-exact mapping's
two query forms stay (D-314's attribute filter, D-347's `| fields -` of the six arrays); the newest-N sort of D-303
does not apply (the index sort starts with @timestamp), nor does D-315's catalog-form reading (one layout).

D-375: `ch-exact-np` is the ch-exact layout with no ingest pipeline and only the fields the queries filter on
indexed: the index is created from schemas/opensearch/chexact/obench-logs-chexact-np-index.json, the ch-exact file
without `index.default_pipeline` and with `attributes.session.id` not indexed (with the ch-exact file's settings;
D-404: `resource.attributes.service.name` stays `index: false`, as in the ch-exact file, because an indexed filter
field makes the scan take a Lucene path that loses the time-range pruning), and
TC-ING-01 creates no pipeline. The six attribute key and item arrays stay in the mapping and stay empty. Everything
else, the query forms included, is the ch-exact layout's.

The shard pre-filter (`analytics.query.pre_filter_shard_size`, default 128) runs only for a query over at least that
many shards. On Amazon OpenSearch Service a domain owner cannot change it (`PUT _cluster/settings` answers that the
payload is not allowed) and the PPL endpoint takes no per-request value (HTTP 400 "contains unrecognized parameter"),
so the benchmark never sets it and runs with the domain's value (D-345): `prefilter_enter` reads the value in effect
and its source before a run's first unit, `in_effect` reads it again before every timed OS-OPT unit (D-316), and every
OS-OPT unit's manifest carries the record (`os_query_settings`).
"""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path

LAYOUTS = ("single", "daily", "ch-exact", "ch-exact-np", "ch-exact-gen")
DEFAULT = "single"
# D-367: the layouts whose PPL logs texts render in the layout's own form (layout_text)
RENDERED = ("daily", "ch-exact", "ch-exact-np", "ch-exact-gen")
# D-375: the layouts of one logs index with the ch-exact mapping, and the index file of each
CHEXACT = ("ch-exact", "ch-exact-np", "ch-exact-gen")
CHX_INDEX = {"ch-exact": "obench-logs-chexact-index.json", "ch-exact-np": "obench-logs-chexact-np-index.json"}
# D-416: ch-exact-gen, the ch-exact-np mapping for a general-engine domain (obench.genlayout), in schemas/opensearch/gen/
GEN = "ch-exact-gen"
GEN_INDEX = "gen/obench-logs-gen-index.json"
NO_PIPELINE = ("ch-exact-np", "ch-exact-gen")


def index_file(layout: str) -> str:
    """The schema file a ch-exact layout creates its logs index from, relative to schemas/opensearch."""
    return GEN_INDEX if layout == GEN else "chexact/" + CHX_INDEX[layout]
DIR = Path(__file__).resolve().parents[2] / "schemas" / "opensearch" / "daily"
FILES = {"pipeline": "obench-logs-ch-exact-pipeline.json", "template": "obench-logs-ch-exact-template.json",
         "write": "obench-logs-ch-exact-write.json"}
CHX_DIR = Path(__file__).resolve().parents[2] / "schemas" / "opensearch" / "chexact"
CHX_FILES = {"index": "obench-logs-chexact-index.json", "pipeline": "obench-logs-chexact-pipeline.json"}
# D-313: the settings the template file contributes; every other setting of a day index is the single layout's
# D-319: plus the Parquet compression of the 17:25 template (ZSTD level 3, and the per-field ZSTD list)
TEMPLATE_SETTINGS = ("index.sort.field", "index.sort.order", "analysis", "index.parquet.compression_type",
                     "index.parquet.compression_level", "index.parquet.compression.field",
                     "index.parquet.compression.value")
LEGACY_SUFFIX = "-ch-exact"          # D-313 names of the pipeline and the template, before D-319
ATTR_MAPS = ((("resource",), "resource_attr_keys", "resource_attr_items"), ((), "log_attr_keys", "log_attr_items"),
             (("instrumentationScope",), "scope_attr_keys", "scope_attr_items"))
PREFILTER = "analytics.query.pre_filter_shard_size"
RECORD = "os-query-settings.json"
ALIGN_FILE = "mapping-align.json"
BUCKET_MS = 300_000
FAIRNESS = (
    "The daily layout lays the OS-OPT logs out as ClickStack's otel_logs table is laid out: one index per UTC day "
    "(PARTITION BY toDate(Timestamp)) sorted by the 5-minute bucket, service and time (ORDER BY "
    "(toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)). The ingest pipeline that computes the bucket and the "
    "day runs on the OpenSearch data nodes during the load, so its cost is in OS-OPT's load time, as ClickHouse's "
    "partitioning and sorting are in its own. The ts_bucket_5m field and the empty write index are in OS-OPT's "
    "storage. A query over the whole 7-day range fans out to every day index's shards plus the write index's.")
NEWEST_TEXT = (
    "On this layout the OS-OPT texts that keep the newest or oldest N logs rows by time (Q2, Q4, Q6, Q27, Q28, Q32) "
    "sort by ts_bucket_5m first and then by the time, in the same direction (D-303): the same rows in the same order, "
    "in the day indices' key order, as the ClickHouse texts order by ClickStack's key (D-293, D-346); the query texts "
    "listed in the catalog are those of the single layout.")
PIPELINE_TEXT = (
    "Only the write index runs the ingest pipeline (its index.default_pipeline); the day indices have none. The loader "
    "always writes to the alias (each action line of a Parquet-built body names the alias; pre-built bodies are posted "
    "to /<alias>/_bulk), so every row passes through the pipeline; a bulk naming a day index directly would skip it and "
    "leave ts_bucket_5m and the six attribute arrays empty. The second script writes each attribute value as text "
    "(Painless toString: a long 200 gives http.response.status_code=200, a boolean gives =true), which is the text "
    "ClickHouse's string maps hold for the same rows; the S data was checked for long, double and boolean values.")
SEARCH_TEXT = (
    "On this layout the attribute filter of Q35's search command (resource.attributes.cloud.region=us-east-*) is "
    "written as where like(resource.attributes.`cloud.region`, 'us-east-%') (D-314): the attribute keywords have "
    "index: false here, and the engine refuses a search-command filter on them (HTTP 400 \"[query_string] is not "
    "supported\"); the LIKE is the one the ClickHouse text runs (ResourceAttributes['cloud.region'] LIKE "
    "'us-east-%').")
HELPERS_TEXT = (
    "On this layout the OS-OPT texts that return whole log rows (Q3, Q6, Q27, Q33, Q39) end with | fields - "
    "ts_bucket_5m and the six attribute key and item arrays (D-347): those fields exist only so the day indices mirror "
    "ClickStack's sort key and attribute text indexes, which ClickHouse keeps out of its rows, so both systems return "
    "the log record's own fields, as on the single layout.")


def conf(env: dict) -> dict:
    c = (env or {}).get("os_logs_layout") or {}
    if not isinstance(c, dict):
        raise ValueError("os_logs_layout must be a mapping, got %r" % (c,))
    return c


def of(env: dict) -> str:
    """The run's logs layout (`single` when the env names none)."""
    lay = conf(env).get("layout") or DEFAULT
    if lay not in LAYOUTS:
        raise ValueError("unknown logs layout %r (one of %s)" % (lay, ", ".join(LAYOUTS)))
    return lay


def logs_name(env: dict) -> str | None:
    """The logs name of a daily run (the alias), None in the single and ch-exact layouts."""
    if of(env) != "daily":
        return None
    return _name(env, "daily")


def _name(env: dict, lay: str) -> str:
    n = conf(env).get("name")
    if not n or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", str(n)):
        raise ValueError("the %s logs layout needs os_logs_layout.name (lower-case index name), got %r" % (lay, n))
    return str(n)


def is_chexact(env: dict) -> bool:
    """One logs index with the ch-exact mapping (`ch-exact` or `ch-exact-np`, D-375)."""
    return of(env) in CHEXACT


def has_attr_pipeline(env: dict) -> bool:
    """D-375: the ch-exact layout runs the attribute pipeline; ch-exact-np runs none."""
    return of(env) == "ch-exact"


def index_name(env: dict) -> str | None:
    """D-367: the logs index name of a ch-exact run (one index, not an alias), None in the other layouts."""
    if not is_chexact(env):
        return None
    return _name(env, of(env))


def name_of(env: dict) -> str | None:
    """The logs name the layout gives (the daily alias or the ch-exact index), None in the single layout."""
    return logs_name(env) or index_name(env)


KEYS = ("layout", "name")


def check(env: dict) -> None:
    """Refuse an `os_logs_layout` key the benchmark does not read: a key that is silently ignored would look like a
    setting of the run (D-345 removed `pre_filter_shard_size`: the domain's value is used)."""
    extra = sorted(set(conf(env)) - set(KEYS))
    if extra:
        raise ValueError("os_logs_layout takes only %s, got %s (pre_filter_shard_size is the domain's own setting, "
                         "which the benchmark reads and does not set, D-345)" % (", ".join(KEYS), ", ".join(extra)))


def object_names(logs: str, legacy: bool = False) -> dict:
    """The names of the layout's objects; `legacy`: the D-313 names of a run from before D-319."""
    sfx = LEGACY_SUFFIX if legacy else "-daily"
    return {"alias": logs, "pipeline": logs + sfx, "template": logs + sfx, "write": logs + "-write",
            "pattern": logs + "-*", "day_prefix": logs + "-"}


def _file(kind: str, logs: str) -> dict:
    txt = (DIR / FILES[kind]).read_text()
    return json.loads(txt.replace("{logs}", logs))


def pipeline_body(logs: str) -> dict:
    return _file("pipeline", logs)


def daily_index_body(env: dict, logs: str | None = None) -> dict:
    """{settings, mappings} every day index must have (D-313): the settings of the single layout's logs body
    (os_bulk.index_body: the schema file of the run's D-164 layout plus T1 creation settings) with the template file's
    sort and analysis in place of the single sort, and the template file's ch-exact mapping."""
    from .loaders.os_bulk import index_body
    base = index_body(env, "logs")
    t = _file("template", logs or "x")["template"]
    st = {k: v for k, v in (base.get("settings") or {}).items() if not k.startswith("index.sort.")}
    st.update({k: copy.deepcopy(v) for k, v in t["settings"].items() if k in TEMPLATE_SETTINGS})
    return {"settings": st, "mappings": copy.deepcopy(t["mappings"])}


def template_body(env: dict, logs: str) -> dict:
    f = _file("template", logs)
    b = daily_index_body(env, logs)
    return {"index_patterns": f["index_patterns"], "priority": f["priority"],
            "template": {"settings": b["settings"], "mappings": b["mappings"], "aliases": f["template"]["aliases"]}}


def write_index_body(logs: str) -> dict:
    return _file("write", logs)


def write_index_settings(env: dict, logs: str) -> dict:
    """The settings the write index must have: a day index's, with the write body's on top."""
    st = dict(daily_index_body(env, logs)["settings"])
    st.update(write_index_body(logs)["settings"])
    return st


# ------------------------------------------------------------------ D-367: the ch-exact mapping in one index
def _chx_file(kind: str, logs: str, layout: str = "ch-exact") -> dict:
    if kind == "index" and layout == GEN:             # D-416
        return json.loads((CHX_DIR.parent / GEN_INDEX).read_text().replace("{logs}", logs))
    f = CHX_INDEX[layout] if kind == "index" else CHX_FILES[kind]
    return json.loads((CHX_DIR / f).read_text().replace("{logs}", logs))


def chexact_pipeline_name(logs: str) -> str:
    return logs + "-attrs"


def chexact_body(logs: str, layout: str = "ch-exact") -> dict:
    """The index body of a ch-exact layout as its file gives it (settings and mapping); on `ch-exact`, with the logs
    name in its pipeline."""
    return _chx_file("index", logs, layout)


def chexact_pipeline_body(logs: str) -> dict:
    return _chx_file("pipeline", logs)


def ensure_chexact_pipeline(o, logs: str) -> int:
    n = chexact_pipeline_name(logs)
    code, j = o.json("PUT", "/_ingest/pipeline/%s" % n, chexact_pipeline_body(logs), timeout_s=120)
    if not _ok(code):
        raise RuntimeError("ch-exact logs pipeline %s: HTTP %s %s" % (n, code, json.dumps(j)[:800]))
    return code


def drop_chexact_pipeline(o, logs: str) -> int:
    return o.json("DELETE", "/_ingest/pipeline/%s" % chexact_pipeline_name(logs), timeout_s=120)[0]


def chexact_pipeline_status(o, logs: str) -> str:
    """D-249 for the pipeline of a reused ch-exact logs index: same | differs | absent."""
    n = chexact_pipeline_name(logs)
    code, j = o.json("GET", "/_ingest/pipeline/%s" % n, timeout_s=120)
    if code == 404:
        return "absent"
    live = (j or {}).get(n) if isinstance(j, dict) else None
    return "same" if code == 200 and (live or {}).get("processors") == chexact_pipeline_body(logs)["processors"] \
        else "differs"


# the layout's sort, partition and mapping text, shared by ch-exact and ch-exact-np (D-375)
CHX_LAYOUT_TEXT = (
    "The ch-exact layout keeps the OS-OPT logs in one index sorted by time, then service (@timestamp, service_name, "
    "both ascending), with the ch-exact mapping: the fields ClickStack's otel_logs table indexes are indexed, every "
    "other field is a Parquet column only, and severity.text is also indexed, as OpenSearch indexes a keyword by "
    "default; ClickStack's table has no index on SeverityText. ClickStack partitions its logs by day and orders them by "
    "5-minute bucket, service and time; this index has no per-day split and no bucket field.")
# D-393: the sort and partition alone, for ch-exact-np, whose index set NP_FAIRNESS and the field table state
CHX_GEOMETRY_TEXT = (
    "The ch-exact-np layout keeps the OS-OPT logs in one index sorted by time, then service (@timestamp, service_name, "
    "both ascending). ClickStack partitions its logs by day and orders them by 5-minute bucket, service and time; this "
    "index has no per-day split and no bucket field. severity.text is indexed, as OpenSearch indexes a keyword by "
    "default; ClickStack's table has no index on SeverityText.")
# the pipeline's load and storage cost: ch-exact only (ch-exact-np runs no pipeline, NP_FAIRNESS)
CHX_PIPELINE_COST = (
    "The ingest pipeline that fills the six attribute key and item arrays runs on the OpenSearch data nodes during the "
    "load, so its cost is in OS-OPT's load time, and the arrays are in OS-OPT's storage, as ClickHouse's attribute "
    "indexes are in its own.")
CHX_FAIRNESS = CHX_LAYOUT_TEXT + " " + CHX_PIPELINE_COST
CHX_PIPELINE_TEXT = (
    "The index runs the ingest pipeline on every row (its index.default_pipeline). The pipeline writes each attribute "
    "value as text (Painless toString: a long 200 gives http.response.status_code=200, a boolean gives =true), which "
    "is the text ClickHouse's string maps hold for the same rows; no query reads the six arrays.")
CHX_SEARCH_TEXT = (
    "On this layout the attribute filter of Q35's search command (resource.attributes.cloud.region=us-east-*) is "
    "written as where like(resource.attributes.`cloud.region`, 'us-east-%') (D-314): the attribute keywords have "
    "index: false here, and the engine refuses a search-command filter on them; the LIKE is the one the ClickHouse "
    "text runs.")
CHX_HELPERS_TEXT = (
    "On this layout the OS-OPT texts that return whole log rows (Q3, Q6, Q27, Q33, Q39) end with | fields - and the "
    "six attribute key and item arrays (D-347): the arrays exist only to mirror ClickStack's attribute text indexes, "
    "which ClickHouse keeps out of its rows, so both systems return the log record's own fields. The newest-N texts "
    "run as the catalog gives them (sort - @timestamp | head N): the index sort starts with @timestamp.")
NP_FAIRNESS = (
    "The ch-exact-np layout is the ch-exact layout with no ingest pipeline that indexes only the fields the queries "
    "filter on (D-375): the six attribute key and item arrays are in the mapping but stay empty, so OS-OPT stores and "
    "indexes nothing for them, while ClickHouse keeps ClickStack's six attribute text indexes (mapKeys and the "
    "*AttributeItems columns) in its storage and load time; no query reads those arrays or indexes on either system. "
    "attributes.session.id is not indexed, while ClickHouse keeps idx_session_id, which no query reads. "
    "resource.attributes.service.name is not indexed either (D-404): the OS-OPT texts filter it as a Parquet column, "
    "which keeps the scan's time-range pruning, where ClickHouse filters ServiceName, the second key of its sort "
    "order.")


def iso_ms(text: str) -> int:
    """Epoch milliseconds of the loader's timestamp text (ISO-8601 UTC, up to nine fraction digits, `Z`), truncated as
    the pipeline's ZonedDateTime parse and toEpochMilli truncate it."""
    import datetime as dt
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z", str(text))
    if not m:
        raise ValueError("not an ISO-8601 UTC timestamp: %r" % (text,))
    base = dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.timezone.utc)
    return int(base.timestamp()) * 1000 + int(((m.group(2) or "") + "000")[:3])


def _date_math(name):
    """`<p{2026.01.07||/d{yyyy.MM.dd|UTC}}>` (the name date_index_name gives a document) -> `p2026.01.07`."""
    m = re.fullmatch(r"<(.*)\{(\d{4}\.\d\d\.\d\d)\|\|/d\{yyyy\.MM\.dd\|UTC\}\}>", str(name or ""))
    return m.group(1) + m.group(2) if m else name


def simulate_check(o, logs: str, docs: list) -> dict:
    """The live `_simulate` test of the pipeline (D-299, D-313): each document through `<logs>-daily`; its
    ts_bucket_5m, day index and six attribute arrays against the models (bucket_ms, day_index, attr_lists). The
    simulated `_index` is the processor's date-math name (`<{logs}-{yyyy.MM.dd||/d{yyyy.MM.dd|UTC}}>`), resolved here;
    the arrays are compared as multisets: the engine iterates an attribute map in its own order (a hash map), and the
    order of a `multi_value` keyword is not significant to a query (ClickHouse's `has()` ignores it too).
    -> {ok, http, docs: [{ok, index, want_index, bucket, want_bucket, arrays_equal, error}]}."""
    n = object_names(logs)
    code, j = o.json("POST", "/_ingest/pipeline/%s/_simulate" % n["pipeline"],
                     {"docs": [{"_index": logs, "_source": d} for d in docs]}, timeout_s=120)
    out, ok = [], code == 200
    for d, r in zip(docs, ((j or {}).get("docs") or []) if isinstance(j, dict) else []):
        got = (r or {}).get("doc") or {}
        src = got.get("_source") or {}
        ms = iso_ms(d["@timestamp"])
        want = attr_lists(d)
        arrays = {k: src.get(k) for f in ATTR_MAPS for k in f[1:] if src.get(k) is not None}
        rec = {"index": _date_math(got.get("_index")), "want_index": day_index(logs, ms),
               "bucket": src.get("ts_bucket_5m"), "want_bucket": bucket_ms(ms),
               "arrays_equal": {k: sorted(v) for k, v in arrays.items()} == {k: sorted(v) for k, v in want.items()},
               "error": json.dumps((r or {}).get("error"))[:300] if (r or {}).get("error") else None}
        rec["ok"] = (rec["index"] == rec["want_index"] and rec["bucket"] == rec["want_bucket"] and rec["arrays_equal"]
                     and not rec["error"])
        if not rec["arrays_equal"]:
            rec["arrays"], rec["want_arrays"] = arrays, want
        ok = ok and rec["ok"]
        out.append(rec)
    return {"ok": ok and len(out) == len(docs), "http": code, "docs": out}


def is_day_index(name: str, logs: str) -> bool:
    return bool(re.fullmatch(re.escape(logs) + r"-\d{4}\.\d\d\.\d\d", name or ""))


def bucket_ms(epoch_ms: int) -> int:
    """`ts_bucket_5m` of a row (the pipeline's script, for tests and checks)."""
    return epoch_ms - (epoch_ms % BUCKET_MS)


def _java_str(v) -> str:
    """Painless `v.toString()` of a JSON value of the ingest document (for attr_lists)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if v != 0 and not 1e-3 <= abs(v) < 1e7:
            raise ValueError("no Java form for %r in the model" % v)   # Java writes these with an exponent
        r = repr(v)
        return r if "." in r else r + ".0"
    if isinstance(v, list):
        return "[" + ", ".join(_java_str(x) for x in v) + "]"
    return str(v)


def attr_lists(doc: dict) -> dict:
    """The pipeline's second script on one document (D-313): for the resource, log and scope attribute maps, the
    keys and `key=value` items of every non-null leaf, a nested map's keys joined with `.`; nothing for a missing or
    empty map. The order is the script's over the document's map order (a map's own leaves first, its nested maps after
    them, last pushed first); the engine's own map order can differ, so compare the arrays as multisets."""
    out = {}
    for parent_path, kf, itf in ATTR_MAPS:
        parent = doc
        for k in parent_path:
            parent = parent.get(k) if isinstance(parent, dict) else None
        attrs = parent.get("attributes") if isinstance(parent, dict) else None
        if not isinstance(attrs, dict):
            continue
        keys, items, stack = [], [], [("", attrs)]
        while stack:
            prefix, obj = stack.pop()
            for k, v in obj.items():
                key = k if prefix == "" else prefix + "." + k
                if isinstance(v, dict):
                    stack.append((key, v))
                elif v is not None:
                    keys.append(key)
                    items.append(key + "=" + _java_str(v))
        if keys:
            out[kf], out[itf] = keys, items
    return out


def day_index(logs: str, epoch_ms: int) -> str:
    return logs + "-" + time.strftime("%Y.%m.%d", time.gmtime(epoch_ms // 1000))


def _ok(code) -> bool:
    return isinstance(code, int) and 200 <= code < 300


def members(o, logs: str) -> list:
    """The concrete indices behind the alias, sorted (the write index included); [] when the alias is absent."""
    code, j = o.json("GET", "/_alias/%s" % logs, timeout_s=120)
    if code == 404:
        return []
    if code != 200 or not isinstance(j, dict):
        raise RuntimeError("GET /_alias/%s: HTTP %s %s" % (logs, code, json.dumps(j)[:300]))
    return sorted(k for k, v in j.items() if logs in ((v or {}).get("aliases") or {}))


def ensure(o, env: dict, logs: str, *, recreate: bool = False) -> dict:
    """Create the pipeline, the template and the write index of `logs` (nothing when the alias exists, unless
    `recreate`). Refuses when an index (not an alias) is named `logs`. -> {index, created, objects}."""
    n = object_names(logs)
    if recreate:
        drop(o, logs)
    if members(o, logs):
        return {"index": logs, "created": False, "layout": "daily"}
    code, _ = o.json("HEAD", "/%s" % logs)
    if code == 200:
        raise RuntimeError("daily logs layout: %s is an index, not an alias; load into another logs name or drop "
                           "it first (an alias cannot have the name of an index)" % logs)
    steps = [("PUT", "/_ingest/pipeline/%s" % n["pipeline"], pipeline_body(logs)),
             ("PUT", "/_index_template/%s" % n["template"], template_body(env, logs)),
             ("PUT", "/%s" % n["write"], write_index_body(logs))]
    rec = {}
    for m, p, b in steps:
        code, j = o.json(m, p, b, timeout_s=300)
        rec[p] = code
        if not _ok(code):
            raise RuntimeError("daily logs layout: %s %s: HTTP %s %s" % (m, p, code, json.dumps(j)[:1200]))
    return {"index": logs, "created": True, "layout": "daily", "objects": rec}


def drop(o, logs: str) -> dict:
    """Delete every index of `logs` (the day indices and the write index), its template and its pipeline."""
    n = object_names(logs)
    out = {}
    for ix in members(o, logs):
        out[ix] = o.json("DELETE", "/%s" % ix, timeout_s=300)[0]
    out["template"] = o.json("DELETE", "/_index_template/%s" % n["template"], timeout_s=120)[0]
    out["pipeline"] = o.json("DELETE", "/_ingest/pipeline/%s" % n["pipeline"], timeout_s=120)[0]
    for kind, path in (("template", "/_index_template/"), ("pipeline", "/_ingest/pipeline/")):    # D-319: old names
        c = o.json("HEAD" if kind == "template" else "GET", path + logs + LEGACY_SUFFIX, timeout_s=120)[0]
        if c == 200:
            out["legacy " + kind] = o.json("DELETE", path + logs + LEGACY_SUFFIX, timeout_s=120)[0]
    return out


def expand(env: dict, names: list, http=None) -> list:
    """The concrete indices of a run's index names: the daily logs alias becomes its members (day indices and write
    index), every other name stays."""
    lg = logs_name(env)
    out = []
    for nm in names:
        if lg and nm == lg:
            from .backends.ppl import os_http
            out.extend(members(http or os_http(env), lg) or [nm])
        else:
            out.append(nm)
    return out


def settings_check(env: dict, http=None) -> dict:
    """D-249 for a daily logs layout: each day index's settings against the template's (daily_index_body), the write
    index's against its body and its document count 0, the pipeline equal to its file, the template present.
    -> {ok, alias, indices: {index: {kind, status, diff}}, objects: {pipeline, template}}."""
    from .backends.ppl import os_http
    from .ossettings import settings_diff
    from .tuning import of as tuning_of
    lg = logs_name(env)
    o = http or os_http(env)
    n = object_names(lg)
    skip = tuple((tuning_of(env, "os").get("after_load_settings") or {}).keys())
    want_day = daily_index_body(env, lg)["settings"]
    want_w = write_index_settings(env, lg)
    out, ok = {}, True
    mem = members(o, lg)
    if not mem:
        return {"ok": True, "alias": lg, "indices": {}, "objects": {}, "status": "absent"}
    for ix in mem:
        kind = "write" if ix == n["write"] else ("day" if is_day_index(ix, lg) else "other")
        code, j = o.json("GET", "/%s/_settings?flat_settings=true" % ix, timeout_s=120)
        live = ((j or {}).get(ix) or {}).get("settings") if isinstance(j, dict) else None
        if code != 200 or not isinstance(live, dict):
            out[ix] = {"kind": kind, "status": "unreadable (HTTP %s)" % code, "diff": []}
            ok = False
            continue
        if kind == "other":
            out[ix] = {"kind": kind, "status": "differs", "diff": [{"setting": "name", "want": n["day_prefix"]
                                                                    + "yyyy.MM.dd or " + n["write"], "live": ix}]}
            ok = False
            continue
        from .caches import explain
        d = explain(settings_diff(want_w if kind == "write" else want_day, live, skip))
        if kind == "write":
            c2, cnt = o.json("GET", "/_cat/indices/%s?format=json&h=docs.count" % ix, timeout_s=120)
            docs = int((cnt or [{}])[0].get("docs.count") or 0) if c2 == 200 and isinstance(cnt, list) else None
            if docs != 0:
                d.append({"setting": "docs.count", "want": "0", "live": None if docs is None else str(docs)})
        out[ix] = {"kind": kind, "status": "differs" if d else "same", "diff": d}
        ok = ok and not d
    objs = {}
    code, j = o.json("GET", "/_ingest/pipeline/%s" % n["pipeline"], timeout_s=120)
    live_p = (j or {}).get(n["pipeline"]) if isinstance(j, dict) else None
    objs["pipeline"] = ("absent" if code == 404 else "same" if (
        code == 200 and (live_p or {}).get("processors") == pipeline_body(lg)["processors"]) else "differs")
    code, j = o.json("GET", "/_index_template/%s" % n["template"], timeout_s=120)
    tl = ((j or {}).get("index_templates") or [{}])[0].get("index_template") if code == 200 else None
    if code == 404 or not tl:
        objs["template"] = "absent"
    else:
        td = settings_diff(want_day, ((tl.get("template") or {}).get("settings") or {}), skip)
        objs["template"] = "same" if not td and tl.get("index_patterns") == [n["pattern"]] else "differs"
    ok = ok and objs["pipeline"] == "same" and objs["template"] == "same"
    return {"ok": ok, "alias": lg, "indices": out, "objects": objs}


def settings_problem(rec: dict) -> str | None:
    if rec.get("ok"):
        return None
    parts = ["%s %s" % (k, v) for k, v in sorted((rec.get("objects") or {}).items()) if v != "same"]
    for ix, r in sorted((rec.get("indices") or {}).items()):
        if r["status"] != "same":
            parts.append("%s: %s" % (ix, "; ".join("%s is %s, the layout gives %s" % (
                x["setting"], json.dumps(x["live"]), "no value" if x["want"] is None else json.dumps(x["want"]))
                for x in r["diff"][:3]) or r["status"]))
    return ("the daily logs layout on the domain was not created from the current layout files (D-249, D-299); "
            "load the logs again: " + "; ".join(parts))[:1500]


# ------------------------------------------------------------------ newest-N in the day indices' key order
# D-303: a PPL top-N on time is answered from the index sort only when the sort's leading key is the query's sort
# key: on the single index (sort @timestamp first) `sort - @timestamp | head N` reads each shard from its end and
# stops; on a day index (sort ts_bucket_5m first) the same text sorts every matching row of every shard. In the daily
# layout the logs texts sort by (ts_bucket_5m, @timestamp) in the same direction instead, which is the same order
# (the bucket is @timestamp rounded down, so it never decreases as @timestamp grows) and the same rows, as the
# ClickHouse texts order by (toStartOfFiveMinutes(Timestamp), Timestamp) for ClickStack's key (D-293, D-346).
_DROPS = ("stats", "eventstats", "fields", "join", "lookup", "top", "rare", "timechart", "chart", "dedup", "rename",
          "patterns", "parse", "grok", "spath")
_SORT = re.compile(r"^sort\s+(-\s*)?(`@timestamp`|@timestamp|(\w+))\s*$")


def newest_sort(text: str, logs: str) -> str:
    """The daily layout's form of a PPL text over `logs`: its first sort, when it orders raw rows by @timestamp (or
    by a field `eval`'d from it) alone, becomes (ts_bucket_5m, that key) in the same direction. Any other text is
    returned unchanged."""
    raw = text.split("|")
    pipes = [x.strip() for x in raw]
    m0 = re.match(r"^source\s*=\s*([^\s|]+)\s*$", pipes[0] if pipes else "")
    if not m0 or m0.group(1) != logs:
        return text
    alias = {"`@timestamp`", "@timestamp"}
    for i, cmd in enumerate(pipes[1:], 1):
        word = cmd.split(None, 1)[0] if cmd else ""
        if word == "eval":
            for a, b in re.findall(r"(\w+)\s*=\s*(`@timestamp`|@timestamp)\s*(?:,|$)", cmd[4:]):
                alias.add(a)
            continue
        if word in _DROPS:
            return text
        if word == "sort":
            m = _SORT.match(cmd)
            if not m or m.group(2) not in alias:
                return text
            d = "- " if m.group(1) else ""
            lead, tail = raw[i][:len(raw[i]) - len(raw[i].lstrip())], raw[i][len(raw[i].rstrip()):]
            raw[i] = lead + "sort %sts_bucket_5m, %s%s" % (d, d, m.group(2)) + tail     # the text's own spacing
            return "|".join(raw)
    return text


# D-314: a search-command filter `<attr field>=<prefix>*` on an attribute keyword. With `index: false` (the ch-exact
# mapping) the engine answers HTTP 400 "[query_string] is not supported on [<field>] for this index"; the daily layout's
# text filters with the LIKE the ClickHouse text runs instead (same rows: a prefix wildcard is a LIKE prefix match).
_SEARCH_ATTR = re.compile(r"^(\s*source\s*=\s*)(\S+)\s+(resource\.attributes|attributes)\.([A-Za-z0-9_.-]+)="
                          r"([A-Za-z0-9-]+)\*\s*\|")


def search_like(text: str, logs: str) -> str:
    """The daily layout's form of a PPL text whose search command filters one attribute keyword by a prefix
    wildcard: the same filter as `where like(<field>, '<prefix>%')`. Any other text is returned unchanged."""
    m = _SEARCH_ATTR.match(text)
    if not m or m.group(2) != logs:
        return text
    return "%s%s | where like(%s.`%s`, '%s%%') |%s" % (m.group(1), logs, m.group(3), m.group(4), m.group(5),
                                                      text[m.end():])


# D-347: the fields the daily layout adds to every row only to mirror ClickStack's sort key and its attribute text
# indexes. They are not log data, ClickStack returns their counterparts in no query (toStartOfFiveMinutes is in ORDER
# BY only, the mapKeys / *AttributeItems indexes are skip-index expressions), and the ClickHouse texts select the log
# record's own columns. A text that returns whole rows leaves them out, so it returns the same record as on the single
# layout (at tier XS they doubled the payload of Q6, 1.81 MB to 3.79 MB for 1,000 rows).
ATTR_FIELDS = ("resource_attr_keys", "resource_attr_items", "log_attr_keys", "log_attr_items", "scope_attr_keys",
               "scope_attr_items")
HELPER_FIELDS = ("ts_bucket_5m",) + ATTR_FIELDS
# the commands after which a text no longer returns the whole rows of the index (an explicit field list, an
# aggregation, or the rows of another source)
_PROJECTS = ("fields", "table", "stats", "top", "rare", "timechart", "chart", "join", "lookup", "append", "appendcol",
             "patterns")


def whole_row_fields(text: str, logs: str, fields: tuple = HELPER_FIELDS) -> str:
    """The daily layout's form of a PPL text over `logs` that returns whole rows: the same text with `| fields - `
    and `fields` (the HELPER_FIELDS; ATTR_FIELDS on the ch-exact layout, D-367) appended. Any other text (a field
    list, an aggregation, another source) is unchanged."""
    pipes = [x.strip() for x in text.split("|")]
    m0 = re.match(r"^source\s*=\s*([^\s|]+)(\s|$)", pipes[0] if pipes else "")
    if not m0 or m0.group(1) != logs:
        return text
    if any((cmd.split(None, 1)[0] if cmd else "") in _PROJECTS for cmd in pipes[1:]):
        return text
    return text.rstrip() + " | fields - " + ", ".join(fields)


def layout_text(text: str, logs: str, layout: str = "daily") -> str:
    """Every rewrite of the layout on one PPL text over `logs`: on the daily layout the D-303 newest-N sort, the D-314
    attribute filter and D-347's helper fields of a whole-row text; on the ch-exact layout (D-367) the D-314 filter
    and the six attribute arrays of a whole-row text (no newest-N sort: the index sort starts with @timestamp); the
    same on ch-exact-np (D-375), whose mapping is the same."""
    if layout in CHEXACT:
        return whole_row_fields(search_like(text, logs), logs, ATTR_FIELDS)
    return whole_row_fields(search_like(newest_sort(text, logs), logs), logs)


# ------------------------------------------------------------------ the mappings behind the alias
def _leaves(props: dict, path=()) -> dict:
    """{(name, ...): leaf mapping} of a `properties` tree; an object node's own parameters stay out (a key of a
    `disable_objects` map is one flat name, as `_mapping` returns it)."""
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, dict) and "properties" in v and "type" not in v:
            out.update(_leaves(v["properties"], path + (k,)))
        elif isinstance(v, dict) and v.get("type") in (None, "object") and "properties" in v:
            out.update(_leaves(v["properties"], path + (k,)))
        else:
            out[path + (k,)] = v
    return out


def _objects(props: dict, path=()) -> dict:
    """{(name, ...): the object node's own parameters (type, dynamic, disable_objects)} of a `properties` tree."""
    out = {}
    for k, v in (props or {}).items():
        if isinstance(v, dict) and "properties" in v and v.get("type") in (None, "object"):
            out[path + (k,)] = {x: y for x, y in v.items() if x != "properties"}
            out.update(_objects(v["properties"], path + (k,)))
    return out


def _tree(leaves: dict, objects: dict | None = None) -> dict:
    """The `properties` tree of `leaves`; each object node carries its parameters from `objects`, so the keys of a
    `disable_objects` map stay flat names (without the parameter the server reads a dotted key as nested objects)."""
    root = {}
    for path, v in sorted(leaves.items()):
        node = root
        for i, k in enumerate(path[:-1]):
            o = node.setdefault(k, {})
            o.update((objects or {}).get(path[:i + 1]) or {})
            node = o.setdefault("properties", {})
        node[path[-1]] = v
    return root


def align_mappings(o, logs: str) -> dict:
    """After a daily load: every field that any index behind the alias maps (the attribute keys the load discovered
    through the dynamic templates) is put into the mapping of every index that lacks it (PUT _mapping; no document
    changes), so each index the alias names knows the same fields. The analytics engine refuses a query on a field
    that one of the indices does not map ("[query_string] is not supported on [<field>] for this index"); the empty
    write index maps none of the discovered keys and a day with few rows maps fewer than the others.
    -> {indices: {index: fields added}, fields, errors}."""
    mem = members(o, logs)
    code, j = o.json("GET", "/%s/_mapping" % logs, timeout_s=300)
    if code != 200 or not isinstance(j, dict):
        return {"indices": {}, "fields": 0, "errors": ["GET /%s/_mapping: HTTP %s" % (logs, code)]}
    props = {ix: ((j.get(ix) or {}).get("mappings") or {}).get("properties") or {} for ix in mem}
    per = {ix: _leaves(props[ix]) for ix in mem}
    union, objs = {}, {}
    for ix in mem:
        for k, v in per[ix].items():
            union.setdefault(k, v)
        for k, v in _objects(props[ix]).items():
            objs.setdefault(k, v)
    out, errors = {}, []
    for ix in mem:
        miss = {k: v for k, v in union.items() if k not in per[ix]}
        out[ix] = sorted(".".join(k) for k in miss)
        if not miss:
            continue
        c, r = o.json("PUT", "/%s/_mapping" % ix, {"properties": _tree(miss, objs)}, timeout_s=300)
        if not _ok(c):
            errors.append("%s: PUT _mapping HTTP %s %s" % (ix, c, json.dumps(r)[:300]))
    return {"indices": out, "fields": len(union), "errors": errors}


# ------------------------------------------------------------------ the shard pre-filter
# D-345: the benchmark reads the pre-filter threshold and never changes it. On Amazon OpenSearch Service a domain owner
# cannot set it (PUT _cluster/settings answers that the payload is not allowed), so the value in effect is part of the
# domain's own configuration, like its other settings (D-270), and is recorded with its source.
def prefilter_read(o) -> dict:
    code, j = o.json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true", timeout_s=120)
    if code != 200 or not isinstance(j, dict):
        return {"readable": False, "http": code}
    return {"readable": True, "persistent": (j.get("persistent") or {}).get(PREFILTER),
            "transient": (j.get("transient") or {}).get(PREFILTER),
            "default": (j.get("defaults") or {}).get(PREFILTER)}


def _effective(rd: dict):
    if not rd.get("readable"):
        return None
    for k in ("transient", "persistent", "default"):
        if rd.get(k) is not None:
            return str(rd[k])
    return None


def _source(rd: dict) -> str | None:
    """Where the value in effect comes from: transient, persistent or default (D-316)."""
    if not rd.get("readable"):
        return None
    return next((k for k in ("transient", "persistent", "default") if rd.get(k) is not None), None)


def prefilter_enter(env: dict, http=None) -> dict:
    """At the start of a run (D-345): the value in effect on the domain and its source, read only. -> the record
    (layout, read, effective, source, status: "recorded", or "not readable" when the read failed)."""
    from .backends.ppl import os_http
    o = http or os_http(env)
    rec = {"layout": of(env), "setting": PREFILTER, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    rec["read"] = prefilter_read(o)
    rec["effective"], rec["source"] = _effective(rec["read"]), _source(rec["read"])
    rec["status"] = "recorded" if rec["effective"] is not None else "not readable"
    return rec


def in_effect(env: dict, http=None) -> dict:
    """D-316: the value in effect, read back before a timed OS-OPT unit (GET _cluster/settings with the defaults):
    {value, source (transient | persistent | default), at} or {readable: false}."""
    from .backends.ppl import os_http
    rd = prefilter_read(http or os_http(env))
    if not rd.get("readable"):
        return {"readable": False, "http": rd.get("http"), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return {"value": _effective(rd), "source": _source(rd), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def unit_record(enter: dict | None, effect: dict | None = None) -> dict | None:
    """The `os_query_settings` entry of a unit's manifest: the value in effect at the start of the run with its
    source and, D-316, the value read back before the unit."""
    if not enter:
        return None
    r = {"status": enter.get("status"), "effective": enter.get("effective"), "source": enter.get("source")}
    if effect is not None:
        r["in_effect"] = effect
        if effect.get("value") is not None:
            r["effective"], r["source"] = effect.get("value"), effect.get("source")
    return {"logs_layout": enter.get("layout"), PREFILTER: r}


def _source_text(rec: dict) -> str:
    src = rec.get("source")
    if src == "default":
        return "engine default"
    if src == "persistent" and rec.get("status") == "set":
        return "persistent cluster setting, set by the benchmark"
    if src in ("persistent", "transient"):
        return "%s cluster setting, set on the domain, not by the benchmark" % src
    return "source not readable"


DOC_TEXT = (
    "What the setting does: the OpenSearch search API documents its pre_filter_shard_size request parameter as \"A "
    "prefilter size threshold for triggering a prefilter operation on search shards. If the number of shards a search "
    "request expands to exceeds this value, OpenSearch performs a prefilter operation to eliminate shards that cannot "
    "match documents based on query rewriting. Default is 128.\" "
    "(https://docs.opensearch.org/latest/api-reference/search-apis/search/). We found no public documentation of the "
    "cluster setting analytics.query.pre_filter_shard_size of the Optimized engine; that it plays the same role for "
    "PPL and SQL queries is our reading of its name and default, not a documented fact.")


# D-345: the one sentence both views add to the value in effect of a run that read it and did not set it
RECOMMENDED_TEXT = ("The next-round document recommends 1 for the daily layout, but a domain owner cannot set it on "
                    "Amazon OpenSearch Service, so the runs use the domain's value (D-345).")


def prefilter_text(enter: dict | None, effect: dict | None = None) -> str:
    """Plain sentences on the pre-filter of a run, for both report views: the value in effect with its source (read
    back before the timed units, D-316; a value the service set is never called the default). A record of a run before
    D-345, when the benchmark asked the domain for a value, keeps its own sentences."""
    if not enter:
        return ""
    st, want = enter.get("status"), enter.get("requested")
    eff = dict(enter)
    if not eff.get("source"):              # a record written before D-316: the source from its read-back
        eff["source"] = _source(eff.get("read") or {})
    if effect and effect.get("value") is not None:
        eff.update(effective=effect["value"], source=effect.get("source"))
    val = eff.get("effective") or "not readable"
    if st in ("recorded", "not readable") and "requested" not in enter:      # D-345
        if eff.get("effective") is None:
            return "%s could not be read before the run." % PREFILTER
        return ("Pre-filter threshold in effect %s (%s), read as %s before the run and before every OpenSearch "
                "unit. %s" % (val, _source_text(eff), PREFILTER, RECOMMENDED_TEXT))
    if want is None:
        if st in ("default", "cleared"):
            return "%s was %s (%s) for every unit%s." % (
                PREFILTER, val, _source_text(eff), ", after the benchmark cleared a persistent value" if st == "cleared"
                else "")
        return "%s could not be cleared before the run: %s; in effect %s (%s)." % (
            PREFILTER, (enter.get("put") or {}).get("error"), val, _source_text(eff))
    if st == "set":
        why = "the benchmark set it after the logs load, before the first timed unit, and restored the earlier value after the run"
    elif st == "refused":
        why = "the domain refused the setting, HTTP %s" % (enter.get("put") or {}).get("http")
    elif st == "pending":
        why = "not set yet: no timed unit ran after the load"
    else:
        why = st or "unknown"
    out = "%s: requested %s, in effect %s (%s; %s)." % (PREFILTER, want, val, _source_text(eff), why)
    if str(want) != str(eff.get("effective")):
        out += (" The requested configuration (pre-filter %s) was not measured: the daily layout's results here are "
                "with %s in effect." % (want, val))
    return out


# D-416: the ch-exact-gen layout's texts (the ch-exact-np texts state index: false and Parquet columns, which a
# general-engine domain does not have)
GEN_FAIRNESS = (
    "The ch-exact-gen layout is the ch-exact-np mapping on a general-engine domain with every field indexed (D-416): "
    "the same fields, types, analyzer and index sort, no composite or Parquet settings (the general engine stores "
    "the documents in Lucene, index.codec best_compression). The six attribute key and item arrays are mapped and "
    "indexed but stay empty, as there is no ingest pipeline, while ClickHouse keeps ClickStack's six attribute text "
    "indexes; no query reads those arrays or indexes on either system. attributes.session.id, "
    "resource.attributes.service.name and every other attribute key are indexed, so this index holds indexes that "
    "neither ClickStack's table nor the OS-OPT index has.")
GEN_GEOMETRY_TEXT = CHX_GEOMETRY_TEXT.replace("The ch-exact-np layout keeps the OS-OPT logs", "The ch-exact-gen layout "
                                              "keeps the OS-GEN logs")
GEN_SEARCH_TEXT = (
    "On this layout the attribute filter of Q35's search command (resource.attributes.cloud.region=us-east-*) is "
    "written as where like(resource.attributes.`cloud.region`, 'us-east-%') (D-314), the text the OS-OPT layouts run, "
    "so both OpenSearch systems run the same text; the LIKE is the one the ClickHouse text runs.")

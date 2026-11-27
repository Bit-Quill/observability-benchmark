# SPDX-License-Identifier: Apache-2.0
"""D-306: the W2 schemas on both systems (obench.w2schema): the same index presence, the OS-OPT body built from the
current logs index's settings, the tokenizer of the message equal to ClickHouse's splitByNonAlpha on lower()."""
import json
import os
import re
import sys

import pytest

from obench import osmapping, w2schema

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))


def test_os_body_is_the_logs_settings_without_the_sort_plus_the_w2_file():
    logs = json.load(open(w2schema.LOGS_FILE))
    b = w2schema.os_body()
    for k, v in logs["settings"].items():
        if not k.startswith("index.sort."):
            assert b["settings"][k] == v, k
    assert b["settings"]["index.sort.field"] == ["timestamp"] and b["settings"]["index.sort.order"] == ["asc"]
    assert "_comment" not in b and set(b) == {"settings", "mappings"}
    # a changed logs body changes the W2 body the same way (built at create time, cannot drift)
    alt = {"settings": {**logs["settings"], "index.number_of_shards": 9}}
    assert w2schema.os_body(alt)["settings"]["index.number_of_shards"] == 9


def test_same_index_presence_on_both_systems():
    ddl = w2schema.local_ddl("obench_r1_w2")
    ids = re.findall(r"INDEX \w+ (\w+) TYPE text\(tokenizer = 'array'\)", ddl)     # D-364 (was bloom_filter)
    assert sorted(ids) == ["pod", "span_id", "trace_id"]
    assert "lower(message) TYPE text(tokenizer = 'splitByNonAlpha')" in ddl
    assert not re.search(r"INDEX \w+ container", ddl)
    assert "ORDER BY (timestamp)" in ddl and "PARTITION BY" not in ddl
    props = w2schema.os_file()["mappings"]["properties"]
    indexed = sorted(k for k, v in props.items() if v["type"] in ("keyword", "text") and v.get("index", True))
    assert indexed == sorted(w2schema.INDEXED_OS)
    assert props["container"] == {"type": "keyword", "index": False}
    # D-376: documents only (no frequencies or positions) and no norms; no W2 query uses phrases or scores
    assert props["message"] == {"type": "text", "analyzer": "w2_split", "index_options": "docs", "norms": False}


def test_every_generated_column_on_both_systems():
    from obgen import w2
    ddl = w2schema.local_ddl("obench_r1_w2")
    cols = re.findall(r"^\s+(\w+) [A-Z]\w*", ddl, re.M)
    cols = [c for c in cols if c not in ("INDEX",)]
    assert cols == w2.COLUMNS
    assert list(w2schema.os_file()["mappings"]["properties"]) == w2.COLUMNS


def test_ddl_names_are_plain_and_the_shard_key_is_the_request_id():
    assert w2schema.dist_ddl("obench_r1_w2", "default").endswith("Distributed(default, obench_r1_w2, w2_logs_local, "
                                                                   "cityHash64(timestamp, pod))")
    with pytest.raises(ValueError):
        w2schema.local_ddl("x; DROP TABLE y")
    assert w2schema.database({"ch_database": "obench_r1"}) == "obench_r1_w2"
    assert w2schema.os_index({"os_logs": "obench-logs-r1"}) == "obench-w2-r1"


def test_analyzer_pattern_and_char_filter_equal_the_model():
    an = w2schema.os_file()["settings"]["analysis"]
    assert an["tokenizer"]["w2_non_alnum"]["pattern"] == w2schema.OS_TOKEN_SPLIT
    maps = an["char_filter"]["w2_ascii_lower"]["mappings"]
    assert maps == ["%s=>%s" % (chr(c), chr(c + 32)) for c in range(65, 91)]
    # the split set is exactly the ASCII characters that are not letters or digits
    rx = re.compile(w2schema.OS_TOKEN_SPLIT)
    for c in range(0x10000):
        ch = chr(c)
        if 0xD800 <= c < 0xE000:
            continue
        assert bool(rx.fullmatch(ch)) == (c < 128 and not ch.isalnum()), hex(c)


@pytest.mark.parametrize("s,toks", [
    ("GET /api/v2/x_y.z 200 17ms request_id=AB12", ["get", "api", "v2", "x", "y", "z", "200", "17ms", "request", "id",
                                                    "ab12"]),
    ("\u00c9T\u00c9 caf\u00c9 \u00b5S \u2192 x", ["\u00c9t\u00c9", "caf\u00c9", "\u00b5s", "\u2192", "x"]),
    ("a\u00a0b \U0001F600x", ["a\u00a0b", "\U0001F600x"]), ("", []), ("--", [])])
def test_token_model(s, toks):
    from obgen import w2
    assert w2schema.tokens(s) == toks == w2.split_by_non_alpha(s)


def test_ch_tokens_sql_is_one_select_over_inline_rows():
    q = w2schema.ch_tokens_sql(["a 'b'", "c\\d"])
    assert q.startswith("SELECT i, tokens(lower(m), 'splitByNonAlpha')") and "FROM format(JSONEachRow" in q
    rows = [json.loads(l) for l in q.split("$$")[1].strip().splitlines()]
    assert rows == [{"i": 0, "m": "a 'b'"}, {"i": 1, "m": "c\\d"}]
    with pytest.raises(ValueError):
        w2schema.ch_tokens_sql(["x $$ y"])


def test_w1_schema_files_and_code_hash_untouched():
    from obench.loaders import prebuilt
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")
    assert "w2" not in osmapping.FILES


def test_w1_records_and_reports_list_only_the_w1_schema_files():
    from obench.report import chlayout, schemas
    names = [n for n, _ in schemas.schema_files(catalog_root())]
    assert names and not [n for n in names if "/w2/" in "/" + n]
    assert "clickhouse/exporter/otel_logs.sql" in names and "opensearch/obench-logs-index.json" in names
    assert set(chlayout.schema_record()["files"]) == {"exporter/otel_logs.sql", "exporter/otel_spans.sql",
                                                      "clickstack/otel_logs.sql", "clickstack/otel_traces.sql"}


def catalog_root():
    from obench import catalog
    return catalog.REPO_ROOT


def test_low_cardinality_columns_are_the_few_valued_strings():
    """D-354 (proposed): LowCardinality(String) on the 12 string columns with at most a few thousand values at any
    tier; ids, the pod, paths, addresses, users and sessions stay String."""
    import re as _re
    ddl = w2schema.local_ddl("obench_r1_w2")
    lc = sorted(_re.findall(r"^\s+(\w+) LowCardinality\(String\),", ddl, _re.M))
    assert lc == sorted(["level", "host", "stream", "namespace", "container", "node", "app", "app_version",
                         "http_method", "region", "zone", "cluster"])
    for c in ("message", "pod", "trace_id", "span_id", "request_id", "http_path", "tls_fingerprint", "user_id",
              "session_id"):
        assert _re.search(r"^\s+%s String," % c, ddl, _re.M), c


def test_w2_data_check_reads_the_server_statement_with_backquoted_names():
    """D-355: SHOW CREATE TABLE writes every column name in backquotes; the W2 schema file writes them plain. The data
    check (D-294) compares the two after normalization, so the same table compares equal and a changed type does not."""
    from obench.clickstack import ddl as csddl
    src = w2schema.local_ddl("obench_r1_w2")
    live = re.sub(r"^(\s+)(\w+) ", r"\1`\2` ", src.replace("IF NOT EXISTS ", ""), flags=re.M)
    assert "`message` String" in live
    assert csddl.diff(src, live) == []
    bad = live.replace("`http_status` UInt16", "`http_status` UInt32")
    assert [d["kind"] for d in csddl.diff(src, bad)] == ["changed"]

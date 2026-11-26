# SPDX-License-Identifier: Apache-2.0
"""D-364: the W2 ClickHouse table has an inverted (text) index with the array tokenizer on trace_id, span_id and pod,
the form ClickStack's logs and traces tables use for TraceId, so every column OS-OPT indexes has an inverted index of
the same kind on ClickHouse; no bloom filter is left in the W2 table. G-19 checks, for a W2 unit, that every W2 text
that filters on an indexed column reads that index (the plan's `__text_index_<index>_` virtual column)."""
import json
import re

import pytest

from obench import catalog, render, textidx, w2schema
from obench.catalog import REPO_ROOT
from obench.clickstack import ddl as csddl
from obench.context import query_ranks
from test_textidx import Stub

INDEX_RX = re.compile(r"^\s+INDEX (\w+) (.+?) TYPE (\w+)\((.*)\)(?: GRANULARITY \d+)?,?$", re.M)


def _indexes():
    return {m.group(2): (m.group(1), m.group(3), m.group(4)) for m in INDEX_RX.finditer(w2schema.local_ddl("d"))}


def test_ids_and_pod_carry_an_array_text_index_with_their_old_names():
    ix = _indexes()
    for col in ("trace_id", "span_id", "pod"):
        assert ix[col] == ("idx_" + col, "text", "tokenizer = 'array'"), col


def test_no_bloom_filter_is_left_in_the_w2_table():
    src = w2schema.ch_source()
    body = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("--"))
    assert "bloom_filter" not in body and "tokenbf" not in body and "ngrambf" not in body
    assert {t for _, t, _ in _indexes().values()} == {"text"}


def test_message_keeps_its_split_by_non_alpha_index_and_container_has_none():
    ix = _indexes()
    assert ix["lower(message)"] == ("idx_lower_message", "text", "tokenizer = 'splitByNonAlpha'")
    assert not any(re.search(r"\bcontainer\b", expr) for expr in ix)
    assert len(ix) == 4


def test_every_os_indexed_field_has_a_ch_inverted_index():
    props = w2schema.os_file()["mappings"]["properties"]
    os_indexed = sorted(k for k, v in props.items() if v["type"] in ("keyword", "text") and v.get("index", True))
    assert os_indexed == sorted(w2schema.INDEXED_OS)
    ch_cols = {re.sub(r"^lower\((\w+)\)$", r"\1", expr): t for expr, (_, t, _) in _indexes().items()}
    assert sorted(ch_cols) == os_indexed
    assert set(ch_cols.values()) == {"text"}
    # a keyword (whole value, exact match) is indexed whole on ClickHouse too: the array tokenizer
    for k in os_indexed:
        if props[k]["type"] == "keyword":
            assert _indexes()[k][2] == "tokenizer = 'array'", k


def test_the_index_form_is_clickstacks_trace_id_form():
    with open(REPO_ROOT + "/schemas/clickhouse/clickstack/otel_logs.sql", encoding="utf-8") as f:
        cs = f.read()
    m = re.search(r"INDEX idx_trace_id TraceId TYPE (text\([^)]*\))", cs)
    assert m and m.group(1) == "text(tokenizer = 'array')"
    for col in ("trace_id", "span_id", "pod"):
        assert "INDEX idx_%s %s TYPE %s," % (col, col, m.group(1)) in w2schema.ch_source()


def test_show_create_table_form_compares_equal():
    # the server writes a text index's default GRANULARITY out; the D-294 comparison adds it to the file's form
    ddl = w2schema.local_ddl("d")
    shown = re.sub(r"(TYPE text\([^)]*\))(,?)$", r"\1 GRANULARITY 100000000\2", ddl, flags=re.M)
    assert shown != ddl
    assert csddl.normalize(shown) == csddl.normalize(ddl)


# G-19 for W2: every W2 text that filters on an indexed column must read that index's virtual column (direct read)
W2_USED = """ReadFromMergeTree (d.w2_logs_local)
  Prewhere filter column: timestamp >= '2026-01-01 00:00:00' AND __text_index_idx_trace_id_equals_78016c45 AND
    __text_index_idx_span_id_equals_1a AND __text_index_idx_pod_equals_2b AND __text_index_idx_lower_message_hasToken_3c
  Indexes:
    Skip
      Name: idx_trace_id
      Description: text GRANULARITY 100000000
      Granules: 1/236"""
# the D-306 table: the bloom filter skips granules, the predicate is evaluated on the column (no virtual column)
W2_BLOOM = """ReadFromMergeTree (d.w2_logs_local)
  Prewhere filter column: timestamp >= '2026-01-01 00:00:00' AND trace_id = '37c440512f0ed3564d61855d1f5235cb'
  Indexes:
    Skip
      Name: idx_trace_id
      Description: bloom_filter GRANULARITY 1
      Granules: 4/236"""


@pytest.fixture(scope="module")
def w2cat():
    return catalog.load_for("w2")


@pytest.fixture(scope="module")
def w2rc(w2cat, tmp_path_factory):
    el = lambda vs: [{"rows": 2, "value": v} for v in vs]
    pools = {"workload": "w2", "trace_ids": el(["t%031d" % i for i in range(3)]),
             "span_ids": el(["s%015d" % i for i in range(3)]), "request_ids": el(["r%023d" % i for i in range(3)]),
             "common_tokens": el(["id", "span"]), "pods": el(["web-gateway-0", "web-gateway-1"]),
             "container_trace": el(["fraud|t%031d" % i for i in range(3)]),
             "container_request": el(["cart|r%023d" % i for i in range(3)]),
             "common_request": el(["id|r%023d" % i for i in range(3)])}
    p = tmp_path_factory.mktemp("w2pools") / "pools.json"
    p.write_text(json.dumps(pools))
    return render.RenderContext(params=w2cat.params, pools=render.Pools.from_file(w2cat.params["pools"], str(p)),
                                targets={"os_w2": "obench-w2-r1", "clickhouse_database": "obench_r1_w2"},
                                ranks=query_ranks(w2cat))


def test_g19_w2_texts_name_the_indexes_they_filter_on(w2cat):
    got = {q: textidx.indexes_of(w2cat.get(q).text("ch", "chsql"), "w2") for q in w2cat.ids()}
    assert got["W01"] == got["W05"] == got["W12"] == got["W16"] == ["idx_trace_id"]
    assert got["W02"] == got["W13"] == ["idx_span_id"]
    assert got["W08"] == got["W19"] == ["idx_pod"]
    for q in ("W03", "W04", "W06", "W07", "W11", "W14", "W15", "W17", "W18"):
        assert got[q] == ["idx_lower_message"], q
    assert got["W09"] == got["W10"] == []
    # the W1 catalog is checked as before (idx_lower_body only)
    w1 = catalog.load()
    assert textidx.indexes_of(w1.get("Q26").text("ch", "chsql")) == ["idx_lower_body"]
    assert textidx.indexes_of(w1.get("Q26").text("ch", "chsql"), "w2") == []


def test_g19_w2_passes_on_direct_reads_and_explains_the_local_table(w2cat, w2rc):
    be = Stub(lambda text: W2_USED)
    doc = textidx.check(be, w2cat, list(w2cat.ids()), w2rc)
    assert doc["status"] == "pass", doc["detail"]
    assert {r["query"] for r in doc["checked"]} == set(w2cat.ids()) - {"W09", "W10", "W09R", "W10R"}
    assert doc["index"] == "idx_trace_id, idx_span_id, idx_lower_message, idx_pod"
    assert all(o == "indexes = 1" and "w2_logs_local" in t and "FROM w2_logs " not in t for o, t in be.seen)
    pods = {r["literals"]["pod"] for r in doc["checked"] if r["query"] == "W08"}
    assert pods == {"web-gateway-0", "web-gateway-1"}                  # every pool value


def test_g19_w2_fails_on_the_bloom_filter_table(w2cat, w2rc):
    doc = textidx.check(Stub(lambda text: W2_BLOOM), w2cat, ["W01", "W09"], w2rc)
    assert doc["status"] == "fail"
    assert doc["detail"].startswith("text index idx_trace_id not used: W01 {'trace_id': ")
    assert "__text_index_idx_trace_id" in doc["detail"]

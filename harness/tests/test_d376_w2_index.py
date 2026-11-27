# SPDX-License-Identifier: Apache-2.0
"""D-376: the W2 OpenSearch index: message indexing documents only, no norms, no sorted-set doc values
and Parquet ZSTD."""
from obench import w2schema


def test_w2_message_indexes_documents_only():
    b = w2schema.os_body()
    assert b["mappings"]["properties"]["message"] == {"type": "text", "analyzer": "w2_split",
                                                      "index_options": "docs", "norms": False}
    assert b["settings"]["index.composite.sorted_set_doc_values.enabled"] is False
    st = b["settings"]
    assert st["index.parquet.compression_type"] == "ZSTD" and st["index.parquet.compression_level"] == 3
    strings = sorted(k for k, v in b["mappings"]["properties"].items() if v["type"] in ("keyword", "text"))
    assert st["index.parquet.compression.field"] == strings and st["index.parquet.compression.value"] == ["ZSTD"] * 21
    # every other field and the analysis are unchanged
    others = {k: v for k, v in b["mappings"]["properties"].items() if k != "message"}
    assert all("index_options" not in v and "norms" not in v for v in others.values())
    assert "w2_split" in b["settings"]["analysis"]["analyzer"]


def test_no_w2_text_needs_positions_or_scores():
    import re
    from obench.catalog import load_for
    cat = load_for("w2")
    for qid, q in cat.queries.items():
        for lang in ("ppl", "sql"):
            t = q.text("os", lang) or ""
            assert not re.search(r"match_phrase|query_string|score\(|_score", t), (qid, lang)

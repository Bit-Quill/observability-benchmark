# SPDX-License-Identifier: Apache-2.0
"""D-438: the raw-response pages (D-130) name the OpenSearch system after the run's engine mode: OS-GEN on a
general-engine run; an OPTIMIZED run's page stays byte for byte as before (pinned by its sha256)."""
from __future__ import annotations

import hashlib

from obench import rawresp
from obench.report import evidence
from obench.systems import GENERAL, OPTIMIZED, os_engine

_BODY = {"status": "ok", "http_status": 200, "bytes": 17, "sha256": "ab" * 32, "encoding": "utf-8",
         "body": '{"datarows": [[1]]}', "file": "r1-TC-VAL-01-both/a1/raw-os.jsonl.gz"}
SET = {"run": "run-1", "round": 1, "test": "TC-VAL-01", "literal_set": 0, "qid": "Q42", "outcome": "match",
       "literals": {"t0": "2026-01-07 22:48:35", "window": "1h"},
       "raw": {"os": dict(_BODY), "ch": dict(_BODY, file="r1-TC-VAL-01-both/a1/raw-ch-cs.jsonl.gz"),
               rawresp.SQL_SIDE: dict(_BODY, file="r1-TC-VAL-01-both/a1/raw-os-sql.jsonl.gz")}}
# the page as the code before D-438 wrote it (an OPTIMIZED run)
OPTIMIZED_SHA = "fe2969fc017ebfbcdf5359c2101246265eb1ecb6e3223058e94fa0b5b4d49786"


def test_an_optimized_run_page_is_unchanged():
    for ctx in (None, OPTIMIZED):
        if ctx is None:
            page = evidence.raw_page("Q42", [SET])
        else:
            with os_engine(ctx):
                page = evidence.raw_page("Q42", [SET])
        assert hashlib.sha256(page.encode()).hexdigest() == OPTIMIZED_SHA
        assert "exactly as OS-OPT and ClickHouse sent it" in page and "OS-GEN" not in page


def test_a_general_engine_run_page_names_os_gen():
    with os_engine(GENERAL):
        page = evidence.raw_page("Q42", [SET])
    assert "OS-OPT" not in page
    assert "exactly as OS-GEN and ClickHouse sent it" in page
    assert '<h3 class="os">OS-GEN: ok' in page and "OS-GEN SQL variant (reported, not scored)" in page
    assert '{&quot;datarows&quot;' in page or '{"datarows"' in page       # the body itself is not touched

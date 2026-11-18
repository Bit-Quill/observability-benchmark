# SPDX-License-Identifier: Apache-2.0
"""D-88: reports label the CH results of runs that ran the previous ClickHouse layout; no number changes."""
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from obench import catalog, cli
from obench.report import chlayout
from obench.report.build import build
from obench.report.campaign import build_campaign

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("lruns")
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-ING-01,TC-STO-01", "--env", "fake", "--runs", str(root), "--run-id", "cur"]) == 0
    # the same run as a pre-D-88 run reads: no ch_schema record in versions.lock.json
    shutil.copytree(root / "cur", root / "prev")
    lock = json.loads((root / "prev" / "versions.lock.json").read_text())
    assert lock["ch_schema"]["text_index"] is True and set(lock["ch_schema"]["files"]) == {"otel_logs.sql",
                                                                                         "otel_spans.sql"}
    del lock["ch_schema"]
    (root / "prev" / "versions.lock.json").write_text(json.dumps(lock))
    shutil.rmtree(root / "prev" / "report", ignore_errors=True)
    return root


def test_previous_layout_is_labelled_and_numbers_unchanged(runs):
    build(str(runs / "cur"))
    build(str(runs / "prev"))
    cur, prev = (json.loads((runs / k / "report" / "report.json").read_text()) for k in ("cur", "prev"))
    assert cur["ch_layout"] == {"previous": False} and prev["ch_layout"]["previous"] is True
    # D-104: a unified query that runs a relabelled source text carries its label (Q26 runs S3, Q4 runs S6)
    assert prev["ch_layout"]["labels"]["Q26"] == FULL and prev["ch_layout"]["labels"]["Q4"].startswith(
        "previous CH layout (bloom_filter on TraceId)")
    assert "Q7" not in prev["ch_layout"]["labels"] and "Q31" not in prev["ch_layout"]["labels"]
    assert chlayout.label("S3") == FULL and chlayout.label("QA2") == FULL      # archived ids keep their labels
    assert chlayout.label("Q35") is None        # Q35 only covers QB10: it ran its own text
    assert cur["per_query"] == prev["per_query"] and cur["categories"] == prev["categories"]
    h_cur, h_prev = (re.sub(r'<a class="xref[^"]*" href="#[^"]*">([^<]*)</a>', r"\1", (
        runs / k / "report" / "index.html").read_text()) for k in ("cur", "prev"))      # ids are links
    assert "previous CH layout" not in h_cur.split('id="explanations"')[0]      # the appendix quotes D-88
    assert FULL in h_prev and chlayout.load_label() in h_prev and "Previous CH layout (D-88)" in h_prev
    assert "hasTokenCaseInsensitive(Body, &#x27;${term}&#x27;)" in h_prev       # the S3 predicate that ran


def test_merged_report_labels_previous_rounds(runs, tmp_path):
    p = build_campaign([str(runs / "prev")], str(tmp_path / "m"), name="t")
    h = re.sub(r"<[^>]+>", "", re.sub(r'<a class="xa"[^>]*>.*?</a>', "", Path(p).read_text()))  # ids are triggers
    d = json.loads((tmp_path / "m" / "campaign-report.json").read_text())
    assert d["ch_layout"]["previous"] and d["notes"]["D-88"] == chlayout.NOTE and FULL in h
    p2 = build_campaign([str(runs / "cur")], str(tmp_path / "c"), name="t")
    # the schema section cites D-88, so the explanations appendix quotes its text; the labels must not appear above it
    assert "previous CH layout" not in Path(p2).read_text().split('id="explanations"')[0]


FULL = "previous CH layout (tokenbf_v1 on Body, index not used by these queries), D-88"

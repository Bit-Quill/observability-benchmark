# SPDX-License-Identifier: Apache-2.0
"""D-158: a ClickStack run's reports show the ClickHouse text that ran (the ClickStack text, on its database) in the
per-round panels, the concise view, the explanations and the answer evidence; an archived exporter comparison keeps
the exporter text."""
import os
import re
from html import unescape

import pytest

from obench import catalog, cli
from obench.report import concise, evidence
from obench.report import explain as X
from obench.report.model import ch_schema

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


def _clickstack_q5(text: str):
    assert "otel_traces" in text and "has(SpanAttributeItems" in text and "otel_spans" not in text, text[:600]


@pytest.fixture(scope="module")
def cs_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("cstexts")
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only", "TC-VAL-01,TC-SER-01",
                     "--env", "fake", "--runs", str(root), "--run-id", "c"]) == 0
    return root / "c"


@pytest.fixture(scope="module")
def wa():
    return X.appendix_json(catalog.REPO_ROOT)


def test_round_report_panel_shows_the_clickstack_text(cs_run):
    html = (cs_run / "report" / "index.html").read_text()
    assert not (cs_run / "report-clickstack").exists()
    panel = html.split('id="q-Q5"')[1].split("</section>")[0]
    sql = unescape(re.search(r"<h4>ClickHouse SQL \(ClickHouse \(ClickStack\), database <code>([^<]+)</code>\)</h4>"
                             r"<pre>(.*?)</pre>", panel, re.S).group(2))
    _clickstack_q5(sql)


def test_concise_pair_shows_the_clickstack_text(wa):
    rd = wa["queries"]["Q5"]["rendered"]
    with ch_schema("cs", both=False):
        h = unescape(concise._pair(rd))
    _clickstack_q5(h.split("SQL sent to", 1)[1])
    assert rd["clickstack_database"] in h
    with ch_schema("ch"):
        h = unescape(concise._pair(rd))
    assert "otel_spans" in h.split("SQL sent to", 1)[1]           # an archived exporter comparison


def test_explain_entry_shows_the_clickstack_text(wa):
    with ch_schema("cs", both=False):
        ex = X.Explainer(catalog.REPO_ROOT, {}, wa=wa)
        body = ex.entry("Q5")
    pre = {k: unescape(v) for k, v in re.findall(r'<pre data-t="([^"]+)">(.*?)</pre>', body, re.S)}
    _clickstack_q5(pre["rendered-clickhouse_sql"])
    _clickstack_q5(pre["template-clickhouse_sql"])


def test_evidence_rebuilds_the_text_of_the_runs_clickhouse_system():
    q = catalog.load().get("Q5")
    e = {"literals": {"t0": "2026-01-07 00:00:00", "t1": "2026-01-08 00:00:00", "route": "/api/cart"}}
    with ch_schema("cs", both=False):
        t = evidence._texts(q, e, {}, 1, "run1", 10000)
    _clickstack_q5(t["ch"])
    with ch_schema("ch"):
        assert "otel_spans" in evidence._texts(q, e, {}, 1, "run1", 10000)["ch"]

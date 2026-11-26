# SPDX-License-Identifier: Apache-2.0
"""D-369: the concise headline tile names the ratio it shows, and a W2 report's Appendix 1 shows the W2 table."""
import re

from obench import chschema, w2schema
from obench.catalog import REPO_ROOT
from obench.report import concise


def _tile(g):
    doc = {"merged": {"overall": {"geomean": g, "n": 19, "per_stack": [g]}}}
    qs = [{"status": "scored", "readings": [], "ratio": g}]
    html = concise.kpis(doc, qs, [])
    big = re.search(r'<div class="k big"><div class="v">(.*?)</div><div class="l">(.*?)</div>', html)
    return big.group(1), big.group(2)


def test_ch_leads_shows_os_over_ch():
    v, label = _tile(3.10)
    assert v.startswith("3.10")
    assert label.startswith("CH has the lower hot latency: OS-OPT latency / CH latency")


def test_os_leads_shows_ch_over_os_and_says_so():
    v, label = _tile(0.596)
    assert v.startswith("1.68")                    # 1 / 0.596
    assert label.startswith("OS-OPT has the lower hot latency: CH latency / OS-OPT latency")
    assert "OS-OPT latency / CH latency" not in label


def test_no_geomean_keeps_the_ch_wording():
    _, label = _tile(None)
    assert "OS-OPT latency / CH latency" in label


def test_w2_appendix_shows_the_w2_table_not_w1():
    html = concise.tables_html(REPO_ROOT, [], "w2")
    assert w2schema.TABLE in html and "obench-w2" in html
    assert "otel_logs" not in html and "otel_traces" not in html
    assert "W2 logs" in html
    # every W2 OS-OPT field is paired with the ClickHouse column of its name (D-306)
    body = w2schema.os_body()
    for f in body["mappings"]["properties"]:
        assert "<td><code>%s</code></td>" % f in html
    assert "no ClickHouse column" not in html and "no OS-OPT field" not in html
    # the exact DDL and the body TC-ING-01 sends
    assert "CREATE TABLE" in html and "TYPE text(tokenizer = &#x27;array&#x27;)" in html


def test_w1_appendix_is_unchanged():
    assert concise.tables_html(REPO_ROOT, []) == concise.tables_html(REPO_ROOT, [], "w1")
    html = concise.tables_html(REPO_ROOT, [])
    assert chschema.table("cs", "logs") in html and w2schema.TABLE not in html

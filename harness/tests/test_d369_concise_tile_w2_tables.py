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


# ------------------------------------------------------------------ D-370: W1 Appendix 1 follows the run's layouts
import json  # noqa: E402
import os  # noqa: E402


def _run(tmp_path, name, env):
    d = tmp_path / name
    d.mkdir()
    (d / "env.json").write_text(json.dumps(env))
    return str(d)


def _sections(html):
    """{label: (header text, field-table rows text, index file text)} of each table of the appendix."""
    import html as H
    out = {}
    for m in re.finditer(r"<h3>(.*?)</h3><p class=\"sm\">(.*?)</p>(.*?)</details>", html, re.S):
        out[m.group(1)] = (" ".join(H.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split()), H.unescape(m.group(3)))
    return out


def test_runs_without_a_layout_show_the_single_and_current_files(tmp_path):
    p = _run(tmp_path, "r0", {"workload": "w1"})
    assert concise.os_schema_files([p]) == {"logs": "obench-logs-index.json", "spans": "obench-spans-index.json"}
    assert concise.tables_html(REPO_ROOT, [p]) == concise.tables_html(REPO_ROOT, [])


def test_chexact_and_improved_runs_show_their_own_files(tmp_path):
    p = _run(tmp_path, "r1", {"os_logs_layout": {"layout": "ch-exact", "name": "obench-logs-r1"},
                              "os_spans_layout": {"layout": "improved", "name": "obench-spans-i1"}})
    assert concise.os_schema_files([p]) == {"logs": "chexact/obench-logs-chexact-index.json",
                                            "spans": "improved/obench-spans-improved-index.json"}
    s = _sections(concise.tables_html(REPO_ROOT, [p]))
    head, rest = s["Logs"]
    assert "OS-OPT index obench-logs-chexact" in head
    assert "{logs}-attrs" in rest                                   # the ch-exact file, not the single one
    assert "<td><code>service_name</code></td><td class=\"mut\">keyword (index: false)</td>" in rest
    assert "<td><code>severity.text</code></td><td class=\"mut\">keyword</td>" in rest      # indexed (D-367)
    assert "<td><code>resource_attr_items</code></td>" in rest     # its own field, OS-OPT only
    assert "ts_bucket_5m" not in rest
    shead, srest = s["Spans"]
    assert "OS-OPT index obench-spans-improved" in shead and "span_attr_items" in srest


def test_daily_runs_show_the_daily_template(tmp_path):
    p = _run(tmp_path, "r2", {"os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}})
    s = _sections(concise.tables_html(REPO_ROOT, [p]))
    head, rest = s["Logs"]
    assert "OS-OPT index obench-logs-ch-exact" in head
    assert "<td><code>ts_bucket_5m</code></td>" in rest and "index_patterns" in rest
    assert "OS-OPT index obench-spans :" in s["Spans"][0]


def test_w2_runs_are_not_read_for_w1_layouts(tmp_path):
    p = _run(tmp_path, "w", {"workload": "w2"})
    assert os.path.isdir(p)
    assert "w2_logs" in concise.tables_html(REPO_ROOT, [p], "w2")

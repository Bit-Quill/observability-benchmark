# SPDX-License-Identifier: Apache-2.0
"""The merged campaign report explains itself (obench.report.explain, obench.report.panel), on synthetic run folders:
every test, query, gate, decision, mix and unit id on the page is ONE link to its entry in the Explanations
appendix (which the page script opens in the side panel); every number in an explanation equals
campaign-report.json, every ratio is recomputed from it; every query text equals the catalog text (and, for suite Q,
its G-18 digest); the page has one inline script and makes no external request."""
import json
import re
from html import unescape

from obench import catalog
from obench.qualify import g18
from obench.report import explain as X

from test_report_viz import main_run

ENTRY = re.compile(r'<section class="xe" id="(ex-[^"]+)"')
TRIG = re.compile(r'<a class="xref[^"]*" href="#(ex-[^"]+)">')
SVG = re.compile(r'<a class="xs" href="#(ex-[^"]+)">')
NUMBER = re.compile(r'<span data-j="([^"]+)"(?: data-s="([^"]+)")?>([^<]*)</span>')
RATIO = re.compile(r'<span data-a="([^"]+)"(?: data-b="([^"]+)")?( data-inv="1")?>([^<]*)</span>')


def _build(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    out = tmp_path / "out"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])], deviation="Two rounds ran. The third did not.")
    return (out / "index.html").read_text(), json.loads((out / "campaign-report.json").read_text())


def _visible_text(html):
    """The page's text outside links, code, styles, scripts and SVG: where an id would not be clickable."""
    h = re.sub(r"<(style|script|title|svg|pre|code|button|a)\b[^>]*>.*?</\1>", " ", html, flags=re.S)
    h = re.sub(r"<h3>.*?</h3>", " ", h, flags=re.S)                  # an entry's own title names its id
    return unescape(re.sub(r"<[^>]+>", " ", h))


def _all_text(html):
    h = re.sub(r"<(style|script|title)\b[^>]*>.*?</\1>", " ", html, flags=re.S)
    return unescape(re.sub(r"<[^>]+>", "", h))


def entries_of(html):
    return dict(re.findall(r'<section class="xe" id="(ex-[^"]+)"[^>]*>(.*?)</section>', html, re.S))


def test_every_id_is_one_link_to_one_entry(tmp_path):
    html, doc = _build(tmp_path)
    ids = ENTRY.findall(html)
    assert len(ids) == len(set(ids)) and len(ids) > 20
    entries = set(ids)
    trig = TRIG.findall(html) + SVG.findall(html)
    assert trig and set(trig) <= entries
    assert entries <= set(trig)                                          # every entry is used
    for e in ("ex-grp-serial", "ex-grp-throughput", "ex-grp-validity", "ex-grp-cost", "ex-grp-mixes", "ex-cat-lvl2", "ex-cat-sre",
              "ex-TC-SER-01", "ex-TC-CON-04", "ex-Q7", "ex-Q17", "ex-G-06", "ex-D-80", "ex-M-Q", "ex-rotation"):
        assert e in entries, e
    assert any(e.startswith("ex-unit-") for e in entries)                # the validity matrix cells open units
    # one element per occurrence: no popover button beside a fallback link, no id written twice in a row
    assert "popovertarget" not in html and 'class="xr"' not in html and "<button type=\"button\" class=\"xr\"" not in html
    ex = X.Explainer(catalog.REPO_ROOT, doc)
    txt = _all_text(html)
    for k in ex.keys:
        assert k + k not in txt, k
    # no id is left as plain text where it could have been a link
    left = sorted(set(m.group(1) for m in ex.rx.finditer(_visible_text(html))))
    assert left == [], left
    # one inline script, no external request
    scripts = re.findall(r"<script\b([^>]*)>", html)
    assert scripts == [""], scripts
    assert not re.search(r'(src|href)="(https?:)?//', html)
    # summary first, the side panel and the search box are on the page
    assert html.index('id="glance"') < html.index('id="stacks"') and 'id="xpanel"' in html and 'role="search"' in html


def test_explanation_numbers_equal_the_report_json(tmp_path):
    html, doc = _build(tmp_path)
    vals = NUMBER.findall(html)
    assert len(vals) > 50
    for path, scale, shown in vals:
        v = X.jget(doc, unescape(path))
        assert X.fmtv(v * float(scale) if scale else v) == shown, (path, shown)
    rat = RATIO.findall(html)
    assert len(rat) > 5
    for a, b, inv, shown in rat:
        x = X.jget(doc, unescape(a)) / X.jget(doc, unescape(b)) if b else X.jget(doc, unescape(a))
        assert X.fmtr(1 / x if inv else x) == shown, (a, b, shown)
    # the explanations name the per-unit verdicts of the report's own gate table
    q = entries_of(html)["ex-TC-CON-01"]
    assert "invalid" in q and "done" in q


def test_query_texts_equal_the_catalog_and_the_g18_digests(tmp_path):
    html, _ = _build(tmp_path)
    cat = catalog.load()
    pinned = json.loads(g18.PIN.read_text())["queries"]
    wa = X.appendix_json(catalog.REPO_ROOT)
    n = 0
    for dom, body in entries_of(html).items():
        qid = dom[3:]
        if qid not in cat.queries:
            continue
        q = cat.queries[qid]
        pre = {k: unescape(v) for k, v in re.findall(r'<pre data-t="([^"]+)">(.*?)</pre>', body, re.S)}
        assert pre["template-ppl"] == q.text("os", "ppl").rstrip("\n")
        assert pre["template-clickhouse_sql"] == q.text("ch", "chsql").rstrip("\n")
        assert pre["rendered-ppl"] == wa["queries"][qid]["rendered"]["ppl"]
        assert pre["rendered-clickhouse_sql"] == wa["queries"][qid]["rendered"]["clickhouse_sql"]
        if qid in pinned:
            assert g18.digest(pre["template-ppl"]) == pinned[qid], qid
        n += 1
    assert n >= 2


def test_linkify_leaves_code_attributes_and_svg_titles_alone():
    doc = {"tests": {"gates": {"units": []}}}
    ex = X.Explainer(catalog.REPO_ROOT, doc, wa={"queries": {"QA1": {}}, "tests": {}, "test_purpose": {"TC-SER-01": {}},
                                                   "gate_meaning": {"G-06": "x"}})
    h = ex.linkify('<p title="QA1">QA1 and r1-TC-SER-01-os, G-06</p><code>QA1</code><svg><title>QA1</title>'
                   '<text class="ql" x="1" y="2">QA1</text></svg><!--x:grp:serial=Serial latency-->')
    assert '<p title="QA1"><a class="xref" href="#ex-QA1">QA1</a>' in h and "r1-TC-SER-01-os" in h
    assert 'href="#ex-G-06">G-06</a>' in h
    assert "<code>QA1</code>" in h and "<title>QA1</title>" in h
    assert '<a class="xs" href="#ex-QA1"><text class="ql" x="1" y="2">QA1</text></a>' in h
    assert '<a class="xref" href="#ex-grp-serial">Serial latency</a>' in h


def test_readings_units_and_comparison():
    assert X.unit_of("knee_rps") == ("req/s", "high") and X.unit_of("p99")[0] == "ms"
    assert X.unit_of("slo_p99_ms") == ("ms", None) and X.unit_of("bytes_per_row") == ("B/row", "low")
    doc = {"a": {"os": 30000.0, "ch": 1000.0, "r": 0.5}}
    ex = X.Explainer(catalog.REPO_ROOT, doc, wa={"queries": {}, "tests": {}, "test_purpose": {}, "gate_meaning": {}})
    assert ex.v("a|os", "p99_ms", unit=True) == '<span data-j="a|os" data-s="0.001">30.00</span> s'
    assert ex.v("a|ch", "p99_ms", unit=True) == '<span data-j="a|ch">1,000</span> ms'
    b = ex.better("a|os", "a|ch", "p99_ms")
    assert 'b-ch' in b and '>30.00</span>' in b and "faster" in b
    assert 'b-os' in ex.better("a|r", None, "p50_ms") and 'data-inv="1">2.00<' in ex.better("a|r", None, "p50_ms")
    t = X.params_table({"mix": "M-Q", "capacity": {"workers": 64}, "steps_pct": [10, 25]})
    assert "<code>capacity.workers</code>" in t and "10, 25" in t


def test_round_report_uses_the_same_explanations_and_panel(tmp_path):
    from obench.report.build import build
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    html = open(build(str(a[0]), out_dir=str(tmp_path / "rr"))).read()
    entries = set(ENTRY.findall(html))
    links = set(TRIG.findall(html)) | set(SVG.findall(html))
    assert entries and links <= entries and entries <= links
    assert not any(e[3:] in catalog.load().queries for e in entries)      # queries open this run's own panels
    own = set(re.findall(r'<section class="qp" id="(q-[^"]+)"', html))
    assert own and set(re.findall(r'<a class="xref" href="#(q-[^"]+)">', html)) <= own
    assert re.findall(r"<script\b([^>]*)>", html) == [""] and 'id="xpanel"' in html
    assert "popovertarget" not in html and not re.search(r'(src|href)="(https?:)?//', html)


def test_answer_checks_folded_with_the_non_exact_rows_first():
    from obench.report.campaign import answers_html
    row = {"run": "r", "unit": "r1-TC-VAL-01-both", "rederived": False, "qid": "S1", "outcome": "match", "scored": True,
           "sets": 3, "match": 3, "approx": 0, "worst_rel_err": 0.0, "bad": []}
    ans = [dict(row, qid="S%d" % i) for i in range(1, 30)] + [dict(row, qid="L5", outcome="approx", match=2, approx=1),
                                                             dict(row, qid="QB1", outcome="mismatch", match=1,
                                                                  bad=["set 2 mismatch: rows differ"])]
    h = answers_html(ans)
    assert "31 checks" in h and "29 match exactly" in h and "did not pass or are not scored (1)" in h
    head, folded = h.split('<details class="pts" id="answers-all">')
    assert "approx, scored): 1 checks of 1 queries" in head and "(L5)" in head
    assert "QB1" in head and "S7" not in head and "Every answer check (31 rows)" in folded


def test_no_knee_is_never_a_rate_of_zero_and_targets_have_no_spurious_decimals():
    from obench.report import charts as C
    assert C.fv(5000.0) == "5,000" and C.fv(25.77) == "25.77" and C.fv(2.0) == "2"
    assert C.fms(5000.0) == "5,000 ms" and C.fms(10000.0) == "10 s" and C.fms(2000) == "2,000 ms"
    doc = {"tests": {"per_test": {"sweeps": {"TC-CON-03": {"os": {"1": {"knee_rps": 0.0}}}}}}}
    ex = X.Explainer(catalog.REPO_ROOT, doc, wa={"queries": {}, "tests": {}, "test_purpose": {}, "gate_meaning": {}})
    assert ex._cell("tests|per_test|sweeps|TC-CON-03|os|1|knee_rps", 0.0, "knee_rps").startswith("no knee")
    assert "knee 0" not in ex._no_knee("TC-CON-03") and "no knee" in ex._no_knee("TC-CON-03")

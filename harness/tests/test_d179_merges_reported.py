# SPDX-License-Identifier: Apache-2.0
"""D-179: G-21 reports failed OS-OPT segment merges and never stops a round; G-03 stays blocking. The reading records
the segment count of each primary shard, the settle watch reads the stats again when merges stopped, and both report
views, campaign-report.json and Mission Control show the failed merges per index with what they mean; a campaign
without a failed merge renders byte for byte as before."""
import gzip
import hashlib
import json
import re
from html import unescape
from types import SimpleNamespace

import pytest

import test_report_viz
from obench import conductor, gates, mergefail
from obench.drivers import ingest
from obench.loaders.os_bulk import merge_check, primary_shard_segments
from obench.mc import publish as P
from obench.rundir import write_json
from test_report_concise import _build
from test_report_reference import FILES, REF, _norm

PER = {"obench-logs-r1": [21, 22, 28, 22, 24, 21], "obench-spans-r1": [21, 15, 22, 20, 16, 20]}
FAILED = {"obench-logs-r1": (3, 10811, 138), "obench-spans-r1": (2, 10602, 114)}


class _Stats:
    def __init__(self, failed=None, per=None):
        self.failed, self.per, self.paths = failed or {}, per if per is not None else PER, []

    def json(self, method, path, body=None, **k):
        self.paths.append(path)
        idx = path.split("/")[1]
        n, tot, seg = self.failed.get(idx, (0, 10, 6))
        shards = {str(i): [{"routing": {"primary": True}, "segments": {"count": c}},
                           {"routing": {"primary": False}, "segments": {"count": c + 1}}]
                  for i, c in enumerate(self.per.get(idx) or [])}
        doc = {"_shards": {"total": 12, "successful": 12, "failed": 0},
               "indices": {idx: {"primaries": {"merges": {"total": tot, "total_time_in_millis": 5,
                                                          "unreferenced_file_cleanups_performed": n},
                                               "segments": {"count": seg}}, **({"shards": shards} if shards else {})}}}
        return 200, doc


def check_doc():
    return merge_check({}, sorted(FAILED), http=_Stats(FAILED))


def test_the_reading_records_each_primary_shard_and_warns_on_failed_merges():
    st = _Stats(FAILED)
    r = merge_check({}, sorted(FAILED), http=st)
    assert all(p.endswith("/_stats/merge,segments?level=shards") for p in st.paths)
    assert r["status"] == "warn"
    assert r["indices"]["obench-logs-r1"]["segments_per_shard"] == [21, 22, 28, 22, 24, 21]
    assert "obench-logs-r1: 3 of 10811 merges failed" in r["detail"]
    assert merge_check({}, ["obench-logs-r1"], http=_Stats())["status"] == "pass"
    assert primary_shard_segments({"0": [{"routing": {"primary": False}, "segments": {"count": 3}}]}) is None
    assert "segments_per_shard" not in merge_check({}, ["x"], http=_Stats(per={}))["indices"]["x"]


def test_g21_never_blocks_and_g03_still_halts_the_round(tmp_path):
    write_json(str(tmp_path / "merge-check.json"), check_doc())
    for status in ("warn", "fail"):                      # failed merges, or a reading that is not complete
        write_json(str(tmp_path / "merge-check.json"), dict(check_doc(), status=status))
        gl = gates.evaluate(str(tmp_path), {"type": "ingest"})
        g21 = {x["gate"]: x for x in gl}["G-21"]
        assert g21["status"] == status and g21["blocking"] is False and "G-21" not in gates.blocking_failures(gl)
    c = conductor.Conductor.__new__(conductor.Conductor)
    c.plan = SimpleNamespace(halt_failed_units=99)
    step = SimpleNamespace(test=SimpleNamespace(type="ingest", id="TC-ING-01"))
    assert c._halt_reason(step, [{"status": "done", "gates_failed": [], "result_status": "ok"}],
                          {"failed_units": 0}) is None
    st, why = c._halt_reason(step, [{"status": "invalid", "gates_failed": ["G-03"]}], {"failed_units": 1})
    assert st == "blocked_answers" and "G-03" in why


def _unit_dir(ad, final=True, settled=True, identity=True):
    write_json(str(ad / "merge-check.json"), merge_check({}, sorted(FAILED), http=_Stats(
        {k: (n - 1, t - 5, s) for k, (n, t, s) in FAILED.items()})))         # fewer, before the merges ended
    if final:
        ingest.final_merges({}, "os", str(ad), ["logs", "spans"], check=lambda env, ix: check_doc())
    write_json(str(ad / "settle.json"), {"targets": {
        "logs": {"settled": True, "time_to_settled_s": 2213.968, "segments": 138} if settled else
        {"settled": False, "time_to_settled_s": None, "note": "not settled after 600 s"},
        "spans": {"settled": True, "time_to_settled_s": 1797.101, "segments": 114}}})
    write_json(str(ad / "result.json"), {"identity": {"logs": identity, "spans": True}})


def test_the_final_reading_is_used_and_explained_in_plain_words(tmp_path):
    _unit_dir(tmp_path)
    fin = json.loads((tmp_path / mergefail.FINAL).read_text())
    assert fin["reading"] == "after the settle watch" and fin["gate"] == "G-21"
    rec = mergefail.of_unit(str(tmp_path))
    assert rec["evidence"] == "merge-final.json" and rec["reading"] == "after merges stopped"
    lg = rec["indices"]["obench-logs-r1"]
    assert (lg["failed"], lg["total"], lg["segments"], lg["share_pct"]) == (3, 10811, 138, 0.0277)
    assert lg["segments_per_shard"] == {"min": 21, "max": 28, "shards": 6} and lg["time_to_settled_s"] == 2213.968
    assert mergefail.rows(1, rec)[0] == ["1", "obench-logs-r1", "3", "10,811", "0.03%", "138", "21-28 (6 shards)",
                                         "settled 2,214 s after the last write; no OS-OPT query unit ran in this round"]
    assert mergefail.explanation(1, rec) == (
        "OpenSearch's background segment merge failed 3 times out of 10,811 on obench-logs-r1 and 2 times out of "
        "10,602 on obench-spans-r1 in round 1. No data was lost: stored row counts match the dataset exactly (G-03), "
        "and query answers are unaffected. A failed merge can leave extra segments, so OpenSearch query timings and "
        "storage in this round may be slightly higher than on a fully merged index. The size of that effect has not "
        "been measured.")
    assert mergefail.mc_line(rec["indices"]) == (
        "merges failed (G-21, reported): obench-logs-r1 3 of 10,811 (0.03%), 138 segments; obench-spans-r1 2 of "
        "10,602 (0.02%), 114 segments")


def test_without_the_final_reading_the_load_reading_is_used_and_an_open_merge_is_named(tmp_path):
    _unit_dir(tmp_path, final=False, settled=False, identity=False)
    rec = mergefail.of_unit(str(tmp_path))
    assert rec["evidence"] == "merge-check.json" and rec["reading"] == "right after the load"
    assert rec["indices"]["obench-logs-r1"]["failed"] == 2 and rec["row_check"] == "fail"
    assert mergefail.after_load_text(rec["indices"]["obench-logs-r1"]) == (
        "not settled after 600 s (a merge was still running); no OS-OPT query unit ran in this round")
    assert "No data was lost" not in mergefail.explanation(1, rec)
    assert "did not pass" in mergefail.explanation(1, rec)
    assert mergefail.explanation(1, {"indices": {"x": {"failed": 1, "total": 9}}, "row_check": "pass"}).startswith(
        "OpenSearch's background segment merge failed once out of 9 on x in round 1.")


def _man(ad, wall_s):
    m = json.loads((ad / "manifest.json").read_text()) if (ad / "manifest.json").exists() else {}
    m["wall_start_ns"] = int(wall_s * 1e9)
    write_json(str(ad / "manifest.json"), m)


def test_whether_merges_settled_before_the_first_os_query_unit_is_stated_per_index(tmp_path):
    run = tmp_path / "run"
    load = run / "r1-TC-ING-01-os" / "a1"
    load.mkdir(parents=True)
    _unit_dir(load, settled=False)                         # logs: not settled after 600 s; spans: 1,797 s
    r = json.loads((load / "result.json").read_text())
    r["targets"] = {"logs": {"last_ack_wall": 5000.0}, "spans": {"last_ack_wall": 5400.0}}
    write_json(str(load / "result.json"), r)
    _man(load, 1000.0)
    units = [{"unit": "r1-TC-ING-01-os", "test": "TC-ING-01", "system": "os", "round": 1, "dir": str(load)}]
    for name, test, sysn, rnd, t in (("r1-COMPAT-os", "COMPAT", "os", 1, 5100.0),         # not a query unit
                                     ("r1-TC-SER-01-ch", "TC-SER-01", "ch", 1, 5200.0),     # not OS-OPT
                                     ("r1-TC-CON-01-os", "TC-CON-01", "os", 1, 7500.0),
                                     ("r1-TC-SER-01-os", "TC-SER-01", "os", 1, 5500.0),     # the first one
                                     ("r2-TC-SER-01-os", "TC-SER-01", "os", 2, 5300.0)):    # another round
        ad = run / name / "a1"
        ad.mkdir(parents=True)
        _man(ad, t)
        units.append({"unit": name, "test": test, "system": sysn, "round": rnd, "dir": str(ad)})
    fq = mergefail.first_query_unit(units[0], units)
    assert (fq["test"], fq["unit"]) == ("TC-SER-01", "r1-TC-SER-01-os")
    rec = mergefail.of_unit(str(load), fq)
    lg, sp = rec["indices"]["obench-logs-r1"], rec["indices"]["obench-spans-r1"]
    assert rec["first_query"] == {"test": "TC-SER-01", "unit": "r1-TC-SER-01-os"}
    assert (lg["first_query_after_s"], lg["settled_before_first_query"]) == (500.0, False)
    assert (sp["first_query_after_s"], sp["settled_before_first_query"]) == (100.0, False)
    assert [row[-1] for row in mergefail.rows(1, rec)] == [
        "no: not settled after 600 s (a merge was still running); TC-SER-01 started 500 s after it",
        "no: settled 1,797 s after the last write; TC-SER-01 started 100 s after it"]
    _man(run / "r1-TC-SER-01-os" / "a1", 9000.0)            # the first query unit is now TC-CON-01 at 7,500 s
    rec = mergefail.of_unit(str(load), mergefail.first_query_unit(units[0], units))
    assert [row[-1] for row in mergefail.rows(1, rec)] == [
        "not known: not settled after 600 s (a merge was still running); TC-CON-01 started 2,500 s after it",
        "yes: settled 1,797 s after the last write; TC-CON-01 started 2,100 s after it"]
    assert mergefail.first_query_unit(units[0], units[:3]) is None


def test_a_round_without_os_query_units_is_explained_and_not_marked():
    rec = {"indices": {"obench-logs-r1": {"failed": 3, "total": 10811}}, "row_check": "fail", "os_query_units": 0}
    assert mergefail.marked_rounds({"1": rec, "2": dict(rec, os_query_units=4)}) == ["2"]
    assert mergefail.explanation(1, rec).endswith(
        "A failed merge can leave extra segments, which can make OpenSearch query timings and storage slightly higher "
        "than on a fully merged index; no OS-OPT query or storage unit ran in round 1, so no figure of this report "
        "was read from these indexes.")
    assert mergefail.mark_html(mergefail.marked_rounds({"1": rec})) == ""


def test_no_failed_merge_gives_nothing(tmp_path):
    write_json(str(tmp_path / "merge-check.json"), merge_check({}, ["obench-logs-r1"], http=_Stats()))
    assert mergefail.of_unit(str(tmp_path)) is None and mergefail.mark_text([]) == "" and mergefail.mc_line({}) == ""
    u = P.ingest_merges({"headline": "x"}, {"merge_failures": {}})
    assert u == {"headline": "x"}


def test_mission_control_names_the_counts_in_the_unit_line():
    mf = mergefail.indices_of(check_doc())
    u = P.ingest_merges({"ingest": {"rows": 1}}, {"merge_failures": mf})
    assert u["ingest"]["merge_failures"]["obench-spans-r1"]["failed"] == 2
    assert u["headline"] == ("[merges failed (G-21, reported): obench-logs-r1 3 of 10,811 (0.03%), 138 segments; "
                             "obench-spans-r1 2 of 10,602 (0.02%), 114 segments]")


def _with_merges(monkeypatch, failed=True, all_done=True):
    """The synthetic campaign of test_report_concise, every unit done (all_done) or as it is built; each OS-OPT load
    has its merge readings, round 1's with failed merges when `failed`."""
    orig = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, "done" if all_done else status, typ)
        if failed and name.startswith("r1-") and name.endswith("-os"):     # start times: load, first query, others
            _man(run / name / "a1", {"TC-ING-01": 1000.0, "TC-SER-01": 10000.0}.get(name[3:-3], 20000.0))
        if name.endswith("-TC-ING-01-os"):
            ad = run / name / "a1"
            if failed and name.startswith("r1-"):
                write_json(str(ad / "merge-check.json"), check_doc())
                ingest.final_merges({}, "os", str(ad), ["logs", "spans"], check=lambda env, ix: check_doc())
                write_json(str(ad / "settle.json"), {"targets": {
                    "logs": {"settled": True, "time_to_settled_s": 2213.968},
                    "spans": {"settled": True, "time_to_settled_s": 1797.101}}})
                r = json.loads((ad / "result.json").read_text())
                r["identity"] = {"logs": True, "spans": True}
                r["targets"] = {"logs": {"last_ack_wall": 7000.0}, "spans": {"last_ack_wall": 7400.0}}
                (ad / "result.json").write_text(json.dumps(r))
            else:
                write_json(str(ad / "merge-check.json"), merge_check({}, sorted(FAILED), http=_Stats()))
                ingest.final_merges({}, "os", str(ad), ["logs", "spans"],
                                    check=lambda env, ix: merge_check({}, ix, http=_Stats()))
    monkeypatch.setattr(test_report_viz, "unit", unit)


# sha256 of the pre-D-179 references' index.html (tests/fixtures/report-ref/<case>/index.html.gz as built before
# D-179) with the explainer entries of G-21, D-146 and D-179 cut out (CUT); concise.html and campaign-report.json of
# those references did not change. D-182 changed the G-13 and Q42/Q43 texts the explainer quotes, so these are the
# pre-D-179 references rebuilt with those texts (everything else as before D-179).
# D-184 changed the G-07 description, which links D-184 (and through it D-173 and D-185), and D-185 added the
# TC-SER-06 entry (docs/test-purpose.md): those explainer entries are
# cut too, and the hashes are of the pre-D-184 references with all eight cut (with the three cut they were
# 05f82294c18e... and c9259b04ce5e..., the pre-D-179 references above).
# D-200 and D-201 changed the cost note, table heads and bars and the TC-SER-01 tail cells, and added their two
# explainer entries (before them: c320a9b137ec... and 15b7e48886c2..., D-191's EC2 note)
# D-222 extended the cost note (before it: 71890059a496... and fd588b3264b5...); D-226 the load note (before it:
# 8b96c3b297eb... and 19877601d614...)
# D-248, D-250 and D-251 changed the two OS-OPT index files and their descriptions in the schema section, the PPL
# distinct-count texts and the M-Q layout text (before them: 42bf1b6cb6fe... and 790a6f61d569..., D-226's load note);
# D-256, D-260 and D-263 the readings note and column, "not recorded" and the hot latency card and row (before them:
# 330bc7614056... and c0652ce18331..., D-248's index files)
# D-265 added its decision entry and D-226's amendment note (before it: b342dc61377c... and 5fa7ee8c4d01..., D-256,
# D-260 and D-263); D-266 the spans index file, its description and the D-132 and D-248 marks (before it:
# 3800b38ea39d... and b8418c89f7fa..., D-265); D-267 the "Setup for comparison" section and its table of contents
# link (before it: 43571cbe9ebc... and 3295a4a1ad10..., D-266)
# D-270 and D-271 the schema file list, the identity's build row, the cluster settings block of the setup appendix,
# the concise table and their decision entries (before them: 0dbe5863f02a... and e553f6a3fa93..., D-267)
# D-273..D-276 the logs index file, its description and the M-Q layout text, the D-248 and D-272 marks, the shard
# placement block of the setup appendix and its concise table, the identity's domain configuration row, G-23 and the
# decision entries (before them: a651395ab56d... and 944d19c61abf..., D-270 and D-271)
# D-292 the Q25 and Q36 texts, notes and query lists, the TC-SER-01 and TC-ALR-01 descriptions, the D-47 note and the
# D-292 and D-180 entries (before it: 339e052af8d0... and 7091d860f4c2..., D-273..D-276); then the escaped _ of
# log\_level in Q25's PPL and its notes (before it: 82bb96dd06c9... and b79709a467b2...)
# D-293 the Q30 and Q32 ClickHouse texts, answer rules, source and text-change notes, the G-19 and D-88 texts that name
# them and the D-293 entry (before it: 181ae82ca0fe... and d518d0a3bb5c..., D-292)
# D-295 and D-297 the TC-STO-01 and TC-WIN-01 test-plan rows and their decision entries (before them: 1afeea1fd681...
# and f13009c8712b..., D-293)
# D-299 the three schema files of the daily logs layout (their rows, the file count) and the D-299 entry (before it:
# 26d5f842a5ad... and 4ca043a15bb3..., D-295 and D-297)
# D-313 the three ch-exact schema files in place of the earlier daily files (their rows, hashes and descriptions; before
# it: 9655873d9e39... and c5569586e7cd..., D-299)
# D-319 the daily template and write-index files changed (ZSTD, priority, 6-shard write index; their hashes and verbatim
# text in the schema appendix; before it: 541201aa6605... and 4e2620ff8fa3..., D-313)
# D-346 the Q2, Q4, Q6, Q27 and Q28 ClickHouse texts (their order), source and text-change notes and the D-346 entry
# (before it: 27aa8706611a... and ef7f20051a17..., D-319); then the D-346 entry's daily-layout sentence and the D-314
# and D-315 entries it links (before it: f9b79875f80c... and a7e3089c8fc5...)
# D-367 the two ch-exact single-index schema files (their rows, the file count) and the D-367 entry with the D-347
# entry it links (before it: 30bd20e8a977... and 942061443f15..., D-346)
# D-404 the two no-pipeline schema files (their hashes, verbatim text and descriptions) and the D-404 entry with the
# entries it links (before it: e678f32f2be3... and 66f8902eeec3..., D-375 and D-377)
# the method documents' rewrite: the test-plan and test-purpose texts in the panels and explainer entries
# the decision log's rewrite: the decision texts in the explainer entries and the entries they link (before it:
# 93942584eb33... and 788ba3b9c7a6..., the method documents' rewrite)
PRE_D179 = {"clean": "4c1c885dda124f1a9536ff47a660f52b3d52f712777b13ebffc059b878b848f5",
            "invalid-without-records": "04914d21d2f4f43ede164f6619dcb33698553d649e6a7e0b8856adf711a3ca57"}
CUT = re.compile(r'<section class="xe" id="ex-(?:G-21|D-146|D-179|G-07|D-173|D-184|D-185|TC-SER-06)"[^>]*>'
                 r'.*?</section>', re.S)
# D-188 added the identity block after the heading "Systems, hardware and data"; its note links D-188, whose entry
# links D-117 and D-166, and D-166's links D-113: the block and those four explainer entries are cut before the hash
IDCUT = re.compile(r'<h3>Identity per round</h3><p class="note">The systems this round measured.*?'
                   r'<!--/obench:os-identity-->'
                   r'|<section class="xe" id="ex-(?:D-113|D-117|D-166|D-188)"[^>]*>.*?</section>', re.S)


@pytest.mark.parametrize("case", ["clean", "invalid-without-records"])
def test_a_campaign_without_failed_merges_differs_from_before_only_in_the_g21_description(tmp_path, monkeypatch,
                                                                                         case):
    """0 failed merges (every OS-OPT load has both merge readings, each index with 0 failed merges): no merge
    section, marker, JSON field or Mission Control text, and the only difference from the output before D-179 is the
    explainer entries of G-21, D-146 and D-179 (the updated G-21 description)."""
    _with_merges(monkeypatch, failed=False, all_done=case == "clean")
    out = _build(tmp_path)
    got = {f: _norm((out / f).read_text(), tmp_path) for f in FILES}
    for f, text in got.items():
        rest = CUT.sub("", text)                           # the D-179 explainer entry quotes the marker
        assert "merge-failures" not in rest and "merges failed" not in rest and "merge_failures" not in rest, f
        with gzip.open(REF / case / (f + ".gz"), "rt", encoding="utf-8") as fh:
            assert text == fh.read(), f                     # the references, rebuilt with the D-179 descriptions
    assert hashlib.sha256(IDCUT.sub("", CUT.sub("", got["index.html"])).encode()).hexdigest() == PRE_D179[case]
    # G-07 and G-21; the simplified gate texts cite none of the decisions whose entries CUT also removes
    assert len(CUT.findall(got["index.html"])) == 2
    assert json.loads(got["campaign-report.json"])["tests"].get("merge_failures") is None
    assert P.ingest_merges({"headline": "x"}, {"merge_failures": None}) == {"headline": "x"}


def _text(html):
    t = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))
    return re.sub(r"\( ", "(", re.sub(r" ([).,;])", r"\1", t))


def _block(full, tid):
    i = full.index('id="test-%s"' % tid)
    j = full.find('id="test-', i + 10)
    return full[i:j if j > 0 else len(full)]


def test_both_views_explain_the_failed_merges_and_mark_the_round_figures(tmp_path, monkeypatch):
    _with_merges(monkeypatch)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    mf = doc["tests"]["merge_failures"]
    assert list(mf) == ["1"] and mf["1"]["evidence"] == "merge-final.json" and mf["1"]["row_check"] == "pass"
    assert mf["1"]["first_query"] == {"test": "TC-SER-01", "unit": "r1-TC-SER-01-os"}
    assert mf["1"]["os_query_units"] >= 1
    assert mf["1"]["indices"]["obench-logs-r1"] == {
        "failed": 3, "total": 10811, "share_pct": 0.0277, "segments": 138, "settled": True,
        "time_to_settled_s": 2213.968, "segments_per_shard": {"min": 21, "max": 28, "shards": 6},
        "first_query_after_s": 3000.0, "settled_before_first_query": True}
    expl = mergefail.explanation(1, mf["1"])
    for html in (full, page):
        i = html.index('id="merge-failures"')
        sec = _text(html[i:i + 6000])
        assert expl in sec and "obench-spans-r1 2 10,602 0.02% 114 15-22 (6 shards)" in sec, sec[:3000]
        assert "yes: settled 2,214 s after the last write; TC-SER-01 started 3,000 s after it" in sec
        assert "yes: settled 1,797 s after the last write; TC-SER-01 started 2,600 s after it" in sec
    # the marker beside the OS-OPT figures of round 1, never round 2 or CH
    blk = _block(full, "TC-SER-01")
    ser = next(t for t in re.findall(r"<table[^>]*>.*?</table>", blk, re.S) if "p50 / tail ms" in t)    # D-201
    rows = [re.findall(r"<td[^>]*>(.*?)</td>", r, re.S) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", ser, re.S)]
    os_a1 = next(r for r in rows if r[:2] == ["A1", "OS-OPT"])
    ch_a1 = next(r for r in rows if r[:2] == ["A1", "CH"])
    assert '<a href="#merge-failures"><span class="warn">[merges failed]</span></a>' in os_a1[2]
    assert "merges failed" not in os_a1[3] and "merges failed: OS-OPT round 1" in os_a1[4]
    assert not any("merges failed" in c for c in ch_a1)
    blk = _block(full, "TC-STO-01")
    sto = next(t for t in re.findall(r"<table[^>]*>.*?</table>", blk, re.S) if "mean bytes/row" in t)
    srow = [re.findall(r"<td[^>]*>(.*?)</td>", r, re.S) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", sto, re.S)]
    os_t = next(r for r in srow if r[:2] == ["OS-OPT", "t"])
    assert "[merges failed]" in os_t[2] and "merges failed" not in os_t[3] and "OS-OPT round 1]" in os_t[4]
    assert not any("merges failed" in c for r in srow if r[:1] == ["CH"] for c in r)
    ing = re.search(r'id="test-TC-ING-01".*?id="merge-failures"', full, re.S).group(0)
    assert "merges failed" not in ing                     # the load rate is not a figure read from the merged index
    glance = full[:full.index('id="test-TC-SER-01"')]
    assert "[merges failed: OS-OPT round 1]" in glance and expl in _text(glance)
    # concise: the test summary line of each marked test, the headline tile and the latency table
    summ = page[page.index('id="summary"'):page.index('id="merge-failures"')]
    assert summ.count('<a href="#merge-failures"><b>[merges failed: OS-OPT round 1]</b></a>') >= 3
    row_ing = re.search(r"<tr><td><a [^>]*><code>TC-ING-01</code>.*?</tr>", summ, re.S)
    assert row_ing and "merges failed" not in row_ing.group(0)
    lat = page[page.index('id="latency"'):page.index('id="tables"')]
    assert "[merges failed: OS-OPT round 1]" in lat

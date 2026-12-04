# SPDX-License-Identifier: Apache-2.0
"""D-417: the reports of a job on a general-engine OpenSearch domain (engine mode GENERAL) name the system OS-GEN and
state nothing that only holds for the Optimized engine; a job on an Optimized-engine domain (OPTIMIZED, or no mode
recorded) renders as before (the reference fixtures, test_report_reference, pin that byte for byte)."""
import copy
import html as _html
import json
import re
import shutil
from pathlib import Path

import compare_fixtures as CF
import test_publishing
import test_reports
from obench import oslayout, systems
from obench.report import build as rbuild, compare, logslayout, osengine, storage, summary, targetmap

ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
DECISION = re.compile(r'<section class="xe" id="[^"]*" data-kind="Decision".*?</section>', re.S)
FILE_LIST = re.compile(r"<h3>Schema files</h3>.*?(?=<h3>|$)", re.S)       # the repository's files, as they are
PRE = re.compile(r"<pre>.*?</pre>", re.S)                                  # verbatim file and record bodies


def _prose(page: str) -> str:
    """A page without the parts that quote files or decisions verbatim (they keep the names they were written with)."""
    return PRE.sub("", FILE_LIST.sub("", DECISION.sub("", page)))


# ------------------------------------------------------------------ names and modes

def test_the_names_follow_the_engine_mode():
    assert systems.os_names() == ("OS-OPT", "Amazon OpenSearch Service, Optimized engine")
    assert systems.os_names("OPTIMIZED") == systems.os_names(None) == systems.os_names("something else")
    assert systems.os_names("GENERAL") == systems.os_names(" general ") == (
        "OS-GEN", "Amazon OpenSearch Service, general engine")
    assert systems.engine_mode(None) == systems.engine_mode("") == "OPTIMIZED"
    assert not systems.is_general()
    with systems.os_engine("GENERAL"):
        assert systems.is_general() and systems.os_mode() == "GENERAL" and systems.os_names()[0] == "OS-GEN"
        with systems.os_engine(None):
            assert systems.os_names()[0] == "OS-OPT"
        assert systems.is_general()
    assert systems.os_mode() == "OPTIMIZED"
    assert systems.NAME["os"] == "OS-OPT" and systems.LONG_NAME["os"].endswith("Optimized engine")


def _wj(p: Path, d):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d))


def test_the_run_mode_is_read_in_the_documented_order(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    assert osengine.recorded_mode(r) == (None, None) and osengine.run_mode(r) == "OPTIMIZED"
    _wj(r / "r1-TC-ING-01-os" / "a1" / "os-indices.json", {"domain": {"engine_mode": "GENERAL"}})
    assert osengine.recorded_mode(r) == ("GENERAL", "os-indices.json domain.engine_mode")
    _wj(r / "r1-COMPAT-os" / "a1" / "compat" / "g01.json", {"os_identity": {"config": {"engine_mode": "OPTIMIZED"}}})
    assert osengine.run_mode(r) == "OPTIMIZED"
    _wj(r / "env.json", {"os": {"domain_config": {"engine_mode": "GENERAL"}}})
    assert osengine.recorded_mode(r) == ("GENERAL", "env.json os.domain_config.engine_mode")
    _wj(r / "env.redacted.json", {"os": {"engine_mode": "OPTIMIZED"}})
    assert osengine.recorded_mode(r) == ("OPTIMIZED", "env.redacted.json os.engine_mode")
    g = tmp_path / "g"
    _wj(g / "env-run.json", {"os": {"engine_mode": "GENERAL"}})
    assert osengine.run_mode(g) == "GENERAL"
    assert osengine.runs_mode([g, g]) == "GENERAL" and osengine.runs_mode([g, r]) == "OPTIMIZED"
    assert osengine.runs_mode([]) == "OPTIMIZED"
    doc = {"runs": [{"run_id": "a"}, {"run_id": "b"}],
           "systems": {"hardware": {"a": {"os": {"engine_mode": "GENERAL"}},
                                    "b": {"os": {"domain_config": {"engine_mode": "GENERAL"}}}}}}
    assert osengine.doc_mode(doc) == "GENERAL" and osengine.doc_mode(doc, "b") == "GENERAL"
    doc["systems"]["hardware"]["b"] = {"os": {}}
    assert osengine.doc_mode(doc) == "OPTIMIZED" and osengine.doc_mode(doc, "a") == "GENERAL"


def test_relabel_changes_nothing_for_an_optimized_job_and_drops_the_optimized_only_clauses():
    page = ('<p>OS-OPT (Amazon OpenSearch Service, Optimized engine). Source A5; The right side holds every span, which '
            'the OPTIMIZED engine reads in full (<a class="xref" href="#ex-D-182">D-182</a>).</p><p>fails G-13 only '
            'when the OS-OPT _explain plan caps the right side, which the OPTIMIZED engine&#x27;s plan does not '
            '(D-33, D-35, D-182)</p><p>Every OS-OPT load is a full bulk load, because the Optimized engine refuses '
            'manual snapshot repositories. A rerun is a full reload: the Optimized engine has no manual snapshot '
            'repository.</p><p>OS-OPT runs it in PPL because the Optimized engine has no <code>_count</code> API: '
            'stats.</p><section class="xe" id="ex-D-02" data-kind="Decision" data-key="D-02"><p>OS-OPT is the '
            'Optimized engine.</p></section>' + osengine.KEEP_OPEN + "OS-OPT file" + osengine.KEEP_CLOSE)
    for mode in ("OPTIMIZED", None, "x"):
        assert osengine.relabel(page, mode) is page
        obj = {"OS-OPT": ["OS-OPT"]}
        assert osengine.relabel_obj(obj, mode) is obj
    got = osengine.relabel(page, "GENERAL")
    assert got == ('<p>OS-GEN (Amazon OpenSearch Service, general engine). Source A5; The right side holds every '
                   'span.</p><p>fails G-13 only when the OS-GEN _explain plan caps the right side</p><p>Every OS-GEN '
                   'load is a full bulk load. A rerun is a full reload.</p><p>OS-GEN runs it in PPL: stats.</p>'
                   '<section class="xe" id="ex-D-02" data-kind="Decision" data-key="D-02"><p>OS-OPT is the '
                   'Optimized engine.</p></section>OS-OPT file')
    body = got[:-len("OS-OPT file")]                               # once written, a page reads the same again
    assert osengine.relabel(body, "GENERAL") == body
    assert osengine.relabel_obj({"OS-OPT ms": ["OS-OPT", 1]}, "GENERAL") == {"OS-GEN ms": ["OS-GEN", 1]}
    assert osengine.keep("x") == "x"
    with systems.os_engine("GENERAL"):
        assert osengine.keep("x") == osengine.KEEP_OPEN + "x" + osengine.KEEP_CLOSE


def test_the_storage_compression_of_a_general_engine_index_names_its_codec_only():
    s = {"compression": {"os": {"logs": {"index.codec": {"value": "best_compression", "source": "settings"}},
                                "spans": {"index.codec": {"value": "best_compression", "source": "settings"},
                                          "index.parquet.compression_type": {"value": "ZSTD"},
                                          "index.parquet.compression_level": {"value": 3}}},
                         "ch": {"logs": {"columns": {"default": 2}}}}}
    opt = storage.compression_line(s)
    assert opt == ("Compression as read with the sizes: OS-OPT logs: Parquet not set, index.codec best_compression; "
                   "OS-OPT spans: Parquet ZSTD level 3, index.codec best_compression; CH logs: 2 columns default "
                   "codec (LZ4).")
    assert storage.compression_line(s, "OPTIMIZED") == opt
    gen = ("Compression as read with the sizes: OS-GEN logs: index.codec best_compression; OS-GEN spans: index.codec "
           "best_compression; CH logs: 2 columns default codec (LZ4).")
    assert storage.compression_line(s, "GENERAL") == gen
    with systems.os_engine("GENERAL"):
        assert storage.compression_line(s) == gen
        assert "OpenSearch 3.7" not in targetmap.differences() and "parquet" not in targetmap.differences()
        assert logslayout._doc_text() == ""
    assert targetmap.differences() == targetmap.DIFFERENCES
    assert logslayout._doc_text() == " " + oslayout.DOC_TEXT


# ------------------------------------------------------------------ the merged report of a general-engine job

def _flip_build(tmp_path, monkeypatch, mode, **os_):
    """The synthetic campaign (test_reports._build) with every run env's `os` {engine_mode: mode, **os_}."""
    orig = test_reports.main_run

    def mr(tmp, rid, rnd, k):
        r = orig(tmp, rid, rnd, k)
        e = json.loads((r[0] / "env.redacted.json").read_text())
        e["os"] = dict(engine_mode=mode, **os_)
        (r[0] / "env.redacted.json").write_text(json.dumps(e))
        return r
    monkeypatch.setattr(test_reports, "main_run", mr)
    return test_reports._build(tmp_path)


def _numbers(page: str) -> list:
    t = _html.unescape(ISO.sub("", DECISION.sub("", page)))
    return re.findall(r"\d+(?:\.\d+)?", re.sub(r"\b(?:D|G|TC|H)-\d+", "", t))


def _leaves(o, p=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _leaves(v, p + "/" + k.replace("OS-GEN", "OS-OPT"))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _leaves(v, "%s[%d]" % (p, i))
    elif isinstance(o, (int, float)) and not isinstance(o, bool):
        yield p, o


def test_a_general_engine_campaign_names_os_gen_with_the_same_numbers(tmp_path, monkeypatch):
    opt = _flip_build(tmp_path / "opt", monkeypatch, "OPTIMIZED")
    gen = _flip_build(tmp_path / "gen", monkeypatch, "GENERAL")
    for f in ("index.html", "concise.html", "campaign-report.json"):
        g, o = (gen / f).read_text(), (opt / f).read_text()
        assert "OS-GEN" in g and "OS-GEN" not in o and "osengine:keep" not in g
        p = _prose(g)
        for bad in ("OS-OPT", "Optimized engine", "OPTIMIZED engine", "index.parquet", "composite", "Parquet ZSTD",
                    "Parquet + Lucene"):
            assert bad not in p, (f, bad, p[max(0, p.find(bad) - 200):p.find(bad) + 100])
    page = (gen / "index.html").read_text()
    assert "OS-GEN (Amazon OpenSearch Service, general engine) vs CH" in page
    assert "OS-GEN (Amazon OpenSearch Service, general engine)" in (gen / "concise.html").read_text()
    assert "OS-OPT" in FILE_LIST.search(page).group(0)            # the Optimized engine's own files keep their name
    # the numbers: every JSON number unchanged; the pages lose only the version numbers of the 3.7 index-body note
    jo, jg = (dict(_leaves(json.loads((d / "campaign-report.json").read_text()))) for d in (opt, gen))
    assert jo == jg and len(jo) > 100
    assert _numbers((gen / "concise.html").read_text()) == _numbers((opt / "concise.html").read_text())
    no, ng = _numbers((opt / "index.html").read_text()), _numbers(page)
    import difflib
    ops = [op for op in difflib.SequenceMatcher(None, no, ng, autojunk=False).get_opcodes() if op[0] != "equal"]
    assert all(op[0] == "delete" for op in ops) and {x for op in ops for x in no[op[1]:op[2]]} <= {"3.7", "3.9"}
    assert 0 < sum(op[2] - op[1] for op in ops) <= 4


# ------------------------------------------------------------------ the round report of a general-engine run

def _flip_records(run: Path) -> int:
    """Every record of the run that names an engine mode says GENERAL; the run env names it in any case."""
    n = 0

    def walk(o):
        nonlocal n
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("engine_mode", "EngineMode") and str(v).upper() == "OPTIMIZED":
                    o[k] = "GENERAL"
                    n += 1
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for p in run.rglob("*.json"):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        before = n
        walk(d)
        if n != before:
            p.write_text(json.dumps(d))
    e = json.loads((run / "env.redacted.json").read_text()) if (run / "env.redacted.json").exists() else {}
    e.setdefault("os", {})["engine_mode"] = "GENERAL"
    (run / "env.redacted.json").write_text(json.dumps(e))
    return n


def test_a_general_engine_round_report_names_os_gen(w1_run, tmp_path):
    run = tmp_path / "run"
    shutil.copytree(w1_run, run)
    shutil.rmtree(run / "report", ignore_errors=True)
    _flip_records(run)
    assert osengine.run_mode(run) == "GENERAL"
    p = rbuild.build(str(run))
    page = Path(p).read_text()
    assert "<h1>OpenSearch general engine vs open-source ClickHouse" in page and "OS-GEN" in page
    prose = _prose(page)
    for bad in ("OS-OPT", "Optimized engine", "OPTIMIZED engine", "osengine:keep"):
        assert bad not in prose, (bad, prose[max(0, prose.find(bad) - 200):prose.find(bad) + 100])
    md = (Path(p).parent / "summary.md").read_text()
    assert "OS-OPT" not in md and "OS-GEN" in md


# ------------------------------------------------------------------ the summary page and the comparison

def _mode(d: Path, mode: str, compression: bool = True) -> Path:
    f = d / "campaign-report.json"
    doc = json.loads(f.read_text())
    run = doc["runs"][0]["run_id"]
    doc["systems"]["hardware"][run]["os"]["domain_config"]["engine_mode"] = mode
    if compression:
        comp = ({"index.codec": {"value": "best_compression", "source": "settings"}} if mode == "GENERAL" else
                {"index.codec": {"value": "best_compression", "source": "settings"},
                 "index.parquet.compression_type": {"value": "ZSTD", "source": "settings"},
                 "index.parquet.compression_level": {"value": 3, "source": "settings"}})
        s1 = doc["tests"]["per_test"]["TC-STO-01"]["summary"]["1"]
        s1["compression"] = {"os": {"logs": comp}}
        s1["read"] = {"os": {"targets": {"logs": {"settled": False}}}}
    f.write_text(json.dumps(doc, indent=1))
    return d


def test_a_summary_of_one_optimized_and_one_general_group(tmp_path):
    r = tmp_path / "in"
    opt = _mode(test_publishing.make_report(r, "camp", "XS", "XS", "W1", "xs-r", 1.0, 1), "OPTIMIZED")
    gen = _mode(test_publishing.make_report(r, "camp", "XS-GEN", "XS", "W1", "xsg-r", 1.2, 2), "GENERAL")
    out = tmp_path / "out"
    assert summary.write([str(opt), str(gen)], str(out), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    sj = json.loads((out / "summary.json").read_text())
    assert sj["check"]["differences"] == 0
    assert "OS-OPT logs: Parquet ZSTD level 3, index.codec best_compression" in page
    assert "OS-GEN logs: index.codec best_compression" in page
    assert "XS-GEN (OS-GEN logs)" in page and "XS (OS-OPT logs)" in page
    assert "engine mode GENERAL" in page and "engine mode OPTIMIZED" in page
    # the same plan and code tree on two engines are not repeat runs of each other
    R = [summary.run_model(x) for x in summary.load_inputs([str(opt), str(gen)])]
    assert summary.repeat_groups(R) == []
    two = _mode(test_publishing.make_report(r, "camp", "XS-GEN-B", "XS", "W1", "xsg2-r", 1.2, 3), "GENERAL")
    R = [summary.run_model(x) for x in summary.load_inputs([str(opt), str(gen), str(two)])]
    assert [[a["label"] for a in g] for g in summary.repeat_groups(R)] == [["XS-GEN", "XS-GEN-B"]]
    assert summary.write([str(opt), str(gen), str(two)], str(tmp_path / "out3"), log=lambda s: None) == 0


def test_a_summary_of_optimized_groups_only_is_unchanged_by_the_engine_mode():
    doc = {"runs": [{"run_id": "a"}], "systems": {"hardware": {"a": {"os": {"engine_mode": "OPTIMIZED"}}}},
           "tests": {"per_test": {"TC-STO-01": {"summary": {"1": {"read": {"os": {"targets": {"logs": {
               "settled": False}}}}}}}}}}
    assert summary.unsettled_targets(doc) == ["OS-OPT logs"]
    del doc["systems"]
    assert summary.unsettled_targets(doc) == ["OS-OPT logs"]


def test_the_comparison_names_a_general_engine_campaign_apart():
    docs = CF.docs()
    a, b = copy.deepcopy(docs[1]), copy.deepcopy(docs[1])
    names = ["opt", "gen"]
    m0 = compare.compare([copy.deepcopy(a), copy.deepcopy(b)], names)
    for rid in [r["run_id"] for r in b["runs"]]:
        b["systems"]["hardware"].setdefault(rid, {}).setdefault("os", {})["engine_mode"] = "GENERAL"
    m = compare.compare([a, b], names)
    t = json.dumps(m)
    assert "general engine" in t and "general engine" not in json.dumps(m0)
    fl = [c["flavour"] for c in m["tiers"][0]["runs"]]
    assert "engine" not in fl[0] and fl[1]["engine"] == "general" and "general engine" in fl[1]["label"]
    lab = [(c.get("label"), c.get("short")) for c in m["tiers"][0]["runs"]]
    assert "general engine" not in str(lab[0]) and "general engine" in str(lab[1]), lab
    ent = compare.campaign_entry(b, "gen", [])
    assert ent["flavour"]["engine"] == "general"
    assert "engine" not in compare.campaign_entry(a, "opt", [])["flavour"]
    with systems.os_engine("GENERAL"):
        assert compare._plain("G-13 limit") == "The OS-GEN answer hits a PPL result-size or join limit (G-13)."
    assert compare._plain("G-13 limit") == "The OS-OPT answer hits a PPL result-size or join limit (G-13)."


def test_d422_a_partial_report_without_a_headline_is_not_paired_for_repeatability(tmp_path):
    r = tmp_path / "in"
    a = _mode(test_publishing.make_report(r, "camp", "S-A-GEN-partial", "S", "W1", "sag-r", 1.2, 2), "GENERAL")
    b = _mode(test_publishing.make_report(r, "camp", "S-B-GEN-partial", "S", "W1", "sbg-r", 1.2, 3), "GENERAL")
    R = [summary.run_model(x) for x in summary.load_inputs([str(a), str(b)])]
    assert len(summary.repeat_groups(R)) == 1                      # two scored runs: compared
    for x in R[1:]:
        x["head"] = {}                                             # a halted job's partial report scored no query
    assert summary.repeat_groups(R) == []

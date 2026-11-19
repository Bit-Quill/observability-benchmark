# SPDX-License-Identifier: Apache-2.0
"""D-130: the answer units keep each OS-OPT and ClickHouse response body as received (raw-os.jsonl.gz,
raw-ch.jsonl.gz); the timed units keep none; every report links one raw-response page per query, the evidence JSON
carries only each body's size and hash, and Mission Control publishes the pages beside a merged report."""
import base64
import gzip
import hashlib
import json
import os
import shutil

import pytest
import yaml

from obench import catalog, cli, rawresp
from obench.backends.chhttp import ChBackend
from obench.backends.ppl import PplBackend
from obench.report import evidence as rev
from obench.report.build import build

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
OS_BODY = b'{"schema":[{"name":"n","type":"bigint"}],"datarows":[[7]],"total":1,"size":1,"status":200}'
CH_BODY = b'{"meta":[{"name":"n","type":"UInt64"}],"data":[[7]],"rows":1,"statistics":{"elapsed":0.002}}'


class _OsHttp:
    def send(self, method, path, body=None, *, timeout_s=60.0, headers=None, ndjson=False):
        return 200, OS_BODY, 0, 1_000_000, None


class _ChHttp:
    hosts = ["h"]

    def prepare_post(self, query, *, params=None, host=None):
        return query

    def send_prepared(self, prep, *, timeout_s=60.0):
        return 200, CH_BODY, {}, 0, 1_000_000, None


def test_backends_keep_the_body_only_when_asked():
    for be, body in ((PplBackend({}, http=_OsHttp()), OS_BODY), (ChBackend({}, http=_ChHttp(), database="d"), CH_BODY)):
        timed = be.execute("q", timeout_s=5, query_id="u:Q1:hot:k:1")
        assert timed.ok and timed.rows == [[7]] and timed.raw is None     # the default: parsed rows only
        kept = be.execute("q", timeout_s=5, query_id="u:Q1:val:k:2", capture=True, raw=True)
        assert kept.raw == body and kept.rows == [[7]] and kept.n_bytes == len(body)


def test_line_keeps_size_hash_and_cuts_inside_a_character():
    body = ("é" * 10).encode()                                  # 20 bytes; a 5-byte cut ends inside the third é
    r = rawresp.line("Q1", 0, "k", {"status": "ok", "http_status": 200}, body, cap=5)
    assert r["bytes"] == 20 and r["kept"] == 4 and r["truncated"] and r["body"] == "éé"
    assert r["sha256"] == hashlib.sha256(body).hexdigest() and r["encoding"] == "utf-8"
    b = rawresp.line("Q1", 0, "k", {}, b"\xff\xfe\x00", cap=5)
    assert b["encoding"] == "base64" and base64.b64decode(b["body"]) == b"\xff\xfe\x00" and not b["truncated"]
    assert rawresp.line("Q1", 0, "k", {}, None) is None        # the backend was not asked for the body


def test_records_append_and_load_with_a_preview_and_survive_a_cut_file(tmp_path):
    p = str(tmp_path / rawresp.file_name("os"))
    for i in range(3):
        body = b"x" * 100 if i < 2 else os.urandom(2000).hex().encode()   # the last member does not compress
        rawresp.append(p, rawresp.line("Q%d" % i, i, "k%d" % i, {"status": "ok"}, body))
    got = rawresp.load(str(tmp_path), "os", preview=10)
    assert sorted(got) == [("Q0", "k0"), ("Q1", "k1"), ("Q2", "k2")]
    assert got[("Q1", "k1")]["body"] == "x" * 10 and got[("Q1", "k1")]["preview_cut"]
    with open(p, "rb") as f:
        data = f.read()
    with open(p, "wb") as f:                                   # the unit stopped while writing the last member
        f.write(data[:-1000])
    assert sorted(rawresp.load(str(tmp_path), "os")) == [("Q0", "k0"), ("Q1", "k1")]
    assert rawresp.load(str(tmp_path), "ch") == {}             # a run before D-130


@pytest.fixture(scope="module")
def val_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("rawruns"))
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-VAL-01", "--env", "fake", "--runs", runs, "--run-id", "rw1"]) == 0
    return os.path.join(runs, "rw1")


def _ad(run, unit):
    d = os.path.join(run, unit)
    return os.path.join(d, sorted(x for x in os.listdir(d) if x.startswith("a"))[-1])


def test_the_answer_unit_keeps_every_body_and_the_timed_unit_none(val_run):
    ad = _ad(val_run, "r1-TC-VAL-01-both")
    entries = json.load(open(os.path.join(ad, "validation.json")))["entries"]
    for side, key in (("os", "datarows"), ("ch", "statistics")):
        with gzip.open(os.path.join(ad, rawresp.file_name(side)), "rt", encoding="utf-8") as f:
            recs = [json.loads(x) for x in f]
        assert len(recs) == len(entries)
        ok = [r for r in recs if r["status"] == "ok"]
        assert ok and all(key in json.loads(r["body"]) for r in ok)          # the engine's own format
        assert all(r["sha256"] == hashlib.sha256(r["body"].encode()).hexdigest() for r in ok)
        assert {(r["qid"], r["literal_key"]) for r in recs} == {(e["qid"], e["literal_key"]) for e in entries}
    for unit in os.listdir(val_run):
        if "TC-SER-01" in unit:
            assert not [x for x in os.listdir(_ad(val_run, unit)) if x.startswith("raw-")]


def test_report_links_one_raw_page_per_query_and_the_json_keeps_no_body(val_run, tmp_path):
    out = tmp_path / "rep"
    build(val_run, str(out))
    html = (out / "index.html").read_text()
    pages = sorted(x.name for x in out.iterdir() if x.name.startswith("raw-"))
    assert pages and 'href="%s#rw1-r1-TC-VAL-01-s1"' % pages[0] in html and "Raw responses" in html
    page = (out / pages[0]).read_text()
    assert 'id="rw1-r1-TC-VAL-01-s1"' in page and "SHA-256" in page and "&quot;" not in page.split("<pre>", 1)[1][:50]
    assert "datarows" in page and "statistics" in page
    doc = json.loads((out / json.loads((out / "evidence.json").read_text())["files"][0]["file"]).read_text())
    raws = [s["raw"] for s in doc["sets"] if s.get("raw")]
    assert raws and all("body" not in r[x] and r[x]["sha256"] and r[x]["file"].endswith(".jsonl.gz")
                        for r in raws for x in r)


def test_a_page_too_large_shows_less_of_each_body(val_run, tmp_path):
    rounds = rev.load_run(val_run, catalog.load())
    s = next(x for x in rounds[0]["sets"] if x.get("raw"))
    s["raw"]["os"]["body"] = "y" * rev.RAW_PREVIEW
    rev.write_raw(str(tmp_path), [{"run": "rw1", "round": 1, "sets": [s]}], budget=1)   # nothing fits: the floor
    page = (tmp_path / rev.raw_name(s["qid"])).read_text()
    n = rev.RAW_LEVELS[-1]
    assert "y" * n in page and "y" * (n + 1) not in page and "Up to %d characters" % n in page


def test_runs_before_d130_say_the_bodies_were_not_kept(val_run, tmp_path):
    old = tmp_path / "rw1"
    shutil.copytree(val_run, old)
    for root, _, files in os.walk(old):
        for f in files:
            if f.startswith("raw-") and f.endswith(".jsonl.gz"):
                os.remove(os.path.join(root, f))
    rounds = rev.load_run(str(old), catalog.load())
    s = next(x for x in rounds[0]["sets"] if x["answers_saved"])
    assert s["raw"] is None and "not kept (runs before D-130" in rev.set_html(s, 5)
    assert rev.write_raw(str(tmp_path / "rep"), rounds) == []


def test_merged_report_raw_pages_are_published_and_relinked(tmp_path):
    from obench.mc import publish as P
    from obench.mc import tunnel_server as TS
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    d = h / "www" / "reports" / "c1-v2"
    d.mkdir(parents=True)
    link = '<a href="raw-Q1.html#rx-r1-TC-VAL-01-s1">OS-OPT 9 bytes</a>'
    (d / "index.html").write_text(link)
    (d / "round-rx.html").write_text(link)
    (d / "campaign-report.json").write_text(json.dumps({"runs": []}))
    (d / "raw-Q1.html").write_text('<section id="rx-r1-TC-VAL-01-s1"><pre>{"datarows":[[7]]}</pre></section>')
    b = tmp_path / "b.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}}))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, {"stacks": {}}) == []
    rep = tmp_path / "out" / "reports"
    want = 'href="merged-c1-v2--raw-Q1.html#rx-r1-TC-VAL-01-s1"'
    assert want in (rep / "merged-c1-v2.html").read_text()
    assert want in (rep / "merged-c1-v2--round-rx.html").read_text()
    assert "datarows" in (rep / "merged-c1-v2--raw-Q1.html").read_text()
    assert TS.REP.match("/reports/c1/merged-c1-v2--raw-Q1.html")

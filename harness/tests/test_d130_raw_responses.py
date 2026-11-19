# SPDX-License-Identifier: Apache-2.0
"""D-130: the answer units keep each OS-OPT and ClickHouse response body as received (raw-os.jsonl.gz,
raw-ch.jsonl.gz; the SQL variant's and each os_variants index's in files of their own); the timed units keep none;
every report links one raw-response page per query (split when even the shortest previews pass its byte budget), a
body that is not UTF-8 shows only its size and hash, the evidence JSON carries only each body's size and hash, a
rebuild drops raw pages it no longer has, and Mission Control publishes the pages beside a merged report and removes
the ones the report no longer has."""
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
    c = rawresp.line("Q1", 0, "k", {}, b"ab\xffcd", cap=3)   # 0xff starts no character: kept, not trimmed
    assert c["encoding"] == "base64" and base64.b64decode(c["body"]) == b"ab\xff" and c["kept"] == 3
    assert c["truncated"] and c["bytes"] == 5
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
    plan = tmp_path_factory.mktemp("rawplan") / "quick-variants.yaml"     # TC-VAL-01 also on qlogs_tpl, as headline
    plan.write_text(yaml.safe_dump({"schema": "obench-plan/1", "extends": QUICK, "test_overrides": {
        "TC-VAL-01": {"params": {"os_variants": ["qlogs_tpl"]}}}}))
    assert cli.main(["run", "--plan", str(plan), "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-VAL-01,TC-VAL-02", "--env", "fake", "--runs", runs, "--run-id", "rw1"]) == 0
    return os.path.join(runs, "rw1")


def _recs(ad, name):
    with gzip.open(os.path.join(ad, name), "rt", encoding="utf-8") as f:
        return [json.loads(x) for x in f]


def _ad(run, unit):
    d = os.path.join(run, unit)
    return os.path.join(d, sorted(x for x in os.listdir(d) if x.startswith("a"))[-1])


def test_the_answer_unit_keeps_every_body_and_the_timed_unit_none(val_run):
    ad = _ad(val_run, "r1-TC-VAL-01-both")
    entries = json.load(open(os.path.join(ad, "validation.json")))["entries"]
    for side, key in (("os", "datarows"), ("ch", "statistics")):      # D-158: ClickStack, raw-ch-cs.jsonl.gz
        with gzip.open(os.path.join(ad, rawresp.file_name(side, schema="cs")), "rt", encoding="utf-8") as f:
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


def test_sql_variant_and_clickstack_bodies_are_kept_apart(val_run, tmp_path):
    # D-140 retired the qlogs_tpl variant; the ClickStack schema's ClickHouse bodies go to raw-ch-cs.jsonl.gz (D-139)
    ad = _ad(val_run, "r1-TC-VAL-01-both")
    val = json.load(open(os.path.join(ad, "validation.json")))
    sqlv = [e for e in val["entries"] if e.get("sql_variant")]
    keys = {(r["qid"], r["literal_key"]) for r in _recs(ad, rawresp.file_name(rawresp.SQL_SIDE))}
    assert sqlv and keys == {(e["qid"], e["literal_key"]) for e in sqlv}
    assert val["ch_system"] == "cs" and not val.get("systems")      # D-158: one ClickHouse schema
    cents = val["entries"]
    cr = _recs(ad, rawresp.file_name("ch", schema="cs"))
    assert rawresp.file_name("ch", schema="cs") == "raw-ch-cs.jsonl.gz"
    assert cents and {(r["qid"], r["literal_key"]) for r in cr} == {(e["qid"], e["literal_key"]) for e in cents
                                                                    if e["ch"].get("status")}
    rounds = rev.load_run(val_run, catalog.load())
    sq = next(x for x in rounds[0]["sets"] if x.get("raw") and rawresp.SQL_SIDE in x["raw"])
    out = tmp_path / "rep"
    build(val_run, str(out))
    assert "OS-OPT SQL variant (reported, not scored)" in (out / rev.raw_name(sq["qid"])).read_text()
    from obench.report.model import ch_schema
    with ch_schema("cs"):
        r2 = rev.load_run(val_run, catalog.load())
    f = [x["raw"]["ch"]["file"] for x in r2[0]["sets"] if x.get("raw") and "ch" in x["raw"]]
    assert f and all(x.endswith("raw-ch-cs.jsonl.gz") for x in f)


def test_a_binary_body_shows_only_its_size_hash_and_archive_file(tmp_path):
    body = b"\xff\xfe error at ip-10-1-2-3.us-west-2.compute.internal for account 123456789012\n"
    ad = tmp_path / "rx" / "r1-TC-VAL-01-both" / "a1"
    ad.mkdir(parents=True)
    rec = rawresp.line("Q1", 0, "k", {"status": "error", "http_status": 500}, body)
    assert rec["encoding"] == "base64"
    rawresp.append(str(ad / rawresp.file_name("os")), rec)
    r = rev._raw_of({"os": rawresp.load(str(ad), "os", preview=rev.RAW_PREVIEW)}, ("Q1", "k"), "r1-TC-VAL-01-both/a1")
    assert r["os"]["body"] is None
    s = {"test": "TC-VAL-01", "round": 1, "run": "rx", "qid": "Q1", "literal_set": 0, "literals": {},
         "outcome": "error", "raw": r}
    assert rev.write_raw(str(tmp_path / "rep"), [{"run": "rx", "round": 1, "sets": [s]}]) == ["raw-Q1.html"]
    page = (tmp_path / "rep" / "raw-Q1.html").read_text()
    assert "123456789012" not in page and "compute.internal" not in page and rec["body"][:16] not in page
    assert hashlib.sha256(body).hexdigest() in page and "%d bytes" % len(body) in page and "not UTF-8" in page
    assert "r1-TC-VAL-01-both/a1/raw-os.jsonl.gz" in page and "<pre>" not in page


def _set(i, body, chars=None):
    return {"test": "TC-VAL-02", "round": 1, "run": "rx", "qid": "Q1", "literal_set": i, "literals": {},
            "outcome": "match", "raw": {"os": {"status": "ok", "http_status": 200, "bytes": len(body.encode()),
                                               "sha256": "0" * 64, "kept": len(body.encode()), "truncated": False,
                                               "encoding": "utf-8", "body": body, "preview_cut": False,
                                               "file": "a1/raw-os.jsonl.gz"}}}


def test_the_page_budget_is_in_utf8_bytes(tmp_path):
    one = [_set(0, "\u20ac" * 300)]                  # 300 characters, 900 bytes
    full, small = rev.raw_page("Q1", one, rev.RAW_PREVIEW), rev.raw_page("Q1", one, rev.RAW_LEVELS[-1])
    budget = len(small.encode())
    assert len(full) <= budget < len(full.encode())   # fits in characters, not in bytes
    assert rev.write_raw(str(tmp_path), [{"run": "rx", "round": 1, "sets": one}], budget=budget) == ["raw-Q1.html"]
    page = (tmp_path / "raw-Q1.html").read_text()
    assert len(page.encode()) <= budget and "\u20ac" * 256 in page and "\u20ac" * 257 not in page


def test_a_page_that_does_not_fit_at_the_floor_is_split(tmp_path, monkeypatch):
    monkeypatch.setattr(rev, "RAW_NAV_RESERVE", 512)
    sets = [_set(i, "\u20ac" * 300) for i in range(6)]
    w = len(rev._raw_doc("Q1", [], rev.RAW_LEVELS[-1]).encode())
    sec = len(rev._raw_section(sets[0], rev.RAW_LEVELS[-1]).encode())
    budget = w + 512 + int(2.5 * sec)                # two sets per page
    rounds = [{"run": "rx", "round": 1, "sets": sets}]
    where = rev.raw_plan(rounds, budget=budget)
    names = rev.write_raw(str(tmp_path), rounds, budget=budget)
    assert names == ["raw-Q1.html", "raw-Q1-part2.html", "raw-Q1-part3.html"]
    for n in names:
        page = (tmp_path / n).read_text()
        assert len(page.encode()) <= budget and "split over 3 pages" in page
        assert all('href="%s"' % m in page for m in names if m != n)
    for s in sets:
        a = rev.raw_anchor(s)
        assert where[a] == s["raw_page"] and 'id="%s"' % a in (tmp_path / s["raw_page"]).read_text()
        assert 'href="%s#%s"' % (s["raw_page"], a) in rev.raw_link(s)
    # a round report copied beside a campaign report: its links follow the campaign's pages
    (tmp_path / "round-rx.html").write_text('<a href="raw-Q1.html#%s">x</a>' % rev.raw_anchor(sets[5]))
    rev.relink_raw_files(str(tmp_path), where)
    assert 'href="raw-Q1-part3.html#%s"' % rev.raw_anchor(sets[5]) in (tmp_path / "round-rx.html").read_text()


def test_a_passing_tc_val_02_row_links_its_own_section(val_run):
    cat = catalog.load()
    rounds = rev.load_run(val_run, cat)
    rev.raw_plan(rounds)
    s = next(x for x in rounds[0]["sets"] if x["test"] == "TC-VAL-02" and x["outcome"] in ("match", "approx")
             and x.get("raw"))
    html = rev.query_html(s["qid"], cat.queries.get(s["qid"]), rounds, None)
    assert 'href="%s#%s"' % (s["raw_page"], rev.raw_anchor(s)) in html and "raw responses</th>" in html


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
    rep = tmp_path / "rep"
    rep.mkdir()
    (rep / "raw-Q1.html").write_text("an earlier attempt")       # a rebuild without bodies drops the old pages
    (rep / "raw-Q1-part2.html").write_text("an earlier attempt")
    assert rev.write_raw(str(rep), rounds) == [] and not [x for x in os.listdir(rep) if x.startswith("raw-")]
    (rep / "raw-Q9.html").write_text("an earlier attempt")
    build(str(old), str(rep))
    assert not (rep / "raw-Q9.html").exists()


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
    # the next build has no Q1 bodies and splits Q2: Q1's published page goes, Q2's parts link each other
    (d / "raw-Q1.html").unlink()
    (d / "raw-Q2.html").write_text('<a href="raw-Q2-part2.html">2</a><section id="a"></section>')
    (d / "raw-Q2-part2.html").write_text('<a href="raw-Q2.html">1</a><section id="b"></section>')
    assert p.publish_merged_reports(camp, {"stacks": {}}) == []
    assert not (rep / "merged-c1-v2--raw-Q1.html").exists()
    assert 'href="merged-c1-v2--raw-Q2-part2.html"' in (rep / "merged-c1-v2--raw-Q2.html").read_text()
    assert 'href="merged-c1-v2--raw-Q2.html"' in (rep / "merged-c1-v2--raw-Q2-part2.html").read_text()


class _S3:
    def __init__(self, keys):
        self.keys, self.lists = set(keys), 0

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        self.lists += 1
        return [{"Contents": [{"Key": k} for k in sorted(self.keys) if k.startswith(Prefix)]}]

    def delete_objects(self, Bucket, Delete):
        self.keys -= {o["Key"] for o in Delete["Objects"]}


def test_published_raw_pages_the_report_no_longer_has_are_removed_from_the_bucket(tmp_path):
    from obench.mc import publish as P
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    b = tmp_path / "b.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}}))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    s3 = _S3({"pfx/reports/merged-c1-v2--raw-Q1.html", "pfx/reports/merged-c1-v2--raw-Q2.html",
              "pfx/reports/merged-c1-v2-h30--raw-Q1.html", "pfx/reports/merged-c1-v2.html"})
    p.bucket, p.prefix, p.home_s3 = "bkt", "pfx/", lambda: s3
    keep = {"reports/merged-c1-v2--raw-Q2.html"}
    assert p.prune_raw("reports/merged-c1-v2--raw-", keep) == ["reports/merged-c1-v2--raw-Q1.html"]
    assert s3.keys == {"pfx/reports/merged-c1-v2--raw-Q2.html", "pfx/reports/merged-c1-v2-h30--raw-Q1.html",
                       "pfx/reports/merged-c1-v2.html"}
    assert p.prune_raw("reports/merged-c1-v2--raw-", keep) == [] and s3.lists == 1   # unchanged set: no listing

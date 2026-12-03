# SPDX-License-Identifier: Apache-2.0
"""Mission Control publishing and public copies: the campaign summary, the combined report builder, the EC2 host
table and the identifier scans that refuse account ids, addresses and host names."""
import copy
import hashlib
import io
import json
import math
import random
import re
import types
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench.campaign import campreport
from obench.mc import publish as P_publish
from obench.report import combinedcheck, publiccopy as P_publiccopy, summary
from obench.report.combined import builder as cbld, collect, fmt, model as cmodel, settings as S


def _page(body, versions=("26.10.5.57",)):
    model = {"jobs": [{"versions": {"ch": list(versions)}}], "n": 1234}
    return ('<html><body>%s<script id="model" type="application/json">%s</script></body></html>'
            % (body, json.dumps(model)))


def test_version_ip_kept_other_ip_refused():
    assert P_publiccopy.mask(_page("ClickHouse 26.10.5.57"))[0] == _page("ClickHouse 26.10.5.57")
    with pytest.raises(P_publiccopy.Refused, match="IPv4"):
        P_publiccopy.mask(_page("node 10.1.2.3"))


def test_a_multi_system_page_declares_its_versions_in_its_own_model():
    """D-465: the three-way and multi-system combined pages hold their versions at the top of the model (no jobs)."""
    def page(body):
        model = {"blocks": [], "versions": {"ch_versions": ["26.10.5.57"], "os_version_number": "3.9.0"}}
        return ('<html><body>%s<script id="model" type="application/json">%s</script></body></html>'
                % (body, json.dumps(model)))
    assert P_publiccopy.mask(page("ClickHouse 26.10.5.57"))[0] == page("ClickHouse 26.10.5.57")
    with pytest.raises(P_publiccopy.Refused, match="IPv4"):
        P_publiccopy.mask(page("ClickHouse 26.10.5.57 on 10.1.2.3"))


def test_placeholders_are_escaped_in_html_and_raw_in_scripts():
    """D-413: a placeholder in the page's text shows as text; inside a script element it stays as the model has it."""
    bucket = "obench-data-123456789012"
    page = _page("<code>s3://%s/runs/</code>" % bucket).replace('"n": 1234', '"uri": "s3://%s/"' % bucket)
    out, reps, accounts = P_publiccopy.mask(page)
    assert "<code>s3://&lt;bucket&gt;/runs/</code>" in out
    assert '"uri": "s3://<bucket>/"' in out
    assert reps == {bucket: 2} and accounts == ["123456789012"]


def test_public_copy_adds_the_licence_texts_once(tmp_path):
    """D-413: a page built without the licence block gets the one a current build writes, before its build line."""
    from obench.report.combined.build import licences_html
    src, dst, again = tmp_path / "in.html", tmp_path / "out.html", tmp_path / "again.html"
    src.write_text(_page('<section id="data"><p class="cap">Built 2026-11-28 01:02 UTC.</p></section>'))
    assert P_publiccopy.main(["--public-copy", str(src), str(dst)]) == 0
    out = dst.read_text()
    assert out.count('id="licences"') == 1 and licences_html() in out
    assert out.index('id="licences"') < out.index('<p class="cap">Built')
    for text in ("Permission to use, copy, modify, and/or distribute this software", "SIL OPEN FONT LICENSE Version 1.1"):
        assert text in out
    assert P_publiccopy.main(["--public-copy", str(dst), str(again)]) == 0
    assert again.read_text() == out


def test_main_refuses_and_writes_nothing(tmp_path, capsys):
    src, dst = tmp_path / "in.html", tmp_path / "out.html"
    src.write_text(_page("instance i-00000000000000c0"))
    assert P_publiccopy.main(["--public-copy", str(src), str(dst)]) == 2
    assert not dst.exists() and not (tmp_path / "out.html.tmp").exists()


V = {"ch": "lower latency: ch", "os": "lower latency: os", "nd": "no measurable difference"}


def _ms(rng, base, n=20):
    return [round(base * (1 + rng.uniform(-0.04, 0.04)), 2) for _ in range(n)]


def _sys(ms):
    a = np.asarray(ms)
    return {"rounds": {"1": {"p50": round(float(np.median(a)), 4), "p90": round(float(np.percentile(a, 90)), 4),
                             "p99": round(float(np.percentile(a, 99)), 4), "n": len(ms), "errors": 0,
                             "max": max(ms), "ms": ms}}}


def make_report(root: Path, camp: str, label: str, tier: str, wl: str, run: str, scale: float, seed: int,
                plan=("plan-x", "a" * 64), code="c0de" * 3, examples=False, failed=()):
    """A minimal merged report: the fields obench.report.summary reads, in the shapes report.campaign writes."""
    rng = random.Random(seed)
    pre = "Q" if wl == "W1" else "W"
    qs = ["%s%d" % (pre, i) for i in range(0, 7)]
    base = {q: (5.0 + 3 * i) for i, q in enumerate(qs)}
    # OpenSearch faster on the last query (more so at the larger tier), about equal on one, ClickHouse faster elsewhere
    fac = {q: (2.0 + 0.3 * i) * scale for i, q in enumerate(qs)}
    fac[qs[-1]] = 0.6 / scale
    fac[qs[-2]] = 1.01
    ser, s2, mq, blk = {}, {}, {}, {}
    for q in qs:
        o, c = _ms(rng, base[q] * fac[q]), _ms(rng, base[q])
        ser[q] = {"os": _sys(o), "ch": _sys(c)}
        s2[q] = {"os": {"rounds": {"1": round(o[0] * 1.3, 3)}}, "ch": {"rounds": {"1": round(c[0] * 1.2, 3)}}}
        om, cm = float(np.median(o)), float(np.median(c))
        r = om / cm
        rd = V["ch"] if r > 1.05 else V["os"] if r < 1 / 1.05 else V["nd"]
        mq[q] = {"os_ms": om, "ch_ms": cm, "geomean": r, "readings": [rd]}
        blk[q] = {"ratio": r, "lo": r * 0.97, "hi": r * 1.03, "threshold": 0.05, "reading": rd}
    unscored = {qs[0]: "a request-path reference"}
    scored = [q for q in qs if q not in unscored and q not in failed]
    titles = {q: "Synthetic query %s" % q for q in qs}
    cats = {q: (["lvl1", "sre"] if i % 2 else ["lvl2", "apm"]) for i, q in enumerate(qs)}
    catscore = {}
    for c_ in ("lvl1", "lvl2", "sre", "apm"):
        xs = [blk[q]["ratio"] for q in scored if c_ in cats[q]]
        if xs:
            catscore[c_] = {"geomean": math.exp(sum(map(math.log, xs)) / len(xs)), "n": len(xs)}
    head = math.exp(sum(math.log(blk[q]["ratio"]) for q in scored) / len(scored))
    rows = int(1e6 * scale * 10)
    doc = {"runs": [{"run_id": run, "record": {"name": camp, "code_hash": code}, "plan": {"name": plan[0], "hash": plan[1]},
                     "scored_ids": [q for q in qs if q not in unscored], "excluded": {"failed": list(failed), "answers": []},
                     "exclusion_reasons": {q: "failed executions (synthetic)" for q in failed},
                     "overall": {"geomean": head, "lo": head * 0.98, "hi": head * 1.02, "n": len(scored)}}],
           "merged": {"queries": mq, "categories": catscore, "overall": {"geomean": head}},
           "tests": {"per_test": {"TC-SER-01": ser, "TC-SER-02": s2,
                                  "TC-ING-01": {"os": {"rounds": {"1": {"rows": rows}}, "mean_rows_per_s": 1e5},
                                                "ch": {"rounds": {"1": {"rows": rows}}, "mean_rows_per_s": 1.2e6}},
                                  "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": rows * 170},
                                                                            "ch_disk": {"total": rows * 90},
                                                                            "parquet": {"total": rows * 60}}}}},
                                  "TC-VAL-01": {"1": {"counts": {"match": len(qs)}, "by_outcome": {"mismatch": []}}}},
                     "gates": {"counts": {"done": 21}},
                     "serial_params": {"warmup": 2, "min_iter": 5, "max_iter": 20, "timeout_s": 60},
                     "cost": {"1": {"sut_usd_per_h": {"os": 5.0, "ch": 3.0}}}},
           "systems": {"datasets": {tier: {}},
                       "versions": {run: {"os_version_number": "9.9.0", "os_service_software": "OS_9_9_SYNTH",
                                          "ch_versions": ["99.1.2"]}},
                       "hardware": {run: {"os": {"domain_config": {"data_nodes": {"count": 3, "instance_type": "x.large"},
                                                                   "masters": {"count": 3, "instance_type": "y.small"},
                                                                   "ebs": {"gb": 100, "iops": 3000, "throughput": 125},
                                                                   "engine_mode": "SYNTH"}},
                                          "ch": {"hosts": [{"instance_type": "z.large"}] * 3,
                                                 "data": {"gb": 100, "iops": 3000, "throughput": 125}},
                                          "clients": [{"instance_type": "c.large"}], "region": "region-1",
                                          "az_id": "az-1"}}},
           "readings": {"headline": {"rounds": {run: {"second": {"overall": head * 1.01}}}}},
           "catalog": {"titles": titles, "categories": cats, "unscored": unscored,
                       "labels": {"lvl1": "Level 1", "lvl2": "Level 2", "sre": "SRE", "apm": "APM"},
                       "order": ["lvl1", "lvl2", "sre", "apm"]},
           "serial_failures": [{"run": run, "round": 1, "query": q, "system": "os", "test": "TC-SER-01", "failed": 2,
                                "total": 20, "kinds": {"timeout": 2}, "http": []} for q in failed],
           "summary": {"version": 1, "runs": {run: {"aa_drift_p90": {"os": 0.07, "ch": 0.02}, "queries": blk}},
                       "examples": {}}}
    if wl == "W2":
        doc["workload"] = {"id": "w2", "note": "synthetic W2"}
    if examples:
        for q in qs:
            bo, bc = '{"rows": [[%d]]}' % len(q), '{"data": [[%d]], "rows": 1}' % len(q)
            doc["summary"]["examples"][q] = {
                "run": run, "literal_key": "k-" + q, "literals": {"t0": "2026-01-01 00:00:00", "load": "r1"},
                "texts": {"os": "source = logs | where id = '%s' | stats count()" % q,
                          "ch": "SELECT count() FROM logs WHERE id = '%s'" % q},
                "outcome": "match", "rule": "exact",
                "sides": {s: {"status": "ok", "http_status": 200, "n_rows": 1, "n_bytes": len(b), "latency_ms": 12.5}
                          for s, b in (("os", bo), ("ch", bc))},
                "raw": {s: {"http_status": 200, "bytes": len(b), "sha256": hashlib.sha256(b.encode()).hexdigest(),
                            "truncated": False, "kept": len(b), "preview": b} for s, b in (("os", bo), ("ch", bc))}}
    d = root / ("%s-%s" % (camp, label))
    d.mkdir(parents=True)
    (d / "campaign-report.json").write_text(json.dumps(doc, indent=1))
    return d


@pytest.fixture
def reports(tmp_path):
    """A W1 campaign (XS, two repeat runs at S, examples in S-A) and a W2 campaign (XS, M) without examples."""
    r = tmp_path / "in"
    return [make_report(r, "camp-w1", "XS", "XS", "W1", "w1xs-r", 1.0, 1),
            make_report(r, "camp-w1", "S-A", "S", "W1", "w1sa-r", 1.4, 2, examples=True, failed=("Q3",)),
            make_report(r, "camp-w1", "S-B", "S", "W1", "w1sb-r", 1.4, 3),
            make_report(r, "camp-w2", "XS", "XS", "W2", "w2xs-r", 1.0, 4, plan=("w2-xs", "b" * 64)),
            make_report(r, "camp-w2", "M", "M", "W2", "w2m-r", 2.0, 5, plan=("w2-m", "c" * 64))]


class FakeEng:
    def __init__(self, home):
        self.home = Path(home)
        self.spec = types.SimpleNamespace(name="camp-w1", jobs=[])
        self.state, self.events, self.logs, self.saved = {}, [], [], 0

    def event(self, job, kind, text, level="info"):
        self.events.append((kind, text, level))

    def log(self, m):
        self.logs.append(m)

    def save(self, upload=False):
        self.saved += 1


def _eng(tmp_path, reports, monkeypatch):
    eng = FakeEng(tmp_path / "home")
    www = eng.home / "www" / "reports"
    www.mkdir(parents=True)
    import shutil
    for p in reports[:3]:
        shutil.copytree(p, www / p.name)
    gs = {"XS": "camp-w1-XS", "S-A": "camp-w1-S-A", "S-B": "camp-w1-S-B"}
    monkeypatch.setattr(campreport, "groups", lambda e: list(gs))
    monkeypatch.setattr(campreport, "get_rp", lambda e, g=None: {"state": "ready", "dir": gs[g]})
    monkeypatch.setattr(campreport, "due", lambda e, g=None: None)
    return eng


def test_the_engine_builds_the_campaign_summary_beside_its_merged_reports(tmp_path, reports, monkeypatch):
    eng = _eng(tmp_path, reports, monkeypatch)
    rec = campreport.build_summary(eng)
    assert rec["state"] == "ready" and eng.state["campaign_summary"] is rec
    d = eng.home / "www" / "reports" / "camp-w1-summary"
    assert (d / "summary.html").is_file() and json.loads((d / "summary.json").read_text())["check"]["differences"] == 0
    assert [k for k, *_ in eng.events] == ["summary_ready"]


def _pub(home, out):
    p = P_publish.Publisher.__new__(P_publish.Publisher)
    p.home, p.root_home, p.out, p.bucket, p.prefix, p._hash, p.key = str(home), str(home), Path(out), None, "data/x/", {}, None
    return p


def test_the_publisher_publishes_the_campaign_summary_and_the_summaries_it_is_in(tmp_path, reports):
    home = tmp_path / "home"
    own = home / "www" / "reports" / "camp-w1-summary"
    assert summary.write([str(p) for p in reports[:3]], str(own), log=lambda s: None) == 0
    assert summary.write([str(p) for p in reports], str(tmp_path / "b"), log=lambda s: None) == 0
    summary.install(str(tmp_path / "b"), str(home), "both")
    pub = _pub(home, tmp_path / "mc")
    camp = {"campaign": "camp-w1"}
    assert pub.publish_summaries(camp) == []
    assert camp["summary"]["html"] == "reports/camp-w1/summary.html" and camp["summary"]["check"]["differences"] == 0
    assert [s["name"] for s in camp["summaries"]] == ["both"]
    assert camp["summaries"][0]["html"] == "reports/camp-w1/summary-both.html"
    assert pub.summaries_listing[0]["campaigns"] == ["camp-w1", "camp-w2"]
    assert (tmp_path / "mc" / "reports" / "summary.html").is_file()
    assert (tmp_path / "mc" / "reports" / "summary-both.html").is_file()
    # the input SHA-256 values are kept (they are named as hashes), so the published page is the built one
    assert (tmp_path / "mc" / "reports" / "summary.html").read_text() == (own / "summary.html").read_text()
    other = {"campaign": "camp-zz"}                        # in no summary, no summary of its own
    pub.publish_summaries(other)
    assert other["summary"] is None and other["summaries"] is None and pub.summaries_listing is None


def _job(wl, label, sets, upd=None):
    tm = {k: {"value": v, "source": s} for k, (v, s) in sets.items()}
    return {"wl": wl, "label": label, "os_settings": {"timed": {"start": tm, "end": copy.deepcopy(tm)}, "changed": []},
            "n_os_settings_records": 1, "hw": {"os": {"service_software_updates": upd or [],
                                                     "service_software": {"CurrentVersion": "sw"}}}}


BASE = {"cluster.ignore_dot_indexes": ("true", "persistent"), "indices.x": ("1", "default")}


def test_settings_differ_split_by_search_settings_majority_is_reference():
    jobs = [_job("W1", "XS", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default")})),
            _job("W1", "S-A", dict(BASE, **{"search.concurrent.max_slice_count": ("16", "persistent")})),
            _job("W1", "S-B", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default")})),
            _job("W2", "M", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default"),
                                         "cluster.ignore_dot_indexes": ("false", "default")}))]
    F = S.analyse(jobs)
    assert F["diff"] == ["search.concurrent.max_slice_count", "cluster.ignore_dot_indexes"]
    assert F["split"] == ["search.concurrent.max_slice_count"]
    assert F["ref"] == (("2", "default"),)
    assert [r for r, d in F["dflt"].items() if not d] == [("W1", "S-A")]
    assert F["tag"][("W1", "S-A")] == "slice count 16"
    assert S.ref_phrase(F) == "OpenSearch's default slice count (2)"
    assert S.alt_with(F, ("W1", "S-A")) == "the slice count set to 16"


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "root"
    camps = []
    for c in ("camp-a", "camp-b"):
        h = tmp_path / c / "home"
        (h / "state").mkdir(parents=True)
        (h / "state" / "campaign-state.json").write_text("{}")
        camps.append({"id": c, "home": str(h)})
    camps.append({"id": "camp-nostate", "home": str(tmp_path / "nope")})
    root.mkdir()
    (root / "campaigns.json").write_text(json.dumps({"campaigns": camps}))
    b = tmp_path / "bindings.yaml"
    b.write_text("home: %s\n" % root)
    return b


class P:
    pid = 4242


def _bld(bindings, alive=True, **kw):
    started = []

    def popen(argv, **k):
        started.append((argv, k))
        return P()
    b = cbld.Builder(str(bindings), deployment="dep1", popen=popen, alive=lambda pid: alive, **kw)
    return b, started


def _raw(**over):
    c = {"action": "build-combined", "target": "dep1--build", "nonce": "n" * 16, "requested_at": cbld.iso(),
         "params": {"campaigns": ["camp-a", "camp-b"], "name": "ab"}}
    c.update(over)
    return json.dumps(c).encode()


def test_builder_reads_the_local_inbox_and_the_hub_prefix(home):
    class S3:
        def __init__(self):
            self.objs = {"commands/dep1--build/1-a.json": _raw(nonce="s" * 16),
                         "commands/dep1--build/2-b.json": b"x" * 9000}

        def get_paginator(self, name):
            objs = self.objs
            return types.SimpleNamespace(paginate=lambda Bucket, Prefix: [
                {"Contents": [{"Key": k, "Size": len(v)} for k, v in objs.items() if k.startswith(Prefix)]}])

        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(self.objs[Key])}
    s3 = S3()
    b, started = _bld(home, bucket="hub", s3=s3)
    (b.dir / "inbox" / "x.json").write_bytes(_raw(nonce="i" * 16, params={"campaigns": ["camp-zz"], "name": "ab"}))
    b.cycle()
    assert (b.dir / "inbox" / "processed" / "x.json").is_file()
    res = [(json.loads(x)["source"], json.loads(x)["result"]) for x in (b.dir / "audit.jsonl").read_text().splitlines()]
    assert res == [("local:x.json", "rejected"), ("s3", "rejected"), ("s3:1-a.json", "applied")]
    b.cycle()                                                                 # each key is read once
    assert len((b.dir / "audit.jsonl").read_text().splitlines()) == 3 and len(started) == 1


def test_publisher_lists_the_builder_only_while_its_heartbeat_is_fresh(home, tmp_path):
    from obench.mc import publish as pub
    b, _ = _bld(home)
    b.save()
    mp = pub.MultiPublisher.__new__(pub.MultiPublisher)
    mp.bindings, mp.bucket, mp.deployment, mp.final = str(home), None, "dep1", False
    mp.out, mp.pubs, mp._closed = tmp_path / "out", {}, set()
    mp.index = types.SimpleNamespace(root_home=b.home)
    rows = [{"id": "dep1-camp-a"}]
    assert mp.publish_builder(rows, {"camp-a"}) == "dep1--build"
    assert rows[0]["builder"] == "dep1--build"
    doc = json.loads((tmp_path / "out" / "dep1--build" / "builds.json").read_text())
    assert doc["key"] == "dep1--build"
    d = json.loads((b.dir / "www" / "builds.json").read_text())
    d["heartbeat"] = "2020-01-01T00:00:00Z"
    (b.dir / "www" / "builds.json").write_text(json.dumps(d))
    rows = [{"id": "dep1-camp-a"}]
    assert mp.publish_builder(rows, {"camp-a"}) is None and "builder" not in rows[0]
    with pytest.raises(ValueError):
        mp.publish_builder([], {"dep1--build"})


def _parquet(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = {k: [r.get(k) for r in rows] for k in ("qid", "purpose", "status", "latency_ms", "http_status", "new_conn",
                                                   "error", "t_start_ns")}
    pq.write_table(pa.table(cols), str(path))


def _unit(rdir, unit, result, rows=None):
    d = rdir / unit / "a1"
    d.mkdir(parents=True, exist_ok=True)
    (rdir / unit / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [
        {"attempt": 1, "status": "done", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:10:00Z"}]}))
    (d / "result.json").write_text(json.dumps(result))
    if rows is not None:
        _parquet(d / "requests.parquet", rows)


def _fixture(tmp, run="st1-r1", seed=1):
    rng = np.random.default_rng(seed)
    rdir = tmp / "raw" / "st1" / "conductor" / run
    hot = {s: {q: [float(round(x, 3)) for x in rng.uniform(lo, lo * 1.2, 10)] for q, lo in
               (("Q1", 10 if s == "os" else 5), ("Q2", 30 if s == "os" else 20))} for s in ("os", "ch")}
    first = {s: {"Q1": 15.0 if s == "os" else 6.0, "Q2": 40.0 if s == "os" else 22.0} for s in ("os", "ch")}
    for s, sfx in (("os", "os"), ("ch", "cs")):
        rows = [{"qid": q, "purpose": "hot", "status": "ok", "latency_ms": v, "http_status": 200, "new_conn": False,
                 "error": None, "t_start_ns": i} for q in ("Q1", "Q2") for i, v in enumerate(hot[s][q])]
        _unit(rdir, "r1-TC-SER-01-" + sfx, {"queries": {q: {"hot": hot[s][q], "errors": 0} for q in hot[s]}}, rows)
        rows2 = [{"qid": q, "purpose": "first_run", "status": "ok", "latency_ms": first[s][q], "http_status": 200,
                  "new_conn": False, "error": None, "t_start_ns": 1} for q in first[s]]
        _unit(rdir, "r1-TC-SER-02-" + sfx, {"queries": {q: {"status": "ok", "ms": first[s][q]} for q in first[s]}},
              rows2)
        _unit(rdir, "r1-TC-AA-01-" + sfx, {"drift_p90": 0.03 if s == "os" else 0.08, "drift": {}, "passes": [{}, {}]})
        _unit(rdir, "r1-TC-ING-01-" + sfx, {"rows": 1000, "seconds": 10, "rows_per_s": 100.0 if s == "os" else 900.0,
                                            "targets": {}})
        _unit(rdir, "r1-TC-STO-01-" + sfx, {"read_at": "2026-01-01T00:20:00Z", "cluster": {"shards": 3,
                                                                                          "replicas_per_shard": 1},
                                            "targets": {"logs": {"bytes": 3000 if s == "os" else 1000, "rows": 1000,
                                                                 "index": "obench-logs", "table": "db.otel_logs",
                                                                 "pri": 6, "rep": 0}},
                                            "dataset": {"logs": {"manifest_bytes": 500, "manifest_rows": 1000}}})
    for t in ("TC-VAL-01", "TC-VAL-02"):
        _unit(rdir, "r1-%s-both" % t, {"counts": {"match": 2}, "excluded": [], "status": "ok"})
    return rdir, hot, first


def _report(tmp, run, D):
    J = D["jobs"][0]
    blk = {}
    for q, x in J["queries"].items():
        c = x["cmp"]
        blk[q] = {"ratio": c["ratio"], "lo": c["ratio_lo"], "hi": c["ratio_hi"], "threshold": 0.08,
                  "reading": "lower latency: ch"}
    st = {s: J["sto"][s][0]["targets"]["logs"]["bytes"] for s in ("os", "ch")}
    rep = {"runs": [{"run_id": run, "scored_ids": ["Q1", "Q2"], "excluded": {"answers": [], "failed": []},
                     "overall": {"geomean": float(np.exp(np.mean([np.log(blk[q]["ratio"]) for q in blk]))),
                                 "lo": 1.1, "hi": 2.5, "n": 2}}],
           "catalog": {"titles": {"Q1": "one", "Q2": "two"}, "categories": {}, "unscored": {}, "labels": {}, "order": []},
           "merged": {"queries": {q: {"os_ms": J["queries"][q]["os"]["stat"]["p50"],
                                      "ch_ms": J["queries"][q]["ch"]["stat"]["p50"],
                                      "readings": ["lower latency: ch"]} for q in blk}},
           "summary": {"runs": {run: {"queries": blk}}, "examples": {}},
           "tests": {"per_test": {
               "TC-SER-01": {q: {s: {"rounds": {"1": {"ms": J["queries"][q][s]["hot"],
                                                       "p90": J["queries"][q][s]["stat"]["p90"],
                                                       "p99": J["queries"][q][s]["stat"]["p99"], "errors": 0}}}
                                 for s in ("os", "ch")} for q in blk},
               "TC-SER-02": {q: {s: {"rounds": {"1": J["queries"][q][s]["first"]["ms"]}} for s in ("os", "ch")}
                             for q in blk},
               "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": st["os"]}, "ch_disk": {"total": st["ch"]}}}}},
               "TC-ING-01": {"os": {"mean_rows_per_s": 100.0}, "ch": {"mean_rows_per_s": 900.0}},
               "TC-VAL-01": {"1": {"counts": {"match": 2}}}, "TC-VAL-02": {"1": {"counts": {"match": 2}}}},
               "cost": {"1": {"sut_usd_per_h": {"os": 5.83, "ch": 3.16}}}},
           "systems": {"datasets": {"XS": {}}, "os_cluster_settings": {run: {
               "timed": {"start": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}},
                         "end": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}}},
               "changed": []}}}}
    p = tmp / "rep" / "campaign-report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep))
    return str(p)


def test_combined_numbers_on_a_small_fixture_agree_with_the_independent_check(tmp_path):
    run = "st1-r1"
    rdir, hot, first = _fixture(tmp_path, run)
    raw = collect.Raw(str(tmp_path / "raw"))
    J = {"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1", "run": run, "campaign": "camp-a",
         "s3": "s3://b/runs/st1/conductor/%s/" % run, "unscored": []}
    D = collect.collect(raw, [J], log=lambda *_: None)
    assert len(D["files"]) == len(list(rdir.rglob("*.json"))) + len(list(rdir.rglob("*.parquet")))
    q1 = D["jobs"][0]["queries"]["Q1"]["cmp"]
    assert q1["ratio"] == pytest.approx(np.median(hot["os"]["Q1"]) / np.median(hot["ch"]["Q1"]), rel=1e-12)
    rp = _report(tmp_path, run, D)
    D["jobs"][0]["report"] = rp
    reports = {rp: {"doc": json.load(open(rp)), "sha256": "0" * 64, "file": rp}}
    M, problems = cmodel.build(D, reports)
    assert problems == []
    j = M["jobs"][0]
    assert j["overall"]["n"] == 2 and j["sto"]["os"]["total"] == 3000 and j["parquet_bytes"] == 500
    nb = fmt.Numbers()
    for k, v, t in (("W1|XS|overall", j["overall"]["ratio"], fmt.fpct(j["overall"]["ratio"])),
                    ("W1|XS|Q1|ratio", q1["ratio"], fmt.fpct(q1["ratio"])),
                    ("W1|XS|Q2|diff", j["queries"]["Q2"]["cmp"]["diff"], fmt.fmsS(j["queries"]["Q2"]["cmp"]["diff"])),
                    ("W1|XS|gm|os", j["gm"]["os"], fmt.ms1(j["gm"]["os"])),
                    ("W1|XS|thr", j["thr"], fmt.lim(j["thr"])),
                    ("W1|XS|first", j["first"]["ratio"], fmt.fpct(j["first"]["ratio"])),
                    ("W1|XS|sto|ratio", 3.0, "3.00\u00d7"), ("W1|XS|parquet", 500, fmt.fgb(500)),
                    ("W1|XS|ing|ratio", 9.0, "9.0\u00d7"), ("W1|XS|count|ch", 2, "2")):
        nb.n(k, v, t)
    runs = [{"wl": "W1", "label": "XS", "stack": "st1", "run": run, "report": rp, "campaign": "camp-a"}]
    res = combinedcheck.check(nb.kv, str(tmp_path / "raw"), runs)
    assert res["diffs"] == [] and res["checked"] == 2 * len(nb.kv)
    bad = copy.deepcopy(nb.kv)
    bad[0]["v"] *= 1.001
    bad[1]["text"] = "+1%"
    bad.append({"k": "W1|XS|unknown_kind", "v": 1, "text": "1"})
    res = combinedcheck.check(bad, str(tmp_path / "raw"), runs)
    assert {d["key"] for d in res["diffs"]} == {"W1|XS|overall", "W1|XS|Q1|ratio", "W1|XS|unknown_kind"}


def test_file_counts_and_the_reread_time_are_recomputed_by_the_check(tmp_path):
    run = "st1-r1"
    rdir, _, _ = _fixture(tmp_path, run)
    u = rdir / "r1-TC-STO-01-os"
    (u / "a2").mkdir()
    (u / "a2" / "result.json").write_text((u / "a1" / "result.json").read_text())
    m = json.loads((u / "manifest.json").read_text())
    m["attempts"].append(dict(m["attempts"][0], attempt=2))
    m["current"] = 2
    (u / "manifest.json").write_text(json.dumps(m))
    raw = collect.Raw(str(tmp_path / "raw"))
    D = collect.collect(raw, [{"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1", "run": run, "campaign": "c",
                               "s3": "", "unscored": []}], log=lambda *_: None)
    assert D["earlier_files"] == ["st1/conductor/%s/r1-TC-STO-01-os/a1/result.json" % run]
    rp = _report(tmp_path, run, D)
    runs = [{"wl": "W1", "label": "XS", "stack": "st1", "run": run, "report": rp, "campaign": "c"}]
    files = D["files"]
    n_all = len(files)
    live = {"W1|XS": {"live_read_at": ["2026-01-01T10:20:31Z", "2026-01-01T10:20:40Z"]}}
    kv = [{"k": "files|counted", "v": n_all - 1, "text": "{:,}".format(n_all - 1)},
          {"k": "files|earlier", "v": 1, "text": "1"},
          {"k": "files|counted_bytes", "v": sum(v["bytes"] for k, v in files.items() if "/a1/result.json" not in k
                                                 or "STO-01-os" not in k),
           "text": "x"},
          {"k": "live|read_at", "v": "2026-01-01 10:20", "text": "2026-01-01 10:20"}]
    kv[2]["text"] = "{:,}".format(kv[2]["v"])
    res = combinedcheck.check(kv, str(tmp_path / "raw"), runs, live=live, files=files)
    assert res["diffs"] == []
    bad = copy.deepcopy(kv)
    bad[1]["v"], bad[1]["text"] = 0, "0"
    bad[3]["v"] = bad[3]["text"] = "2026-01-01 10:42"                    # the build time is not the re-read's
    res = combinedcheck.check(bad, str(tmp_path / "raw"), runs, live=live, files=files)
    assert {d["key"] for d in res["diffs"]} == {"files|earlier", "live|read_at"}
    (rdir / "r1-TC-SER-01-os" / "a1" / "result.json").write_text("{}")
    res = combinedcheck.check(kv, str(tmp_path / "raw"), runs, live=live, files=files)
    assert any(d["key"].startswith("file ") for d in res["diffs"])


# ------------------------------------------------------------------ D-443: the summary shows P95

def _with_rounds(d):
    """The merged report's per-round medians and common set (as report.campaign writes them), so P95 is shown."""
    f = d / "campaign-report.json"
    doc = json.loads(f.read_text())
    mg = doc["merged"]
    for q, m in mg["queries"].items():
        m["per_stack_os_ms"], m["per_stack_ch_ms"] = [m["os_ms"]], [m["ch_ms"]]
    r0 = doc["runs"][0]
    mg["common"] = {"ids": [q for q in r0["scored_ids"] if q not in r0["excluded"]["failed"]]}
    r0["rounds"] = [1]
    f.write_text(json.dumps(doc, indent=1))
    return doc


def test_d443_the_summary_shows_p95_and_its_check_recomputes_it(tmp_path, reports):
    from obench import stats as S_
    from obench.report import summarycheck
    for d in reports:
        _with_rounds(d)
    out = tmp_path / "s"
    assert summary.write([str(p) for p in reports], str(out), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    assert page.count(summary.P95_NOTE) == 1 and "faster, P95 " in page
    doc = json.loads((reports[0] / "campaign-report.json").read_text())
    ser = doc["tests"]["per_test"]["TC-SER-01"]["Q2"]
    o, c = S_.p95(ser["os"]["rounds"]["1"]["ms"]), S_.p95(ser["ch"]["rounds"]["1"]["ms"])
    m = re.search(r'data-k="cell\|r0\|Q2"[^>]*><b>([^<]*)</b><span>([^<]*)</span>', page)
    assert m.group(1) == summary.fx(o / c) and m.group(2).startswith("%s/%s" % (summary.fms(o), summary.fms(c)))
    assert doc["merged"]["overall"]["geomean"] != o / c               # the stored score stays on medians
    assert summarycheck.check(page, [str(p) for p in reports])["diffs"] == []
    bad = page.replace(m.group(0), m.group(0).replace("<b>%s</b>" % m.group(1), "<b>%s</b>" % summary.fx(o / c * 1.1)))
    assert [d[0] for d in summarycheck.check(bad, [str(p) for p in reports])["diffs"]] == ["cell r0 Q2"]
    page2 = page.replace(summary.P95_NOTE, "")
    assert "D-441 note" in [d[0] for d in summarycheck.check(page2, [str(p) for p in reports])["diffs"]]


def test_d443_a_summary_without_execution_lists_shows_its_medians(tmp_path, reports):
    from obench.report import summarycheck
    out = tmp_path / "s"
    assert summary.write([str(p) for p in reports[:3]], str(out), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    assert "faster, median " in page and "No execution lists recorded" in page
    assert summarycheck.check(page, [str(p) for p in reports[:3]])["diffs"] == []

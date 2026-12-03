# SPDX-License-Identifier: Apache-2.0
"""Index setup: the daily layout behind an alias, the cache policy and the cache readings, the created index
settings checked before any bulk, the partitioned row checks of tier M, and the domain deploy (encryption, HTTPS,
the pinned engine version, the recorded configuration, the placement checks of a load unit)."""
import argparse
import copy
import functools
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from obench import caches, failedexec, gates, oslayout, rowcheck, setupcap, shardplace
from obench.loaders import os_bulk
from obench.ossettings import _flat
from obench.report import caches as rcaches, compare, concise, osident, setup as rsetup, shardplacement
from obench.report.concise import _caches_html
from obench.report.envinfo import _caches_html as full_caches_html


# ---------------------------------------- the daily layout
REPO = Path(__file__).resolve().parents[2]
ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


class FakeOs:
    """Enough of the REST API for the daily layout: pipelines, templates, indices, aliases, cluster settings."""

    def __init__(self, refuse_settings=False):
        self.pipelines, self.templates, self.indices, self.calls = {}, {}, {}, []
        self.persistent, self.refuse = {}, refuse_settings

    def _flat(self, st):
        from obench.ossettings import _flat
        return {k if k.startswith("index.") else "index." + k: v for k, v in _flat(st).items()}

    def create(self, name, body=None):
        st, al = {}, {}
        for t in self.templates.values():
            pat = t["index_patterns"][0].rstrip("*")
            if name.startswith(pat):
                st.update(self._flat(t["template"]["settings"]))
                al.update(copy.deepcopy(t["template"].get("aliases") or {}))
        st.update(self._flat((body or {}).get("settings") or {}))
        al.update(copy.deepcopy((body or {}).get("aliases") or {}))
        self.indices[name] = {"settings": {k: (json.dumps(v) if isinstance(v, bool) else v) for k, v in st.items()},
                              "aliases": al, "docs": 0}

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        self.calls.append((method, path))
        p = path.split("?")[0]
        if p == "/_cluster/settings":
            if method == "PUT":
                if self.refuse:
                    return 401, {"Message": "Your request: '/_cluster/settings' payload is not allowed."}
                for k, v in body["persistent"].items():
                    if v is None:
                        self.persistent.pop(k, None)
                    else:
                        self.persistent[k] = str(v)
                return 200, {"acknowledged": True}
            return 200, {"persistent": dict(self.persistent), "transient": {},
                         "defaults": {oslayout.PREFILTER: "128"}}
        if p.startswith("/_ingest/pipeline/"):
            n = p.rsplit("/", 1)[1]
            if method == "PUT":
                self.pipelines[n] = body
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.pipelines.pop(n, None) else (404, {})
            return (200, {n: self.pipelines[n]}) if n in self.pipelines else (404, {})
        if p.startswith("/_index_template/"):
            n = p.rsplit("/", 1)[1]
            if method == "PUT":
                self.templates[n] = body
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.templates.pop(n, None) else (404, {})
            return (200, {"index_templates": [{"name": n, "index_template": self.templates[n]}]}) \
                if n in self.templates else (404, {})
        if p.startswith("/_alias/"):
            a = p.rsplit("/", 1)[1]
            got = {i: {"aliases": {a: v["aliases"][a]}} for i, v in self.indices.items() if a in v["aliases"]}
            return (200, got) if got else (404, {})
        if p.startswith("/_cat/indices/"):
            i = p.rsplit("/", 1)[1]
            return 200, [{"docs.count": str(self.indices[i]["docs"])}]
        parts = p.strip("/").split("/")
        i = parts[0]
        if len(parts) == 1:
            if method == "HEAD":
                return (200, {}) if i in self.indices else (404, {})
            if method == "PUT":
                self.create(i, body)
                return 200, {"acknowledged": True}
            if method == "DELETE":
                return (200, {}) if self.indices.pop(i, None) else (404, {})
        if parts[1:] == ["_mapping"]:
            if method == "GET":
                names = [x for x, v in self.indices.items() if i in v["aliases"]] or [i]
                return 200, {x: {"mappings": {"properties": self.indices[x].setdefault("props", {})}} for x in names}
            from obench.oslayout import _leaves, _tree
            cur = _leaves(self.indices[i].setdefault("props", {}))
            cur.update(_leaves(body["properties"]))
            self.indices[i]["props"] = _tree(cur)
            return 200, {"acknowledged": True}
        if parts[1:] == ["_settings"]:
            return (200, {i: {"settings": self.indices[i]["settings"]}}) if i in self.indices else (404, {})
        raise AssertionError("unexpected %s %s" % (method, path))


def case_ensure_members_check_drop():
    o = FakeOs()
    rec = oslayout.ensure(o, ENV, "obench-logs-d1")
    assert rec["created"] and oslayout.members(o, "obench-logs-d1") == ["obench-logs-d1-write"]
    assert oslayout.ensure(o, ENV, "obench-logs-d1")["created"] is False
    for day in ("2026.01.01", "2026.01.02"):
        o.create("obench-logs-d1-" + day)
    assert oslayout.members(o, "obench-logs-d1") == ["obench-logs-d1-2026.01.01", "obench-logs-d1-2026.01.02",
                                                     "obench-logs-d1-write"]
    assert oslayout.expand(ENV, ["obench-logs-d1", "obench-spans-r1"], o) == [
        "obench-logs-d1-2026.01.01", "obench-logs-d1-2026.01.02", "obench-logs-d1-write", "obench-spans-r1"]
    assert oslayout.expand({}, ["obench-logs-r1"], o) == ["obench-logs-r1"]
    chk = oslayout.settings_check(ENV, o)
    assert chk["ok"], chk
    assert {r["kind"] for r in chk["indices"].values()} == {"day", "write"}
    # a day index created with another sort, a write index with a document, a changed pipeline: each found
    o.indices["obench-logs-d1-2026.01.02"]["settings"]["index.sort.field"] = ["@timestamp", "service_name"]
    o.indices["obench-logs-d1-write"]["docs"] = 1
    o.pipelines["obench-logs-d1-daily"] = {"processors": []}
    chk = oslayout.settings_check(ENV, o)
    assert not chk["ok"] and chk["objects"]["pipeline"] == "differs"
    assert chk["indices"]["obench-logs-d1-2026.01.02"]["status"] == "differs"
    assert chk["indices"]["obench-logs-d1-write"]["diff"][-1]["setting"] == "docs.count"
    assert "D-299" in oslayout.settings_problem(chk)
    # the D-249 entry point reads the daily layout through it
    r = os_bulk.settings_check(ENV, {"logs": "obench-logs-d1"}, http=o)
    assert not r["ok"] and "obench-logs-d1-2026.01.02" in r["indices"]
    d = oslayout.drop(o, "obench-logs-d1")
    assert not o.indices and not o.templates and not o.pipelines and d["template"] == 200


def case_ensure_refuses_an_index_of_the_alias_name():
    o = FakeOs()
    o.create("obench-logs-d1")
    with pytest.raises(RuntimeError, match="is an index, not an alias"):
        oslayout.ensure(o, ENV, "obench-logs-d1")


def case_storage_reads_the_alias_as_one_target():
    """TC-STO-01 over a daily alias: each index's record and their sums under one target."""
    from obench.loaders import sizes
    mem = ["obench-logs-d1-2026.01.01", "obench-logs-d1-2026.01.02", "obench-logs-d1-write"]
    cat = [{"index": m, "store.size": str(s), "pri.store.size": str(s), "docs.count": str(d), "docs.deleted": "0",
            "pri": str(p), "rep": "0", "health": "green", "status": "open", "creation.date.string": "2026-01-0%dT" % i}
           for i, (m, s, d, p) in enumerate(zip(mem, (1000, 2000, 10), (5, 7, 0), (6, 6, 1)), 1)]
    stats = {"indices": {m: {"primaries": {"store": {"size_in_bytes": s}, "docs": {"count": d}},
                             "total": {"store": {"size_in_bytes": s}, "docs": {"count": d}, "merges": {"current": 0},
                                       "segments": {"count": 2}}} for m, s, d in zip(mem, (1000, 2000, 10), (5, 7, 0))}}
    segs = [{"index": m, "prirep": "p", "size": "100"} for m in mem]
    r = sizes.os_alias("obench-logs-d1", mem, cat, stats, segs, 12)
    assert r["store_bytes"] == 3010 and r["stats"]["total_store_bytes"] == 3010 and r["rows"] == 12
    assert r["pri"] == 13 and r["indices_count"] == 3 and r["segments"]["primary"] == {"count": 3, "bytes": 300}
    # D-467: the record keeps the store; a report counts the alias by its live segments
    assert r["bytes"] == 3010 and sizes.os_counted_bytes(r) == 300
    assert [m["index"] for m in r["members"]] == mem and "errors" not in r
    assert sizes.os_alias("x", [], [], {}, [], None)["errors"]


def case_both_views_state_the_layout_and_the_pre_filter(tmp_path):
    """The record and the section of a daily run (day indices, write index, the pre-filter value in effect) and of a
    single run; a run from before D-299 has none."""
    from obench.report import logslayout
    run = tmp_path / "r"
    (run / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (run / "env.redacted.json").write_text(json.dumps(ENV))
    o = FakeOs()
    enter = oslayout.prefilter_enter(ENV, o)
    (run / oslayout.RECORD).write_text(json.dumps({"enter": [enter]}))
    srt = {"field": ["ts_bucket_5m", "service_name", "@timestamp"], "order": ["asc"] * 3}
    idx = {"obench-logs-d1-2026.01.0%d" % d: {"docs": 10 * d, "store_bytes": 10**9, "primaries": 6,
                                             "settings": {"sort": srt}} for d in (1, 2)}
    idx["obench-logs-d1-write"] = {"docs": 0, "store_bytes": 577, "primaries": 1, "settings": {"sort": srt}}
    (run / "r1-TC-ING-01-os" / "a1" / "os-indices.json").write_text(json.dumps({"indices": idx}))
    rec = logslayout.run_record(str(run))
    assert rec["layout"] == "daily" and [d["index"] for d in rec["day_indices"]] == [
        "obench-logs-d1-2026.01.01", "obench-logs-d1-2026.01.02"]
    assert rec["write_index"]["docs"] == 0 and rec["pre_filter"]["status"] == "recorded"
    h = logslayout.html({"r": rec})
    assert "one index per UTC day" in h and "obench-logs-d1-ch-exact" in h
    assert "Pre-filter threshold in effect 128 (engine default)" in h
    assert "ingest pipeline that computes the bucket" in h and "(write index)" in h and ">30<" in h
    assert "sort by ts_bucket_5m first and then by the time" in h
    assert "2 day indices" in h and ">13<" in h          # 6 + 6 + 1 primary shards
    assert "577 B" in h and "overflow-x:auto" in h and logslayout._gb(295037) == "295.0 kB"
    single = tmp_path / "s"
    single.mkdir()
    (single / "env.redacted.json").write_text(json.dumps({"os_logs_layout": {"layout": "single"}}))
    (single / oslayout.RECORD).write_text(json.dumps({"enter": [oslayout.prefilter_enter({}, FakeOs())]}))
    hs = logslayout.html({"s": logslayout.run_record(str(single))})
    assert "single index" in hs and "Pre-filter threshold in effect 128 (engine default)" in hs
    old = tmp_path / "old"
    old.mkdir()
    (old / "env.redacted.json").write_text("{}")
    assert logslayout.run_record(str(old)) is None and logslayout.html({}) == ""


def case_the_comparison_tells_the_two_layouts_apart():
    """report/compare.py: a campaign that records its logs layout carries it in its flavour and label; two campaigns
    of the same version and domain differ by it in their short labels; a campaign before D-299 is unchanged."""
    from obench.report import compare

    def doc(rid, lay):
        sysd = {"hardware": {rid: {"os": {"masters": {"count": 3}}, "region": "r", "az_id": "a"}},
                "versions": {rid: {"os_version_number": "3.9.0"}}}
        if lay:
            sysd["os_logs_layout"] = {rid: {"layout": lay}}
        return {"runs": [{"run_id": rid}], "systems": sysd}
    fs = [compare.flavour(doc("x", "single")), compare.flavour(doc("y", "daily"))]
    assert fs[0]["logs_layout"] == "single" and fs[1]["label"].endswith("; logs: one index per day")
    runs = [{"flavour": f, "name": n} for f, n in zip(fs, ("a", "b"))]
    assert [s for _, s in compare.run_labels(runs)] == ["3.9 own single", "3.9 own daily"]
    old = compare.flavour(doc("z", None))
    assert "logs_layout" not in old and "logs:" not in old["label"]


def case_align_puts_every_field_into_every_index_behind_the_alias():
    o = FakeOs()
    oslayout.ensure(o, ENV, "obench-logs-d1")
    o.create("obench-logs-d1-2026.01.01")
    o.create("obench-logs-d1-2026.01.08")
    kw = {"type": "keyword", "ignore_above": 8191}
    o.indices["obench-logs-d1-2026.01.01"]["props"] = {"resource": {"properties": {"attributes": {
        "type": "object", "dynamic": "true", "disable_objects": True,
        "properties": {"cloud.region": kw, "host.name": kw}}}}, "body": {"type": "text"}}
    o.indices["obench-logs-d1-2026.01.08"]["props"] = {"resource": {"properties": {"attributes": {
        "type": "object", "properties": {"cloud.region": kw}}}}}
    r = oslayout.align_mappings(o, "obench-logs-d1")
    assert not r["errors"] and r["fields"] == 3
    assert r["indices"]["obench-logs-d1-2026.01.01"] == []
    assert r["indices"]["obench-logs-d1-2026.01.08"] == ["body", "resource.attributes.host.name"]
    assert r["indices"]["obench-logs-d1-write"] == ["body", "resource.attributes.cloud.region",
                                                     "resource.attributes.host.name"]
    leaves = oslayout._leaves(o.indices["obench-logs-d1-write"]["props"])
    assert leaves[("resource", "attributes", "cloud.region")] == kw
    assert all(v == [] for v in oslayout.align_mappings(o, "obench-logs-d1")["indices"].values())
    # each object node of the request carries its parameters, so a disable_objects map keeps flat key names
    t = oslayout._tree({("resource", "attributes", "cloud.region"): {"type": "keyword"}},
                       {("resource", "attributes"): {"type": "object", "disable_objects": True}})
    assert t == {"resource": {"properties": {"attributes": {"type": "object", "disable_objects": True, "properties": {
        "cloud.region": {"type": "keyword"}}}}}}


def case_newest_n_texts_take_the_day_indices_sort():
    """D-303: on the daily layout a top-N on time sorts by (ts_bucket_5m, the time key) in the same direction; every
    other text, and every text of the single layout and of the spans, is unchanged."""
    lg = "obench-logs-d1"
    w = "where `@timestamp` >= 'a' and `@timestamp` < 'b'"
    assert oslayout.newest_sort("source=%s | %s | sort - `@timestamp` | head 1000" % (lg, w), lg) == \
        "source=%s | %s | sort - ts_bucket_5m, - `@timestamp` | head 1000" % (lg, w)
    assert oslayout.newest_sort("source=%s | %s | sort `@timestamp` | head 100 | fields body" % (lg, w), lg) == \
        "source=%s | %s | sort ts_bucket_5m, `@timestamp` | head 100 | fields body" % (lg, w)
    q32 = "source=%s | where ilike(body, '%%x%%') | eval ts = `@timestamp` | sort - ts | head 100 | fields ts" % lg
    assert oslayout.newest_sort(q32, lg) == ("source=%s | where ilike(body, '%%x%%') | eval ts = `@timestamp` | "
                                             "sort - ts_bucket_5m, - ts | head 100 | fields ts" % lg)
    for t in ("source=%s | stats count() by service_name | sort - `@timestamp`" % lg,          # after stats
              "source=%s | sort - n | head 5" % lg,                                           # another key
              "source=%s | sort - `@timestamp`, service_name | head 5" % lg,                  # two keys
              "source=obench-spans-r1 | sort - timestamp | head 5",                           # not the logs
              "source=obench-logs-r1 | sort - `@timestamp` | head 5"):                        # the single index
        assert oslayout.newest_sort(t, lg) == t
    from obench import catalog, render
    from obench.context import render_context
    from obench.backends import fake
    cat = catalog.load()
    env = dict(fake.fake_env(), **ENV)
    rc_d = render_context(env, type("P", (), {"tier": "S"})(), cat, 1)
    rc_s = render_context(fake.fake_env(), type("P", (), {"tier": "S"})(), cat, 1)
    changed = []
    for q in cat.queries.values() if isinstance(cat.queries, dict) else cat.queries:
        if not q.text("os", "ppl") or q.id == "Q35":      # Q35: its attribute filter (D-314, test_d313_ch_exact_layout)
            continue
        a = render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_d))
        a = a.replace(" | fields - " + ", ".join(oslayout.HELPER_FIELDS), "")      # D-347, test_d347_helper_fields
        b = render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_s))
        if a.replace("ts_bucket_5m, - ", "").replace("ts_bucket_5m, ", "").replace(rc_d.targets["os_logs"], "X") != \
                b.replace(rc_s.targets["os_logs"], "X"):
            raise AssertionError("%s differs beyond the sort: %s / %s" % (q.id, a, b))
        if "ts_bucket_5m" in a:
            changed.append(q.id)
        assert "ts_bucket_5m" not in render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_s))
    assert sorted(changed, key=lambda x: int(x[1:])) == ["Q2", "Q4", "Q6", "Q27", "Q28", "Q32"]


# ---------------------------------------- the cache policy
BASE = {"os_attr_layout": "typed", "round": 1,
        "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                                "clickhouse_database": "obench_x"}}}
OFF = dict(BASE, os_index_caches="off")


class ConvOs:
    """An index with both caches at the defaults; close, settings and open as the domain answers them."""

    def __init__(self, close=200, change_docs=False):
        self.close_code, self.change_docs = close, change_docs
        self.settings = {"index.sort.field": ["@timestamp"], "index.number_of_shards": "6"}
        self.state, self.docs, self.calls = "open", 100, []

    def json(self, m, p, b=None, timeout_s=None, **k):
        p = p.split("?")[0]
        self.calls.append((m, p))
        if p.startswith("/_cat/indices/"):
            return 200, [{"health": "green" if self.state == "open" else "red", "status": self.state, "pri": "6",
                          "docs.count": str(self.docs), "store.size": "1000"}]
        if "/_stats/" in p:
            tl = 1000 if self.state == "open" and not getattr(self, "flushed", False) else 0
            return 200, {"_all": {"primaries": {"segments": {"count": 12}, "docs": {"count": self.docs},
                                                "translog": {"size_in_bytes": tl}}}}
        if p.startswith("/_cat/segments/"):
            return 200, [{"shard": "0", "segment": "_0", "docs.count": str(self.docs), "size": "500"}]
        if p.endswith("/_mapping"):
            return 200, {"ix": {"mappings": {"properties": {"a": {"type": "keyword"}}}}}
        if p.endswith("/_close"):
            if self.close_code == 200:
                self.state, self.flushed = "close", True
            return self.close_code, {"acknowledged": self.close_code == 200}
        if p.endswith("/_open"):
            self.state = "open"
            if self.change_docs:
                self.docs += 1
            return 200, {"acknowledged": True}
        if m == "PUT" and p.endswith("/_settings"):
            self.settings.update({k2: str(v).lower() for k2, v in b.items()})
            return 200, {"acknowledged": True}
        if p.endswith("/_settings"):
            return 200, {"ix": {"settings": dict(self.settings)}}
        if p.startswith("/_cluster/health"):
            return 200, {"status": "green" if self.state == "open" else "yellow"}
        return 404, {}


def case_convert_ok_and_already():
    o = ConvOs()
    rec = caches.convert(o, "ix", "off", allowed=("ix",))
    assert rec["status"] == "converted" and rec["changed"] == []
    assert rec["store_change"]["translog_bytes"] == [1000, 0]          # a close flushes: recorded, not a change
    assert [s["step"] for s in rec["steps"]] == ["close", "health while closed", "update settings", "open",
                                                 "wait for green"]
    assert rec["after"]["caches"] == {"index.queries.cache.enabled": "false", "index.requests.cache.enable": "false"}
    assert caches.convert(o, "ix", "off", allowed=("ix",))["status"] == "already"


def case_convert_refuses():
    with pytest.raises(caches.ConvertRefused, match="not one of the run's indices"):
        caches.convert(ConvOs(), "other", "off", allowed=("ix",))
    with pytest.raises(caches.ConvertRefused, match="refused to close it \\(HTTP 400\\).*loaded again") as e:
        caches.convert(ConvOs(close=400), "ix", "off", allowed=("ix",))
    assert e.value.record["status"] == "refused"
    with pytest.raises(caches.ConvertRefused, match="docs 100 -> 101.*segments_list_sha256.*load it again"):
        caches.convert(ConvOs(change_docs=True), "ix", "off", allowed=("ix",))


def case_cache_stats_around_a_pass():
    class B:
        system = "os"

        class http:
            n = [0]

            @classmethod
            def json(cls, m, p, b=None, timeout_s=None):
                cls.n[0] += 5
                return 200, {"nodes": {"a": {"indices": {"query_cache": {"hit_count": cls.n[0], "miss_count": 1},
                                                         "request_cache": {"hit_count": 0}}}}}
    res, st = caches.around(B, lambda: "done")
    assert res == "done" and st["delta"]["query_cache"]["hit_count"] == 5 and st["delta"]["query_cache"]["miss_count"] == 0

    class F:
        system = "os"
    assert caches.around(F, lambda: 1) == (1, None)        # the fake backend: no counters


def case_conductor_converts_reused_indices_before_d249(tmp_path, monkeypatch):
    from obench import conductor
    from obench.backends import ppl

    class Run:
        def p(self, n):
            return str(tmp_path / n)

        def event(self, *a, **k):
            pass
    o = ConvOs()

    class Self:
        env = dict(OFF, os_cache_convert=True, round_targets={"1": {"os_logs": "ix", "os_spans": "ix",
                                                                     "clickhouse_database": "obench_x"}})
        run = Run()

        def reused_os_rounds(self, st, by_key):
            return [1]

        def loaded_targets(self, st, by_key):
            return {1: {"os": {"spans"}}}

        def lane_env(self, system, r):
            return dict(self.env, round=r)
    monkeypatch.setattr(ppl, "os_http", lambda env: o)
    assert conductor.Conductor.caches_convert(Self(), {}, {}) is None
    import json
    doc = json.loads((tmp_path / caches.CONVERT_FILE).read_text())
    assert [c["status"] for c in doc["conversions"]] == ["converted"]
    s = Self()
    s.env = dict(s.env, os_cache_convert=False)
    assert conductor.Conductor.caches_convert(s, {}, {}) is None          # not asked: nothing happens
    o2 = ConvOs(close=403)
    monkeypatch.setattr(ppl, "os_http", lambda env: o2)
    why = conductor.Conductor.caches_convert(Self(), {}, {})
    assert "refused to close it (HTTP 403)" in why


# ---------------------------------------- cache readings
KEYS = caches.OS_KEYS


class CacheOs:
    def __init__(self, off=()):
        self.off = set(off)

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        if path.startswith("/_alias/"):
            return 200, {"obench-logs-d1-2026.01.01": {"aliases": {"obench-logs-d1": {}}},
                         "obench-logs-d1-write": {"aliases": {"obench-logs-d1": {"is_write_index": True}}}}
        ix = path.strip("/").split("/")[0]
        st = {k: "false" for k in KEYS if (ix, k) in self.off}
        return 200, {ix: {"settings": st, "defaults": {k: "true" for k in KEYS if k not in st}}}


class FakeCh:
    hosts = ["n1"]

    def query(self, q, host=None, timeout_s=None):
        if "system.server_settings" in q:
            return {"rows": [["mark_cache_size", "5368709120", 0], ["uncompressed_cache_size", "8589934592", 1]]}
        return {"rows": [["use_query_cache", "0", 0], ["use_query_condition_cache", "1", 0],
                         ["use_uncompressed_cache", "0", 0]]}


def _env(daily=True):
    e = dict(ENV) if daily else {"os_attr_layout": "typed"}
    e["round_targets"] = {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                "clickhouse_database": "obench_r1"}}
    e["round"] = 1
    return e


def case_capture_reads_every_index_with_its_source():
    rec = caches.os_capture(_env(), CacheOs())
    assert sorted(rec) == ["obench-logs-d1-2026.01.01", "obench-logs-d1-write", "obench-spans-r1"]
    assert rec["obench-logs-d1-write"]["kind"] == "daily logs, write index"
    assert rec["obench-spans-r1"]["index.requests.cache.enable"] == {"value": "true", "source": "engine default"}
    assert caches.os_problems({"os": rec}) == []
    bad = caches.os_capture(_env(), CacheOs(off={("obench-logs-d1-2026.01.01", "index.queries.cache.enabled")}))
    assert bad["obench-logs-d1-2026.01.01"]["index.queries.cache.enabled"] == {"value": "false",
                                                                                "source": "set on the index"}
    assert caches.os_problems({"os": bad}) == ["obench-logs-d1-2026.01.01 index.queries.cache.enabled=false"]
    single = caches.os_capture(_env(False), CacheOs())
    assert sorted(single) == ["obench-logs-r1", "obench-spans-r1"] and single["obench-logs-r1"]["kind"] == "single logs"
    ch = caches.ch_capture({}, FakeCh())
    assert ch["settings"]["use_query_cache"] == {"value": "0", "changed": False}
    assert ch["server_settings"]["uncompressed_cache_size"]["changed"] is True


def case_both_views_state_the_caches_in_full():
    rec = {"at": "t", "before_step": "r1-TC-STO-01", "os": caches.os_capture(_env(), CacheOs()),
           "ch": caches.ch_capture({}, FakeCh())}
    full = full_caches_html({"run": rec})
    conc = _caches_html({"caches": {"run": rec}})
    for h in (full, conc):
        assert "<h3>Caches</h3>" in h and "engine defaults, on, in both logs layouts and on the spans index" in h
        assert "same for both" in h
        for ix in ("obench-logs-d1-2026.01.01", "obench-logs-d1-write", "obench-spans-r1"):
            assert ix in h
        assert "<b>true</b> (engine default)" in h
        for n in ("use_query_cache", "use_query_condition_cache", "use_uncompressed_cache", "mark_cache_size",
                  "uncompressed_cache_size"):
            assert n in h
    assert rcaches.html({}) == "" and full_caches_html({"old": None}) == ""


# ---------------------------------------- created index settings
W2 = {"os_attr_layout": "typed", "round": 1, "workload": "w2", "os_index_caches": "off",
      "round_targets": {"1": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                              "clickhouse_database": "obench_r1"}}}


class Domain:
    """Creates indexes; `rewrite` changes the settings the service reports for them."""
    def __init__(self, rewrite=None):
        self.indices, self.rewrite, self.calls = {}, rewrite or {}, []

    def json(self, m, p, b=None, **k):
        self.calls.append((m, p))
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            self.indices[ix] = copy.deepcopy(b)
            return 200, {"acknowledged": True}
        if m == "GET" and "_settings" in p:
            st = {("index." + k if not k.startswith("index.") else k): v
                  for k, v in _flat(self.indices[ix]["settings"]).items()}
            st.update(self.rewrite)
            return 200, {ix: {"settings": st}}
        return 404, {}


def case_a_rewritten_setting_stops_the_load_before_any_bulk(monkeypatch, rewrite, key):
    d = Domain(rewrite)
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    with pytest.raises(RuntimeError, match="D-390: obench-w2-r1 was created with other settings.*%s" % key.replace(".", r"\.")):
        os_bulk.OsLoader().ensure_index(W2, "w2")
    assert not [c for c in d.calls if "_bulk" in c[1]]


def case_d396_settings_that_cannot_be_read_stop_the_load(monkeypatch):
    class Gone(Domain):
        def json(self, m, p, b=None, **k):
            if m == "GET" and "_settings" in p:
                self.calls.append((m, p))
                return 404, {}
            return super().json(m, p, b, **k)
    d = Gone()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: d)
    monkeypatch.setattr(os_bulk, "CREATED_READ_PAUSE_S", 0.0)
    with pytest.raises(RuntimeError, match="D-396: the settings of the new index obench-w2-r1 could not be read"):
        os_bulk.OsLoader().ensure_index(W2, "w2")
    assert sum(1 for c in d.calls if "_settings" in c[1]) == os_bulk.CREATED_READS


# ---------------------------------------- partitioned row checks
REFUSAL = ('HTTP 429: {"error": {"reason": "Error occurred in OpenSearch engine: native memory allocation rejected: '
           'Unable to allocate buffer", "details": "CircuitBreakingException[native memory allocation rejected]"}}')


class R:
    def __init__(self, ok, rows=None, columns=None, http_status=200, error=None):
        self.ok, self.rows, self.columns, self.http_status, self.error = ok, rows, columns, http_status, error


class FakeOs_tierm:
    """Trace ids per row; refuses (429) any trace-id query over more than `limit` distinct ids."""

    def __init__(self, ids, limit):
        self.ids, self.limit, self.sent = ids, limit, []

    def __call__(self, text, tag):
        self.sent.append(text)
        import re
        m = re.search(r"lower\(substring\((\w+), 1, (\d+)\)\) = '([0-9a-f]+)'", text)
        rows = [i for i in self.ids if i]
        if m:
            rows = [i for i in rows if i[:int(m.group(2))].lower() == m.group(3)]
        if "stats count() as rows" in text and "by" not in text:
            return R(True, [[len(rows)]], ["rows"])
        n = len(set(i.lower() for i in rows))
        if n > self.limit:
            return R(False, http_status=429, error=REFUSAL)
        if m:
            return R(True, [[n, len(rows)]], ["n", "rows"])
        return R(True, [[n]], ["n"])


def _ids(k=3000, seed=3):
    import random
    rnd = random.Random(seed)
    ids = ["%032x" % rnd.getrandbits(128) for _ in range(k)]
    ids += ids[:500] + [""] * 50 + [ids[7].upper()]            # repeats, empty ids, one in upper case
    return ids


def case_an_unreadable_partition_and_an_uncovered_id_are_refused_with_the_query():
    srv = FakeOs_tierm(_ids(), limit=0)                                              # refused at every depth
    with pytest.raises(rowcheck.RowCheckUnreadable) as ei:
        rowcheck.trace_ids_os(srv, "ix", "spans", rowcheck.os_ppl("ix", "spans")["trace_ids"])
    assert ei.value.info["http_status"] == 429 and "substring(trace_id, 1, 3)" in ei.value.info["query"]
    srv = FakeOs_tierm(_ids() + ["zz" + "0" * 30], limit=2000)                       # not a hex trace id
    with pytest.raises(rowcheck.RowCheckUnreadable, match="partitions hold"):
        rowcheck.trace_ids_os(srv, "ix", "spans", rowcheck.os_ppl("ix", "spans")["trace_ids"])


def case_read_os_on_an_external_target_partitions_the_same_way(monkeypatch):
    ids = _ids()
    srv = FakeOs_tierm(ids, limit=2000)

    class Be:
        def __init__(self, env):
            assert env["os"]["external"]

        def execute(self, text, timeout_s, query_id):
            if "stats count() as n by span" in text or "service_name, status_code" in text:
                return R(True, [["svc", "2026-01-01", "OK", 7]], ["service_name", "day", "status_code", "n"])
            if "duration_mod_p" in text:
                return R(True, [[7, None, None, 0, 0]], ["rows", "tmin", "tmax", "duration_mod_p", "http_route"])
            return srv(text, query_id)
    monkeypatch.setattr("obench.backends.ppl.PplBackend", Be)
    got = rowcheck.read_os({"os": {"external": True, "endpoint": "https://search.example"}}, "ix", "spans")
    assert got["totals"]["trace_ids"] == 3000 and got["trace_ids_read"]["queries"] == 18


def case_g03_and_both_views_show_an_unreadable_check(tmp_path):
    ad = tmp_path / "r1-TC-ING-01-os" / "a1"
    ad.mkdir(parents=True)
    un = {"query": "source=obench-logs-r1 | where traceId != '' | stats count() as c by traceId | stats count() as n",
          "http_status": 429, "error": REFUSAL}
    (ad / "load-check.json").write_text(json.dumps({"targets": {"logs": {"equal": False, "error": "x",
                                                                         "unreadable": un},
                                                                "spans": {"equal": True}}}))
    r = gates.g03(str(ad), {"type": "ingest"}, {})
    assert r["status"] == "fail" and r["detail"].startswith("row check not readable on logs: HTTP 429: ")
    assert "native memory allocation rejected" in r["detail"]
    rc = failedexec.row_check_failures(str(ad))
    assert rc["failed"][0]["target"] == "logs" and rc["failed"][0]["http_status"] == 429
    from obench.report import campaign_tests, concise
    u = {"round": 1, "test": "TC-ING-01", "system": "os", "run": "x-m-dry-run-03-a", "status": "invalid",
         "gates_failed": ["G-03"], "row_checks_unread": rc}
    full, short = campaign_tests.rc_html([u]), concise.failed_html([u])
    for h in (full, short):
        assert 'id="row-checks-unread"' in h and "native memory allocation rejected" in h and ">429<" in h
        assert "stats count() as c by traceId" in h
    assert campaign_tests.rc_html([]) == "" and failedexec.row_check_failures(str(tmp_path)) is None


# ---------------------------------------- row check retries
R503 = SimpleNamespace(ok=False, http_status=503, rows=[], columns=[],
                       error='HTTP 503: {"error": {"context": {"retryable": true, "stage": "executing"}, '
                             '"reason": "lost the connection to node [x] mid-query"}}')
R400 = SimpleNamespace(ok=False, http_status=400, rows=[], columns=[], error='HTTP 400: {"retryable": false}')


class Be:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def execute(self, text, timeout_s=None, query_id=None):
        self.calls += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def case_a_retryable_503_is_read_again_then_final():
    slept = []
    be = Be([R503])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 3 and slept == [rowcheck.RETRY_WAIT_S] * 2
    be = Be([R400])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 1


RCONN = SimpleNamespace(ok=False, http_status=None, rows=[], columns=[],
                        error="connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection "
                              "without response'))")
RTIME = SimpleNamespace(ok=False, http_status=None, rows=[], columns=[], error="timeout: read timed out after 1800 s")


def case_a_closed_connection_is_read_again_and_recorded_a_timeout_is_not():
    """D-461: a row-check reading that got no HTTP answer because the domain closed the connection is read again,
    as a retryable 503 is (D-304); the retry is recorded; a timeout stays final at once."""
    slept = []
    be = Be([RCONN])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 3 and slept == [rowcheck.RETRY_WAIT_S] * 2
    assert rowcheck.retryable(RCONN) and not rowcheck.retryable(RTIME)
    be = Be([RTIME])
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({}, "obench-spans-r1", "spans", backend=be, sleep=slept.append)
    assert be.calls == 1


# ---------------------------------------- domain deploy and load placement
NODES = ["d-c", "d-a", "d-b"]                    # data node names; reports number them in name order


# ------------------------------------------------------------------------------------------------ D-274 the check
class Dom:
    """A fake domain: 3 data nodes, 3 cluster managers, the shards of each index on given nodes; a PUT of the
    placement setting moves them to `after` (or leaves them, `stuck`)."""

    def __init__(self, placement: dict, after: dict | None = None, stuck=False):
        self.pl, self.after, self.stuck, self.calls = dict(placement), after or {}, stuck, []

    def json(self, method, path, body=None, timeout_s=None):
        self.calls.append((method, path, body))
        if path.startswith("/_cat/nodes"):
            return 200, [{"name": n, "node.role": "dimr"} for n in NODES] + [
                {"name": "m-%d" % i, "node.role": "m"} for i in range(3)]
        if path.startswith("/_cluster/health"):
            return 200, {"status": "green", "timed_out": False, "relocating_shards": 0, "initializing_shards": 0}
        if path.startswith("/_cat/shards/"):
            ixs = path.split("/")[3].split("?")[0].split(",")
            return 200, [{"index": ix, "shard": str(i), "prirep": "p", "state": "STARTED", "node": n, "docs": "10",
                          "store": "100"} for ix in ixs for i, n in enumerate(self.pl.get(ix, []))]
        if path.startswith("/_cat/allocation"):
            return 200, [{"node": n, "host": "10.0.0.%d" % i, "ip": "10.0.0.%d" % i, "shards": "2",
                          "disk.used": "5"} for i, n in enumerate(NODES)]
        if method == "PUT" and path.endswith("/_settings"):
            ix = path.split("/")[1]
            if not self.stuck:
                self.pl[ix] = self.after[ix]
            return 200, {"acknowledged": True}
        return 404, {}


EVEN = ["d-a", "d-b", "d-c", "d-a", "d-b", "d-c"]
UNEVEN = ["d-a", "d-a", "d-a", "d-a", "d-b", "d-c"]          # 4/1/1


def case_an_index_still_uneven_fails_before_any_bulk(tmp_path):
    h = Dom({"obench-logs-r1": UNEVEN}, stuck=True)
    with pytest.raises(shardplace.PlacementError) as e:
        shardplace.check(h, ["obench-logs-r1"], str(tmp_path))
    assert "still uneven" in str(e.value) and "4/1/1" in str(e.value) and "nothing loaded" in str(e.value)
    g = gates._hook_gate("G-23", str(tmp_path), "shard-placement.json")
    assert g["status"] == "fail" and g["blocking"] and g["title"] == "Shard placement (OS-OPT)"
    assert not [c for c in h.calls if "_bulk" in c[1]]


def case_the_load_unit_checks_placement_before_it_loads(tmp_path, monkeypatch):
    from obench.drivers import ingest
    seen = []

    class L:
        def drop(self, env, t):
            return {}

        def place_shards(self, env, man, targets, indexes, ad):
            seen.append(("place", tuple(targets), tuple(indexes)))
            raise shardplace.PlacementError("uneven")
    monkeypatch.setattr(ingest, "dataset", lambda env, tier: {"manifest": {"files": []}, "manifest_path": None})
    monkeypatch.setattr(ingest.backends, "make_loader", lambda env, s: L())
    monkeypatch.setattr(os_bulk, "preload_check", lambda ds, sig, env: {"ok": True})
    monkeypatch.setattr(ingest, "_load_all", lambda *a, **k: seen.append(("load",)) or ({}, []))
    monkeypatch.setattr(ingest, "_os_index", lambda env, t: "obench-%s-r1" % t)
    ctx = type("C", (), {"system": "os", "ad": str(tmp_path), "env": {"kind": "aws"}})()
    with pytest.raises(shardplace.PlacementError):
        ingest.load_targets(ctx, "S", ["logs", "spans"])
    assert seen == [("place", ("logs", "spans"), ("obench-logs-r1", "obench-spans-r1"))]      # no load after it


def case_the_os_loader_creates_checks_then_samples(tmp_path, monkeypatch):
    seen = []
    h = Dom({"obench-logs-r1": EVEN})
    monkeypatch.setattr(os_bulk.OsLoader, "ensure_index", lambda self, env, t, **k: seen.append(("create", t, k)))
    monkeypatch.setattr(os_bulk, "os_http", lambda env: h)
    monkeypatch.setattr(os_bulk, "layout", lambda env, m=None: "typed")
    s = os_bulk.OsLoader().place_shards({}, {}, ["logs"], ["obench-logs-r1"], str(tmp_path))
    s.stop()
    assert seen == [("create", "logs", {"layout_": "typed"})]
    assert json.loads((tmp_path / "shard-placement.json").read_text())["status"] == "pass"
    assert (tmp_path / "shard-samples.jsonl").exists()


# ------------------------------------------------------------------------------------------------ D-274 reports
def _run(tmp_path, applied=True):
    run = tmp_path / "run"
    ing = run / "r1-TC-ING-01-os" / "a1"
    ing.mkdir(parents=True)
    h = Dom({"obench-logs-r1": UNEVEN if applied else EVEN, "obench-spans-r1": EVEN},
            after={"obench-logs-r1": EVEN})
    shardplace.check(h, ["obench-logs-r1", "obench-spans-r1"], str(ing))
    shardplace.Sampler(h, ["obench-logs-r1", "obench-spans-r1"], str(ing)).sample()
    env = {"kind": "aws", "targets": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}}
    for test, point in (("TC-SER-02", "start"), ("TC-SER-01", "end")):
        ad = run / ("r1-%s-os" % test) / "a1"
        ad.mkdir(parents=True)
        setupcap.take(env, "os", str(ad), point, os_client=h)
    return run


def case_the_setup_block_the_concise_line_and_the_comparison_row(tmp_path):
    run = _run(tmp_path)
    rec = shardplacement.run_record(str(run))
    h = shardplacement.html({"r1": rec, "old": None}, derived={"old": "primaries per data node 2/2/2 (setup "
                                                                       "readings, D-269)"})
    assert 'id="setup-shard-placement"' in h and "4/1/1 (uneven)" in h and "set to 2; after it 2/2/2" in h
    assert "2 to 2 shards and 20 to 20 documents per data node over 1 sample" in h
    assert "not recorded; primaries per data node 2/2/2" in h
    doc = {"runs": [{"run_id": "r1"}, {"run_id": "old"}], "systems": {"os_shard_placement": {"r1": rec}}}
    c = shardplacement.concise_html(concise._sp_recs(doc))
    assert "logs 2/2/2, spans 2/2/2, balanced; total_shards_per_node set to 2 on logs" in c and "not recorded" in c
    assert compare.shard_placement(doc) == rec["line"]
    assert compare.shard_placement({"runs": [{"run_id": "r9"}], "systems": {}}) == "not recorded"
    view = (REPO / "mission-control" / "src" / "compare-view.js").read_text()
    ts = (REPO / "mission-control" / "src" / "compare.ts").read_text()
    assert '"Shard placement", r.shard_placement' in view and "shard_placement: shardPlacement(doc)" in ts
    assert '"Domain configuration", d.domain_config' in view and '"domain_config", "domain_config_source"' in ts
    sec = rsetup.section_html([{"run": "r1", "sections": [], "values": {}}], None, {"r1": rec})
    assert sec.index("setup-shard-placement") < sec.index('<h3 id="setup-r1">')


# ------------------------------------------------------------------------------------------------ D-275
DS = {"ARN": "arn:aws:es:eu-west-1:123456789012:domain/obench-t1eu1sa1", "DomainName": "obench-t1eu1sa1",
      "EngineVersion": "OpenSearch_3.9", "EngineMode": "OPTIMIZED", "UseCase": "OBSERVABILITY",
      "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_9_R20261120"},
      "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                        "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3,
                        "ZoneAwarenessEnabled": False},
      "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
      "EncryptionAtRestOptions": {"Enabled": True}, "NodeToNodeEncryptionOptions": {"Enabled": True},
      "DomainEndpointOptions": {"EnforceHTTPS": True, "TLSSecurityPolicy": "Policy-Min-TLS-1-2-PFS-2023-10"},
      "SoftwareUpdateOptions": {"AutoSoftwareUpdateEnabled": False}}
TEXT = ("arn:aws:es:eu-west-1:123456789012:domain/obench-t1eu1sa1; OpenSearch_3.9, engine mode OPTIMIZED, use case "
        "OBSERVABILITY, service software OpenSearch_3_9_R20261120; 3 x or2.4xlarge.search data nodes, 3 x "
        "m7g.large.search dedicated cluster managers, zone awareness off; gp3 1000 GiB / 9000 IOPS / 1000 MiB/s per "
        "data node; node-to-node encryption on, encryption at rest on, HTTPS enforced on, TLS policy "
        "Policy-Min-TLS-1-2-PFS-2023-10; automatic software update off")


def case_the_identity_takes_g01_then_the_deploy_then_the_capture(tmp_path):
    from obench.qualify import osinfo
    run = tmp_path / "run"
    (run / "compat").mkdir(parents=True)
    o = {"domain": "obench-t1eu1sa1", "instance_type": "or2.4xlarge.search", "count": 3}
    assert osident.identity(str(run), {"os": o})["domain_config"] is None
    ing = run / "r1-TC-ING-01-os" / "a1"
    ing.mkdir(parents=True)
    (ing / "os-indices.json").write_text(json.dumps({"domain": dict(osinfo._domain(DS), engine_mode=None,
                                                                     use_case=None)}))
    i = osident.identity(str(run), {"os": o})
    assert i["domain_config_source"] == osident.SRC_CFG_LOAD and "engine mode not recorded" in i["domain_config"]
    i = osident.identity(str(run), {"os": dict(o, domain_config=osinfo.domain_config(DS))})
    assert (i["domain_config"], i["domain_config_source"]) == (TEXT, osident.SRC_CFG_DEPLOY)
    (run / "compat" / "g01.json").write_text(json.dumps({"os_identity": {"config": osinfo.domain_config(DS)}}))
    i = osident.identity(str(run), {"os": o})
    assert (i["domain_config"], i["domain_config_source"]) == (TEXT, osident.SRC_CFG_G01)
    rows = {r[0]: r[1] for r in osident.rows(i)}
    assert rows["OpenSearch domain configuration"].endswith("(%s)" % osident.SRC_CFG_G01)
    ext = osident.identity(str(tmp_path / "e"), {"os": {"external": True, "declared": {"version": "OpenSearch 3.9"}}})
    assert ext["domain_config"] == "version OpenSearch 3.9" and ext["domain_config_source"] == osident.SRC_CFG_DECLARED
    assert "domain_config" in compare.IDENT_KEYS and "domain_config_source" in compare.IDENT_KEYS


def case_the_deploy_records_the_configuration_once_the_domain_is_ready(monkeypatch, tmp_path):
    from obench import env as E

    class A:
        def __call__(self, *a, **k):
            if a[:2] == ("opensearch", "describe-domain"):
                return {"DomainStatus": dict(DS, Processing=False, Endpoints={"vpc": "vpc-x.example.test"})}
            return {"Reservations": []}
    monkeypatch.setattr(E, "s3_json", lambda *a, **k: None)
    env = {"os": {"domain": "obench-t1eu1sa1", "count": 3}, "run_id": "r", "topology": "headline-v2-euw1",
           "ttl": "2027-01-20T00:00:00Z", "created": "2026-11-23T00:00:00Z",
           "resources": {"instances": []}, "ch": {"hosts": [], "count": 3}, "clients": [], "bucket": "b"}
    out = E.status(env, A())
    assert out["domain"]["config"]["engine_mode"] == "OPTIMIZED" and out["domain"]["config"]["use_case"] == "OBSERVABILITY"


def _deploy(tmp_path, topology, region="us-west-2", os_version="OpenSearch_3.7"):
    from obench import env as E
    a = argparse.Namespace(topology=topology, run_id="t1", env=str(tmp_path / "env.json"), profile=None, region=region,
                           bucket="b", subnet="subnet-1", ssh_cidr=["203.0.113.7/32"], ttl="2026-11-08T18:00Z",
                           key_dir="/keys", owner="op", ch_version="26.10.5.57", ch_channel="stable",
                           os_version=os_version, no_schedules=False, dry_run=True)
    aws = E.Aws(None, a.region, dry_run=True)
    orig = E.Aws
    E.Aws = lambda *x, **k: aws
    try:
        E.deploy(a)
    finally:
        E.Aws = orig
    return aws.calls


def case_create_domain_keeps_encryption_and_https(tmp_path, topology, region):
    calls = _deploy(tmp_path, topology, region, "OpenSearch_3.9")
    (cd,) = [c for c in calls if c[:2] == ["opensearch", "create-domain"]]

    def arg(k):
        return cd[cd.index(k) + 1]
    assert arg("--node-to-node-encryption-options") == "Enabled=true"
    assert arg("--encryption-at-rest-options") == "Enabled=true"
    assert arg("--domain-endpoint-options") == "EnforceHTTPS=true,TLSSecurityPolicy=Policy-Min-TLS-1-2-PFS-2023-10"
    assert (arg("--engine-mode"), arg("--use-case"), arg("--engine-version")) == ("OPTIMIZED", "OBSERVABILITY",
                                                                                 "OpenSearch_3.9")
    assert arg("--software-update-options") == "AutoSoftwareUpdateEnabled=false"


def case_the_engine_deploys_the_pinned_engine_version(tmp_path):
    import types
    from obench.campaign.engine import Engine
    s = types.SimpleNamespace()
    s.spec = types.SimpleNamespace(doc={"topology": "headline-v2-euw1", "region": "eu-west-1",
                                        "pins": {"ch_tag": "v26.10.5.57-stable", "os_engine_version": "OpenSearch_3.9"}})
    s.bind = {"ttl": "2027-01-20T00:00:00Z", "ssh_cidrs": ["198.51.100.9/32"], "key_dir": "/h/keys"}
    s.acct = lambda k: {"bucket": "b1", "data_bucket": "d1", "profile": None}
    s.py = lambda: "/h/venv/bin/python"
    s.stack_subnet = lambda k, r: "subnet-1"
    s.os_external = lambda: Engine.os_external(s)
    cmd = Engine.deploy_cmd(s, "a", "t1eu1sa1", str(tmp_path / "env.json"))
    assert "--os-version OpenSearch_3.9 " in cmd and "--region eu-west-1" in cmd and "--topology headline-v2-euw1" in cmd
    s.spec.doc["pins"].pop("os_engine_version")
    assert "--os-version" not in Engine.deploy_cmd(s, "a", "t1eu1sa1", str(tmp_path / "env.json"))


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_the_daily_layout_reads_and_writes_every_index_behind_its_alias(tmp_path):
    _cases(tmp_path,
           case_ensure_members_check_drop,
           case_storage_reads_the_alias_as_one_target,
           case_align_puts_every_field_into_every_index_behind_the_alias,
           case_ensure_refuses_an_index_of_the_alias_name,
           case_newest_n_texts_take_the_day_indices_sort)


def test_the_reports_tell_the_daily_layout_apart(tmp_path):
    _cases(tmp_path,
           case_both_views_state_the_layout_and_the_pre_filter,
           case_the_comparison_tells_the_two_layouts_apart)


def test_the_cache_policy_and_the_cache_readings(tmp_path):
    _cases(tmp_path,
           case_cache_stats_around_a_pass,
           case_conductor_converts_reused_indices_before_d249,
           case_convert_refuses,
           case_convert_ok_and_already,
           case_both_views_state_the_caches_in_full,
           case_capture_reads_every_index_with_its_source)


def test_a_created_index_setting_that_differs_stops_the_load_before_any_bulk(tmp_path):
    cases = [functools.partial(case_a_rewritten_setting_stops_the_load_before_any_bulk, rewrite={k: v}, key=k)
             for k, v in (("index.composite.sorted_set_doc_values.enabled", "true"),
                          ("index.parquet.compression_type", "LZ4"), ("index.queries.cache.enabled", "true"))]
    _cases(tmp_path,
           *cases,
           case_d396_settings_that_cannot_be_read_stop_the_load)


def test_partitioned_row_checks_of_a_large_index(tmp_path):
    _cases(tmp_path,
           case_read_os_on_an_external_target_partitions_the_same_way,
           case_g03_and_both_views_show_an_unreadable_check,
           case_an_unreadable_partition_and_an_uncovered_id_are_refused_with_the_query,
           case_a_retryable_503_is_read_again_then_final,
           case_a_closed_connection_is_read_again_and_recorded_a_timeout_is_not)


def test_the_domain_deploy_keeps_encryption_and_https_and_records_its_configuration(tmp_path):
    _cases(tmp_path,
           functools.partial(case_create_domain_keeps_encryption_and_https, topology="headline-v2",
                                     region="us-west-2"),
           functools.partial(case_create_domain_keeps_encryption_and_https, topology="headline-v2-euw1", region="eu-west-1"),
           case_the_deploy_records_the_configuration_once_the_domain_is_ready,
           case_the_engine_deploys_the_pinned_engine_version,
           case_the_identity_takes_g01_then_the_deploy_then_the_capture,
           case_the_setup_block_the_concise_line_and_the_comparison_row)


def test_a_load_unit_checks_shard_placement_before_it_loads(tmp_path):
    _cases(tmp_path,
           case_the_load_unit_checks_placement_before_it_loads,
           case_the_os_loader_creates_checks_then_samples,
           case_an_index_still_uneven_fails_before_any_bulk)

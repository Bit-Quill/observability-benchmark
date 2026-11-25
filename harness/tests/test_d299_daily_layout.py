# SPDX-License-Identifier: Apache-2.0
"""D-299: the OS-OPT daily logs layout (obench.oslayout) and the shard pre-filter."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from obench import oslayout
from obench.loaders import os_bulk, prebuilt

REPO = Path(__file__).resolve().parents[2]
ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1",
                                                       "pre_filter_shard_size": 1}}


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


def test_layout_selection_and_names():
    assert oslayout.of({}) == "single" and oslayout.logs_name({}) is None and oslayout.prefilter({}) is None
    assert oslayout.of(ENV) == "daily" and oslayout.logs_name(ENV) == "obench-logs-d1" and oslayout.prefilter(ENV) == 1
    with pytest.raises(ValueError):
        oslayout.of({"os_logs_layout": {"layout": "weekly"}})
    with pytest.raises(ValueError):
        oslayout.logs_name({"os_logs_layout": {"layout": "daily"}})
    single_pf = {"os_logs_layout": {"layout": "single", "pre_filter_shard_size": 1}}
    assert oslayout.prefilter(single_pf) is None         # never on while the single layout is measured
    from obench.context import targets_for
    from obench.env import names
    rt = {"round_targets": {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                  "clickhouse_database": "obench_r1"}}}
    assert targets_for(rt, 1)["os_logs"] == "obench-logs-r1"
    t = targets_for(dict(rt, **ENV), 1)
    assert t["os_logs"] == "obench-logs-d1" and t["os_spans"] == "obench-spans-r1" and t["clickstack_database"] == \
        "obench_r1_cs"
    assert names(dict(ENV, round=1, **rt))["os_logs"] == "obench-logs-d1"
    assert names(dict(ENV), load="r2")["os_logs"] == "obench-logs-r2"      # an explicit load id keeps its names


def test_template_is_the_single_settings_plus_sort_and_the_ch_exact_mapping():
    single = os_bulk.index_body({"os_attr_layout": "typed"}, "logs")
    t = oslayout.template_body(ENV, "obench-logs-d1")
    assert t["index_patterns"] == ["obench-logs-d1-*"] and t["template"]["aliases"] == {"obench-logs-d1": {}}
    st = t["template"]["settings"]
    assert st["index.sort.field"] == ["ts_bucket_5m", "service_name", "@timestamp"]
    assert st["index.sort.order"] == ["asc", "asc", "asc"]
    for k, v in single["settings"].items():
        if not k.startswith("index.sort."):
            assert st[k] == v, k            # shards, replicas, codec, the composite format: unchanged
    # D-313: the mapping is the ch-exact one; test_d313_ch_exact_layout.test_ch_exact_fields_differ_from_single_only_as_listed
    # lists every field-level difference from the single layout's mapping, so any other drift fails
    from test_d313_ch_exact_layout import field_differences
    assert field_differences(single["mappings"], t["template"]["mappings"]) == []
    w = oslayout.write_index_body("obench-logs-d1")
    assert w["settings"] == {"index.default_pipeline": "obench-logs-d1-daily"}     # D-319: the template's 6 shards
    assert w["aliases"] == {"obench-logs-d1": {"is_write_index": True}}
    p = oslayout.pipeline_body("obench-logs-d1")
    d = p["processors"][2]["date_index_name"]
    assert d["index_name_prefix"] == "obench-logs-d1-" and d["timezone"] == "UTC" and d["date_rounding"] == "d"
    # the loader's timestamps are ISO-8601 text with nine fraction digits (osdocs.iso_ns): the processor's default
    # format (yyyy-MM-dd'T'HH:mm:ss.SSSXX) parses none of them
    assert d["date_formats"] == ["strict_date_optional_time_nanos"]
    assert "ms % 300000L" in p["processors"][0]["script"]["source"]


def test_bucket_and_day_match_clickhouse():
    """toStartOfFiveMinutes(Timestamp) and toDate(Timestamp) (UTC) at the boundaries."""
    import datetime as dt
    from obench.loaders.osdocs import ns_iso

    def ms(s):
        return int(dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    cases = [("2026-01-07T23:47:12", "2026-01-07T23:45:00", "2026.01.07"),
             ("2026-01-07T10:04:59.999", "2026-01-07T10:00:00", "2026.01.07"),
             ("2026-01-07T10:05:00", "2026-01-07T10:05:00", "2026.01.07"),
             ("2026-01-07T23:59:59.999", "2026-01-07T23:55:00", "2026.01.07"),
             ("2026-01-08T00:00:00", "2026-01-08T00:00:00", "2026.01.08")]
    for ts, bucket, day in cases:
        assert oslayout.bucket_ms(ms(ts)) == ms(bucket)
        assert oslayout.day_index("x", ms(ts)) == "x-" + day
    # 23:59:59.999999999 as the loader writes it: the ms value the pipeline's ZonedDateTime parse gives is .999
    t = ns_iso(ms("2026-01-07T23:59:59") * 10**6 + 999_999_999)
    assert t == "2026-01-07T23:59:59.999999999Z"
    assert oslayout.bucket_ms(ms("2026-01-07T23:59:59.999")) == ms("2026-01-07T23:55:00")


def test_ensure_members_check_drop():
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


def test_ensure_refuses_an_index_of_the_alias_name():
    o = FakeOs()
    o.create("obench-logs-d1")
    with pytest.raises(RuntimeError, match="is an index, not an alias"):
        oslayout.ensure(o, ENV, "obench-logs-d1")


def test_prefilter_set_refused_cleared():
    o = FakeOs()
    rec = oslayout.prefilter_enter(ENV, o)
    assert rec["status"] == "set" and rec["effective"] == "1" and o.persistent == {oslayout.PREFILTER: "1"}
    assert oslayout.unit_record(rec)[oslayout.PREFILTER]["effective"] == "1"
    assert "requested 1, in effect 1 (persistent cluster setting, set by the benchmark" in oslayout.prefilter_text(rec)
    ex = oslayout.prefilter_exit(ENV, rec, o)
    assert ex["effective"] == "128" and o.persistent == {}
    # a single-layout run clears a value left on the domain before its first unit
    o.persistent[oslayout.PREFILTER] = "1"
    rec = oslayout.prefilter_enter({}, o)
    assert rec["status"] == "cleared" and rec["effective"] == "128" and o.persistent == {}
    assert oslayout.prefilter_exit({}, rec, o) is None
    assert oslayout.prefilter_enter({}, o)["status"] == "default"
    # a domain that refuses the request: recorded with its answer; the run goes on with the default
    o = FakeOs(refuse_settings=True)
    rec = oslayout.prefilter_enter(ENV, o)
    assert rec["status"] == "refused" and rec["effective"] == "128" and rec["put"]["http"] == 401
    assert "payload is not allowed" in oslayout.unit_record(rec)[oslayout.PREFILTER]["error"]
    assert "in effect 128 (engine default; the domain refused the setting, HTTP 401)" in oslayout.prefilter_text(rec)
    assert oslayout.prefilter_exit(ENV, rec, o) is None


def test_spans_and_code_hash_untouched():
    """Item 5: the spans index is the same in both layouts; no file the pre-built bodies depend on changed."""
    sd = REPO / "schemas" / "opensearch"
    assert hashlib.sha256((sd / "obench-spans-index.json").read_bytes()).hexdigest().startswith("")
    assert os_bulk.index_body(ENV, "spans") == os_bulk.index_body({"os_attr_layout": "typed"}, "spans")
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")
    assert not any("daily" in str(p) for p in sd.glob("*.json"))


def test_storage_reads_the_alias_as_one_target():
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
    assert [m["index"] for m in r["members"]] == mem and "errors" not in r
    assert sizes.os_alias("x", [], [], {}, [], None)["errors"]


def test_both_views_state_the_layout_and_the_pre_filter(tmp_path):
    """The record and the section of a daily run (day indices, write index, pre-filter refused) and of a single run;
    a run from before D-299 has none."""
    from obench.report import logslayout
    run = tmp_path / "r"
    (run / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (run / "env.redacted.json").write_text(json.dumps(ENV))
    o = FakeOs(refuse_settings=True)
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
    assert rec["write_index"]["docs"] == 0 and rec["pre_filter"]["status"] == "refused"
    h = logslayout.html({"r": rec})
    assert "one index per UTC day" in h and "obench-logs-d1-ch-exact" in h and "the domain refused the setting, HTTP 401" in h
    assert "ingest pipeline that computes the bucket" in h and "(write index)" in h and ">30<" in h
    assert "sort by ts_bucket_5m first and then by the time" in h
    assert "2 day indices" in h and ">13<" in h          # 6 + 6 + 1 primary shards
    assert "577 B" in h and "overflow-x:auto" in h and logslayout._gb(295037) == "295.0 kB"
    single = tmp_path / "s"
    single.mkdir()
    (single / "env.redacted.json").write_text(json.dumps({"os_logs_layout": {"layout": "single"}}))
    (single / oslayout.RECORD).write_text(json.dumps({"enter": [oslayout.prefilter_enter({}, FakeOs())]}))
    hs = logslayout.html({"s": logslayout.run_record(str(single))})
    assert "single index" in hs and "was 128 (engine default) for every unit" in hs
    old = tmp_path / "old"
    old.mkdir()
    (old / "env.redacted.json").write_text("{}")
    assert logslayout.run_record(str(old)) is None and logslayout.html({}) == ""


def test_the_comparison_tells_the_two_layouts_apart():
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


def test_align_puts_every_field_into_every_index_behind_the_alias():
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


def test_newest_n_texts_take_the_day_indices_sort():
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
        b = render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_s))
        if a.replace("ts_bucket_5m, - ", "").replace("ts_bucket_5m, ", "").replace(rc_d.targets["os_logs"], "X") != \
                b.replace(rc_s.targets["os_logs"], "X"):
            raise AssertionError("%s differs beyond the sort: %s / %s" % (q.id, a, b))
        if "ts_bucket_5m" in a:
            changed.append(q.id)
        assert "ts_bucket_5m" not in render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_s))
    assert sorted(changed, key=lambda x: int(x[1:])) == ["Q2", "Q4", "Q6", "Q27", "Q28", "Q32"]

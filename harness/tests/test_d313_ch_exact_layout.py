# SPDX-License-Identifier: Apache-2.0
"""D-313: the daily layout is the "ch-exact" layout of the next-round document (its mapping, template, pipeline and
write index files); the single layout stays as it was (body.keyword included)."""
import copy
import json
from pathlib import Path

from obench import oslayout, osmapping
from obench.loaders import os_bulk, prebuilt

REPO = Path(__file__).resolve().parents[2]
DAILY = REPO / "schemas" / "opensearch" / "daily"
ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}
KEYWORD = {"type": "keyword", "ignore_above": 8191}
NOT_INDEXED = dict(KEYWORD, index=False)

# Every field-level difference of the ch-exact mapping from the single layout's (obench-logs-index.json, typed):
ADDED = {"ts_bucket_5m": {"type": "date"},
         **{f: dict(KEYWORD, multi_value=True) for f in (
             "resource_attr_keys", "resource_attr_items", "log_attr_keys", "log_attr_items", "scope_attr_keys",
             "scope_attr_items")}}
REMOVED = {"body.keyword"}                      # item 7: no keyword copy of the body
BODY = {"type": "text", "analyzer": "ch_split_non_alpha", "norms": False}     # the file's body: no store (D-313)
# keywords ClickHouse does not index: doc values only (index: false); traceId stays indexed (idx_trace_id)
INDEX_FALSE = {"instrumentationScope.name", "instrumentationScope.schemaUrl", "instrumentationScope.version",
               "resource.schemaUrl", "service_name", "severity.text", "spanId"}
# the string attribute keys the single layout maps on their first row through its dynamic templates; the ch-exact file
# declares them up front, with the mapping its own string templates give (keyword, index: false)
PREDECLARED = (
    "resource.attributes.cloud.account.id", "resource.attributes.cloud.availability_zone",
    "resource.attributes.cloud.platform", "resource.attributes.cloud.provider", "resource.attributes.cloud.region",
    "resource.attributes.deployment.environment.name", "resource.attributes.host.arch",
    "resource.attributes.host.name", "resource.attributes.k8s.cluster.name",
    "resource.attributes.k8s.deployment.name", "resource.attributes.k8s.namespace.name",
    "resource.attributes.k8s.node.name", "resource.attributes.k8s.pod.name", "resource.attributes.os.description",
    "resource.attributes.os.type", "resource.attributes.process.command", "resource.attributes.process.command_args",
    "resource.attributes.process.command_line", "resource.attributes.process.executable.name",
    "resource.attributes.process.executable.path", "resource.attributes.process.owner",
    "resource.attributes.process.runtime.description", "resource.attributes.process.runtime.name",
    "resource.attributes.process.runtime.version", "resource.attributes.service.criticality",
    "resource.attributes.service.instance.id", "resource.attributes.service.name",
    "resource.attributes.service.namespace", "resource.attributes.service.version",
    "resource.attributes.telemetry.auto.version", "resource.attributes.telemetry.distro.name",
    "resource.attributes.telemetry.distro.version", "resource.attributes.telemetry.sdk.language",
    "resource.attributes.telemetry.sdk.name", "resource.attributes.telemetry.sdk.version", "attributes.@OrderResult",
    "attributes.amount", "attributes.cardType", "attributes.code.file.path", "attributes.code.function.name",
    "attributes.context", "attributes.currency.from", "attributes.currency.to", "attributes.demo.order.id",
    "attributes.demo.product.id", "attributes.demo.product.name", "attributes.demo.shipping.tracking.id",
    "attributes.destination.address", "attributes.event.name", "attributes.exception.message",
    "attributes.exception.stacktrace", "attributes.exception.type", "attributes.feature_flag_key",
    "attributes.feature_flag_provider_name", "attributes.feature_flag_variant", "attributes.http.request.method",
    "attributes.id", "attributes.lastFourDigits", "attributes.loyalty_level", "attributes.otelServiceName",
    "attributes.otelSpanID", "attributes.otelTraceID", "attributes.productId", "attributes.quote_service_addr",
    "attributes.scraper", "attributes.server.address", "attributes.service.name", "attributes.source.address",
    "attributes.tracking_id", "attributes.transactionId", "attributes.transaction_id", "attributes.upstream.cluster",
    "attributes.upstream.host", "attributes.url.full", "attributes.url.path", "attributes.url.query",
    "attributes.url.template", "attributes.userId", "attributes.user_agent.original", "attributes.user_currency",
    "attributes.user_id")
# attributes.session.id: declared and indexed (ClickHouse indexes LogAttributes['session.id'], idx_session_id)
SESSION_ID = ("attributes.session.id", KEYWORD)
# object nodes: the same objects; the file writes `"dynamic": "true"` and no `"type": "object"`, and nests the
# severity and instrumentationScope fields instead of dotted names; instrumentationScope.attributes is new (scope
# attributes, ClickHouse's ScopeAttributes, with its own string template)
OBJECTS = {"attributes": {"disable_objects": True, "dynamic": "true"},
           "resource.attributes": {"disable_objects": True, "dynamic": "true"},
           "instrumentationScope.attributes": {"disable_objects": True, "dynamic": "true"},
           "instrumentationScope": {}, "resource": {}, "severity": {}}


def _leaves(props, path=()):
    out, objs = {}, {}
    for k, v in (props or {}).items():
        key = path + (k,)
        if isinstance(v, dict) and "properties" in v and v.get("type") in (None, "object"):
            objs[".".join(key)] = {x: y for x, y in v.items() if x not in ("properties", "type")}
            a, b = _leaves(v["properties"], key)
            out.update(a)
            objs.update(b)
        else:
            out[".".join(key)] = {x: y for x, y in v.items() if x != "fields"}
            for fk, fv in (v.get("fields") or {}).items():
                out[".".join(key) + "." + fk] = fv
    return out, objs


def field_differences(single: dict, chx: dict) -> list:
    """The differences of `chx` from `single` that the lists above do not explain ([] when they explain all)."""
    ls, _ = _leaves(single["properties"])
    lc, oc = _leaves(chx["properties"])
    bad = []
    want = {}
    for k, v in ls.items():
        if k in REMOVED:
            continue
        v = dict(v)
        if k == "body":
            v = BODY
        elif k in INDEX_FALSE:
            v = dict(v, index=False)
        want[k] = v
    want.update(ADDED)
    want.update({k: NOT_INDEXED for k in PREDECLARED})
    want[SESSION_ID[0]] = SESSION_ID[1]
    for k in sorted(set(want) | set(lc)):
        if want.get(k) != lc.get(k):
            bad.append((k, want.get(k), lc.get(k)))
    if oc != OBJECTS:
        bad.append(("objects", OBJECTS, oc))
    for k in ("dynamic", "date_detection", "numeric_detection"):
        if single.get(k) != chx.get(k):
            bad.append((k, single.get(k), chx.get(k)))
    sd = {list(d)[0]: d[list(d)[0]] for d in single["dynamic_templates"]}
    cd = {list(d)[0]: d[list(d)[0]] for d in chx["dynamic_templates"]}
    for name, spec in sd.items():
        exp = copy.deepcopy(spec)
        if exp["mapping"].get("type") == "keyword":
            exp["mapping"]["index"] = False
        if cd.get(name) != exp:
            bad.append(("dynamic_templates." + name, exp, cd.get(name)))
    extra = {n: s for n, s in cd.items() if n not in sd}
    if extra != {"scope_attributes_string": {"path_match": "instrumentationScope.attributes.*",
                                             "match_mapping_type": "string", "mapping": NOT_INDEXED}}:
        bad.append(("dynamic_templates (added)", None, extra))
    return bad


def test_ch_exact_fields_differ_from_single_only_as_listed():
    single = os_bulk.index_body({"os_attr_layout": "typed"}, "logs")["mappings"]
    chx = oslayout.daily_index_body(ENV, "obench-logs-d1")["mappings"]
    assert field_differences(single, chx) == []
    # any other drift fails: a changed analyzer, an index: false dropped, a stored body
    for path, change in ((("body",), {"store": True}), (("traceId",), {"index": False}),
                         (("service_name",), {"index": True})):
        m = copy.deepcopy(chx)
        m["properties"][path[0]].update(change)
        assert field_differences(single, m), path
    m = copy.deepcopy(chx)
    m["properties"]["body"]["fields"] = {"keyword": KEYWORD}
    assert field_differences(single, m)
    assert len(PREDECLARED) == 81


def test_single_layout_unchanged():
    """The single layout keeps body.keyword and its stored body (the earlier rounds' and the M bodies' baseline)."""
    b = os_bulk.index_body({"os_attr_layout": "typed"}, "logs")
    assert b["mappings"]["properties"]["body"] == {"type": "text", "store": True,
                                                   "fields": {"keyword": KEYWORD}}
    assert b["settings"]["index.sort.field"] == ["@timestamp", "service_name"]
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")


def test_template_settings_come_from_the_single_body():
    t = json.loads((DAILY / "obench-logs-ch-exact-template.json").read_text())
    single = os_bulk.index_body({"os_attr_layout": "typed"}, "logs")["settings"]
    fst = t["template"]["settings"]
    assert t["priority"] == 100 and t["index_patterns"] == ["{logs}-*"] and t["template"]["aliases"] == {"{logs}": {}}
    # the file's other settings equal the current logs file's (they come from it at create time, D-313); D-319: the
    # file's two cache settings (both false) are not taken from it, the run's cache policy sets them (D-321)
    for k, v in fst.items():
        if k not in oslayout.TEMPLATE_SETTINGS and "cache" not in k:
            assert single[k] == v, k
    assert {k: v for k, v in fst.items() if "cache" in k} == {"index.requests.cache.enable": False,
                                                              "index.queries.cache.enabled": False}
    st = oslayout.daily_index_body(ENV, "obench-logs-d1")["settings"]
    assert st["analysis"] == fst["analysis"]
    assert st["analysis"]["analyzer"]["ch_split_non_alpha"] == {"type": "custom", "tokenizer": "ch_split_non_alpha_tok",
                                                                "filter": ["lowercase"]}
    assert {k: v for k, v in st.items() if k not in oslayout.TEMPLATE_SETTINGS} == {
        k: v for k, v in single.items() if not k.startswith("index.sort.")}


def test_pipeline_and_write_index_names():
    n = oslayout.object_names("obench-logs-d1")
    assert n["pipeline"] == n["template"] == "obench-logs-d1-daily"          # D-319
    assert oslayout.object_names("obench-logs-d1", legacy=True)["pipeline"] == "obench-logs-d1-ch-exact"
    w = oslayout.write_index_body("obench-logs-d1")
    assert w["settings"]["index.default_pipeline"] == n["pipeline"]
    p = oslayout.pipeline_body("obench-logs-d1")
    kinds = [list(x)[0] for x in p["processors"]]
    assert kinds == ["script", "script", "date_index_name"]
    assert p["processors"][1]["script"]["params"]["maps"] == [
        ["resource", "attributes", "resource_attr_keys", "resource_attr_items"],
        ["", "attributes", "log_attr_keys", "log_attr_items"],
        ["instrumentationScope", "attributes", "scope_attr_keys", "scope_attr_items"]]
    d = p["processors"][2]["date_index_name"]
    assert d["date_formats"] == ["strict_date_optional_time_nanos"] and d["timezone"] == "UTC"
    assert d["index_name_prefix"] == "obench-logs-d1-" and d["date_rounding"] == "d"
    assert "ms % 300000L" in p["processors"][0]["script"]["source"]
    assert [m[1:] for m in oslayout.ATTR_MAPS] == [tuple(x[2:]) for x in p["processors"][1]["script"]["params"]["maps"]]


def test_attribute_lists_model():
    doc = {"resource": {"attributes": {"service.name": "cart", "k8s": {"pod": {"name": "p1"}}, "host.cpu": 4,
                                       "none": None}},
           "attributes": {"ok": True, "ratio": 0.5, "nested": {}, "list": ["a", "b"]},
           "instrumentationScope": {"name": "x"}}
    out = oslayout.attr_lists(doc)
    # the map's own leaves first, then its nested maps (last pushed first); null values are left out
    assert out["resource_attr_keys"] == ["service.name", "host.cpu", "k8s.pod.name"]
    assert out["resource_attr_items"] == ["service.name=cart", "host.cpu=4", "k8s.pod.name=p1"]
    assert out["log_attr_keys"] == ["ok", "ratio", "list"]
    assert out["log_attr_items"] == ["ok=true", "ratio=0.5", "list=[a, b]"]
    assert "scope_attr_keys" not in out                 # missing map
    assert oslayout.attr_lists({"resource": {"attributes": {}}, "attributes": {"x": {}}}) == {}   # empty maps
    assert oslayout.attr_lists({"resource": "text", "instrumentationScope": {"attributes": "y"}}) == {}
    s = oslayout.attr_lists({"resource": {"attributes": {"a": {"b": 1, "c": {"d": "e"}}, "z": 2}}})
    assert s["resource_attr_keys"] == ["z", "a.b", "a.c.d"]


class SimOs:
    """_simulate through the models (a domain that runs the pipeline as the models say)."""

    def __init__(self, break_arrays=False):
        self.break_arrays = break_arrays

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        assert method == "POST" and path == "/_ingest/pipeline/obench-logs-d1-daily/_simulate"
        out = []
        for d in body["docs"]:
            src = copy.deepcopy(d["_source"])
            ms = oslayout.iso_ms(src["@timestamp"])
            src["ts_bucket_5m"] = oslayout.bucket_ms(ms)
            src.update(oslayout.attr_lists(src))
            if self.break_arrays:
                src.pop("log_attr_keys", None)
            day = oslayout.day_index("obench-logs-d1", ms).rsplit("-", 1)[1]
            for k in ("resource_attr_keys", "log_attr_items"):          # the engine's map order is its own
                if k in src:
                    src[k] = list(reversed(src[k]))
            out.append({"doc": {"_index": "<obench-logs-d1-{%s||/d{yyyy.MM.dd|UTC}}>" % day, "_source": src}})
        return 200, {"docs": out}


def test_simulate_check_compares_with_the_models():
    docs = [{"@timestamp": "2026-01-07T23:59:59.999999999Z", "resource": {"attributes": {"a": "b"}},
             "attributes": {"k": 1, "m": {"n": "o"}}},
            {"@timestamp": "2026-01-08T00:00:00.000000000Z", "attributes": {}},
            {"@timestamp": "2026-01-07T10:04:59.999999999Z"}]
    assert oslayout.iso_ms(docs[0]["@timestamp"]) % 1000 == 999
    r = oslayout.simulate_check(SimOs(), "obench-logs-d1", docs)
    assert r["ok"] and [d["want_index"] for d in r["docs"]] == [
        "obench-logs-d1-2026.01.07", "obench-logs-d1-2026.01.08", "obench-logs-d1-2026.01.07"]
    assert r["docs"][0]["want_bucket"] == oslayout.iso_ms("2026-01-07T23:55:00Z")
    r = oslayout.simulate_check(SimOs(break_arrays=True), "obench-logs-d1", docs)
    assert not r["ok"] and r["docs"][0]["arrays"] != r["docs"][0]["want_arrays"]


def test_q35_attribute_filter_on_the_daily_layout():
    """D-314: on the daily layout Q35's search-command filter on an index: false attribute becomes the LIKE the
    ClickHouse text runs; no other text and no single-layout text changes."""
    lg = "obench-logs-d1"
    t = "source = %s resource.attributes.cloud.region=us-east-* | where x > 1 | stats count()" % lg
    assert oslayout.search_like(t, lg) == ("source = %s | where like(resource.attributes.`cloud.region`, 'us-east-%%') "
                                           "| where x > 1 | stats count()" % lg)
    for u in ("source = obench-logs-r1 resource.attributes.cloud.region=us-east-* | stats count()",   # single index
              "source = %s resource.attributes.cloud.region=us_east* | stats count()" % lg,              # LIKE wildcard
              "source = %s | where service_name = 'a'" % lg, "source = %s body=error | head 5" % lg):
        assert oslayout.search_like(u, lg) == u
    from obench import catalog, render
    from obench.backends import fake
    from obench.context import render_context
    cat = catalog.load()
    rc_d = render_context(dict(fake.fake_env(), **ENV), type("P", (), {"tier": "S"})(), cat, 1)
    rc_s = render_context(fake.fake_env(), type("P", (), {"tier": "S"})(), cat, 1)
    q = cat.queries["Q35"]
    a = render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_d))
    b = render.render(q, "os", "ppl", render.literals(q, 1, 0, "hot", rc_s))
    assert a.startswith("source = %s | where like(resource.attributes.`cloud.region`, 'us-east-%%') | where " % lg)
    assert b.startswith("source = %s resource.attributes.cloud.region=us-east-* | where" % rc_s.targets["os_logs"])
    assert a.split("| where `@timestamp`", 1)[1] == b.split("| where `@timestamp`", 1)[1]
    assert "LIKE 'us-east-%'" in q.text("ch", "chsql")
    hit = [x.id for x in cat.queries.values() if x.text("os", "ppl") and oslayout.search_like(
        render.render(x, "os", "ppl", render.literals(x, 1, 0, "hot", rc_d)), lg) != render.render(
        x, "os", "ppl", render.literals(x, 1, 0, "hot", rc_d)) or (x.text("os", "ppl") and "region=" in x.text("os", "ppl"))]
    assert hit == ["Q35"]


def test_the_field_table_matches_both_files():
    """report/chexact: every ClickHouse index named is in the ClickStack logs DDL, every OpenSearch field named has the
    indexing the row says in the ch-exact template, and both views show the table on the daily layout."""
    import re
    from obench.report import chexact, logslayout
    ddl = (REPO / "schemas" / "clickhouse" / "clickstack" / "otel_logs.sql").read_text()
    idx = dict(re.findall(r"INDEX (\w+) (.+?) TYPE", ddl))
    named = [m for r in chexact.ROWS for m in re.findall(r"idx_\w+", r[1])]
    assert sorted(named) == sorted(idx)                 # every ClickHouse index is in the table, once
    assert "ORDER BY (toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)" in ddl
    assert "PARTITION BY toDate(Timestamp)" in ddl
    lc, _ = _leaves(oslayout.daily_index_body(ENV, "obench-logs-d1")["mappings"]["properties"])
    indexed = {k for k, v in lc.items() if v.get("type") == "keyword" and v.get("index") is not False}
    assert indexed == {"traceId", "attributes.session.id", "resource_attr_keys", "resource_attr_items",
                       "log_attr_keys", "log_attr_items", "scope_attr_keys", "scope_attr_items"}
    for a, b, c, d, e in chexact.ROWS:
        for f in (x.strip() for x in c.split(",")):
            if f in lc and lc[f].get("type") == "keyword":
                assert ("index: false" in d) == (f not in indexed), f
    assert [r[0] for r in chexact.ROWS if r[4] != "same"] == ["Body", "ResourceAttributeItems (key=value)",
                                                               "LogAttributeItems (key=value)"]
    rec = {"layout": "daily", "name": "obench-logs-d1", "objects": oslayout.object_names("obench-logs-d1")}
    for concise in (False, True):
        h = logslayout.html({"r": rec}, concise=concise)
        assert "What each system indexes (D-313)" in h and "idx_lower_body" in h and "ch_split_non_alpha" in h

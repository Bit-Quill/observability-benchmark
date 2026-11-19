# SPDX-License-Identifier: Apache-2.0
"""D-164: typed attribute values on OS-OPT. Both index bodies map every attribute map by `match_mapping_type`
(long, double, boolean, string -> keyword) and list every non-string key of the seed's type table; the loaders write
those keys typed on logs and spans; G-22 takes a templated field of any of the template types; the ClickHouse insert
keeps the string maps as they are."""
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pyarrow as pa

from obench import osmapping
from obench.loaders import ch_insert, os_bulk
from obench.loaders.osdocs import docs

REPO = Path(__file__).resolve().parents[2]
SEED = REPO / "generator" / "seed" / "v4" / "u200"
MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")
EV = pa.struct([("time", TS), ("name", pa.string()), ("attributes", MAPT)])
MAPS = {"logs": ["resource.attributes", "attributes"],
        "spans": ["resource_attributes", "span_attributes", "events.attributes"]}
TABLE_MAP = {"resource.attributes": "resource_attributes", "attributes": "log_attributes",
             "resource_attributes": "resource_attributes", "span_attributes": "span_attributes",
             "events.attributes": "event_attributes"}
OS_TYPE = {"int": "long", "double": "double", "bool": "boolean"}


def _table():
    return json.loads((SEED / "seed_types.json").read_text())


def test_bodies_follow_the_seed_type_table():
    r = subprocess.run([sys.executable, str(REPO / "tools" / "attr_types.py"), "--check"], capture_output=True,
                       text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    t = _table()["types"]
    for sig, maps in MAPS.items():
        b = osmapping.body(sig)
        nm = osmapping.node_map(b["mappings"]["properties"])
        for m in maps:
            listed = {k: v["type"] for k, v in (nm[m].get("properties") or {}).items()}
            want = {k: OS_TYPE[v] for k, v in t[TABLE_MAP[m]].items() if v in OS_TYPE}
            assert listed == want, (sig, m)
            assert nm[m]["disable_objects"] is True
            tp = [(mt, ty) for _, pm, mt, ty in osmapping.templates(b) if pm == m + ".*"]
            assert tp == [("long", "long"), ("double", "double"), ("boolean", "boolean"), ("string", "keyword")]


def _spans(span_attrs, res=None, events=None):
    n = len(span_attrs)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "timestamp": pa.array([1767830399000000000] * n, TS), "trace_id": s("ab" * 16), "span_id": s("cd" * 8),
        "parent_span_id": s(""), "trace_state": s(""), "span_name": s("GET"), "span_kind": s("Server"),
        "service_name": s("frontend"), "duration_ns": pa.array([10] * n), "status_code": s("Ok"),
        "status_message": s(""), "scope_name": s(""), "scope_version": s(""),
        "resource_attributes": pa.array(res or [[("service.name", "frontend")]] * n, MAPT),
        "span_attributes": pa.array(span_attrs, MAPT), "events": pa.array(events or [[]] * n, pa.list_(EV))})


def _listed(sig, prefix, typ):
    return sorted(k[len(prefix):] for k, v in osmapping.listed_types(sig).items() if k.startswith(prefix) and v == typ)


def test_span_documents_carry_typed_values():
    longs = _listed("spans", "span_attributes.", "long")
    assert longs, "the capture has integer span attributes"
    k = longs[0]
    unm = Counter()
    d = list(docs(_spans([[(k, "200"), ("http.route", "/api/cart")]]), "spans", unm, layout="typed"))[0]
    assert d["span_attributes"][k] == 200 and d["span_attributes"]["http.route"] == "/api/cart" and not unm
    bad = Counter()
    list(docs(_spans([[(k, "x")]]), "spans", bad, layout="typed"))
    assert bad == {"span_attributes.%s (value not long)" % k: 1}           # fails the load, as on the logs
    # the event loader: message.id (long) and demo.shipping.quote.cost.total (double) are the seed's typed event keys
    assert osmapping.listed_types("spans")["events.attributes.message.id"] == "long"
    assert osmapping.listed_types("spans")["events.attributes.demo.shipping.quote.cost.total"] == "double"
    e = [[{"time": 1767830399000000001, "name": "message",
           "attributes": [("message.id", "7"), ("demo.shipping.quote.cost.total", "12.5"), ("message.type", "SENT")]}]]
    unm = Counter()
    ea = list(docs(_spans([[]], events=e), "spans", unm, layout="typed"))[0]["events"][0]["attributes"]
    assert ea == {"message.id": 7, "demo.shipping.quote.cost.total": 12.5, "message.type": "SENT"} and not unm
    list(docs(_spans([[]], events=[[{"time": 1767830399000000001, "name": "m",
                                     "attributes": [("message.id", "x")]}]]), "spans", unm, layout="typed"))
    assert unm == {"events.attributes.message.id (value not long)": 1}


def test_clickhouse_keeps_the_string_maps():
    assert ch_insert.SPAN_ATTRS == "span_attributes" and ch_insert.LOG_ATTRS == "log_attributes"


def _live(sig, field, node):
    b = osmapping.body(sig)
    m = {"dynamic": "strict", "dynamic_templates": b["mappings"]["dynamic_templates"],
         "properties": json.loads(json.dumps(b["mappings"]["properties"]))}
    m["properties"]["span_attributes"].setdefault("properties", {})[field] = node
    return m


def test_g22_takes_an_unlisted_key_as_keyword_only():
    r = osmapping.check(osmapping.body("spans"), _live("spans", "new.key", {"type": "keyword", "ignore_above": 8191}))
    assert r["ok"], r["problems"]
    for typ in ("long", "double", "boolean", "float"):     # a typed value the table does not give its key
        r = osmapping.check(osmapping.body("spans"), _live("spans", "new.key", {"type": typ}))
        assert not r["ok"] and any("span_attributes.new.key: %s" % typ in p for p in r["problems"]), typ
    r = osmapping.check(osmapping.body("spans"), _live("spans", "new.key", {"type": "keyword", "ignore_above": 256}))
    assert any("ignore_above is 256 live, 8191" in p for p in r["problems"])


def test_prebuilt_bodies_hash_both_index_bodies():
    from obench.loaders import prebuilt
    src = Path(prebuilt.__file__).read_text()
    assert "obench-spans-index.json" in src and "obench-logs-index.json" in src
    assert os_bulk.TARGETS["spans"][2] == "obench-spans-index.json"


# ------------------------------------------------------------------------------- layouts per dataset (review)
V3_MAN = {"files": [], "rows": {}}                       # a seed v3 dataset: no attribute_types


def _v5_man():
    return {"files": [], "rows": {}, "attribute_types": _table()}


def test_layout_follows_the_manifest():
    assert osmapping.layout_of(V3_MAN) == "legacy" and osmapping.layout_of(_v5_man()) == "typed"
    assert os_bulk.layout({}, V3_MAN) == "legacy" and os_bulk.layout({}, _v5_man()) == "typed"
    try:
        os_bulk.layout({"os_attr_layout": "typed"}, V3_MAN)
        raise AssertionError("a v3 dataset loaded into typed indexes")
    except RuntimeError as e:
        assert "legacy index layout" in str(e)
    env = {"datasets": {"M": {"manifest_doc": V3_MAN}, "S": {"manifest_doc": _v5_man()}}}
    try:
        osmapping.env_layout(env)
        raise AssertionError("mixed layouts accepted")
    except RuntimeError as e:
        assert "both index layouts" in str(e)
    assert osmapping.env_layout({"datasets": {"M": {"manifest_doc": V3_MAN}}}) == "legacy"


def test_legacy_bodies_are_the_bodies_before_typed_attributes():
    legacy = {s: osmapping.body(s, "legacy") for s in ("logs", "spans")}
    assert osmapping.typed_summary("logs", "legacy") == "2 resource + 19 log keys"
    assert osmapping.typed_summary("spans", "legacy") == "no attribute key"
    for s, b in legacy.items():
        assert all(mt == "string" for _, _, mt, _ in osmapping.templates(b)), s
    body = os_bulk.index_body({"datasets": {"M": {"manifest_doc": V3_MAN}}}, "spans")
    assert body["mappings"] == legacy["spans"]["mappings"]


def test_legacy_documents_keep_string_values():
    port = "network.local.port"
    e = [[{"time": 1767830399000000001, "name": "m", "attributes": [("message.id", "ab12")]}]]
    unm = Counter()
    d = list(docs(_spans([[(port, "9f3a0c1d2e4b5a69")]], events=e), "spans", unm, "legacy"))[0]
    assert d["span_attributes"][port] == "9f3a0c1d2e4b5a69" and d["events"][0]["attributes"]["message.id"] == "ab12"
    assert not unm
    unm = Counter()
    list(docs(_spans([[(port, "9f3a0c1d2e4b5a69")]]), "spans", unm, "typed"))
    assert unm == {"span_attributes.%s (value not long)" % port: 1}      # the typed path fails a v3 dataset


def test_types_check_before_ingest():
    man = _v5_man()
    for s in ("logs", "spans"):
        assert osmapping.types_check(man, s, "typed") == []
        assert osmapping.types_check(V3_MAN, s, "legacy") == []
        assert osmapping.types_check(V3_MAN, s, "typed") and osmapping.types_check(man, s, "legacy")
    bad = json.loads(json.dumps(man))
    bad["attribute_types"]["types"]["span_attributes"]["http.route"] = "int"
    del bad["attribute_types"]["types"]["log_attributes"]["code.line.number"]
    assert osmapping.types_check(bad, "spans", "typed") == [
        "span_attributes.http.route: long in the dataset's attribute_types, not listed in the body"]
    assert osmapping.types_check(bad, "logs", "typed") == [
        "attributes.code.line.number: string in the dataset's attribute_types, long in the body"]
    try:
        os_bulk.preload_check({"manifest": bad, "root": "", "tier": "XS"}, ["spans"])
        raise AssertionError("mismatch accepted")
    except RuntimeError as e:
        assert "differ from the typed index bodies" in str(e)


def test_values_without_a_json_number_fail_the_load():
    from obench.loaders.osdocs import _typed
    import pytest
    for v, t in (("nan", "double"), ("inf", "double"), ("-inf", "double"), ("1e999", "double"),
                 ("9223372036854775808", "long"), ("-9223372036854775809", "long")):
        with pytest.raises(ValueError):
            _typed(v, t)
    assert _typed("9223372036854775807", "long") == 9223372036854775807 and _typed("1e300", "double") == 1e300
    k = _listed("spans", "span_attributes.", "double")[0]
    unm = Counter()
    list(docs(_spans([[(k, "NaN")]]), "spans", unm, layout="typed"))
    assert unm == {"span_attributes.%s (value not double)" % k: 1}


def test_both_bulk_writers_refuse_nan():
    from obench.loaders import prebuilt
    for mod in (os_bulk, prebuilt):
        lines = [x for x in Path(mod.__file__).read_text().splitlines() if "json.dumps(doc" in x]
        assert lines and all("allow_nan=False" in x for x in lines), mod.__name__

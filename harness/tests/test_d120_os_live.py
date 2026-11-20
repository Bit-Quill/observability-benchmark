# SPDX-License-Identifier: Apache-2.0
"""D-120: the reports show the OS-OPT domain (ARN, configuration) and each loaded index's live settings and mapping."""
import json
import os

from obench.catalog import REPO_ROOT
from obench.drivers import ingest
from obench.qualify import osinfo
from obench.redact import scrub
from obench.report import envinfo, schemas

DS = {"ARN": "arn:aws:es:us-west-2:123456789012:domain/obench-x1", "DomainName": "obench-x1",
      "EngineVersion": "OpenSearch_3.7", "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_7_R20261023-P2"},
      "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                        "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3},
      "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
      "EncryptionAtRestOptions": {"Enabled": True, "KmsKeyId": "arn:aws:kms:us-west-2:123456789012:key/k"},
      "DomainEndpointOptions": {"EnforceHTTPS": True, "TLSSecurityPolicy": "Policy-Min-TLS-1-2-PFS-2023-10"},
      "SoftwareUpdateOptions": {"AutoSoftwareUpdateEnabled": False}, "VPCOptions": {"AvailabilityZones": ["us-west-2b"]}}


def _tpl(name, layout="typed"):
    sub = ("legacy",) if layout == "legacy" else ()
    with open(os.path.join(REPO_ROOT, "schemas", "opensearch", *sub, name + "-index.json")) as f:
        return json.load(f)


def _live(name, mutate=None, rnd=1, layout="typed"):
    t = _tpl(name, layout)
    st = {"index": {"uuid": "u", "creation_date": "1", "provided_name": "p", "version": {"created": "1"},
                    "number_of_shards": "6", "number_of_replicas": "0", "replication": {"type": "SEGMENT"}}}
    for k, v in (t.get("settings") or {}).items():
        node = st["index"]
        parts = k.replace("index.", "", 1).split(".")
        for i, p in enumerate(parts[:-1]):
            if isinstance(node.get(p), str):     # a.b set and a.b.c too: the domain keeps "b.c" beside "b"
                parts = parts[:i] + [".".join(parts[i:])]
                break
            node = node.setdefault(p, {})
        node[parts[-1]] = [str(x) for x in v] if isinstance(v, list) else str(v)
    mp = json.loads(json.dumps(t["mappings"]))
    if mutate:
        mutate(st, mp)
    ix = "%s-r%d" % (name, rnd)
    return ix, {ix: {"settings": st}}, {ix: {"mappings": mp}}, [{"index": ix, "docs.count": "10", "pri": "6",
                                                                "rep": "0", "store.size": "2048"}]


def _rec(name="obench-logs", mutate=None, rnd=1, layout="typed"):
    ix, st, mp, cat = _live(name, mutate, rnd, layout)
    ds = dict(DS, ARN=DS["ARN"].replace("x1", "x%d" % rnd))
    return dict(scrub(osinfo.build(ds, cat, st, mp, [ix]), ["123456789012"]), layout=layout)


def test_build_keeps_config_drops_volatile_and_scrubs_account():
    r = _rec()
    assert r["domain"]["arn"] == "arn:aws:es:us-west-2:<account>:domain/obench-x1"
    assert "123456789012" not in json.dumps(r)
    ix = r["indices"]["obench-logs-r1"]
    assert ix["docs"] == 10 and ix["primaries"] == 6 and ix["store_bytes"] == 2048 and not ix["missing"]
    assert not set(osinfo.VOLATILE) & set(ix["settings"])
    assert r["domain"]["masters"] == {"instance_type": "m7g.large.search", "count": 3}


def test_template_diff_matches_and_lists_service_additions():
    r = _rec()
    d = envinfo.template_diff("obench-logs-r1", r["indices"]["obench-logs-r1"], REPO_ROOT, "typed")
    assert d["template"] == "obench-logs-index.json"
    assert d["settings_changed"] == {} and d["mapping_diff"] == {}
    assert "replication.type" in d["settings_added"]


def test_template_diff_flags_a_changed_sort_and_field_type():
    def mut(st, mp):
        st["index"]["sort"]["order"] = ["desc", "desc"]
        mp["properties"]["traceId"]["type"] = "text"
    r = _rec(mutate=mut)
    d = envinfo.template_diff("obench-logs-r1", r["indices"]["obench-logs-r1"], REPO_ROOT, "typed")
    assert "sort.order" in d["settings_changed"]
    assert d["mapping_diff"]["traceId.type"] == ("keyword", "text")
    html = envinfo.os_live_html(r, REPO_ROOT)
    assert "mismatch" in html and "traceId.type" in html


def test_nested_and_dotted_field_names_compare_equal():
    def mut(st, mp):  # the logs file uses dotted names; the domain returns nested properties
        p = mp["properties"]
        for k in [k for k in p if "." in k]:
            node = p
            parts = k.split(".")
            v = p.pop(k)
            for q in parts[:-1]:
                node = node.setdefault(q, {}).setdefault("properties", {})
            node[parts[-1]] = v
    r = _rec("obench-logs", mut)
    d = envinfo.template_diff("obench-logs-r1", r["indices"]["obench-logs-r1"], REPO_ROOT, "typed")
    assert d["mapping_diff"] == {}


def test_run_section_shows_domain_and_indices(tmp_path):
    a = tmp_path / "run" / "r1-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps(_rec()))
    html = envinfo.os_live_html(envinfo.os_live(str(tmp_path / "run")), REPO_ROOT)
    assert "arn:aws:es:us-west-2:&lt;account&gt;:domain/obench-x1" in html
    assert "OpenSearch_3_7_R20261023-P2" in html and "9000 IOPS" in html and "obench-logs-r1" in html
    assert "dynamic" in html and "&quot;traceId&quot;" in html          # the full mapping is embedded
    rec = dict(_rec(), note="after the round, from the kept stack")
    assert "after the round, from the kept stack" in envinfo.os_live_html(rec, REPO_ROOT)


def test_missing_capture_is_stated(tmp_path):
    assert "No live OS-OPT capture" in envinfo.os_live_html(envinfo.os_live(str(tmp_path)), REPO_ROOT)
    assert "boom" in envinfo.os_live_html({"error": "boom"}, REPO_ROOT)


def test_campaign_section_says_whether_rounds_match(tmp_path):
    infos = []
    for n, mut in ((1, None), (2, None)):
        a = tmp_path / ("r%d" % n) / ("r%d-TC-ING-01-os" % n) / "a1"
        a.mkdir(parents=True)
        (a / "os-indices.json").write_text(json.dumps(_rec(mutate=mut, rnd=n)))
        infos.append({"id": "r%d" % n, "path": str(tmp_path / ("r%d" % n))})
    assert "same domain configuration" in envinfo.os_live_campaign_html(infos, REPO_ROOT)
    a = tmp_path / "r3" / "r3-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps(_rec(mutate=lambda s, m: m["properties"].pop("spanId"), rnd=3)))
    infos.append({"id": "r3", "path": str(tmp_path / "r3")})
    assert "differ" in envinfo.os_live_campaign_html(infos, REPO_ROOT)


def test_capture_failure_never_fails_the_load(tmp_path):
    def bad(env, ix, path):
        raise RuntimeError("403 forbidden")
    rec = ingest.capture_os_indices({}, ["obench-logs-r1"], str(tmp_path), capture=bad)
    assert "403" in rec["error"]
    assert json.loads((tmp_path / "os-indices.json").read_text())["indices_requested"] == ["obench-logs-r1"]


# ------------------------------------------------------------------------- D-164: the run's index layout
def test_a_type_drift_fails_on_both_layouts():
    for layout in ("typed", "legacy"):
        for name in ("obench-logs", "obench-spans"):
            drift = {}

            def mut(st, mp):          # a genuine type drift: the first keyword field of the mapping is text live
                k = next(k for k, v in mp["properties"].items() if v.get("type") == "keyword")
                mp["properties"][k]["type"] = "text"
                drift["k"] = k
            r = _rec(name, mut, layout=layout)
            ix = name + "-r1"
            d = envinfo.template_diff(ix, r["indices"][ix], REPO_ROOT, layout)
            assert d["mapping_diff"]["%s.type" % drift["k"]] == ("keyword", "text"), (layout, name)
            assert schemas._os_ok(r, REPO_ROOT) is False, (layout, name)


def test_an_unknown_layout_has_no_template():
    r = dict(_rec(), layout=None)
    assert envinfo.template_diff("obench-logs-r1", r["indices"]["obench-logs-r1"], REPO_ROOT, None)["template"] is None
    assert schemas._os_ok(r, REPO_ROOT) is False
    assert "the run records no index layout" in envinfo.os_live_html(r, REPO_ROOT)


def test_os_live_reads_the_runs_layout(tmp_path):
    run = tmp_path / "run"
    a = run / "r1-TC-ING-01-os" / "a1"
    a.mkdir(parents=True)
    (a / "os-indices.json").write_text(json.dumps(_rec(layout="legacy")))
    (run / "env.redacted.json").write_text(json.dumps({"os_attr_layout": "legacy"}))
    rec = envinfo.os_live(str(run))
    assert rec["layout"] == "legacy" and schemas._os_ok(rec, REPO_ROOT) is True
    (a / "preload-check.json").write_text(json.dumps({"ok": True, "layout": "typed"}))
    rec = envinfo.os_live(str(run))           # the load unit's own record wins
    assert rec["layout"] == "typed" and schemas._os_ok(rec, REPO_ROOT) is False
    (a / "preload-check.json").unlink()
    (run / "env.redacted.json").write_text(json.dumps({}))
    assert envinfo.os_live(str(run))["layout"] is None

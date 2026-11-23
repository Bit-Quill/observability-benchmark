# SPDX-License-Identifier: Apache-2.0
"""D-273: the logs index sorts on time, then service; D-274: the OS-OPT shard placement checked before the first bulk,
sampled during the load, read again at the timed pass and reported; D-275: the domain configuration recorded and
shown; D-276: the p1-os39 campaign (two stacks with domains of their own, behind run signals)."""
import argparse
import json
import os
from pathlib import Path

import pytest
import yaml

from obench import gates, setupcap, shardplace
from obench.loaders import os_bulk
from obench.report import compare, concise, explain, osident, schemas, shardplacement
from obench.report import setup as rsetup

REPO = Path(__file__).resolve().parents[2]
OS = REPO / "schemas" / "opensearch"
NODES = ["d-c", "d-a", "d-b"]                    # data node names; reports number them in name order


# ------------------------------------------------------------------------------------------------ D-273 logs sort
def test_the_logs_sort_is_time_then_service_both_ascending_on_the_top_level_copy():
    b = json.loads((OS / "obench-logs-index.json").read_text())
    st, props = b["settings"], b["mappings"]["properties"]
    assert st["index.sort.field"] == ["@timestamp", "service_name"] and st["index.sort.order"] == ["asc", "asc"]
    assert props["service_name"] == {"type": "keyword", "ignore_above": 8191}       # D-145's copy, no new field
    sp = json.loads((OS / "obench-spans-index.json").read_text())["settings"]       # D-266 unchanged
    assert sp["index.sort.field"] == ["service_name", "span_name", "timestamp"]
    assert sp["index.sort.order"] == ["asc", "asc", "asc"]


def test_an_index_of_the_earlier_logs_sort_is_refused_for_reuse():
    body = os_bulk.index_body({}, "logs", layout_="typed")["settings"]
    live = {k: (v if isinstance(v, list) else str(v).lower() if isinstance(v, bool) else str(v))
            for k, v in body.items()}
    assert os_bulk.settings_diff(body, live) == []
    old = dict(live, **{"index.sort.field": ["service_name", "@timestamp"], "index.sort.order": ["asc", "desc"]})
    d = {x["setting"]: x for x in os_bulk.settings_diff(body, old)}
    assert d["index.sort.field"]["want"] == ["@timestamp", "service_name"]
    assert d["index.sort.order"]["want"] == ["asc", "asc"] and d["index.sort.order"]["live"] == ["asc", "desc"]


def test_the_texts_that_state_the_logs_sort():
    dec = (REPO / "docs" / "decisions.md").read_text().splitlines()
    row = {x.split("|")[1].strip(): x for x in dec if x.startswith("| D-")}
    assert "logs sort superseded by D-273" in row["D-248"]
    assert row["D-272"].startswith("| D-272 | 2026-11-23 | **Not run; superseded by D-276**")
    for d in ("D-273", "D-274", "D-275", "D-276"):
        assert d in row, d
    assert "0.79x" in row["D-273"] and "145 -> 830 ms" in row["D-273"] and "one-day logs data set" in row["D-273"]
    for doc in ("test-plan.md", "data-generation.md"):
        t = (REPO / "docs" / doc).read_text()
        assert "`@timestamp` descending (D-145, D-248)" not in t and "D-273" in t, doc
    desc = schemas.PURPOSE["opensearch/obench-logs-index.json"][0]
    assert "time, then service" in desc and "D-273" in desc and "descending" not in desc
    assert "sorted by time, then service (D-273" in explain.QLAYOUT_TEXT
    assert "G-23 Shard placement (OS-OPT)" in (REPO / "docs" / "test-plan.md").read_text()


def test_the_distinct_counts_stay_approximate():
    from obench import catalog
    cat = catalog.load()
    for q in ("Q18", "Q20", "Q22", "Q23", "Q43"):
        t = cat.get(q).text("os", "ppl")
        assert "distinct_count_approx(" in t and "dc(" not in t.replace("distinct_count_approx(", ""), q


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


def test_a_balanced_index_gets_no_setting(tmp_path):
    h = Dom({"obench-logs-r1": EVEN, "obench-spans-r1": EVEN})
    rec = shardplace.check(h, ["obench-logs-r1", "obench-spans-r1"], str(tmp_path))
    assert rec["status"] == "pass" and rec["data_nodes"] == 3
    assert not [c for c in h.calls if c[0] == "PUT"]
    r = rec["indices"]["obench-logs-r1"]
    assert r["before"]["text"] == "2/2/2" and r["balanced"] and "applied" not in r
    disk = json.loads((tmp_path / "shard-placement.json").read_text())
    assert disk["status"] == "pass" and "d-a" not in json.dumps(disk)              # numbered, no node names


def test_an_uneven_index_gets_the_ceiling_and_is_read_again(tmp_path):
    h = Dom({"obench-logs-r1": UNEVEN, "obench-spans-r1": EVEN}, after={"obench-logs-r1": EVEN})
    rec = shardplace.check(h, ["obench-logs-r1", "obench-spans-r1"], str(tmp_path))
    puts = [c for c in h.calls if c[0] == "PUT"]
    assert puts == [("PUT", "/obench-logs-r1/_settings", {"index.routing.allocation.total_shards_per_node": 2})]
    r = rec["indices"]["obench-logs-r1"]
    assert r["before"]["text"] == "4/1/1" and not r["before"]["balanced"] and r["applied"]["value"] == 2
    assert r["after"]["text"] == "2/2/2" and r["balanced"] and rec["status"] == "pass"
    assert "total_shards_per_node set to 2" in rec["detail"]
    # the health waits come before the readings and again after the setting
    paths = [p for _, p, _ in h.calls if "obench-logs-r1" in p]
    assert paths[0].startswith("/_cluster/health/obench-logs-r1?wait_for_status=green")
    assert gates._hook_gate("G-23", str(tmp_path), "shard-placement.json")["status"] == "pass"


def test_an_index_still_uneven_fails_before_any_bulk(tmp_path):
    h = Dom({"obench-logs-r1": UNEVEN}, stuck=True)
    with pytest.raises(shardplace.PlacementError) as e:
        shardplace.check(h, ["obench-logs-r1"], str(tmp_path))
    assert "still uneven" in str(e.value) and "4/1/1" in str(e.value) and "nothing loaded" in str(e.value)
    g = gates._hook_gate("G-23", str(tmp_path), "shard-placement.json")
    assert g["status"] == "fail" and g["blocking"] and g["title"] == "Shard placement (OS-OPT)"
    assert not [c for c in h.calls if "_bulk" in c[1]]


def test_the_load_unit_checks_placement_before_it_loads(tmp_path, monkeypatch):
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


def test_the_os_loader_creates_checks_then_samples(tmp_path, monkeypatch):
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


def test_the_load_sampler_writes_numbered_readings(tmp_path):
    h = Dom({"obench-logs-r1": EVEN, "obench-spans-r1": UNEVEN})
    s = shardplace.Sampler(h, ["obench-logs-r1", "obench-spans-r1"], str(tmp_path), every_s=3600)
    s.sample()
    s.sample()
    lines = (tmp_path / "shard-samples.jsonl").read_text().splitlines()
    assert len(lines) == 2
    r = json.loads(lines[0])
    assert r["data_nodes"] == 3 and {x["node"] for x in r["shards"]} == {"data node 1", "data node 2", "data node 3"}
    assert all(set(a) <= {"node", *shardplace.ALLOC_KEEP} for a in r["allocation"])
    txt = (tmp_path / "shard-samples.jsonl").read_text()
    assert "10.0.0." not in txt and "d-a" not in txt and "host" not in txt
    sm = shardplace.load_summary(str(tmp_path / "shard-samples.jsonl"))
    assert sm["samples"] == 2
    assert sm["indices"]["obench-logs-r1"] == {"shards_min": 2, "shards_max": 2, "docs_min": 20, "docs_max": 20,
                                               "uneven_samples": 0}
    assert sm["indices"]["obench-spans-r1"]["shards_max"] == 4 and sm["indices"]["obench-spans-r1"]["uneven_samples"] == 2
    s.start()
    s.stop()                                    # one reading at the end of the load
    assert len((tmp_path / "shard-samples.jsonl").read_text().splitlines()) >= 3


def test_the_timed_pass_reading_gates_an_uneven_placement(tmp_path):
    env = {"kind": "aws", "targets": {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}}
    setupcap.take(env, "os", str(tmp_path), "start", os_client=Dom({"obench-logs-r1": EVEN, "obench-spans-r1": EVEN}))
    rec = json.loads((tmp_path / "setup-capture-start.json").read_text())
    pl = rec["os"]["placement"]
    assert pl["data_nodes"] == 3 and pl["indices"]["obench-logs-r1"]["text"] == "2/2/2"
    assert "d-a" not in json.dumps(pl)
    assert gates._hook_gate("G-23", str(tmp_path), "timed-placement-start.json")["status"] == "pass"
    bad = tmp_path / "b"
    bad.mkdir()
    setupcap.take(env, "os", str(bad), "start", os_client=Dom({"obench-logs-r1": UNEVEN, "obench-spans-r1": EVEN}))
    g = {x["gate"]: x for x in gates.evaluate(str(bad), {"type": "serial"})}["G-23"]
    assert g["status"] == "fail" and "obench-logs-r1 4/1/1" in g["detail"] and g["blocking"]
    end = tmp_path / "e"
    end.mkdir()
    setupcap.take(env, "os", str(end), "end", os_client=Dom({"obench-logs-r1": UNEVEN}))
    assert not (end / "timed-placement-start.json").exists()          # the end is recorded, not gated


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


def test_the_round_record_and_its_line(tmp_path):
    rec = shardplacement.run_record(str(_run(tmp_path)))
    lg = rec["indices"]["obench-logs-r1"]
    assert lg["creation"] == "4/1/1" and lg["setting"] == 2 and lg["after"] == "2/2/2" and lg["start"] == "2/2/2"
    assert lg["load"]["shards_min"] == 2 and lg["end"] == "2/2/2"
    assert rec["line"] == "logs 2/2/2, spans 2/2/2, balanced; total_shards_per_node set to 2 on logs"
    rec2 = shardplacement.run_record(str(_run(tmp_path / "x", applied=False)))
    assert rec2["line"] == "logs 2/2/2, spans 2/2/2, balanced; total_shards_per_node not set"
    assert shardplacement.run_record(str(tmp_path / "none")) is None and shardplacement.line(None) == "not recorded"


def test_the_setup_block_the_concise_line_and_the_comparison_row(tmp_path):
    run = _run(tmp_path)
    rec = shardplacement.run_record(str(run))
    h = shardplacement.html({"r1": rec, "old": None}, derived={"old": "primaries per data node 2/2/2 (setup "
                                                                       "readings, D-269)"})
    assert 'id="setup-shard-placement"' in h and "4/1/1" in h and "total_shards_per_node set to 2; after it 2/2/2" in h
    assert "2 to 2 shards and 20 to 20 documents per data node over 1 samples" in h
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


def test_the_live_index_section_names_the_setting_as_the_checks():
    from obench.report import envinfo
    rec = {"indices": {"obench-logs-r1": {"settings": {}, "mapping": {}}}}
    out = envinfo._live_raw(rec, {"obench-logs-r1": {"settings_added": [
        "routing.allocation.total_shards_per_node", "replication.type"]}})
    assert "the service added: replication.type." in out
    assert "Set by the shard placement check (D-274): routing.allocation.total_shards_per_node." in out


# ------------------------------------------------------------------------------------------------ D-275
DS = {"ARN": "arn:aws:es:eu-west-1:123456789012:domain/obench-p1eu1sa1", "DomainName": "obench-p1eu1sa1",
      "EngineVersion": "OpenSearch_3.9", "EngineMode": "OPTIMIZED", "UseCase": "OBSERVABILITY",
      "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_9_R20261120"},
      "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                        "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3,
                        "ZoneAwarenessEnabled": False},
      "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
      "EncryptionAtRestOptions": {"Enabled": True}, "NodeToNodeEncryptionOptions": {"Enabled": True},
      "DomainEndpointOptions": {"EnforceHTTPS": True, "TLSSecurityPolicy": "Policy-Min-TLS-1-2-PFS-2023-10"},
      "SoftwareUpdateOptions": {"AutoSoftwareUpdateEnabled": False}}
TEXT = ("arn:aws:es:eu-west-1:123456789012:domain/obench-p1eu1sa1; OpenSearch_3.9, engine mode OPTIMIZED, use case "
        "OBSERVABILITY, service software OpenSearch_3_9_R20261120; 3 x or2.4xlarge.search data nodes, 3 x "
        "m7g.large.search dedicated cluster managers, zone awareness off; gp3 1000 GiB / 9000 IOPS / 1000 MiB/s per "
        "data node; node-to-node encryption on, encryption at rest on, HTTPS enforced on, TLS policy "
        "Policy-Min-TLS-1-2-PFS-2023-10; automatic software update off")


def test_the_configuration_fields_and_text():
    from obench.qualify import osinfo
    c = osinfo.domain_config(DS)
    assert (c["engine_mode"], c["use_case"], c["service_software"]) == ("OPTIMIZED", "OBSERVABILITY",
                                                                       "OpenSearch_3_9_R20261120")
    assert c["node_to_node_encryption"] and c["encryption_at_rest"] and c["enforce_https"]
    assert c["ebs"] == {"type": "gp3", "gb": 1000, "iops": 9000, "throughput": 1000}
    assert osinfo.config_text(c) == TEXT


def test_the_identity_takes_g01_then_the_deploy_then_the_capture(tmp_path):
    from obench.qualify import osinfo
    run = tmp_path / "run"
    (run / "compat").mkdir(parents=True)
    o = {"domain": "obench-p1eu1sa1", "instance_type": "or2.4xlarge.search", "count": 3}
    assert osident.identity(str(run), {"os": o})["domain_config"] is None
    ing = run / "r1-TC-ING-01-os" / "a1"
    ing.mkdir(parents=True)
    (ing / "os-indices.json").write_text(json.dumps({"domain": dict(osinfo._domain(DS), engine_mode=None,
                                                                     use_case=None)}))
    i = osident.identity(str(run), {"os": o})
    assert i["domain_config_source"] == osident.SRC_CFG_LOAD and "engine mode n/a" in i["domain_config"]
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


def test_the_deploy_records_the_configuration_once_the_domain_is_ready(monkeypatch, tmp_path):
    from obench import env as E

    class A:
        def __call__(self, *a, **k):
            if a[:2] == ("opensearch", "describe-domain"):
                return {"DomainStatus": dict(DS, Processing=False, Endpoints={"vpc": "vpc-x.example.test"})}
            return {"Reservations": []}
    monkeypatch.setattr(E, "s3_json", lambda *a, **k: None)
    env = {"os": {"domain": "obench-p1eu1sa1", "count": 3}, "run_id": "r", "topology": "headline-v2-euw1",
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


@pytest.mark.parametrize("topology,region", [("headline-v2", "us-west-2"), ("headline-v2-euw1", "eu-west-1")])
def test_create_domain_keeps_encryption_and_https(tmp_path, topology, region):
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


# ------------------------------------------------------------------------------------------------ D-276
def test_the_p1_spec_two_stacks_behind_signals():
    from obench.campaign import campreport
    from obench.campaign.spec import load_spec
    p = REPO / "campaigns" / "p1-os39.yaml"
    s = load_spec(str(p))
    d = s.doc
    assert d["name"] == "p1-os39" and d["region"] == "eu-west-1" and d["topology"] == "headline-v2-euw1"
    assert d["pins"]["os_engine_version"] == "OpenSearch_3.9" and d["pins"]["os_label"] == "OS 3.9"
    assert "os_service_software" not in d["pins"] and d["pins"]["ch_tag"] == "v26.10.5.57-stable"
    assert d["pins"]["types"] == {"os": "or2.4xlarge.search", "ch": "r8g.4xlarge", "client": "c7g.8xlarge"}
    assert d["placements"] == {"euw1-az2": ["SA", "MA"]} and d["pins"]["az_id"] == "euw1-az2"
    ref = yaml.safe_load((REPO / "campaigns" / "flv1-os37.yaml").read_text())
    assert d["dataset"]["pins"] == ref["dataset"]["pins"] and d["frozen"] == ref["frozen"]
    pb = d["dataset"]["prebuilt"]["M"]
    assert pb["prefix"] == "datasets/v5/M/42/os-bulk-d273" and pb["prefix"] != ref["dataset"]["prebuilt"]["M"]["prefix"]
    assert len(pb["manifest_sha256"]) == 64 and int(pb["manifest_sha256"], 16) >= 0
    js = {j.id: j for j in s.jobs}
    assert set(js) == {"p1-os39-s", "p1-os39-m"}
    S, M = js["p1-os39-s"], js["p1-os39-m"]
    assert (S.stack, S.plan, S.round, S.loader_from) == ("SA", "plans/p0-S.yaml", 1, ["sweep"])
    assert (M.stack, M.plan, M.round, M.loader_from) == ("MA", "plans/p0-M.yaml", 1, ["sweep", "sweep-pb"])
    assert not S.needs and not M.needs and not S.teardown and not M.teardown
    assert (S.params["run_signal"], M.params["run_signal"]) == ("p1-os39-s-go", "p1-os39-m-go")
    assert S.params["tiers"] == ["S"] and M.params["tiers"] == ["M"]
    assert sorted(x or "" for x in campreport.groups(type("E", (), {"spec": s})())) in (["M", "S"], [""])
    txt = p.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]


def test_the_topology_and_its_prices():
    t = yaml.safe_load((REPO / "infra" / "deploy" / "topologies.yaml").read_text())
    e, h, x = t["headline-v2-euw1"], t["headline-v2"], t["headline-v2-extos"]
    for k in ("os", "ch", "clients", "loader"):
        assert e[k] == h[k], k
    assert "external" not in e["os"] and e["prices"] == x["prices"]
    assert e["prices"] == {"os_node": 1.793, "os_master": 0.151, "ch_node": 1.0547, "client": 1.2403}
    from obench.campaign.engine import STACK_VCPU
    assert STACK_VCPU["headline-v2-euw1"] == STACK_VCPU["headline-v2"]


def test_the_engine_deploys_the_pinned_engine_version(tmp_path):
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
    cmd = Engine.deploy_cmd(s, "a", "p1eu1sa1", str(tmp_path / "env.json"))
    assert "--os-version OpenSearch_3.9 " in cmd and "--region eu-west-1" in cmd and "--topology headline-v2-euw1" in cmd
    s.spec.doc["pins"].pop("os_engine_version")
    assert "--os-version" not in Engine.deploy_cmd(s, "a", "p1eu1sa1", str(tmp_path / "env.json"))
    assert os.path.basename(__file__).startswith("test_d273")

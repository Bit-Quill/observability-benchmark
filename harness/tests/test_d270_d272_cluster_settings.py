# SPDX-License-Identifier: Apache-2.0
"""D-270: the benchmark sets no OpenSearch cluster setting. D-271: G-14 records the domain's own settings (value and
source of every tracked key) and G-01 the build, and the round, merged, concise and comparison reports show them.
D-272: the four tier S campaign specs flv3-*.

The fixture (tests/fixtures/d271-cluster-settings.json) is three external OS 3.9 domains' settings answers, reduced
to the tracked keys plus three untracked ones (the cluster name, a zone and a certificate path, placeholders) that
must never be recorded."""
import json
from pathlib import Path

import pytest
import yaml

from obench.qualify import hooks
from obench.report import clustersettings as cs
from obench.report import compare

ROOT = Path(__file__).resolve().parents[2]
FX = json.loads((Path(__file__).parent / "fixtures" / "d271-cluster-settings.json").read_text())


class Http:
    def __init__(self, answer, status=200):
        self.answer, self.status, self.calls = answer, status, []

    def json(self, m, p, *a, **k):
        self.calls.append((m, p))
        return self.status, self.answer


def _env(tmp_path, rnd=1):
    # D-403: these tests are about what G-14 records, so they drop the default slice-count expectation
    # (test_d403_default_expected checks it)
    return {"round": rnd, "os": {"external": True, "endpoint": "https://search.example"},
            "os_expect_cluster_settings": {"search.concurrent.max_slice_count": None}}


def _unit(tmp_path, name):
    d = tmp_path / "runs" / "run1" / name / "a1"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ D-270: nothing is set
def test_prepare_sends_no_put(tmp_path, monkeypatch):
    from obench import prepare
    from obench.backends import ppl
    h = Http({})
    monkeypatch.setattr(ppl, "os_http", lambda env: h)
    envp = tmp_path / "env.json"
    envp.write_text(json.dumps({"run_id": "stack1", "region": "us-west-2", "data_bucket": "b",
                                "os": {"count": 3, "external": True, "endpoint": "https://search.example"},
                                "ch": {"count": 3}}))
    out = prepare.prepare(str(envp), str(tmp_path / "out" / "env-run.json"), str(tmp_path / "data"), {}, archive=False)
    assert h.calls == [("GET", "/")] and "os_cluster_settings" not in out


def test_no_cluster_settings_file_and_no_put_allowed():
    from obench.backends.ppl import external_allowed
    assert not (ROOT / "schemas" / "opensearch" / "cluster-settings.json").exists()
    assert external_allowed("PUT", "/_cluster/settings") is False
    for f in ("harness/obench/prepare.py", "harness/obench/loaders/os_bulk.py", "harness/obench/qualify/hooks.py"):
        assert "cluster-settings.json" not in (ROOT / f).read_text()
        assert '"PUT", "/_cluster/settings"' not in (ROOT / f).read_text()


def test_g14_has_no_pinned_value_failure(tmp_path, monkeypatch):
    # a domain whose max_slice_count is its default (0), on our own domain too: recorded, not a failure
    ans = {"defaults": {"search.concurrent.max_slice_count": "0", "analytics.shard_bucket_oversampling_factor": "1.5"}}
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: Http(ans))
    e = dict(_env(tmp_path), os={"endpoint": "https://x"})
    r = hooks.g14(e, str(_unit(tmp_path, "r1-COMPAT-os")))
    assert r["status"] == "pass" and r["tracked"]["search.concurrent.max_slice_count"] == {"value": "0",
                                                                                           "source": "default"}
    assert "pinned" not in r and "not_applied_external" not in r


# ------------------------------------------------------------------ D-271: what G-14 records
def test_the_tracked_list():
    assert hooks.G14_TRACKED == (
        "search.concurrent.", "search.concurrent_segment_search.", "analytics.", "dsl.query_executor.",
        "plugins.query.", "plugins.ppl.", "plugins.calcite.", "plugins.sql.", "indices.queries.cache.",
        "indices.requests.cache.", "plugins.intelligence.enabled", "cluster.ignore_dot_indexes")
    assert all(hooks.tracked_entry(k) for k in hooks.G14_SETTINGS)          # the four of before D-271 are tracked
    assert hooks.tracked_entry("cluster.name") is None and hooks.tracked_entry("plugins.intelligence.enabledx") is None
    assert hooks.tracked_entry("search.concurrentx") is None


@pytest.mark.parametrize("dom", ["A", "B", "C"])
def test_tracked_settings_of_the_fixture(dom):
    r = hooks.tracked_settings(FX[dom]["settings"])
    t = r["tracked"]
    assert all(hooks.tracked_entry(k) for k in t)
    assert not {"cluster.name", "node.attr.zone", "plugins.security.ssl.http.pemcert_filepath"} & set(t)
    assert "<owner>" not in json.dumps(r) and "<certificate>" not in json.dumps(r)
    want = {"A": {"search.concurrent.max_slice_count": ("8", "persistent"),
                  "analytics.query.distributed.qtf.min_saved_bytes": ("1048576", "default"),
                  "analytics.query.distributed_engine": ("true", "persistent"),
                  "cluster.ignore_dot_indexes": ("true", "persistent"),
                  "plugins.intelligence.enabled": ("false", "default")},
            "B": {"search.concurrent.max_slice_count": ("16", "persistent"),
                  "analytics.query.distributed.qtf.min_saved_bytes": ("0", "persistent"),
                  "analytics.query.distributed.window_topn": ("false", "persistent")},
            "C": {"search.concurrent.max_slice_count": ("8", "persistent"),
                  "cluster.ignore_dot_indexes": ("false", "default"),
                  "plugins.intelligence.enabled": ("true", "default"),
                  "dsl.query_executor.calcite.enabled": ("true", "default")}}[dom]
    for k, (v, s) in want.items():
        assert t[k] == {"value": v, "source": s}, k
    absent = set(r["absent"])
    assert ("dsl.query_executor." in absent) is (dom != "C")
    assert {"search.concurrent_segment_search.", "plugins.calcite.", "plugins.sql."} <= absent


def test_an_exact_name_the_answer_lacks_is_absent():
    r = hooks.tracked_settings({"defaults": {"search.concurrent.max_slice_count": "0"}})
    assert "plugins.intelligence.enabled" in r["absent"] and "cluster.ignore_dot_indexes" in r["absent"]


def test_values_that_may_name_a_secret_or_an_address_are_withheld():
    r = hooks.tracked_settings({"defaults": {
        "plugins.query.datasources.encryption.masterkey": "abc", "plugins.query.slowlog.warn": "5s",
        "plugins.query.executionengine.spark.config": "{}", "plugins.sql.x": "arn:aws:iam::123456789012:role/x",
        "analytics.y": "https://h.example/", "analytics.z": "10.0.0.1"}})["tracked"]
    w = {k for k, v in r.items() if v["value"] == hooks.G14_WITHHELD}
    assert w == {"plugins.query.datasources.encryption.masterkey", "plugins.query.executionengine.spark.config",
                 "plugins.sql.x", "analytics.y", "analytics.z"}
    assert r["plugins.query.slowlog.warn"]["value"] == "5s" and all(v["source"] == "default" for v in r.values())


@pytest.mark.parametrize("change", ["value", "source", "presence"])
def test_g14_fails_when_a_reading_changes_within_a_round(tmp_path, monkeypatch, change):
    first = {"defaults": {"search.concurrent.max_slice_count": "0", "plugins.intelligence.enabled": "false"},
             "persistent": {"analytics.query.distributed_engine": "true"}}
    later = json.loads(json.dumps(first))
    if change == "value":
        later["persistent"]["analytics.query.distributed_engine"] = "false"
    elif change == "source":
        later["persistent"]["search.concurrent.max_slice_count"] = "0"          # same value, set on the domain now
    else:
        del later["defaults"]["plugins.intelligence.enabled"]
    h = Http(first)
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: h)
    e = _env(tmp_path)
    assert hooks.g14(e, str(_unit(tmp_path, "r1-COMPAT-os")))["status"] == "pass"
    assert hooks.g14(e, str(_unit(tmp_path, "r1-TC-CAL-01-os")))["status"] == "pass"      # unchanged: pass
    h.answer = later
    r = hooks.g14(e, str(_unit(tmp_path, "r1-TC-SER-01-os")))
    assert r["status"] == "fail" and "changed" in r["detail"] and "during round 1" in r["detail"]
    assert hooks.g14(dict(e, round=2), str(_unit(tmp_path, "r2-COMPAT-os")))["status"] == "pass"   # a new round


def test_g14_unreadable_settings_fail(tmp_path, monkeypatch):
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: Http({"error": "x"}, status=403))
    r = hooks.g14(_env(tmp_path), str(_unit(tmp_path, "r1-COMPAT-os")))
    assert r["status"] == "fail" and "not readable (http 403)" in r["detail"]


def test_g01_records_the_build(monkeypatch):
    from obench.qualify import compat
    cur, problems = compat.external_version({"os": {"version_pin": "3.9"}}, FX["C"]["root"], 200)
    assert not problems and (cur["os_build_date"], cur["os_build_hash"], cur["os_lucene_version"]) == (
        "2026-11-23T06:56:41Z", "unknown", "10.5.1")


# ------------------------------------------------------------------ D-271: the reports
def _record(tmp_path, monkeypatch, dom, units=("r1-COMPAT-os", "r1-TC-SER-01-os")):
    monkeypatch.setattr("obench.backends.ppl.os_http", lambda env: Http(FX[dom]["settings"]))
    for u in units:
        r = hooks.g14(_env(tmp_path), str(_unit(tmp_path, u)))
        (_unit(tmp_path, u) / "compat").mkdir(exist_ok=True)
        (_unit(tmp_path, u) / "compat" / "g14.json").write_text(json.dumps(r))
    return tmp_path / "runs" / "run1"


def _old_record(run):
    d = run / "r1-COMPAT-os" / "a1" / "compat"
    d.mkdir(parents=True)
    d.joinpath("g14.json").write_text(json.dumps({"gate": "G-14", "recorded": {
        "analytics.shard_bucket_oversampling_factor": {"from": "defaults", "value": "1.5"},
        "search.concurrent.max_slice_count": {"from": "persistent", "value": "8"}}}))
    return run


def test_run_record_and_cells(tmp_path, monkeypatch):
    rec = cs.run_record(_record(tmp_path, monkeypatch, "A"))
    assert rec["recorded_by"] == cs.NEW and rec["units"] == 2 and not rec["changed"]
    assert cs.cell(rec, "search.concurrent.max_slice_count") == "8 (persistent)"
    assert cs.cell(rec, "dsl.query_executor.calcite.enabled") == cs.ABSENT
    old = cs.run_record(_old_record(tmp_path / "old"))
    assert old["recorded_by"] == cs.OLD
    assert cs.cell(old, "search.concurrent.max_slice_count") == "8 (persistent)"
    assert cs.cell(old, "analytics.shard_bucket_oversampling_factor") == "1.5 (default)"
    assert cs.cell(old, "analytics.query.distributed.qtf.min_saved_bytes") == cs.NOT_RECORDED
    assert cs.cell(None, "x") == cs.NOT_RECORDED and cs.run_record(tmp_path / "nothing") is None


def test_the_tables(tmp_path, monkeypatch):
    new = cs.run_record(_record(tmp_path / "a", monkeypatch, "B"))
    old = cs.run_record(_old_record(tmp_path / "old"))
    h = cs.html({"run-old": old, "run-new": new})
    # D-280: a page with a run before D-271 does not say that the benchmark set none
    assert "OpenSearch cluster settings" in h and "From D-270 on the benchmark sets none of these settings" in h
    assert "The benchmark sets none of these settings (D-270)" in cs.html({"run-new": new})
    assert "not recorded" in h and "run-old recorded only the four settings" in h
    assert '<tr class="bad"><td style="overflow-wrap:anywhere"><code>analytics.query.distributed.qtf.min_saved_bytes</code>' in h
    assert "0 (persistent)" in h and "highlighted row differs between the rounds (" in h
    assert "no key of the domain&#x27;s answer starts with" in h or "no key of the domain's answer starts with" in h
    c = cs.html({"run-new": new}, concise=True)
    rows = [k for k in cs.keys_of({"run-new": new}, concise=True)]
    assert rows[:3] == list(cs.ALWAYS) and "cluster.ignore_dot_indexes" in rows      # persistent: shown
    assert "plugins.intelligence.enabled" not in rows and "plugins.query.size_limit" not in rows     # defaults
    assert "the full table is in the full report" in c
    a = cs.run_record(_record(tmp_path / "c", monkeypatch, "C"))
    assert "plugins.intelligence.enabled" not in cs.keys_of({"r": a}, concise=True)


def test_a_change_between_units_is_shown(tmp_path, monkeypatch):
    run = _record(tmp_path, monkeypatch, "A", units=("r1-COMPAT-os",))
    _record(tmp_path, monkeypatch, "B", units=("r1-TC-SER-01-os",))
    rec = cs.run_record(run)
    assert "search.concurrent.max_slice_count" in rec["changed"]
    assert "changed between its units" in cs.html({"run1": rec})


def test_identity_build_row():
    from obench.report import osident
    rows = dict((a, b) for a, b in osident.rows({"os_build": "unknown", "os_build_date": "2026-11-23T06:56:41Z",
                                                 "os_lucene_version": "10.5.1"}))
    assert rows["OpenSearch build (GET /)"] == "build date 2026-11-23T06:56:41Z, build hash unknown, Lucene 10.5.1"
    old = dict((a, b) for a, b in osident.rows({"os_build": "unknown"}))
    assert old["OpenSearch build (GET /)"] == "build date not recorded, build hash unknown, Lucene not recorded"


def _doc(rid, rec, build=None):
    return {"runs": [{"run_id": rid, "rounds": [1]}], "systems": {
        "os_identity": {rid: dict({"os_version": "3.9.0"}, **(build or {}))},
        **({"os_cluster_settings": {rid: rec}} if rec is not None else {})}}


def test_comparison_rows(tmp_path, monkeypatch):
    a = cs.run_record(_record(tmp_path / "a", monkeypatch, "A"))
    b = cs.run_record(_record(tmp_path / "b", monkeypatch, "B"))
    c = cs.run_record(_record(tmp_path / "c", monkeypatch, "C"))
    old = cs.run_record(_old_record(tmp_path / "old"))
    runs = [{"cluster_settings": compare.cluster_settings(_doc("r%d" % i, x))} for i, x in enumerate((a, b, c, old))]
    runs.append({"cluster_settings": compare.cluster_settings(_doc("r9", None))})      # a report before D-271
    rows = {x["key"]: x for x in compare.cluster_settings_diff(runs)}
    assert list(rows)[:3] == list(cs.ALWAYS)
    assert rows["search.concurrent.max_slice_count"]["values"] == [
        "8 (persistent)", "16 (persistent)", "8 (persistent)", "8 (persistent)", "not recorded"]
    assert rows["analytics.query.distributed.qtf.min_saved_bytes"]["values"][:4] == [
        "1048576 (default)", "0 (persistent)", "1048576 (default)", "not recorded"]
    assert rows["dsl.query_executor.calcite.enabled"]["values"][:3] == [cs.ABSENT, cs.ABSENT, "true (default)"]
    assert rows["plugins.intelligence.enabled"]["differs"] and rows["cluster.ignore_dot_indexes"]["differs"]
    # D-280: a row is listed when its texts differ; "differs" only where two campaigns have values that differ
    assert all(len(set(x["values"])) > 1 for k, x in rows.items() if k not in cs.ALWAYS)
    assert all(x["differs"] == (x["known"] > 1 and len({v for v in x["values"] if v != cs.NOT_RECORDED}) > 1)
               for x in rows.values())
    same = compare.cluster_settings_diff(runs[:1] + runs[:1])
    assert [x["key"] for x in same] == list(cs.ALWAYS) and not any(x["differs"] for x in same)


def test_comparison_build_identity():
    assert {"os_build", "os_build_date", "os_lucene_version"} <= set(compare.IDENT_KEYS)
    d = _doc("r1", None, {"os_build": "unknown", "os_build_date": "2026-11-23T06:56:41Z", "os_lucene_version": "10.5.1"})
    (e,) = compare.identities(d)
    assert e["os_build_date"] == "2026-11-23T06:56:41Z" and e["os_lucene_version"] == "10.5.1"


def test_the_view_has_the_card():
    js = (ROOT / "mission-control" / "src" / "compare-view.js").read_text()
    assert "OpenSearch build and cluster settings" in js and "cluster_settings_diff" in js and "differs" in js
    ts = (ROOT / "mission-control" / "src" / "compare.ts").read_text()
    assert "clusterSettingsDiff" in ts and '"os_build_date"' in ts


# ------------------------------------------------------------------ D-272: the four specs
SPECS = {"flv3-os37": ("MB", "OS 3.7", "us-west-2", "flv2-os37"),
         "flv3-os39-nomgr": ("EA1", "OS 3.9 (external, no dedicated managers)", "eu-west-1", "flv2-os39-nomgr"),
         "flv3-os39-mgr": ("EA1", "OS 3.9 (external, dedicated managers)", "eu-west-1", "flv2-os39-mgr"),
         "flv3-os39-new": ("EA1", "OS 3.9 new build (external, dedicated managers)", "eu-west-1", "flv2-os39-mgr")}


@pytest.mark.parametrize("name", sorted(SPECS))
def test_flv3_specs(name):
    from obench.campaign import campreport
    from obench.campaign.spec import load_spec
    stack, label, region, ref = SPECS[name]
    p = ROOT / "campaigns" / (name + ".yaml")
    s, r = load_spec(str(p)), yaml.safe_load((ROOT / "campaigns" / (ref + ".yaml")).read_text())
    assert s.doc["name"] == name and s.doc["region"] == region and s.doc["pins"]["os_label"] == label
    assert s.doc["topology"] == r["topology"]
    for k in ("ch_tag", "types"):
        assert s.doc["pins"][k] == r["pins"][k], k
    assert s.doc["dataset"] == r["dataset"] and s.doc["frozen"] == r["frozen"]
    (j,) = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == (name + "-s", "round", stack, 1, "plans/p0-S.yaml")
    assert j.loader_from == ["sweep"] and j.params["tiers"] == ["S"] and not j.teardown and not j.needs
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]
    txt = p.read_text()
    assert "D-272" in txt and "amazonaws" not in txt and not any(c.isdigit() and len(w) == 12 and w.isdigit()
                                                                    for w in txt.split() for c in w[:1])
    if name == "flv3-os39-new":
        assert s.doc["pins"]["az_id"] == "euw1-az1" and s.doc["placements"] == {"euw1-az1": ["EA1"]}
        assert "GET / p90 lower on euw1-az3" in s.doc["pins"]["az_choice"] and "AZ_ID_TBD" not in txt
        assert s.doc["topology"] == "headline-v2-extos" and s.doc["pins"]["os_version"] == "3.9.0"
        for x in ("3 x or2.4xlarge.search", "3 x m7g.large.search", "1000 GiB / 9000 IOPS", "eu-west-1c", "2026-11-23"):
            assert x in txt, x
    else:
        for k in ("az_id", "az_choice", "os_version", "os_service_software"):
            assert s.doc["pins"].get(k) == r["pins"].get(k), k
        assert s.doc["placements"] == r["placements"]


# ------------------------------------------------------------------ D-271 in D-269's setup readings and D-267's appendix
def test_setup_capture_keeps_the_tracked_settings():
    from obench import setupcap

    class H:
        def json(self, m, p, timeout_s=None):
            if p.startswith("/_cluster/settings"):
                return 200, FX["B"]["settings"]
            return 200, [] if p.startswith("/_cat") else {}
    c = setupcap.capture_os(H(), ["obench-logs-r1"])["cluster"]
    assert c["tracked"]["search.concurrent.max_slice_count"] == {"value": "16", "source": "persistent"}
    assert "cluster.name" not in json.dumps(c) and "<certificate>" not in json.dumps(c)
    assert "dsl.query_executor." in c["absent"]


def _capture(run, test, point, dom):
    d = run / ("r1-%s-os" % test) / "a1"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"point": point, "system": "os", "os": {"cluster": dict({"status": 200},
                                                                  **hooks.tracked_settings(FX[dom]["settings"]))}}
    (d / ("setup-capture-%s.json" % point)).write_text(json.dumps(rec))


def test_timed_pass_readings(tmp_path, monkeypatch):
    run = _record(tmp_path, monkeypatch, "A")
    assert cs.run_record(run)["timed"] is None                                   # a run before D-271
    _capture(run, "TC-SER-02", "start", "A")
    _capture(run, "TC-SER-01", "end", "A")
    rec = cs.run_record(run)
    assert rec["timed"]["start"] == rec["timed"]["end"] == {k: v for k, v in rec["settings"].items()}
    h = cs.html({"run1": rec})
    assert "timed pass start" not in h and "setup-capture-start.json" in h      # equal: only the note
    _capture(run, "TC-SER-01", "end", "B")
    h = cs.html({"run1": cs.run_record(run)})
    assert "8 (persistent); timed pass start: 8 (persistent), end: 16 (persistent)" in h


def test_the_setup_appendix_opens_with_the_block(tmp_path, monkeypatch):
    from obench.report import setup
    run = _record(tmp_path, monkeypatch, "C")
    h, _ = setup.run_section(str(run), str(ROOT))
    i = h.index('<h3 id="setup-cluster-settings">OpenSearch cluster settings</h3>')
    assert i == h.index('<h3 id="setup-')                         # before the per-run blocks
    assert "true (default)" in h and "sets none of these settings (D-270)" in h

# SPDX-License-Identifier: Apache-2.0
"""D-286..D-290: the ninth round of report accuracy fixes. The merged report carries the schema files its runs
recorded and the comparison reads those, not the tree that built the report (D-286); G-14's old-form reading counts
in the comparison, and a merged report without any reading says so (D-287); the comparison's load-errors note names
its scope (D-288); the merged page states the re-send rule each load's own loader followed (D-289); a mismatch line
names a missing side as absent (D-290). Made-up values only."""
import json
import pathlib

from obench import loaderrors
from obench.report import campaign_tests as CT, clustersettings as cs, compare as C, envinfo, schemas

ROOT = pathlib.Path(__file__).resolve().parents[2]
PIN = "9203d5d71691f3bbb7a5bdae3fa821cf4328c451f9718246edeabef2b6572896"
OTHER = {"opensearch/obench-logs-index.json": "1" * 64}
BY = "8 (persistent, set by the benchmark, D-133)"


def _write(p: pathlib.Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj))


def _old_g14(run: pathlib.Path) -> None:
    """G-14's record before D-271 (keys gate, pinned, recorded), as every flv1 run holds it."""
    _write(run / "r1-COMPAT-os" / "a1" / "compat" / "g14.json", {"gate": "G-14", "pinned": {
        "search.concurrent.max_slice_count": 8}, "recorded": {
        "analytics.shard_bucket_oversampling_factor": {"value": "1.5", "from": "defaults"},
        "plugins.ppl.join.subsearch_maxout": {"value": "50000", "from": "defaults"},
        "plugins.query.size_limit": {"value": "10000", "from": "defaults"},
        "search.concurrent.max_slice_count": {"value": "8", "from": "persistent"}}})


def _doc(rid, schemas_=None, rec=None, keep_cs=True):
    sy = {"os_identity": {rid: {"os_version": "3.9.0"}}}
    if schemas_ is not None:
        sy["schemas"] = schemas_
    if keep_cs:
        sy["os_cluster_settings"] = {rid: rec} if rec is not None else {}
    return {"runs": [{"run_id": rid, "rounds": [1]}], "systems": sy}


def _run(d):
    return {"cluster_settings": C.cluster_settings(d), "benchmark_settings": C.benchmark_settings(d),
            "cluster_settings_in_report": isinstance(d["systems"].get("os_cluster_settings"), dict)}


NEW = {"recorded_by": cs.NEW, "settings": {
    "search.concurrent.max_slice_count": {"value": "16", "source": "persistent"},
    "analytics.shard_bucket_oversampling_factor": {"value": "1.5", "source": "default"},
    "plugins.ppl.join.subsearch_maxout": {"value": "50000", "source": "default"},
    "plugins.query.size_limit": {"value": "10000", "source": "default"},
    "analytics.query.distributed_engine": {"value": "true", "source": "persistent"}}}


# ------------------------------------------------------------------ D-286 the runs' own schema files

def test_the_merged_report_carries_what_its_runs_recorded(tmp_path):
    a, b = tmp_path / "stk-a", tmp_path / "stk-b"
    for r in (a, b):
        _write(r / "versions.lock.json", {"schema_files": dict(OTHER, **{C.PIN_FILE: PIN})})
    infos = [schemas._info(str(r), str(ROOT)) for r in (a, b)]
    rs = schemas.run_schema_files(infos)
    assert rs["agree"] and rs["files"][C.PIN_FILE] == PIN and set(rs["by_run"]) == {"stk-a", "stk-b"}
    _write(b / "versions.lock.json", {"schema_files": OTHER})
    rs = schemas.run_schema_files([schemas._info(str(r), str(ROOT)) for r in (a, b)])
    assert not rs["agree"] and rs["files"] is None and C.PIN_FILE not in rs["by_run"]["stk-b"]
    _write(b / "versions.lock.json", {})
    assert schemas.run_schema_files([schemas._info(str(b), str(ROOT))])["by_run"] == {"stk-b": None}


def test_a_report_rebuilt_by_a_tree_without_the_settings_file_still_reads_8_set_by_the_benchmark(tmp_path):
    """The real case: a flv1 merged report rebuilt by a tree without opensearch/cluster-settings.json (D-270) said
    "none" for runs that set 8; the runs' own versions.lock.json decides now."""
    run = tmp_path / "p0x-flv1-os39-m"
    _write(run / "versions.lock.json", {"schema_files": dict(OTHER, **{C.PIN_FILE: PIN})})
    _old_g14(run)
    rec = cs.run_record(str(run))
    assert rec["recorded_by"] == cs.OLD and "`recorded`" in rec["read_from"]
    d = _doc(run.name, {"run_schema_files": schemas.run_schema_files([schemas._info(str(run), str(ROOT))]),
                        "build_tree_schema_files": OTHER}, rec)
    b = C.benchmark_settings(d)
    assert b["set"] == {"search.concurrent.max_slice_count": {"value": 8, "source": "persistent"}}
    assert b["source"] == C.RUNS_SRC and "; from the tree" not in b["text"]
    # G-14 read 8 persistent too: the cell names it as the benchmark's own, and compares on the reading
    assert C.cluster_settings_cell(_run(d), "search.concurrent.max_slice_count") == (BY, "8 (persistent)")


def test_rounds_that_recorded_different_files_are_named_each():
    d = _doc("r", {"run_schema_files": {"by_run": {"r1": dict(OTHER, **{C.PIN_FILE: PIN}), "r2": OTHER}}})
    b = C.benchmark_settings(d)
    assert b["set"] is None and b["text"].startswith("differs between its rounds: r1: search.concurrent")
    assert "r2: none (its code tree has no cluster-settings file" in b["text"]
    assert C.benchmark_settings(_doc("r", {"run_schema_files": {"by_run": {"r1": None}}}))["recorded"] is False


def test_a_report_built_before_d286_falls_back_to_its_build_tree_and_says_so():
    # the six flv1 inputs: built by a tree that still had the file, no G-14 reading kept
    old = C.benchmark_settings(_doc("f", {"schema_files": dict(OTHER, **{C.PIN_FILE: PIN})}, keep_cs=False))
    assert old["set"]["search.concurrent.max_slice_count"]["value"] == 8 and old["source"] == C.TREE_SRC
    assert old["text"].endswith("; from the tree that built its merged report (built before D-286)")
    # rebuilt before D-286 by a tree without the file: the build tree proves nothing about the runs
    nf = C.benchmark_settings(_doc("f", {"schema_files": OTHER}, {"recorded_by": cs.OLD, "settings": {}}))
    assert nf["recorded"] is False and nf["set"] is None and "names only the schema files of the tree" in nf["text"]
    # ... unless its G-14 record is of the D-271 form, which came with the code that removed the file
    p1 = C.benchmark_settings(_doc("p", {"schema_files": OTHER}, NEW))
    assert p1["set"] == {} and p1["text"].startswith("none (its code tree has no cluster-settings file, D-270")
    assert p1["source"] == C.FORM_SRC


# ------------------------------------------------------------------ D-287 old-form readings in the comparison

def test_the_split_counts_old_form_readings_as_known(tmp_path):
    run = tmp_path / "f"
    _old_g14(run)
    flv = _run(_doc("f", {"run_schema_files": {"by_run": {"f": {C.PIN_FILE: PIN}}}}, cs.run_record(str(run))))
    p1 = _run(_doc("p", {"run_schema_files": {"by_run": {"p": OTHER}}}, NEW))
    runs = [p1, flv, flv, flv]
    rows = {x["key"]: x for x in C.cluster_settings_diff(runs)}
    ms = rows["search.concurrent.max_slice_count"]
    assert ms["values"] == ["16 (persistent)"] + [BY] * 3 and ms["differs"] and ms["known"] == 4
    # the three G-14 read on every campaign are known and equal: not a row (D-271), listed with their value
    assert C.cluster_settings_same(runs) == [
        {"key": "analytics.shard_bucket_oversampling_factor", "value": "1.5 (default)"},
        {"key": "plugins.ppl.join.subsearch_maxout", "value": "50000 (default)"},
        {"key": "plugins.query.size_limit", "value": "10000 (default)"}]
    assert "plugins.query.size_limit" not in rows and rows["analytics.query.distributed_engine"]["one_only"]
    assert rows["analytics.query.distributed_engine"]["values"][1] == "not recorded"     # read four settings only
    assert [sum(1 for x in rows.values() if x["differs"]), sum(1 for x in rows.values() if x["one_only"])] == [
        1, len(rows) - 1]
    # known for two of three campaigns and equal: a row, marked the same
    two = {x["key"]: x for x in C.cluster_settings_diff([p1, p1, _run(_doc("x", {}, keep_cs=False))])}
    assert two["plugins.query.size_limit"]["same"] and two["plugins.query.size_limit"]["known"] == 2
    assert C.cluster_settings_same([p1]) == []


def test_a_merged_report_without_any_reading_does_not_say_the_run_lacks_it():
    flv = _run(_doc("f", {"schema_files": {C.PIN_FILE: PIN}}, keep_cs=False))          # built before D-271
    p1 = _run(_doc("p", {"run_schema_files": {"by_run": {"p": OTHER}}}, NEW))
    rows = {x["key"]: x for x in C.cluster_settings_diff([p1, flv])}
    assert rows["plugins.query.size_limit"]["values"] == ["10000 (default)", C.NOT_IN_REPORT]
    assert rows["plugins.query.size_limit"]["one_only"]
    assert rows["search.concurrent.max_slice_count"]["values"] == ["16 (persistent)", BY]
    assert C.NOT_IN_REPORT == "not in this merged report (built before D-271)"


def test_the_view_states_the_new_rules():
    js = (ROOT / "mission-control" / "src" / "compare-view.js").read_text()
    assert "a campaign without that reading (a run before D-271) shows the value the benchmark set" not in js
    assert "the same on every campaign that has a value" in js and "not in this merged report (built before D-271)" in js
    assert "the same on every campaign, not listed" in js and "cluster_settings_same" in js
    assert "Load errors (every one the clients recorded, D-283)" not in js
    assert "Load errors of the scored attempt" in js and "Attempt row of the campaign" in js
    ts = (ROOT / "mission-control" / "src" / "compare.ts").read_text()
    assert "run_schema_files" in ts and "cluster_settings_in_report" in ts and "clusterSettingsSame" in ts


# ------------------------------------------------------------------ D-289 the run's own re-send rule

def _worker(d: pathlib.Path, per_file) -> None:
    _write(d / "load" / "client-cli-a" / "worker.json", {"system": "os", "files": len(per_file), "per_file": per_file})


def test_the_rule_comes_from_the_loaders_own_records(tmp_path):
    new, old, none = tmp_path / "n", tmp_path / "o", tmp_path / "x"
    _worker(new, [{"file": "a", "bulks_resent_502": 0, "bulks_resent_no_response": 0}])
    _worker(old, [{"file": "a", "bulks_resent_502": 1}, {"error": "aborted"}])
    (none / "load").mkdir(parents=True)
    assert loaderrors.resend_rule(str(new / "load")) == loaderrors.RULE_D278
    assert loaderrors.resend_rule(str(old / "load")) == loaderrors.RULE_D176
    assert loaderrors.resend_rule(str(none / "load")) is None


def test_the_intro_states_the_rule_the_load_followed():
    one = lambda rule: {("os", 1): {"resend_rule": rule}, ("ch", 1): {"resend_rule": None}}
    assert CT._resend_rule_text(one(loaderrors.RULE_D278)) == CT.NEW_RULE + "."
    old = CT._resend_rule_text(one(loaderrors.RULE_D176))
    assert old.startswith(CT.OLD_RULE) and "a bulk without a response, stop the load" in old
    assert "per D-278 also" not in old and "count no re-sent bulk without a response" in old
    assert "the rule of the code that built this report" in CT._resend_rule_text(one(None))
    mixed = CT._resend_rule_text({("os", 1): {"resend_rule": loaderrors.RULE_D176},
                                  ("os", 2): {"resend_rule": loaderrors.RULE_D278}})
    assert mixed.startswith("round 2 (OpenSearch): per D-278") and "round 1 (OpenSearch, a loader before D-278" in mixed


# ------------------------------------------------------------------ D-290 a missing side is "absent"

def test_a_mismatch_side_without_a_value_reads_absent():
    assert envinfo._side(None) == "absent" and envinfo._side("object") == "object"
    src = (ROOT / "harness" / "obench" / "report" / "envinfo.py").read_text()
    assert src.count("_side(a), _side(b)") == 4 and "live %s\" % (k, a, b)" not in src

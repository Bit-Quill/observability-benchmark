# SPDX-License-Identifier: Apache-2.0
"""D-415, D-416: the general-engine OpenSearch system (OS-GEN) of a three-system stack: the second domain beside a
stack's own (obench.osgen), the job switch to it (campaign engine `job_env`, `params.os_domain: gen`), the OS-GEN
index layouts (obench.genlayout), the OpenSearch-only load plans and the two three-system campaign specs."""
import copy
import json
from pathlib import Path

import pytest
import yaml

from obench import env as envmod, genlayout, osgen, oslayout, osspans, w2schema
from obench.campaign import engine as eng_mod
from obench.campaign.spec import load_spec
from obench.plan import read_doc

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ layouts (D-416)
def test_committed_gen_layouts_are_the_derivation_of_the_optimized_ones():
    assert genlayout.check() == []


def _leaves(node, pre=""):
    out = {}
    for k, v in ((node or {}).get("properties") or {}).items():
        p = pre + k
        if isinstance(v, dict) and v.get("properties"):
            out.update(_leaves(v, p + "."))
        out[p] = {kk: vv for kk, vv in v.items() if kk not in ("properties", "index")}
    return out


@pytest.mark.parametrize("target", ["logs", "spans", "w2"])
def test_a_gen_layout_keeps_every_field_type_analyzer_and_sort_and_indexes_every_field(target):
    src = genlayout.source_bodies()[target]
    gen = genlayout.file_body(target)
    assert _leaves(gen["mappings"]) == _leaves(src["mappings"])
    assert '"index": false' not in json.dumps(gen)
    assert gen["mappings"].get("dynamic_templates") is None or all(
        "index" not in list(t.values())[0].get("mapping", {}) for t in gen["mappings"]["dynamic_templates"])
    assert not [k for k in gen["settings"] if k.startswith(genlayout.DROP_SETTING_PREFIXES)]
    keep = {k: v for k, v in src["settings"].items() if not k.startswith(genlayout.DROP_SETTING_PREFIXES)}
    assert gen["settings"] == keep
    assert gen["settings"]["index.codec"] == "best_compression"
    assert gen["settings"]["index.number_of_shards"] == 6 and gen["settings"]["index.number_of_replicas"] == 0


def test_the_layouts_select_the_gen_files_and_leave_the_others_unchanged():
    e = {"os_logs_layout": {"layout": "ch-exact-gen", "name": "obench-logs-r1"},
         "os_spans_layout": {"layout": "improved-gen", "name": "obench-spans-i1"}}
    assert oslayout.is_chexact(e) and not oslayout.has_attr_pipeline(e) and oslayout.name_of(e) == "obench-logs-r1"
    assert oslayout.chexact_body("obench-logs-r1", "ch-exact-gen") == genlayout.file_body("logs", "obench-logs-r1")
    assert osspans.is_improved(e) and not osspans.has_pipeline(e) and osspans.spans_name(e) == "obench-spans-i1"
    assert osspans.body("obench-spans-i1", "improved-gen") == genlayout.file_body("spans", "obench-spans-i1")
    assert w2schema.layout({"os_w2_layout": "gen"}) == "gen" and w2schema.layout({}) == "default"
    assert w2schema.os_body(layout_="gen") == genlayout.file_body("w2")
    # the Optimized layouts read the same files as before
    np_ = json.loads((ROOT / "schemas/opensearch/chexact/obench-logs-chexact-np-index.json").read_text())
    assert oslayout.chexact_body("x", "ch-exact-np") == np_
    with pytest.raises(ValueError):
        w2schema.layout({"os_w2_layout": "other"})


def test_the_loader_creates_the_gen_bodies_with_the_cache_policy_and_no_pipeline():
    os_bulk = pytest.importorskip("obench.loaders.os_bulk")
    e = {"os_logs_layout": {"layout": "ch-exact-gen", "name": "obench-logs-r1"},
         "os_spans_layout": {"layout": "improved-gen", "name": "obench-spans-i1"}, "os_index_caches": "off"}
    for t in ("logs", "spans"):
        b = os_bulk.index_body(e, t)
        assert not [k for k in b["settings"] if k.startswith(genlayout.DROP_SETTING_PREFIXES)]
        assert b["settings"]["index.requests.cache.enable"] is False and os_bulk.runs_no_pipeline(e, t)
    w = os_bulk.index_body({"workload": "w2", "os_w2_layout": "gen", "os_index_caches": "off"}, "w2")
    assert "index.parquet.compression_type" not in w["settings"] and w["mappings"] == genlayout.file_body("w2")["mappings"]
    assert os_bulk.index_body({"workload": "w2"}, "w2") == os_bulk.index_body({"workload": "w2", "os_w2_layout": "default"}, "w2")


# ------------------------------------------------------------------ the second domain (D-415)
def _stack_env():
    return {"run_id": "p1x", "account": "111122223333", "region": "eu-west-1", "bucket": "b", "data_bucket": "d",
            "owner": "o", "ttl": "2027-02-15T00:00:00Z",
            "os": {"domain": "obench-p1x", "role_arn": "arn:aws:iam::111122223333:role/obench-p1x-host", "replicas": 0},
            "ch": {"secret_arn": "arn:aws:secretsmanager:eu-west-1:111122223333:secret:s"}}


def test_host_policy_is_unchanged_without_a_gen_domain_and_adds_it_with_one():
    e = _stack_env()
    p = envmod.host_policy(e)
    assert p["Statement"][0]["Resource"] == ["arn:aws:es:eu-west-1:111122223333:domain/obench-p1x",
                                             "arn:aws:es:eu-west-1:111122223333:domain/obench-p1x/*"]
    assert p["Statement"][1]["Resource"] == "arn:aws:es:eu-west-1:111122223333:domain/obench-p1x"
    e["os_gen"] = {"domain": "obench-p1xg"}
    q = envmod.host_policy(e)
    assert "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg/*" in q["Statement"][0]["Resource"]
    assert q["Statement"][1]["Resource"][1] == "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg"
    assert q["Statement"][2:] == p["Statement"][2:]


def _status(name, mode="OPTIMIZED"):
    return {"DomainName": name, "EngineVersion": "OpenSearch_3.9", "EngineMode": mode, "UseCase": "OBSERVABILITY",
            "ClusterConfig": {"InstanceType": "or2.4xlarge.search", "InstanceCount": 3, "DedicatedMasterEnabled": True,
                              "DedicatedMasterType": "m7g.large.search", "DedicatedMasterCount": 3},
            "EBSOptions": {"VolumeType": "gp3", "VolumeSize": 1000, "Iops": 9000, "Throughput": 1000},
            "VPCOptions": {"SubnetIds": ["subnet-1"], "SecurityGroupIds": ["sg-1"], "AvailabilityZones": ["eu-west-1a"]},
            "DomainEndpointOptions": {"TLSSecurityPolicy": "Policy-Min-TLS-1-2-PFS-2023-10"},
            "AdvancedOptions": {"rest.action.multi.allow_explicit_index": "true"},
            "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_9_R20261119-P2"}}


def test_the_gen_domain_copies_the_stack_domain_except_name_and_engine_mode():
    a = osgen.create_args(_stack_env(), _status("obench-p1x"), "obench-p1xg")
    kv = dict(zip(a[2::2], a[3::2]))
    assert kv["--domain-name"] == "obench-p1xg" and kv["--engine-mode"] == "GENERAL"
    assert kv["--engine-version"] == "OpenSearch_3.9" and kv["--use-case"] == "OBSERVABILITY"
    cc = json.loads(kv["--cluster-config"])
    assert (cc["InstanceType"], cc["InstanceCount"], cc["DedicatedMasterType"], cc["DedicatedMasterCount"]) == (
        "or2.4xlarge.search", 3, "m7g.large.search", 3)
    assert json.loads(kv["--ebs-options"])["Iops"] == 9000
    assert json.loads(kv["--vpc-options"]) == {"SubnetIds": ["subnet-1"], "SecurityGroupIds": ["sg-1"]}
    assert kv["--software-update-options"] == "AutoSoftwareUpdateEnabled=false"
    ap = json.loads(kv["--access-policies"])
    assert ap["Statement"][0]["Principal"]["AWS"].endswith("role/obench-p1x-host")
    assert ap["Statement"][0]["Resource"].endswith("domain/obench-p1xg/*")


def test_os_record_of_the_gen_domain():
    ds = dict(_status("obench-p1xg", "GENERAL"), Endpoints={"vpc": "vpc-obench-p1xg.example"}, ARN="arn:x")
    r = osgen.os_record(_stack_env(), ds)
    assert r["domain"] == "obench-p1xg" and r["engine_mode"] == "GENERAL"
    assert r["endpoint"] == "https://vpc-obench-p1xg.example" and r["domain_config"]["engine_mode"] == "GENERAL"


class _Job:
    def __init__(self, params):
        self.id, self.params = "j", params


def test_job_env_names_the_jobs_domain():
    e = _stack_env()
    assert eng_mod.job_env(_Job({}), e) is e
    with pytest.raises(ValueError):
        eng_mod.job_env(_Job({"os_domain": "gen"}), e)          # no gen domain on the stack
    e["os_gen"] = {"domain": "obench-p1xg", "endpoint": "https://g", "engine_mode": "GENERAL"}
    g = eng_mod.job_env(_Job({"os_domain": "gen"}), e)
    assert g["os"]["domain"] == "obench-p1xg" and e["os"]["domain"] == "obench-p1x"
    assert eng_mod.job_env(_Job({"os_domain": "own"}), e)["os"]["domain"] == "obench-p1x"
    with pytest.raises(ValueError):
        eng_mod.job_env(_Job({"os_domain": "other"}), e)


# ------------------------------------------------------------------ plans and specs (D-415)
@pytest.mark.parametrize("gen,base", [("p1-gen1-os-XS", "p1-np2-full-XS"), ("p1-gen1-os-S", "p1-np2-full-S"),
                                      ("p1-gen1-os-M", "p1-np2-full-M"), ("w2-gen-XS", "w2-XS"),
                                      ("w2-gen-S", "w2-S"), ("w2-gen-M", "w2-M")])
def test_a_gen_plan_is_its_base_with_an_opensearch_only_load(gen, base):
    a, b = read_doc(str(ROOT / "plans" / (gen + ".yaml"))), read_doc(str(ROOT / "plans" / (base + ".yaml")))
    assert [t["id"] for t in a["tests"]] == [t["id"] for t in b["tests"]]
    assert {k: v for k, v in a.items() if k not in ("tests", "name")} == \
        {k: v for k, v in b.items() if k not in ("tests", "name")}
    for x, y in zip(a["tests"], b["tests"]):
        if x["id"] != "TC-ING-01":
            assert x == y
            continue
        assert x["systems"] == ["os"] and set(x["params"]["targets"]) == {"os"}
        assert x["params"]["targets"]["os"] == y["params"]["targets"]["os"]
        assert {k: v for k, v in x["params"].items() if k != "targets"} == \
            {k: v for k, v in y["params"].items() if k != "targets"}


@pytest.mark.parametrize("gen,pub", [("p1-os39-gen1", "p1-os39-np2"), ("p1-os39-gen1-w2", "p1-os39-np2-w2")])
def test_each_stack_runs_the_published_job_then_its_gen_job(gen, pub):
    s, p = load_spec(str(ROOT / "campaigns" / (gen + ".yaml"))), load_spec(str(ROOT / "campaigns" / (pub + ".yaml")))
    assert {k: v for k, v in s.doc.items() if k not in ("name", "jobs", "estimate_h")} == \
        {k: v for k, v in p.doc.items() if k not in ("name", "jobs", "estimate_h")}
    by = {j.id: j for j in s.jobs}
    assert len(s.jobs) == 2 * len(p.jobs)
    for pj in p.jobs:
        j1, j2 = by[pj.id.replace("p1-np2", "p1-gen1")], by[pj.id.replace("p1-np2", "p1-gen1") + "-gen"]
        assert (j1.stack, j1.plan, j1.loader_from, j1.estimate_h) == (pj.stack, pj.plan, pj.loader_from, pj.estimate_h)
        assert j1.run_needs == [x.replace("p1-np2", "p1-gen1") for x in pj.run_needs] and not j1.needs
        pp = {k: v for k, v in pj.params.items() if k not in ("os_label", "run_signal")}
        assert {k: v for k, v in j1.params.items() if k not in ("os_label", "run_signal")} == pp
        assert "Optimized engine" in j1.params["os_label"] and j1.params.get("os_domain") is None
        assert j2.stack == j1.stack and j2.needs == [j1.id] and not j2.run_needs and not j2.teardown
        assert j2.params["os_domain"] == "gen" and "general engine" in j2.params["os_label"]
        g = pj.params.get("report_group") or pj.params["tiers"][0]
        assert j2.params["report_group"] == g + "-GEN"
        for k in ("tiers", "workload", "os_index_caches", "ch_query_settings", "os_expect_cluster_settings"):
            assert j2.params.get(k) == j1.params.get(k)
        if j2.params.get("workload") == "w2":
            assert j2.params["os_w2_layout"] == "gen" and j2.plan == pj.plan.replace("w2-", "w2-gen-")
        else:
            assert j2.params["os_logs_layout"] == {"layout": "ch-exact-gen", "name": pj.params["os_logs_layout"]["name"]}
            assert j2.params["os_spans_layout"] == {"layout": "improved-gen",
                                                    "name": pj.params["os_spans_layout"]["name"]}
            assert j2.plan == pj.plan.replace("p1-np2-full-", "p1-gen1-os-")


# ------------------------------------------------------------------ the engine on a fake stack
def test_the_engine_runs_job_2_on_the_gen_domain_and_job_1_on_its_own(tmp_path):
    from tests.test_campaign import FakeEngine, fake_env
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {s: {"run_id": "r" + s.lower(), "account": "a", "existing": True} for s in ("WX", "WS", "WM")}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    for s in ("WX", "WS", "WM"):
        e = fake_env("r" + s.lower())
        e["os"]["engine_mode"] = "OPTIMIZED"
        e["ch"]["tag"] = "v26.10.5.57-stable"
        e["os_gen"] = dict(copy.deepcopy(e["os"]), domain=e["os"]["domain"] + "g", engine_mode="GENERAL",
                           endpoint="https://gen")
        p = home / "stacks" / e["run_id"] / "env.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(e))
    eng = FakeEngine(str(ROOT / "campaigns" / "p1-os39-gen1-w2.yaml"), str(bp), log=lambda m: None)
    eng.sso = "OpenSearch_3_9_R20261119-P2"
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    described = []
    real_aws = eng.aws

    def aws(k):
        c = real_aws(k)

        def call(*a, **kw):
            if a[:2] == ("opensearch", "describe-domain"):
                described.append(a[3])
                r = c(*a, **kw)
                r["DomainStatus"]["EngineVersion"] = "OpenSearch_3.9"
                r["DomainStatus"]["VPCOptions"] = {"AvailabilityZones": ["us-west-2a"]}
                return r
            return c(*a, **kw)
        call.must = call
        call.exists = call
        return call
    eng.aws = aws
    eng.stack_az = lambda run: "usw2-az2"
    j1, j2 = eng.spec.job("p1-gen1-w2-xs"), eng.spec.job("p1-gen1-w2-xs-gen")
    for _ in range(6):
        eng.step(j1)
        eng.step(j2)
    js1 = eng.state["jobs"][j1.id]
    assert js1["phase"] == "running", json.dumps([js1.get("history"), eng.state["events"][-3:]])[:3000]
    assert eng.state["jobs"][j2.id]["phase"] == "pending"            # waits for job 1 (`needs`)
    w1 = [c for c in eng.ssh_log if "env-run.json" in c and "obench-rwx" in c]
    assert w1 and '"domain": "obench-rwx"' in w1[-1] and "obench-rwxg" not in w1[-1]
    assert set(described) == {"obench-rwx"}
    eng.state["jobs"][j1.id]["phase"] = "done"
    eng.ssh_log.clear()
    described.clear()
    for _ in range(6):
        eng.step(j2)
    assert eng.state["jobs"][j2.id]["phase"] == "running"
    assert set(described) == {"obench-rwxg"}
    w2 = [c for c in eng.ssh_log if "env-run.json" in c and "obench-rwxg" in c]
    assert w2 and '"engine_mode": "GENERAL"' in w2[-1] and '"os_w2_layout": "gen"' in w2[-1]
    sh = (home / "stacks" / "rwx" / "run-p1-gen1-w2-xs-gen.sh").read_text()
    assert "--plan ../plans/w2-gen-XS.yaml" in sh


def test_a_restart_of_a_gen_job_drops_only_the_opensearch_targets(monkeypatch):
    from obench.campaign import dropattempt
    from obench.loaders import ch_insert
    os_bulk = pytest.importorskip("obench.loaders.os_bulk")
    calls = []
    monkeypatch.setattr(os_bulk.OsLoader, "drop", lambda self, e, t: calls.append(("os", t)) or {"status": 404,
                                                                                                  "index": t})
    monkeypatch.setattr(ch_insert.ChLoader, "drop", lambda self, e: calls.append(("ch", None)) or {"status": 200})
    monkeypatch.setattr(dropattempt, "names_of", lambda env, run, rnd: [{"os_logs": "l", "os_spans": "s"}])
    r = dropattempt.drop({}, "x", 1, "os")
    assert calls == [("os", "logs"), ("os", "spans")] and r["dropped"][0]["ch"] is None
    calls.clear()
    dropattempt.drop({}, "x", 1)
    assert ("ch", None) in calls
    assert "--round {round}{systems} " in eng_mod.ABORT_SCRIPT


def test_the_report_side_layout_files_and_texts_cover_the_gen_layouts():
    from obench.report import chexact, concise
    assert oslayout.index_file("ch-exact-np") == "chexact/obench-logs-chexact-np-index.json"
    assert oslayout.index_file("ch-exact-gen") == "gen/obench-logs-gen-index.json"
    assert osspans.index_file("improved-np") == "improved/obench-spans-improved-np-index.json"
    assert osspans.index_file("improved-gen") == "gen/obench-spans-gen-index.json"
    for f in (oslayout.index_file("ch-exact-gen"), osspans.index_file("improved-gen"),
              concise.LOGS_LAYOUT_FILES["ch-exact-gen"], concise.SPANS_LAYOUT_FILES["improved-gen"]):
        assert (ROOT / "schemas" / "opensearch" / f).exists()
    for t in (oslayout.GEN_FAIRNESS, oslayout.GEN_SEARCH_TEXT, osspans.GEN_FAIRNESS):
        assert "index: false" not in t and "Parquet column" not in t
    g = chexact.html(False, "ch-exact-gen") + chexact.spans_html(False, "improved-gen")
    assert "OS-GEN" in g and "gen/obench-logs-gen-index.json" in g
    assert chexact.html(False, "ch-exact-np") != chexact.html(False, "ch-exact-gen")


def test_the_gen_schema_files_belong_to_gen_runs_only():
    from obench.report import schemas
    base = [n for n, _ in schemas.schema_files(str(ROOT))]
    assert not [n for n in base if n.startswith(schemas.GEN_PREFIX)]
    w1 = [n for n, _ in schemas.schema_files(str(ROOT), gen=True)]
    assert sorted(set(w1) - set(base)) == ["opensearch/gen/obench-logs-gen-index.json",
                                           "opensearch/gen/obench-spans-gen-index.json"]
    w2 = [n for n, _ in schemas.schema_files(str(ROOT), "w2", gen=True)]
    assert sorted(set(w2) - {n for n, _ in schemas.schema_files(str(ROOT), "w2")}) == [
        "opensearch/gen/obench-w2-gen-index.json"]
    assert schemas.is_gen({"os_logs_layout": {"layout": "ch-exact-gen"}}) and schemas.is_gen({"os_w2_layout": "gen"})
    assert not schemas.is_gen({"os_logs_layout": {"layout": "ch-exact-np"}})
    assert schemas.lock_gen({"schema_files": {"opensearch/gen/obench-w2-gen-index.json": "x"}})


def test_a_label_relabel_keeps_quoted_decision_rows():
    from obench.report import extos
    dec = ('<section class="xe" id="ex-D-02" data-kind="Decision" data-x="1"><p>OS-OPT is managed OpenSearch_3.7'
           '</p></section>')
    t = "<p>OS-OPT 12 ms</p>" + dec + "<p>OS-OPT again</p>"
    out = extos.relabel(t, "OS 3.9 general engine", external=False)
    assert out == "<p>OS 3.9 general engine 12 ms</p>" + dec + "<p>OS 3.9 general engine again</p>"
    assert extos.relabel(t, None) == t

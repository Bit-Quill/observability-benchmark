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


# ------------------------------------------------------------------ D-420: the row check on a general-engine domain
class _R:
    def __init__(self, ok, rows=None, columns=None, http_status=200, error=None):
        self.ok, self.rows, self.columns, self.http_status, self.error = ok, rows, columns, http_status, error


class _GenOs:
    """Rows of a spans index (trace id, timestamp ms, status, duration); answers the GEN row check's statements and
    refuses (as the engine does past its limits) any whole-index trace-id or totals statement."""

    def __init__(self, rows, partial_over=None):
        # D-440: a totals or groups reading over more than `partial_over` rows answers HTTP 200 with half of them,
        # as a general-engine search past its time limit does
        self.rows, self.sent, self.partial_over = rows, [], partial_over

    def execute(self, text, timeout_s=None, query_id=None):
        import datetime as dt
        import re
        self.sent.append(text)
        rows = self.rows
        w = re.search(r"where timestamp >= '([^']+)' and timestamp < '([^']+)'", text)
        if w:
            a, b = (int(dt.datetime.strptime(x, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
                    for x in w.groups())
            rows = [r for r in rows if a <= r[1] < b]
        p = re.search(r"like\(trace_id, '([0-9a-f]+)%'\)", text)
        if "stats count() as c by trace_id" in text:
            if not p:
                return _R(False, http_status=None, error="connection: Remote end closed connection")
            sel = [r for r in rows if r[0] and r[0].lower().startswith(p.group(1))]
            return _R(True, [[len({r[0] for r in sel}), len(sel)]], ["n", "rows"])
        if "where trace_id != '' | stats count() as rows" in text:
            return _R(True, [[len([r for r in rows if r[0]])]], ["rows"])
        if w and text.endswith("' | stats count() as rows"):         # D-440: a window's plain count
            return _R(True, [[len(rows)]], ["rows"])
        if self.partial_over is not None and len(rows) > self.partial_over and (
                "eval d = duration_ns" in text or "by span(timestamp, 1d)" in text):
            rows = rows[: len(rows) // 2]
        if "eval d = duration_ns" in text:
            if not w:
                return _R(False, http_status=429, error="HTTP 429: the background task failed or interrupted")

            def ts(ms):
                return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            return _R(True, [[len(rows), ts(min(r[1] for r in rows)) if rows else None,
                              ts(max(r[1] for r in rows)) if rows else None,
                              sum(r[3] % 1000003 for r in rows), 0]],
                      ["rows", "tmin", "tmax", "duration_mod_p", "http_route"])
        if "stats count() as rows, min(timestamp) as tmin, max(timestamp) as tmax" in text:
            def ts(ms):
                return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            return _R(True, [[len(rows), ts(min(r[1] for r in rows)), ts(max(r[1] for r in rows))]],
                      ["rows", "tmin", "tmax"])
        if "by span(timestamp, 1d)" in text:
            from collections import Counter
            c = Counter((dt.datetime.fromtimestamp(r[1] / 1000, dt.timezone.utc).strftime("%Y-%m-%d"), r[2])
                        for r in rows)
            return _R(True, [[n, d + " 00:00:00", "svc", s] for (d, s), n in c.items()],
                      ["n", "day", "service_name", "status_code"])
        raise AssertionError("unexpected statement: " + text)


def _gen_rows(k=5000, seed=5):
    import random
    rnd = random.Random(seed)
    t0 = 1767225600000
    ids = ["%032x" % rnd.getrandbits(128) for _ in range(k // 3)]
    return [(rnd.choice(ids) if rnd.random() > 0.02 else "", t0 + rnd.randrange(0, 7 * 86400 * 1000),
             rnd.choice(["Ok", "Error"]), rnd.randrange(10 ** 9)) for _ in range(k)]


def test_a_general_engine_row_check_reads_windows_and_prefix_partitions(monkeypatch):
    from obench import rowcheck
    rows = _gen_rows()
    be = _GenOs(rows)
    monkeypatch.setattr(rowcheck, "GEN_PART_ROWS", 300)
    got = rowcheck.read_os({"os": {"engine_mode": "GENERAL"}}, "ix", "spans", backend=be)
    tr = [r for r in rows if r[0]]
    assert got["totals"]["rows"] == len(rows) and got["totals"]["trace_ids"] == len({r[0] for r in tr})
    assert got["totals"]["duration_mod_p"] == sum(r[3] % 1000003 for r in rows)
    assert got["totals"]["ts_min_ms"] == min(r[1] for r in rows) and got["totals"]["ts_max_ms"] == max(r[1] for r in rows)
    assert got["totals_read"]["windows"] >= 7 * 24 and got["trace_ids_read"]["depth"] == 2
    assert not [t for t in be.sent if "substring(" in t]
    # an OPTIMIZED domain is read as before: the whole-index statements (refused here)
    with pytest.raises(rowcheck.RowCheckUnreadable):
        rowcheck.read_os({"os": {"engine_mode": "OPTIMIZED"}}, "ix", "spans", backend=_GenOs(rows))


def test_gen_depth_and_window_statements():
    from obench import rowcheck
    assert rowcheck.gen_depth(5_000_000) == 1 and rowcheck.gen_depth(93_000_000) == 2
    assert rowcheck.gen_depth(930_000_000) == 3 and rowcheck.gen_depth(10 ** 12) == rowcheck.MAX_PREFIX
    q = rowcheck.os_ppl("obench-logs-r1", "logs")["totals"]
    w = rowcheck.os_window(q, "logs", "2026-01-01 00:00:00", "2026-01-01 01:00:00")
    assert w.startswith("source=obench-logs-r1 | where `@timestamp` >= '2026-01-01 00:00:00' and `@timestamp` < "
                        "'2026-01-01 01:00:00' | eval acc")
    assert rowcheck.is_gen({"os": {"engine_mode": "GENERAL"}}) and not rowcheck.is_gen({"os": {}})


def test_d440_a_reading_that_misses_rows_is_read_again_in_smaller_windows(monkeypatch):
    from obench import rowcheck
    rows = _gen_rows(k=20000)
    monkeypatch.setattr(rowcheck, "GEN_PART_ROWS", 3000)
    be = _GenOs(rows, partial_over=100)        # an hour holds ~119 rows: most hourly readings answer half
    got = rowcheck.read_os({"os": {"engine_mode": "GENERAL"}}, "ix", "spans", backend=be)
    assert got["totals"]["rows"] == len(rows)
    assert got["totals"]["duration_mod_p"] == sum(r[3] % 1000003 for r in rows)
    tr = got["totals_read"]
    assert tr["split"] and all(x["rows_read"] < x["rows"] for x in tr["split"])
    # the whole-index groups reading answered half: read again per window and complete
    assert tr["groups_whole_index"] == len(rows) // 2 and tr["groups_read"]["split"]
    assert sum(got["groups"].values()) == len(rows)
    # a window still short at the smallest size is unreadable, never a wrong value
    with pytest.raises(rowcheck.RowCheckUnreadable, match="its reading"):
        rowcheck.read_os({"os": {"engine_mode": "GENERAL"}}, "ix", "spans", backend=_GenOs(rows, partial_over=0))


# ------------------------------------------------------------------ several general-engine domains (D-452)
def test_d452_host_policy_covers_every_gen_domain():
    e = _stack_env()
    e["os_gen"] = {"domain": "obench-p1xg"}
    e["os_gen8"] = {"domain": "obench-p1xg8"}
    e["os_genx"] = {}                                   # names no domain: not covered
    q = envmod.host_policy(e)
    res = q["Statement"][0]["Resource"]
    assert res[2:] == ["arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg",
                       "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg/*",
                       "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg8",
                       "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg8/*"]
    assert q["Statement"][1]["Resource"][1:] == ["arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg",
                                                 "arn:aws:es:eu-west-1:111122223333:domain/obench-p1xg8"]


def test_d452_a_gen_domain_of_another_data_node_type():
    e = _stack_env()
    src = _status("obench-p1x")
    a = osgen.create_args(e, src, "obench-p1xg8", instance_type="r8g.4xlarge.search")
    b = osgen.create_args(e, src, "obench-p1xg8")
    cc_a = json.loads(a[a.index("--cluster-config") + 1])
    cc_b = json.loads(b[b.index("--cluster-config") + 1])
    assert cc_a["InstanceType"] == "r8g.4xlarge.search"
    assert cc_b["InstanceType"] == src["ClusterConfig"]["InstanceType"]
    assert {k: v for k, v in cc_a.items() if k != "InstanceType"} == {k: v for k, v in cc_b.items()
                                                                       if k != "InstanceType"}
    assert [x for x in a if x != a[a.index("--cluster-config") + 1]] == \
        [x for x in b if x != b[b.index("--cluster-config") + 1]]


def test_d452_create_refuses_a_bad_key_and_an_existing_domain_of_another_type(tmp_path):
    with pytest.raises(SystemExit, match="os_gen followed by"):
        osgen.create(str(tmp_path / "env.json"), None, key="os_other")
    p = tmp_path / "env.json"
    p.write_text(json.dumps(_stack_env()))

    class Fake:
        profile, region, log, dry_run, calls = None, "eu-west-1", None, False, []

        def __init__(self, *a, **k):
            pass

        def must(self, *a):
            return {"DomainStatus": _status("obench-p1x")}

        def exists(self, *a):
            s = _status("obench-p1xg8", mode="GENERAL")
            s["ClusterConfig"]["InstanceType"] = "or2.4xlarge.search"
            return {"DomainStatus": s}

        def __call__(self, *a):
            raise AssertionError("no call may be made")
    import obench.osgen as og
    old = og.Aws
    og.Aws = Fake
    try:
        with pytest.raises(SystemExit, match="data nodes or2.4xlarge.search, not r8g.4xlarge.search"):
            og.create(str(p), Fake(), suffix="g8", instance_type="r8g.4xlarge.search", key="os_gen8")
    finally:
        og.Aws = old


def test_d452_job_env_and_type_pin_of_a_second_gen_domain():
    class J:
        def __init__(self, dom):
            self.id, self.params = "j", ({"os_domain": dom} if dom else {})
    e = _stack_env()
    e["os_gen"] = {"domain": "obench-p1xg", "endpoint": "https://g", "instance_type": "or2.4xlarge.search"}
    e["os_gen8"] = {"domain": "obench-p1xg8", "endpoint": "https://g8", "instance_type": "r8g.4xlarge.search"}
    pins = {"types": {"os": "or2.4xlarge.search", "os_gen8": "r8g.4xlarge.search"}}
    assert eng_mod.job_env(J(None), e) is e
    assert eng_mod.job_env(J("gen"), e)["os"]["domain"] == "obench-p1xg"
    j8 = eng_mod.job_env(J("gen8"), e)
    assert j8["os"]["domain"] == "obench-p1xg8" and j8["os_gen8"] == e["os_gen8"]
    assert eng_mod.os_type_pin(pins, e) == "or2.4xlarge.search"
    assert eng_mod.os_type_pin(pins, eng_mod.job_env(J("gen"), e)) == "or2.4xlarge.search"
    assert eng_mod.os_type_pin(pins, j8) == "r8g.4xlarge.search"
    assert eng_mod.os_type_pin({"types": {"os": "or2.4xlarge.search"}}, j8) == "or2.4xlarge.search"
    with pytest.raises(ValueError, match="own, or gen followed"):
        eng_mod.job_env(J("other"), e)
    del e["os_gen8"]["endpoint"]
    with pytest.raises(ValueError, match="--key os_gen8"):
        eng_mod.job_env(J("gen8"), e)


@pytest.mark.parametrize("new,old", [("p1-os39-gen2", "p1-os39-gen1"), ("p1-os39-gen2-w2", "p1-os39-gen1-w2")])
def test_d452_each_stack_runs_the_three_system_jobs_then_its_r8g_job(new, old):
    s, p = load_spec(str(ROOT / "campaigns" / (new + ".yaml"))), load_spec(str(ROOT / "campaigns" / (old + ".yaml")))
    pins = dict(s.doc["pins"])
    assert pins["types"].pop("os_gen8") == "r8g.4xlarge.search"
    assert pins == p.doc["pins"]
    assert {k: v for k, v in s.doc.items() if k not in ("name", "jobs", "estimate_h", "pins")} == \
        {k: v for k, v in p.doc.items() if k not in ("name", "jobs", "estimate_h", "pins")}
    by = {j.id: j for j in s.jobs}
    assert len(s.jobs) == 3 * len(p.jobs) // 2
    sig = lambda x: (x.replace("gen1-w2-go", "gen2-w2-go") if isinstance(x, str) else x)
    for pj in p.jobs:
        j = by[pj.id.replace("p1-gen1", "p1-gen2")]
        assert (j.stack, j.plan, j.loader_from, j.estimate_h, j.needs) == \
            (pj.stack, pj.plan, pj.loader_from, pj.estimate_h, [x.replace("p1-gen1", "p1-gen2") for x in pj.needs])
        assert j.run_needs == [x.replace("p1-gen1", "p1-gen2") for x in pj.run_needs]
        want = {k: sig(v) for k, v in pj.params.items()}
        want["os_system"] = "OS-GEN (or2.4xlarge)" if pj.params.get("os_domain") == "gen" else "OS-OPT"
        # D-455: every job loads OpenSearch with 16 MB bulks and the three index settings
        want["loader_override"] = {"os_bulk_mb": 16, "os_index_settings": {
            "index.translog.batch_append.max_size": "16mb", "index.translog.batch_append.max_operations": "50000",
            "index.append_only.enabled": "true"}}
        if want["os_system"] == "OS-OPT":       # D-456: OS-OPT also spreads its 6 primaries 2 per data node
            want["loader_override"]["os_index_settings"]["index.routing.allocation.total_primary_shards_per_node"] = "2"
        assert j.params == want
        if pj.params.get("os_domain") != "gen":
            continue
        j8 = by[j.id + "8"]
        assert j8.stack == j.stack and j8.needs == [j.id] and not j8.run_needs and not j8.teardown
        assert (j8.plan, j8.loader_from, j8.estimate_h, j8.round) == (j.plan, j.loader_from, j.estimate_h, j.round)
        assert j8.params == dict(j.params, os_domain="gen8", os_system="OS-GEN (r8g.4xlarge)",
                                 report_group=j.params["report_group"] + "8",
                                 os_label=j.params["os_label"].replace("general engine", "general engine r8g.4xlarge"))


# ------------------------------------------------------------------ a job's own load override (D-455)
def test_d455_a_job_override_is_checked_at_spec_load_and_lands_in_its_loader(tmp_path):
    class J:
        def __init__(self, p):
            self.id, self.params = "j", p
    base = {"os_procs": 96, "ch_procs": 12, "bulk_mb": 10.0}
    assert eng_mod.job_loader(J({}), base) is base
    ov = {"os_bulk_mb": 16, "os_index_settings": {"index.translog.batch_append.max_size": "16mb",
                                                  "index.translog.batch_append.max_operations": 50000,
                                                  "index.append_only.enabled": True}}
    lo = eng_mod.job_loader(J({"loader_override": ov}), base)
    assert lo["os_procs"] == 96 and lo["bulk_mb"] == 10.0 and lo["os_bulk_mb"] == 16
    assert lo["os_index_settings"] == {"index.translog.batch_append.max_size": "16mb",
                                       "index.translog.batch_append.max_operations": "50000",
                                       "index.append_only.enabled": "true"}
    doc = yaml.safe_load((ROOT / "campaigns" / "p1-os39-gen2-w2.yaml").read_text())
    doc["jobs"][0]["params"]["loader_override"] = ov
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(doc))
    s = load_spec(str(p))
    assert s.jobs[0].params["loader_override"]["os_index_settings"]["index.append_only.enabled"] == "true"
    doc["jobs"][0]["params"]["loader_override"] = {"os_bulk_mb": 100}
    p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="p1-gen2-w2-xs: params.loader_override"):
        load_spec(str(p))

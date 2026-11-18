# SPDX-License-Identifier: Apache-2.0
"""D-124: ClickHouse on the ClickStack schema, an unscored addendum on kept stacks. The source DDL and its
substitutions, the normalized SHOW CREATE diff, the copy and G-03c statements, the text overlay, the addendum's
unique-text numbers, the executors against a fake ClickHouse, the engine job kind `addendum` (every phase and the
refusals), the merged-report and Mission Control hooks, and the report section. No AWS, no live system."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from obench import catalog, cli, plan as plan_mod
from obench.campaign import addendum as add_mod
from obench.campaign import campreport as cr
from obench.campaign import engine as eng_mod
from obench.campaign import status as cstatus
from obench.campaign.spec import load_spec, spec_stack_names
from obench.clickstack import copy as cpy
from obench.clickstack import ddl, drivers, overlay

from test_campaign import FakeEngine, fake_env

ROOT = Path(__file__).resolve().parents[2]
FIX = Path(__file__).resolve().parent / "fixtures" / "clickstack-show-create.json"


# ------------------------------------------------------------------ DDL
def test_source_files_are_the_pinned_upstream_text():
    for sig in ddl.TABLES:
        h = ddl.header(sig)
        assert re.fullmatch(r"[0-9a-f]{40}", h["commit"]) and h["commit"] in h["source_url"]
        assert h["source_url"].startswith(ddl.REPO_URL + "/blob/") and h["license"].startswith("MIT")
        assert ddl.source_sha256(sig) == h["sha256"]          # the text below the header is the source byte for byte
        assert "${DATABASE}" in ddl.source_text(sig)


def test_local_ddl_makes_only_the_listed_substitutions():
    for sig, t in ddl.TABLES.items():
        sql = ddl.local_ddl("obench_r1_cs", sig)
        assert "${" not in sql and "goose" not in sql
        assert sql.startswith("CREATE TABLE IF NOT EXISTS obench_r1_cs.%s_local" % t["table"])
        assert "INTERVAL 3650 DAY" in sql
        src = ddl.source_text(sig)
        back = sql
        for s in ddl.substitutions("obench_r1_cs", sig):
            back = back.replace(s["to"], s["from"])
        body = [ln for ln in src.splitlines() if not ln.startswith("-- +goose")]
        assert back == "\n".join(body).strip().rstrip(";").strip()
    assert "rand()" in ddl.dist_ddl("obench_r1_cs", "spans", "obench") and \
        "Distributed(obench, obench_r1_cs, otel_traces_local" in ddl.dist_ddl("obench_r1_cs", "spans", "obench")


def test_show_create_of_the_live_tables_differs_only_in_form():
    fx = json.loads(FIX.read_text())
    for sig in ("logs", "spans"):
        assert ddl.diff(ddl.local_ddl("obench_r1_cs", sig), fx[sig]) == []
    changed = fx["logs"].replace("`SeverityNumber` UInt8", "`SeverityNumber` UInt16")
    d = ddl.diff(ddl.local_ddl("obench_r1_cs", "logs"), changed)
    assert [x["kind"] for x in d] == ["changed"] and "UInt16" in d[0]["server"]
    extra = fx["spans"].replace("    INDEX idx_duration", "    `Extra` String,\n    INDEX idx_duration")
    assert any(x["kind"] == "only_server" for x in ddl.diff(ddl.local_ddl("obench_r1_cs", "spans"), extra))
    nottl = re.sub(r"\nTTL [^\n]*", "", fx["logs"])
    assert any(x["kind"] == "only_source" and x["source"].startswith("TTL")
               for x in ddl.diff(ddl.local_ddl("obench_r1_cs", "logs"), nottl))
    assert ddl.table_settings(fx["logs"]) == {"index_granularity": "8192", "ttl_only_drop_parts": "1",
                                              "enable_block_number_column": "1", "enable_block_offset_column": "1"}


def test_only_addendum_databases_are_dropped():
    assert ddl.cs_database("obench_r2") == "obench_r2_cs"
    assert ddl.is_ours("obench_r2_cs") and ddl.is_ours("obench_r1_csdev")
    for db in ("obench_r2", "system", "default", "obench_r2_cs; DROP", "x_cs"):
        assert not ddl.is_ours(db)
    with pytest.raises(ValueError):
        drivers._drop(FakeCh(), "obench_r1")
    with pytest.raises(ValueError):
        drivers.setup(FakeCh(), "obench_r1", "obench", "/nonexistent", cs="obench_r2_cs")


# ------------------------------------------------------------------ copy and G-03c
def test_copy_reads_the_load_and_writes_only_the_clickstack_tables():
    for sig, t in ddl.TABLES.items():
        sql = cpy.copy_sql("obench_r1", "obench_r1_cs", sig, "2026-01-03")
        assert sql.startswith("INSERT INTO obench_r1_cs.%s_local " % t["table"])
        assert "FROM obench_r1.%s_local WHERE toDate(Timestamp) = '2026-01-03'" % t["obench"] in sql
    logs = cpy.copy_sql("obench_r1", "obench_r1_cs", "logs", "2026-01-03")
    for k in cpy.LOG_ADDED:
        assert "'%s'" % k in logs
    assert "mapFilter((k, v) -> v != ''" in logs
    spans = cpy.copy_sql("obench_r1", "obench_r1_cs", "spans", "2026-01-03")
    assert "NOT mapContains(SpanAttributes, 'http.route')" in spans and "toUInt64(Duration)" in spans


def test_g03c_both_sides_have_the_same_checks():
    for sig in ("logs", "spans"):
        a, b = cpy.g03c_sql("obench_r1", sig, "obench"), cpy.g03c_sql("obench_r1_cs", sig, "cs")
        alias = lambda s: re.findall(r" AS (`?[\w.]+`?)", s)  # noqa: E731
        assert alias(a) == alias(b) and "row_sum" in alias(a)
        assert ("FROM obench_r1.%s" % ddl.TABLES[sig]["obench"]) in a
        assert ("FROM obench_r1_cs.%s" % ddl.TABLES[sig]["table"]) in b
        assert len(cpy.PLACEMENT[sig]) == len({r[0] for r in cpy.PLACEMENT[sig]})
    ok = cpy.g03c_compare("logs", {"n": 5, "row_sum": 7}, {"n": 5, "row_sum": 7})
    bad = cpy.g03c_compare("logs", {"n": 5, "row_sum": 7}, {"n": 5, "row_sum": 8})
    assert ok["status"] == "pass" and bad["status"] == "fail"
    assert cpy.g03c_compare("logs", {"n": 5}, {"n": 5, "x": 1})["status"] == "fail"


# ------------------------------------------------------------------ text overlay
def test_overlay_is_current_and_covers_every_query():
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "clickstack_overlay.py"), "--check"], capture_output=True,
                       text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    cat = catalog.load()
    doc = overlay.load_doc()
    ids = [q for q, v in cat.queries.items() if not v.extra and v.text("ch", "chsql")]
    assert [e["id"] for e in doc["texts"]] == ids and len(ids) == 43
    lay = overlay.layouts(cat)
    gone = r"\b(RowId|ObservedTimestamp|K8sPodName|K8sNamespaceName|ServiceVersion|HostName|SessionId|UserId|" \
           r"ClusterRegion|LogType|HttpStatus|HttpRoute|HttpStatusCode|otel_spans|otel_spans_local)\b"
    for l in overlay.LAYOUTS:
        for q, qq in lay[l].items():
            txt = drivers.expand_macros(qq.text("ch", "chsql"), qq.macros)
            assert not re.search(gone, txt), (l, q, re.search(gone, txt).group(0))
            assert qq.text("os", "ppl") == cat.get(q).text("os", "ppl")
            assert "row_id" not in txt and "observed_timestamp" not in txt
    assert "`__hdx_materialized_k8s.pod.name`" in lay["cs_mat"]["Q8"].text("ch", "chsql")
    assert "ResourceAttributes['k8s.pod.name']" in lay["cs_map"]["Q8"].text("ch", "chsql")
    assert not any("__hdx" in drivers.expand_macros(q.text("ch", "chsql"), q.macros) for q in lay["cs_map"].values())
    assert "otel_traces_local" in lay["cs_map"]["Q42"].text("ch", "chsql")
    assert "otel_traces" in lay["cs_map"]["Q42"].equivalence["join_right_count"]
    assert "row_id" not in lay["cs_map"]["Q6"].equivalence["columns"]
    # the unchanged texts say so, the changed ones give a reason for every change
    for e in doc["texts"]:
        for l in overlay.LAYOUTS:
            assert all(c["reason"] for c in e[l + "_changes"])
        if not e["cs_map_changes"]:
            assert e.get("note")


def test_overlay_leaves_the_catalog_and_its_hash_alone():
    cat = catalog.load()
    assert not any(os.path.basename(f) == "clickstack.yaml" for f in cat.files)
    assert len(cat.ids()) == 43
    from obench.qualify import e10
    assert "clickstack.yaml" not in e10.catalog_files()


def test_addendum_text_numbers_are_unique_and_after_every_catalog_number():
    cat = catalog.load()
    from obench.context import query_ranks
    from obench.render import block_layout

    class RC:
        params = cat.params
        ranks = query_ranks(cat)
    blocks = drivers.cs_blocks(drivers.PASS_ORDER)
    assert len(blocks) == 6
    _, slots = block_layout(cat.params)
    region = (max(RC.ranks.values()) + 1) * slots
    seen = set()
    for q in cat.ids():
        for b in blocks:
            for i in range(drivers.CS_SLOTS_PER_PASS):
                u = drivers.cs_index(q, i, b, blocks, RC)
                assert u >= region and u not in seen
                seen.add(u)


# ------------------------------------------------------------------ plans and spec
def test_clickstack_plans_hold_the_addendum_tests_only():
    for name, tier in (("clickstack-S", "S"), ("clickstack-M", "M")):
        p = plan_mod.load(str(ROOT / "plans" / (name + ".yaml")), catalog.load(), cli.executor_types())
        assert p.tier == tier and [t.id for t in p.tests] == ["TC-CS-01", "TC-CS-02", "TC-CS-03", "TC-CS-04"]
        by = {t.id: t for t in p.tests}
        assert len(by["TC-CS-02"].queries) == 43 and len(by["TC-CS-03"].queries) == 41
        assert by["TC-CS-02"].params["unique_block"] == "TC-VAL-01"


def test_p0_spec_addenda():
    sp = load_spec(str(ROOT / "campaigns" / "p0-sm-v1.yaml"))
    ad = {j.id: j for j in sp.jobs if j.kind == "addendum"}
    assert set(ad) == {"s2-r1-cs", "s2-r2-cs", "s2-r3-cs", "m-r1-cs", "m-r2-cs", "m-r3-cs"}
    for j in ad.values():
        a = sp.job(j.after)
        assert j.stack == a.stack and not a.teardown and not j.teardown and j.round == a.round
    for k in ("s2-r1-cs", "s2-r2-cs", "s2-r3-cs"):
        assert ad[k].params == {"report_group": "S-rerun"} and ad[k].plan == "plans/clickstack-S.yaml"
    for k in ("m-r1-cs", "m-r2-cs", "m-r3-cs"):
        assert ad[k].params["run_signal"] == "cs-m-go" and ad[k].params["report_group"] == "M"
    doc = dict(sp.doc, jobs=[j for j in sp.doc["jobs"] if j["kind"] != "addendum"])
    assert spec_stack_names(sp.doc) == spec_stack_names(doc)


def test_spec_rejects_an_addendum_without_a_kept_stack(tmp_path):
    rnd = {"id": "r1", "kind": "round", "stack": "A", "plan": "plans/p0-S.yaml", "round": 1}
    add = {"id": "x", "kind": "addendum", "stack": "A", "after": "r1", "plan": "plans/clickstack-S.yaml", "round": 1}
    cases = ((rnd, add, "kept stack"),                                         # the round tears its stack down
             (dict(rnd, teardown=False), dict(add, after="nope"), "stack job"),
             (dict(rnd, teardown=False), dict(add, stack="B"), "kept stack"),
             (dict(rnd, teardown=False), dict(add, round=None), "a plan and a round"))
    for r, a, msg in cases:
        p = tmp_path / "s.yaml"
        p.write_text(yaml.safe_dump({"schema": "obench-campaign/1", "name": "t", "jobs": [r, a]}))
        with pytest.raises(ValueError, match=msg):
            load_spec(str(p))
    p.write_text(yaml.safe_dump({"schema": "obench-campaign/1", "name": "t", "jobs": [dict(rnd, teardown=False), add]}))
    j = load_spec(str(p)).job("x")
    assert j.teardown is False and j.post_plan is None


# ------------------------------------------------------------------ executors against a fake ClickHouse
class FakeCh:
    """Answers the setup's statements: every node UTC, Production-tier settings, the fixture's SHOW CREATE, two day
    partitions per node, and equal G-03c sides. Records every statement."""
    hosts = ["n1", "n2", "n3"]

    def __init__(self, g03c_differs=False):
        self.log, self.g03c_differs = [], g03c_differs
        self.fx = json.loads(FIX.read_text())

    def command(self, sql, host=None, settings=None, timeout_s=600):
        self.log.append(("command", host, sql))
        return b""

    def query(self, sql, host=None, database=None, settings=None, timeout_s=600):
        self.log.append(("query", host, sql))
        if sql.startswith("SELECT serverTimezone()"):
            return {"columns": ["a", "b"], "rows": [["Etc/UTC", "Etc/UTC"]]}
        if sql.startswith("SHOW CREATE TABLE"):
            name = sql.split()[-1]
            sig = "logs" if "otel_logs" in name else "spans"
            txt = self.fx[sig] if name.endswith("_local") else ddl.dist_ddl(name.split(".")[0], sig, "obench")
            return {"columns": ["statement"], "rows": [[txt]]}
        if "system.merge_tree_settings" in sql:
            names = re.findall(r"'(\w+)'", sql)
            return {"columns": ["n", "v", "t"], "rows": [[n, "1", "Production"] for n in names]}
        if "FROM system.settings WHERE changed" in sql:
            return {"columns": ["n", "v", "t"], "rows": [["max_threads", "16", "Production"]]}
        if "system.settings WHERE name ILIKE" in sql:
            return {"columns": ["n", "v", "t", "c"], "rows": [["enable_full_text_index", "1", "Production", 0]]}
        if "system.data_skipping_indices" in sql:
            return {"columns": ["t", "n", "ty", "f"], "rows": [["otel_logs_local", "idx_lower_body", "text", "text"]]}
        if "SELECT DISTINCT partition" in sql:
            return {"columns": ["p"], "rows": [["2026-01-01"], ["2026-01-02"]]}
        if sql.startswith("SELECT count() FROM"):
            return {"columns": ["n"], "rows": [[100]]}
        if sql.startswith("SELECT count() AS n, sum("):
            cols = re.findall(r" AS (`?[\w.]+`?)", sql)
            cols = [c.strip("`") for c in cols]
            side = "cs" if "_cs" in sql else "ob"
            return {"columns": cols, "rows": [[9 if (self.g03c_differs and side == "cs" and c == "row_sum") else 7
                                               for c in cols]]}
        raise AssertionError("unexpected query: " + sql[:200])


def test_setup_builds_checks_and_copies_without_writing_the_load(tmp_path):
    h = FakeCh()
    out = drivers.setup(h, "obench_r1", "obench", str(tmp_path))
    assert out["status"] == "ok", out.get("reason")
    assert out["g03c"]["status"] == "pass" and out["g11"]["status"] == "pass" and out["tz"]["status"] == "pass"
    assert all(not d for d in out["tables"]["diffs"].values())
    assert len(out["copy"]["partitions"]) == 3 * 2 * 2 and out["copy"]["label"].startswith("server-side copy time")
    writes = [s for kind, _, s in h.log if kind == "command"]
    assert writes and all(re.match(r"(CREATE|DROP DATABASE IF EXISTS|INSERT INTO|ALTER TABLE) obench_r1_cs\b",
                                   re.sub(r"^CREATE (DATABASE|TABLE) IF NOT EXISTS ", r"CREATE ", s)) or
                          s.startswith(("CREATE DATABASE IF NOT EXISTS obench_r1_cs",
                                        "CREATE TABLE IF NOT EXISTS obench_r1_cs.")) for s in writes), writes[:3]
    assert not any("obench_r1." in s.split(" SELECT ")[0] for s in writes)
    assert json.loads((tmp_path / "clickstack-setup.json").read_text())["status"] == "ok"


def test_setup_fails_on_a_differing_copy_or_a_non_utc_node(tmp_path):
    out = drivers.setup(FakeCh(g03c_differs=True), "obench_r1", "obench", str(tmp_path))
    assert out["status"] == "fail" and out["reason"].startswith("G-03c")
    h = FakeCh()
    q = h.query
    h.query = lambda sql, **k: ({"columns": ["a", "b"], "rows": [["America/Vancouver", "UTC"]]}
                                if sql.startswith("SELECT serverTimezone()") else q(sql, **k))
    out = drivers.setup(h, "obench_r1", "obench", str(tmp_path))
    assert out["status"] == "fail" and "timezone" in out["reason"]
    assert not any(kind == "command" for kind, _, _ in h.log)     # nothing created before the gate


def test_projected_backend_drops_row_id_and_runs_each_text_once():
    from obench.backends.base import Result
    calls = []

    class Be:
        system, lang = "os", "ppl"

        def execute(self, text, timeout_s, query_id, capture=True):
            calls.append(text)
            return Result(status="ok", t_start_ns=0, t_end_ns=1, columns=["row_id", "a", "observed_timestamp"],
                          rows=[[1, 2, 3]], n_rows=1, n_bytes=1, http_status=200, error=None)
    p = drivers._Projected(Be())
    r = p.execute("x", timeout_s=1, query_id="q")
    assert r.columns == ["a"] and r.rows == [[2]] and p.execute("x", timeout_s=1, query_id="q2") is r
    assert calls == ["x"]


# ------------------------------------------------------------------ engine: job kind addendum
def _spec(tmp_path, extra_jobs=None, after_teardown=False, run_signal=None):
    jobs = [{"id": "r1", "kind": "round", "stack": "A", "plan": "plans/p0-S.yaml", "round": 1,
             "teardown": after_teardown, "params": {"tiers": ["S"], "report_group": "G"}},
            {"id": "r1-cs", "kind": "addendum", "stack": "A", "after": "r1", "plan": "plans/clickstack-S.yaml",
             "round": 1, "estimate_h": 0.5, "params": {"run_signal": run_signal} if run_signal else {}}]
    doc = {"schema": "obench-campaign/1", "name": "t", "topology": "headline-v2", "region": "us-west-2",
           "pins": {"az_id": "usw2-az2"}, "dataset": {"tier": "S", "tiers": {"S": "datasets/S"}},
           "jobs": jobs + list(extra_jobs or [])}
    p = tmp_path / "campaigns" / "t.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(doc))
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {"A": {"run_id": "ra", "account": "a"}, "B": {"run_id": "rb", "account": "a"}}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    ep = home / "stacks" / "ra" / "env.json"
    ep.parent.mkdir(parents=True, exist_ok=True)
    ep.write_text(json.dumps(fake_env("ra")))
    e = FakeEngine(str(p), str(bp), log=lambda m: None)
    return e


def _round_done(e):
    js = e.state["jobs"]["r1"]
    js.update(phase="done", run="ra", account="a", conductor_run="ra-r1", ended=eng_mod.iso())
    e.state["stacks"]["ra"] = {"account": "a"}


def test_addendum_waits_for_its_job_then_installs_runs_archives_and_keeps_the_stack(tmp_path):
    e = _spec(tmp_path)
    j = e.spec.job("r1-cs")
    js = e.state["jobs"]["r1-cs"]
    e.step(j)
    assert js["phase"] == "pending" and "waits for r1" in js["note"]
    _round_done(e)
    e.step(j)
    assert js["phase"] == "installing" and js["install"]["hash"]
    sh = (e.home / "stacks" / "ra" / "code-r1-cs.sh").read_text()
    assert "treehash.py" in sh and "CODE=ok" in sh and "obench.env deploy" not in sh
    e.remote = {"code-": "CODE=ok code x"}
    e.step(j)
    assert js["phase"] == "running" and js["conductor_run"] == "ra-r1-r1-cs" and js["results_from"] == "ra-r1"
    run_sh = (e.home / "stacks" / "ra" / "run-r1-cs.sh").read_text()
    assert ("--plan ../plans/clickstack-S.yaml --round-index 1 --reuse-load --results-from ra-r1 "
            "--env ~/run/env-run.json --run-id ra-r1-r1-cs") in run_sh
    assert js["record"]["addendum"] is True and js["record"]["after"] == "r1"
    st = json.dumps({"state": "archived", "steps": []})
    e.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % st}
    e.step(j)
    assert js["phase"] == "archiving"
    e.step(j)
    assert js["phase"] == "done" and "stack kept" in e.state["events"][-1]["text"]
    assert not any("teardown" in str(c) for c in e.ssh_log) and not (e.state["stacks"]["ra"]).get("down")
    assert not any(x.startswith("deploy-") for x in os.listdir(e.home / "bg")) if (e.home / "bg").exists() else True


def test_addendum_refusals(tmp_path):
    e = _spec(tmp_path, run_signal="go-cs")
    j = e.spec.job("r1-cs")
    js = e.state["jobs"]["r1-cs"]
    _round_done(e)
    e.step(j)
    assert js["phase"] == "pending" and "go-cs" in js["note"]          # its operator signal
    e.state["signals"]["go-cs@x"] = eng_mod.iso()
    e.leased_away = lambda job: {"stack": "ra", "leased_to": "other", "since": "t"}
    e.step(j)
    assert js["phase"] == "pending" and "leased to other" in js["note"]
    n = len([x for x in e.state["events"] if x["kind"] == "addendum_refused"])
    e.step(j)
    assert len([x for x in e.state["events"] if x["kind"] == "addendum_refused"]) == n   # one event per reason
    e.leased_away = lambda job: None
    e.state["stacks"]["ra"]["down"] = eng_mod.iso()
    e.step(j)
    assert js["phase"] == "rejected" and "down" in js["history"][-1]["note"]


def test_addendum_waits_while_another_job_of_its_stack_runs(tmp_path):
    e = _spec(tmp_path, extra_jobs=[{"id": "r1-cs2", "kind": "addendum", "stack": "A", "after": "r1",
                                     "plan": "plans/clickstack-S.yaml", "round": 1}])
    _round_done(e)
    e.state["jobs"]["r1-cs"]["phase"] = "running"
    j2 = e.spec.job("r1-cs2")
    e.step(j2)
    js2 = e.state["jobs"]["r1-cs2"]
    assert js2["phase"] == "pending" and "busy: r1-cs (running)" in js2["note"]
    assert add_mod.blockers(e, e.spec.job("r1-cs")) == []       # a later addendum never blocks an earlier one


def test_addendum_restart_drops_nothing_and_runs_again(tmp_path):
    e = _spec(tmp_path)
    j = e.spec.job("r1-cs")
    js = e.state["jobs"]["r1-cs"]
    _round_done(e)
    e.step(j)
    e.remote = {"code-": "CODE=ok code x"}
    e.step(j)
    assert js["phase"] == "running"
    e.state["signals"]["restart-r1-cs@t1"] = eng_mod.iso()
    e.step(j)
    assert js["phase"] == "aborting"
    ab = (e.home / "stacks" / "ra" / "abort-r1-cs-1.sh").read_text()
    assert "dropattempt" not in ab and "obench.archive" in ab and "ra-r1-r1-cs" in ab
    assert "dropattempt" in eng_mod.ABORT_SCRIPT                   # a round's restart is unchanged
    e.remote = {"abort-r1-cs-1": "ABORT=ok archived x"}
    e.step(j)
    assert js["phase"] == "pending" and js["attempt"] == 2
    e.remote = {}
    e.step(j)
    assert js["phase"] == "installing"
    e.remote = {"code-": "CODE=ok code x"}
    e.step(j)
    assert js["conductor_run"] == "ra-r1-r1-cs-a2"


def test_addendum_infra_failure_halts_instead_of_redeploying(tmp_path):
    e = _spec(tmp_path)
    _round_done(e)
    js = e.state["jobs"]["r1-cs"]
    js.update(phase="running", run="ra", account="a", retries=0)
    e.infra_failure(e.spec.job("r1-cs"), js, "client A unreachable for 30 polls")
    assert js["phase"] == "halted" and not js.get("teardown")


def test_reports_wait_for_running_addenda_but_not_for_waiting_ones(tmp_path):
    e = _spec(tmp_path, run_signal="go-cs")
    _round_done(e)
    assert cr.all_terminal(e, "G") and "r1-cs" not in cr.built_from(e, "G")
    e.state["jobs"]["r1-cs"]["phase"] = "running"
    assert not cr.all_terminal(e, "G") and "r1-cs" in cr.built_from(e, "G")
    e.state["jobs"]["r1-cs"].update(phase="done", run="ra", account="a", conductor_run="ra-r1-r1-cs")
    runs = cr.plan_runs(e, "G")
    assert [x["run"] for x in runs["addenda"]] == ["ra-r1-r1-cs"] and not runs["partial"]
    assert runs["addenda"][0]["s3"] == "s3://d1/runs/ra/conductor/ra-r1-r1-cs/"
    assert [x["run"] for x in runs["rounds"]] == ["ra-r1"]
    assert cr.groups(e) == [None]                                 # an addendum is not a round of its own


def test_status_and_mission_control_show_the_addendum(tmp_path):
    e = _spec(tmp_path)
    _round_done(e)
    v = cstatus.job_view(e.spec.job("r1-cs"), e.spec.doc)
    assert "r1" in v["deps"] and v["kind"] == "addendum"
    info = cstatus.engine_stack_info(e)
    assert info["r1-cs"]["new"] is False
    t, basis = cstatus.eta(v, e.state["jobs"]["r1-cs"], 1e9, {"r1": (1e9, "finished")})
    assert t == 1e9 + 0.5 * 3600, basis                     # no deploy lead: the stack is up
    out = cstatus.build(e)
    j = next(x for x in out["jobs"] if x["id"] == "r1-cs")
    assert j["kind"] == "addendum" and j["stack"] == "ra"
    assert "addendum" in (e.home / "www" / "index.html").read_text()
    from obench.mc.publish import Publisher
    assert "addendum" in Publisher.UNIT_KINDS


# ------------------------------------------------------------------ report
def _unit(root, unit, result, files=None):
    d = root / unit / "a1"
    d.mkdir(parents=True)
    (root / unit / "manifest.json").write_text(json.dumps({"unit": unit, "attempts": [{"attempt": 1, "status": "done"}],
                                                           "current": 1}))
    (d / "result.json").write_text(json.dumps(result))
    (d / "manifest.json").write_text(json.dumps({"unit": unit}))
    for k, v in (files or {}).items():
        (d / k).write_text(json.dumps(v))


def _fake_runs(tmp_path):
    runs = tmp_path / "runs"
    rr, ar = runs / "ra-r1", runs / "ra-r1-r1-cs"
    for p in (rr, ar):
        p.mkdir(parents=True)
    (ar / "run.json").write_text(json.dumps({"run_id": "ra-r1-r1-cs", "results_from": "ra-r1"}))
    (rr / "run.json").write_text(json.dumps({"run_id": "ra-r1"}))
    _unit(rr, "r1-TC-SER-01-os", {"queries": {"Q1": {"summary": {"p50": 40.0}}, "Q2": {"summary": {"p50": 90.0}}}})
    _unit(rr, "r1-TC-SER-01-ch", {"queries": {"Q1": {"summary": {"p50": 10.0}}, "Q2": {"summary": {"p50": 30.0}}}})
    _unit(rr, "r1-TC-VAL-01-both", {"scored": ["Q1", "Q2"]})
    fx = json.loads(FIX.read_text())
    setup = {"status": "ok", "source": {s: dict(ddl.header(s), file="schemas/clickhouse/clickstack/x.sql",
                                                sha256_text=ddl.source_sha256(s)) for s in ddl.TABLES},
             "substitutions": {s: ddl.substitutions("obench_r1_cs", s) for s in ddl.TABLES},
             "tables": {"show_create": {"otel_logs_local": fx["logs"]}, "diffs": {"otel_logs_local": []}},
             "placement": {s: [{"field": f, "placed": w} for f, _, _, w in cpy.PLACEMENT[s]] for s in cpy.PLACEMENT},
             "not_stored": {s: [{"field": f, "why": w} for f, w in v] for s, v in cpy.NOT_STORED.items()},
             "tz": {"status": "pass"}, "g11": {"status": "pass", "table_settings": ["index_granularity"]},
             "g03c": {"status": "pass", "method": "m", "signals": {"logs": {"rows": [
                 {"check": "n", "obench": 5, "cs": 5, "ok": True}, {"check": "set.LogType", "obench": 5, "cs": 5,
                                                                   "ok": True}], "nodes": []}}},
             "copy": {"label": "server-side copy time, not an ingest measurement", "wall_s": 3.0, "per_signal": {}}}
    _unit(ar, "r1-TC-CS-01-ch", setup)
    _unit(ar, "r1-TC-CS-02-both", {"status": "ok"}, {"clickstack-validation.json": {
        "literal_sets": 3, "literal_block": "TC-VAL-01", "summary": {
            "os": {"cs_mat": {"Q1": {"outcome": "match"}}, "cs_map": {"Q1": {"outcome": "mismatch", "reasons": ["x"]}}},
            "obench": {"cs_mat": {"Q1": {"outcome": "match"}}, "cs_map": {"Q1": {"outcome": "match"}}}}}})
    _unit(ar, "r1-TC-CS-03-ch", {"status": "ok", "per_layout": {
        "obench": {"Q1": {"median_ms": 10.0}, "Q2": {"median_ms": 30.0}},
        "cs_mat": {"Q1": {"median_ms": 12.0}, "Q2": {"median_ms": 33.0}},
        "cs_map": {"Q1": {"median_ms": 20.0}, "Q2": {"median_ms": 45.0}}}})
    _unit(ar, "r1-TC-CS-04-ch", {"status": "ok", "tables": [{"database": "obench_r1_cs", "table": "otel_logs_local",
                                                            "parts": 3, "rows": 5, "bytes_on_disk": 1e6}],
                                 "columns": [], "indexes": []})
    return rr, ar


def test_report_section_numbers_and_chart_match_the_archived_units(tmp_path):
    from obench.report import clickstack as rep
    rr, ar = _fake_runs(tmp_path)
    c = rep.collect(str(ar), None)
    assert c["round"] == 1 and c["round_run_found"]
    by = {r["q"]: r for r in c["latency"]}
    assert by["Q1"]["os"] == 40.0 and by["Q1"]["ratio_cs_map"] == 2.0 and by["Q2"]["vs_obench_cs_mat"] == 1.1
    assert abs(c["geomean"]["os_over_obench"] - (4.0 * 3.0) ** 0.5) < 1e-9 and c["geomean"]["queries"] == 2
    svg, check = rep.chart(c["latency"], "x")
    assert "each equal to its value in" in check and check.startswith("chart check: 8 points")
    sec, doc = rep.campaign_section([str(ar)], [str(rr)])
    assert sec[0] == "clickstack" and "not scored" in sec[1]
    for s in ("cs_mat", "cs_map", "G-03c", "SHOW CREATE TABLE otel_logs_local", "no difference",
              "server-side copy time", "OS-OPT (round)", "csq-Q40", "mismatch"):
        assert s in sec[2], s
    assert doc["runs"][0]["geomean"]["queries"] == 2

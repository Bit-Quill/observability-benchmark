# SPDX-License-Identifier: Apache-2.0
"""Mission Control publisher: reads only the engine's files (no AWS here), scrubs addresses and credentials, and
writes each document only when it changed."""
import json
import time

import yaml

from obench.mc import publish as P


def home(tmp_path):
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/r1/sweep"):
        (h / d).mkdir(parents=True)
    st = {"campaign": "c1", "created": "2026-01-01T00:00:00Z", "spec_hash": "s" * 64,
          "jobs": {"j1": {"kind": "round", "phase": "running", "run": "r1", "account": "a", "stack": "C",
                          "code_hash": "h" * 64, "conductor_run": "r1-j1",
                          "conductor": {"current": "r1-TC-SER-01", "rounds": {"1": [3, 10]}, "state": "running",
                                        "steps": 5, "steps_done": 2},
                          "guards": {"ok": True, "problems": [], "public_ip": "198.51.100.9"},
                          "history": [{"t": "2026-01-01T00:00:00Z", "from": "pending", "to": "running", "note": ""}]},
                   "j2": {"kind": "tune", "phase": "pending", "history": []}},
          "events": [{"id": 1, "t": "2026-01-01T00:00:00Z", "job": None, "kind": "x", "text": "t", "level": "info"}],
          "frozen": {"sweep": {"os": {"conc": 96}}}, "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": "2026-01-01T00:01:00Z", "spend_usd": 1.5,
              "jobs": [{"id": "j1", "phase": "running", "units": 10, "units_done": 3}],
              "stacks": [{"run": "r1", "down": None}], "alerts": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    env = {"run_id": "r1", "bucket": "b", "data_bucket": "b", "az_id": "usw2-az2", "topology": "smoke",
           "os": {"instance_type": "or2.xlarge.search", "domain": "obench-r1", "endpoint": "https://x"},
           "ch": {"instance_type": "r8g.xlarge", "tag": "v1", "hosts": ["10.0.0.1"], "secret_arn": "arn:x"},
           "client_spec": {"instance_type": "c7g.2xlarge"},
           "clients": [{"name": "cli-a", "public_ip": "198.51.100.1"}]}
    (h / "stacks" / "r1" / "env.json").write_text(json.dumps(env))
    (h / "stacks" / "r1" / "record-j1.json").write_text(json.dumps(
        {"job": "j1", "code_commit": "abc", "dataset": {"manifest_sha256": "m" * 64}, "az_id": "usw2-az2",
         "loader_setting": {"os": {"conc": 96}}}))
    (h / "stacks" / "r1" / "sweep" / "sweep-os.json").write_text(json.dumps(
        {"system": "os", "rule": {"errors": 0}, "steps": [{"step": "os-c24", "conc": 24, "rows_per_s": 10.0,
                                                          "rule_ok": True}]}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000", "profile": None}},
                                 "controller": {"account": "a"}, "stacks": {"C": {"run_id": "r1"}}}))
    return b, h


def test_campaign_doc_and_scrub(tmp_path):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    st, status = p.engine_files()
    d = p.campaign_doc(st, status)
    j = {x["id"]: x for x in d["jobs"]}["j1"]
    assert j["units"] == 10 and j["az_id"] == "usw2-az2" and j["code_commit"] == "abc"
    assert j["manifest_sha256"] == "m" * 64 and j["types"]["ch"] == "r8g.xlarge" and j["rounds"] == {"1": [3, 10]}
    s = json.dumps(d)
    assert "198.51.100" not in s and "10.0.0.1" not in s and "arn:x" not in s


def test_cycle_writes_only_changed_docs(tmp_path, monkeypatch):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    monkeypatch.setattr(p, "host_names", lambda *a: [])
    monkeypatch.setattr(p, "poll_domain", lambda *a: None)
    monkeypatch.setattr(p, "poll_results", lambda *a: None)
    r1 = p.cycle()
    assert set(r1["changed"]) >= {"campaign", "events", "loading", "resources", "results", "repro"}
    assert not r1["errors"]
    r2 = p.cycle()
    assert set(r2["changed"]) <= {"campaign", "audit"}   # at most the documents' generated times moved
    res = json.loads((tmp_path / "out" / "results.json").read_text())
    assert res["sweeps"]["sweep-os"]["steps"][0]["conc"] == 24
    rep = json.loads((tmp_path / "out" / "repro.json").read_text())
    assert rep["records"][0]["job"] == "j1"
    for f in (tmp_path / "out").iterdir():
        assert "198.51.100" not in f.read_text()


def test_one_stack_error_does_not_stop_the_cycle(tmp_path, monkeypatch):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))

    def boom(*a):
        raise RuntimeError("no credentials")
    monkeypatch.setattr(p, "host_names", boom)
    monkeypatch.setattr(p, "poll_domain", boom)
    monkeypatch.setattr(p, "poll_results", boom)
    r = p.cycle()
    assert len(r["errors"]) == 3 and "campaign" in r["changed"]


def test_unit_parts_and_serial_summary():
    assert P.unit_parts("runs/r/conductor/c/r1-TC-SER-01-os/a2/result.json") == ("r1", "TC-SER-01", "os", "a2")
    assert P.unit_parts("runs/r/conductor/c/r3-TC-VAL-01-both/a1/result.json") == ("r3", "TC-VAL-01", "both", "a1")
    assert P.unit_parts("runs/r/conductor/c/state.json") is None
    s = P.serial_summary({"queries": {"A1": {"errors": 0, "summary": {"p50": 4.5, "n": 5}}, "X": 3}})
    assert s == {"A1": {"p50": 4.5, "n": 5, "errors": 0}}     # only the percentiles the result has


def test_host_point_aggregation(tmp_path):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    rows = [{"t": time.time() - 3 + i, "cpu_pct": 10.0 * i, "mem_MemTotal_kb": 100, "mem_MemAvailable_kb": 25,
             "disk_nvme0n1_w_bps": 100, "disk_nvme1n1_w_bps": 50, "net_ens5_rx_bps": 7} for i in range(3)]
    p.add_point(("r1", "ch-1"), rows)
    pt = p.series[("r1", "ch-1")][-1]
    assert pt["cpu_pct"] == 10.0 and pt["mem_used_pct"] == 75.0 and pt["disk_w_bps"] == 150 and pt["net_rx_bps"] == 7
    p.add_point(("r1", "ch-1"), rows)            # same chunk again: not appended twice
    assert len(p.series[("r1", "ch-1")]) <= 1


def test_restarted_job_shows_only_its_current_conductor_run(tmp_path):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    st, _ = p.engine_files()
    old = {"job": "j1", "crun": "r1-j1", "round": "r1", "test": "TC-SER-01", "side": "os", "attempt": "a1"}
    new = dict(old, crun="r1-j1-2")
    p.results["r1"] = {"at": 0, "units": {"k1": old, "k2": new}, "etags": {}, "states": {},
                       "crun": {"j1": ["r1-j1-2"]}, "runs": {"r1-j1-2": {"job": "j1", "label": ""}}}
    d = p.results_doc(st)
    assert [u["crun"] for u in d["stacks"]["r1"]["units"]] == ["r1-j1-2"]


def test_tune_trials_are_their_own_conductor_runs():
    js = {"kind": "tune", "trials": [{"slot": 0, "conductor_run": "hl-tune-t0", "ids": {"os": "os-t0", "ch": "ch-t0"},
                                      "state": "done"}],
          "current_trial": {"slot": 1, "conductor_run": "hl-tune-t1", "ids": {"os": "os-sort", "ch": "ch-order"}}}
    r = P.Publisher.job_cruns("tune", js, {})
    assert [x[0] for x in r] == ["hl-tune-t0", "hl-tune-t1"] and r[1][2]["ids"]["os"] == "os-sort"
    assert P.Publisher.job_cruns("rehearsal", {"kind": "adopt", "stack": "A"},
                                 {"stacks": {"A": {"conductor_run": "hl"}}})[0][0] == "hl"


def test_explain_from_the_repository():
    from pathlib import Path
    from obench.mc import explain
    root = Path(__file__).resolve().parents[2]
    d = explain.build(str(root), ["plans/smoke-S.yaml"])
    t = d["tests"]["TC-SER-01"]
    assert t["code"]["path"] == "harness/obench/drivers/serial.py" and t["code"]["line"]
    assert t["plans"]["smoke-S"]["tier"] == "S"
    assert "TC-SCL-02" not in d["tests"]
    assert d["queries"]["Q7"]["clickhouse_sql"] and d["queries"]["Q7"]["ppl"]
    assert d["queries"]["Q7"]["level"] == 2 and d["queries"]["Q7"]["source"] == "S1"
    assert any(k.startswith("schemas/clickhouse/") for k in d["schemas"])


def test_denylist_redacts_and_refuses():
    d = P.deny_scrub({"text": "s3://obench-data-123456789012/x", "a": "arn:aws:iam::1:role/x", "h": "ip-10-0-0-1",
                      "n": 123456789012, "ok": 1001805104, "i": "i-0" + "123456789abcdef0", "cloud.account.id": "x",
                      "code_hash": "a" * 64, "os.description": "container " + "b" * 64, "addr": "10.0.0.5"})
    assert d["h"] == d["i"] == d["os.description"] == d["addr"] == P.REDACTED
    # D-191: account ids, ARNs and the cloud.account.id attribute are kept
    assert d["text"] == "s3://obench-data-123456789012/x" and d["a"] == "arn:aws:iam::1:role/x" and d["n"] == 123456789012
    assert d["ok"] == 1001805104 and d["code_hash"] == "a" * 64 and d["cloud.account.id"] == "x"
    assert P.deny_scrub({"ch_tag": "v26.10.2.103-stable"})["ch_tag"] == "v26.10.2.103-stable"
    assert P.deny_scrub({"f": 0.123456789012345})["f"] == 0.1235
    assert not P.denied('{"x":"arn:aws:s3:::b"}') and not P.denied('{"code_hash":"%s"}' % ("a" * 64))
    assert P.denied('{"x":"10.0.0.5"}')


def test_report_redaction_keeps_decimal_digits():
    """Report files are redacted as text and stay valid JSON; since D-191 a 12-digit account id is kept too."""
    import json
    pub = object.__new__(P.Publisher)
    txt = '{"r": 47.378722540024, "e": 1.123456789012e-05, "b": "obench-data-123456789012"}'
    d = json.loads(pub.redact_report(txt))
    assert d["r"] == 47.378722540024 and d["e"] == 1.123456789012e-05 and d["b"] == "obench-data-123456789012"
    assert not P.denied('{"r": 47.378722540024}') and not P.denied('{"n": 123456789012}')


def test_clickhouse_version_is_not_an_address():
    """A ClickHouse build number has the shape of an IPv4 address: it is kept where the text marks it a version (its
    release tag beside it, or a *version* key), and every other dotted quad is still replaced."""
    pub = object.__new__(P.Publisher)
    cell = "<td><b>26.10.5.57</b> (v26.10.5.57-stable, git 25ea79f784e1), open source</td>"
    assert pub.redact_report(cell) == cell and not P.denied(cell)
    assert P.redact_text(cell) == cell
    mixed = cell + "<td>host 26.10.5.58 and 10.0.0.5</td>"
    out = pub.redact_report(mixed)
    assert "<b>26.10.5.57</b>" in out and "26.10.5.58" not in out and "10.0.0.5" not in out and P.denied(mixed)
    js = '{"ch_versions": ["26.10.5.57", "26.10.5.57"], "addr": "26.10.5.57x", "ip": "10.1.2.3"}'
    assert not P.denied('{"ch_versions": ["26.10.5.57"]}') and P.denied('{"ip": "10.1.2.3"}')
    assert "10.1.2.3" not in pub.redact_report(js)
    d = P.deny_scrub({"ch_versions": ["26.10.5.57"], "version": "26.10.5.57", "addr": "26.10.5.57"})
    assert d["ch_versions"] == ["26.10.5.57"] and d["version"] == "26.10.5.57" and d["addr"] == P.REDACTED


def test_report_redaction_keeps_hashes():
    """A 64-hex value labelled a hash in the cell before it (HTML tags between) is kept and an unlabelled one is
    replaced; an account id (D-191) and a trace id are kept."""
    pub = object.__new__(P.Publisher)
    trace = "2e3540e9d06a2e" + "123456789012" + "e87292aa"
    sha = "c" * 64
    html = "<tr><td>manifest sha256</td><td><code>%s</code></td></tr><td>%s</td>" % (sha, trace)
    assert pub.redact_report(html) == html and P.denied(html) == ["64-hex id"]   # 64-hex: decided by redact_report
    bad = "<td>bucket obench-data-123456789012</td><td>%s</td>" % ("d" * 64)
    out = pub.redact_report(bad)
    assert "obench-data-123456789012" in out and "d" * 64 not in out and not P.denied("acct 123456789012")
    assert P.deny_scrub({"trace_id": trace})["trace_id"] == trace


def test_campaign_plan_comes_first_with_query_coverage(tmp_path):
    """The explanation of a test names the selected campaign's plan (merged parameters, per-tier values, plan
    defaults) and the queries it runs: planned by the selector, minus the queries one engine cannot run as written."""
    from pathlib import Path
    from obench.mc import explain
    root = Path(__file__).resolve().parents[2]
    q = tmp_path / "quick.yaml"
    q.write_text(yaml.safe_dump({
        "schema": "obench-plan/1", "extends": str(root / "plans" / "smoke-S.yaml"), "name": "quick", "tier": "XS",
        "rounds": 1, "budget_factor": 3, "quick_na": {"TC-SER-03": "needs G-16"},
        "defaults": {"serial": {"warmup": 1, "min_iter": 2, "max_iter": 2}},
        "test_overrides": {"TC-SER-01": {"params": {"budget_s": {"XS": 40, "S": 60}}}}}))
    cp = explain.campaign_plans(root, [str(q)])[0]
    t = cp["tests"]["TC-SER-01"]
    assert cp["name"] == "quick" and cp["tier"] == "XS" and cp["budget_factor"] == 3
    assert t["params"]["budget_s"] == {"XS": 40, "S": 60} and t["defaults"]["max_iter"] == 2
    # D-292: no catalog query is unsupported any more, so every planned query runs (Q25 and Q36 included)
    assert t["excluded"] == {} and t["queries_run"] == t["queries_planned"] and {"Q25", "Q36"} <= set(t["queries_run"])
    v = cp["tests"].get("TC-VAL-01")
    assert v is None or not v["excluded"]                  # validation keeps every query
    assert cp["tests"]["TC-SER-03"]["quick_na"] == "needs G-16"


def test_only_stacks_with_live_work_are_polled_and_unchanged_docs_skip_the_scrub(tmp_path, monkeypatch):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    st, status = p.engine_files()
    assert p.active_runs(st, status) == {"r1"}
    st["jobs"]["j1"]["phase"] = "checking"
    assert p.active_runs(st, status) == set()
    st["jobs"]["q"] = {"kind": "quick", "phase": "running", "run": "r1",
                       "parts": [{"conductor_run": "q-xs", "run": "r1", "state": "running"},
                                 {"conductor_run": "q-s", "run": "r9", "state": "done"}]}
    assert p.active_runs(st, status) == {"r1"}
    calls = []
    real = P.denied
    monkeypatch.setattr(P, "denied", lambda s: calls.append(1) or real(s))
    assert p.put("x", {"a": 1}) is True and p.put("x", {"a": 1}) is False and len(calls) == 1
    assert p.put("x", {"a": 2}) is True and len(calls) == 2


def test_event_text_keeps_its_words_and_loses_only_the_values(tmp_path):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    st = {"events": [
        {"id": 1, "kind": "engine_start", "text": "engine started (spec 111122223333, commit tree 0a1b2c3d4e5f)"},
        {"id": 2, "kind": "x", "text": "deploy failed: arn:aws:iam::123456789012:role/x on ip-10-0-0-1 (10.0.0.5)"}]}
    ev = p.events_doc(st)["events"]
    assert ev[0]["text"] == st["events"][0]["text"]                     # D-191: the 12-digit value is kept
    assert ev[1]["text"] == "deploy failed: arn:aws:iam::123456789012:role/x on [redacted] ([redacted])"
    body = json.dumps(P.deny_scrub(ev))
    assert not P.denied(body) and "engine started" in body and "10.0.0.5" not in body


def test_instance_bindings_next_to_the_home_are_used(tmp_path):
    """An engine instance keeps its bindings in instances/<id>/bindings.yaml beside home/: its spec and stacks come
    from its own code tree (without this the publisher read the controller's tree and had no spec)."""
    b, h = home(tmp_path)
    inst = tmp_path / "instances" / "c2"
    (inst / "home" / "state").mkdir(parents=True)
    (inst / "src" / "campaigns").mkdir(parents=True)
    (inst / "src" / "campaigns" / "c2.yaml").write_text(yaml.safe_dump({"name": "c2", "jobs": [{"id": "x"}]}))
    (inst / "bindings.yaml").write_text(yaml.safe_dump({"home": str(inst / "home"), "src": str(inst / "src"),
                                                        "stacks": {"A": {"run_id": "ra", "account": "a"}},
                                                        "accounts": {"b": {"account_id": "000000000001"}}}))
    p = P.Publisher(str(b), None, str(tmp_path / "out2"), entry={"home": str(inst / "home")})
    assert p.spec("c2")["jobs"] == [{"id": "x"}] and p.bind["stacks"]["A"]["run_id"] == "ra"
    assert p.bind["accounts"]["a"]["account_id"] == "000000000000" and p.bind["accounts"]["b"]
    (inst / "bindings.yaml").write_text(yaml.safe_dump({"home": "/elsewhere", "src": str(inst / "src")}))
    assert P.Publisher.own_bindings({"home": str(inst / "home")}, {"home": str(h)}) is None


def test_merged_report_dirs_are_published_and_linked(tmp_path):
    b, h = home(tmp_path)
    st, status = json.loads((h / "state" / "campaign-state.json").read_text()), {}
    st["stacks"] = {"hv1c": {}}
    for name, stack, age in (("m-core-d80", "hv1c", 100), ("m-core-d80-v2", "hv1c", 10), ("other", "zz", 5),
                             ("c1-partial", "q", 1)):
        d = h / "www" / "reports" / name
        d.mkdir(parents=True)
        (d / "index.html").write_text("<p>account 123456789012 sha256 %s</p>" % ("a" * 64))
        (d / "campaign-report.json").write_text(json.dumps({"runs": [
            {"stack": stack, "path": "/x/results-mirror/b/runs/%s/conductor/%s-r1" % (stack, stack)}],
            "notes": {"D-81": "x"}}))
        t = time.time() - age
        import os
        os.utime(d / "index.html", (t, t))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, st) == []
    assert [x["dir"] for x in camp["merged_reports"]] == ["c1-partial", "m-core-d80-v2", "m-core-d80"]
    m = {x["dir"]: x for x in camp["merged_reports"]}["m-core-d80-v2"]
    assert m["html"] == "reports/c1/merged-m-core-d80-v2.html" and m["json"] == "reports/c1/merged-m-core-d80-v2.json"
    body = (tmp_path / "out" / "reports" / "merged-m-core-d80-v2.html").read_text()
    assert "a" * 64 in body and P.denied(body) == ["64-hex id"]
    assert camp["merged_report"]["dir"] == "c1-partial"
    from obench.mc import truthcheck as T
    shown = {"campaign": "c1", "merged_report": m}
    assert any("merged report" in x for x in T.compare(shown, {}, {}, fetch_text=lambda p: ""))
    assert not any("merged report" in x for x in T.compare(shown, {}, {}, fetch_text=lambda p: "<html>"))


def test_campaign_spend_is_counted_from_the_campaigns_use(tmp_path):
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    st, status = p.engine_files()
    now = time.time()
    st["created"] = P.iso(now - 10 * 3600)
    st["jobs"]["j1"]["started"] = P.iso(now - 10 * 3600)
    st["stacks"] = {"r1": {"created": P.iso(now - 60 * 3600), "usd_per_h": 10.0}}
    status = dict(status, spend_usd=601.5, stacks=[{"run": "r1", "spend_usd": 600.0}])
    d = p.campaign_doc(st, status)
    assert abs(d["spend_usd"] - 101.5) < 0.1 and d["spend_controller_usd"] == 1.5
    assert d["stacks"][0]["up_h"] == 10 and d["stacks"][0]["up_total_h"] == 60


def test_installed_publisher_uses_its_own_sibling_modules(tmp_path):
    """On the controller the publisher's files sit together in one directory; the venv's `obench` package points at
    an engine code tree that can be older. The installed copy must import its siblings, not that package."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    root = Path(P.__file__).resolve().parents[1]
    d = tmp_path / "mc"
    d.mkdir()
    shutil.copy(root / "mc" / "publish.py", d / "publish.py")
    shutil.copy(root / "mc" / "explain.py", d / "explain.py")
    shutil.copy(root / "mc" / "truthcheck.py", d / "truthcheck.py")
    (d / "campaign_status.py").write_text((root / "campaign" / "status.py").read_text() + "\nSIBLING = True\n")
    subprocess.run([sys.executable, str(root.parents[1] / "tools" / "mc_publisher_lib.py"), str(tmp_path / "lib.tgz")],
                   check=True, capture_output=True)          # D-192: the obench modules publish.py imports
    import tarfile
    with tarfile.open(tmp_path / "lib.tgz") as t:
        t.extractall(d)
    r = subprocess.run([sys.executable, "-c", "import publish, truthcheck; print(publish.cstatus.__file__, "
                        "getattr(publish.cstatus, 'SIBLING', False), truthcheck.read_json.__module__)"],
                       cwd=str(tmp_path), env={"PYTHONPATH": str(d)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert str(d / "campaign_status.py") in r.stdout and " True " in r.stdout and r.stdout.strip().endswith("publish")


def test_schedule_per_job_derived_start_projection_progress_and_sum(tmp_path):
    from obench.campaign import status as S
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p._mirror_at, p._mirror_dur = time.time(), {("TC-SER-01", "os"): [300.0], ("TC-SER-01", "ch"): [60.0]}
    now = 1_800_000_000.0
    view = S.job_view({"id": "j1", "kind": "round", "estimate_h": 2, "post_plan": None})
    eta = now + 1800
    p._eta_state = {"etas": {"j1": (eta, "x")}, "views": {"j1": view}, "now": now,
                    "ms": {"j1": {"os_end": now + 600, "load_end": now + 900, "load_basis": "1M rows left"}},
                    "jss": {"j1": {"phase": "running", "run_started": P.iso(now - 3000), "conductor_run": "r1-j1",
                                   "progress": {"counters": {"rows_done": 2e9, "rows_total": 3e9,
                                                             "rows_per_s_60s": 3e5}}}},
                    "spec": {"jobs": [{"id": "j1", "kind": "round", "round": 1, "plan": "plans/x.yaml"}]}}
    steps = [{"key": "r1-COMPAT", "test": "COMPAT", "units": ["r1-COMPAT-os"], "started": P.iso(now - 3000),
              "ended": P.iso(now - 2400)},
             {"key": "r1-TC-ING-01", "test": "TC-ING-01", "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-ch"]},
             {"key": "r1-TC-SER-01", "test": "TC-SER-01", "units": ["r1-TC-SER-01-os", "r1-TC-SER-01-ch"]}]
    us = {"r1-COMPAT-os": {"status": "done", "started_at": P.iso(now - 3000), "ended_at": P.iso(now - 2400)},
          # the dashboard saw the load running from its last poll only: not the load's real start
          "r1-TC-ING-01-os": {"status": "running", "started_at": P.iso(now - 30)},
          "r1-TC-ING-01-ch": {"status": "running", "started_at": P.iso(now - 30)}}
    camp = {"jobs": [{"id": "j1"}]}
    p.add_schedules(camp, {"stacks": {"r1": {"runs": {"r1-j1": {"steps": steps, "unit_status": us}}}}})
    j = camp["jobs"][0]
    by = {r["unit"]: r for r in j["schedule"]}
    assert by["r1-TC-ING-01-os"]["start"] == P.iso(now - 2400) and by["r1-TC-ING-01-os"]["start_kind"] == "derived"
    assert by["r1-TC-ING-01-os"]["end"] == P.iso(now + 600) and by["r1-TC-ING-01-ch"]["end"] == P.iso(now + 900)
    assert by["r1-TC-ING-01-ch"]["start"] == P.iso(now + 600) and by["r1-TC-ING-01-ch"]["start_kind"] == "estimate"
    assert j["step_end"]["at"] == P.iso(now + 900) and "2.0B of 3.0B rows (67%)" in j["step_end"]["progress"]
    assert by["r1-TC-SER-01-os"]["start"] == P.iso(now + 900) and by["r1-TC-SER-01-os"]["end"] == P.iso(eta)
    assert "tier M" in by["r1-TC-SER-01-ch"]["basis"]
    assert j["schedule_check"]["adds_up"] and j["schedule_check"]["round_start_kind"] == "actual"


def test_round_job_lists_its_archived_run_report(tmp_path):
    """A round job has no parts: once its conductor has archived, report_runs lists the run's own report so the
    dashboard shows it (operations.md 6.4); a running round lists nothing."""
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p.bind["accounts"]["a"]["data_bucket"] = "data-bkt"
    js = {"kind": "round", "account": "a", "run": "s1run", "stack": "S1", "conductor_run": "s1run-smoke-a3",
          "run_started": "2026-01-01T08:00:00Z", "ended": "2026-01-01T10:00:00Z", "phase": "done"}
    runs = p.report_runs(js, None)
    assert len(runs) == 1 and runs[0]["parts"][0]["report_s3"] == \
        "s3://data-bkt/runs/s1run/conductor/s1run-smoke-a3/report/index.html"
    assert p.report_runs(dict(js, phase="running"), None) == []
    assert p.report_runs(dict(js, kind="quick"), None) == []


def test_round_job_report_shows_the_spec_tier(tmp_path):
    """A round job's state has no tier: the report list takes the job's dataset tier from the campaign spec
    (publish_full_reports passes it), so the list shows "S", not "-"."""
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p.bind["accounts"]["a"]["data_bucket"] = "data-bkt"
    js = {"kind": "round", "account": "a", "run": "s1run", "stack": "S1", "conductor_run": "s1run-smoke-a3",
          "run_started": "2026-01-01T08:00:00Z", "ended": "2026-01-01T10:00:00Z", "phase": "done"}
    assert p.report_runs(js, None, "S")[0]["parts"][0]["tier"] == "S"
    assert p.report_runs(js, None)[0]["parts"][0]["tier"] == "-"
    assert p.report_runs(dict(js, tier="M"), None, "S")[0]["parts"][0]["tier"] == "M"
    (tmp_path / "src" / "campaigns").mkdir(parents=True)
    (tmp_path / "src" / "campaigns" / "c.yaml").write_text(yaml.safe_dump(
        {"name": "c1", "dataset": {"tier": "S"}, "jobs": [{"id": "smoke", "kind": "round"}]}))
    p.bind["src"] = str(tmp_path / "src")
    assert (p.spec("c1").get("dataset") or {}).get("tier") == "S"


def test_run_report_index_names_its_job_and_links_the_merged_report(tmp_path):
    """A round campaign merges across its rounds, so a run's own index says which job and round it belongs to and
    links the campaign's merged report (full, concise, each round) instead of calling it not available; the
    quick-run wording stays for quick runs and for a round campaign whose merged report is not built yet."""
    b, h = home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    groups = [{"id": "addendum", "stack": "XA3", "exit": 0}]
    m = {"dir": "p0-xs-v2", "html": "reports/c1/merged-p0-xs-v2.html", "concise": "reports/c1/merged-p0-xs-v2--concise.html",
         "rounds": ["reports/c1/merged-p0-xs-v2--round-r1.html", "reports/c1/merged-p0-xs-v2--round-r2.html"]}
    job = {"id": "xs-r3-cs", "kind": "addendum", "round": 3, "stack": "XA3"}
    t = p.group_index("run-1", "XS", groups, job, m).decode()
    assert "Job <b>xs-r3-cs</b> (addendum), round 3, stack XA3." in t
    # served as reports/c1/run-1/XS/index.html: the merged reports are two levels up, in reports/c1/
    assert 'href="../../merged-p0-xs-v2.html"' in t and "Full report" in t
    assert 'href="../../merged-p0-xs-v2--concise.html"' in t and ">Round r2</a>" in t
    assert "not available" not in t
    assert "built when all its rounds have finished" in p.group_index("run-1", "XS", groups, job, None).decode()
    assert "not available" in p.group_index("run-1", "XS", groups, {"id": "q", "kind": "quick"}, None).decode()
    assert "not available" in p.group_index("run-1", "XS", groups).decode()

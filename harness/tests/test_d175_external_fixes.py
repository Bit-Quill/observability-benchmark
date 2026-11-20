# SPDX-License-Identifier: Apache-2.0
"""D-175: on an external OpenSearch domain the SQL query endpoints are allowed (TC-VAL's SQL variants, COMPAT's
explain of every text), and TC-CAL-01's curl cross-check authenticates like the driver: HTTP Basic from the mode-600
file, with the credentials only in a temporary mode-600 config. A domain of the stack keeps SigV4. Spec
campaigns/eu-xs-dry-run-02.yaml is eu-xs-dry-run-01 under its own name."""
import json
import os
import subprocess
import types
from pathlib import Path

import pytest
import yaml

from obench.backends.ppl import OsHttp, external_allowed
from obench.qualify import cal

ROOT = Path(__file__).resolve().parents[2]
MARKER = "pw-MARKER-d174-3c1b"


def _auth(tmp_path):
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"user": "bench-user", "password": MARKER}))
    os.chmod(f, 0o600)
    return str(f)


@pytest.mark.parametrize("path", ["/_plugins/_sql", "/_plugins/_sql/_explain", "/_plugins/_ppl",
                                  "/_plugins/_ppl/_explain"])
def test_sql_and_ppl_queries_are_allowed_on_an_external_domain(path):
    assert external_allowed("POST", path) and not external_allowed("PUT", path)
    assert not external_allowed("DELETE", path) and not external_allowed("POST", "/_plugins/_sql/close")


def test_external_sql_explain_prepares(tmp_path):
    h = OsHttp("https://x.example.test", "eu-west-1", basic_auth_file=_auth(tmp_path))
    req = h.prepare("POST", "/_plugins/_sql/_explain", {"query": "SELECT 1"})
    assert req.headers["Authorization"].startswith("Basic ")


def _fake_run(seen):
    def run(cmd, **k):
        cfg = Path(cmd[cmd.index("-K") + 1])
        seen["mode"] = oct(cfg.stat().st_mode & 0o777)
        seen["cfg"] = cfg.read_text()
        seen["dir"] = cfg.parent
        return types.SimpleNamespace(stdout="200 0.002\n" * seen["cfg"].count("url = "), stderr="", returncode=0)
    return run


def test_curl_cross_check_uses_basic_auth_on_an_external_domain(tmp_path, monkeypatch):
    http = OsHttp("https://x.example.test", "eu-west-1", basic_auth_file=_auth(tmp_path))
    seen = {}
    monkeypatch.setattr(subprocess, "run", _fake_run(seen))
    import boto3
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: pytest.fail("no AWS session for an external domain"))
    ms, bad = cal.curl_os({"region": "eu-west-1"}, http, "/_plugins/_ppl", [b'{"query": "a"}', b'{"query": "b"}'])
    assert len(ms) == 2 and bad == 0 and seen["mode"] == "0o600"
    assert "aws-sigv4" not in seen["cfg"] and "\nbasic\n" in seen["cfg"]
    assert ('user = "bench-user:%s"' % MARKER) in seen["cfg"]
    assert not seen["dir"].exists()                     # the config is removed with its directory


def test_curl_cross_check_keeps_sigv4_for_a_domain_of_the_stack(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", _fake_run(seen))
    frozen = types.SimpleNamespace(access_key="AKIDEXAMPLE", secret_key="s", token=None)
    creds = types.SimpleNamespace(get_frozen_credentials=lambda: frozen)
    import boto3
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: types.SimpleNamespace(get_credentials=lambda: creds))
    http = OsHttp("https://d.example.test", "us-west-2", signer=lambda *a: {})
    cal.curl_os({"region": "us-west-2"}, http, "/_plugins/_ppl", [b'{"query": "a"}'])
    assert 'aws-sigv4 = "aws:amz:us-west-2:es"' in seen["cfg"] and "\nbasic\n" not in seen["cfg"]


def test_eu_xs_dry_run_02_is_01_under_its_own_name():
    a = yaml.safe_load(open(ROOT / "campaigns" / "eu-xs-dry-run-01.yaml"))
    b = yaml.safe_load(open(ROOT / "campaigns" / "eu-xs-dry-run-02.yaml"))
    assert b["name"] == "eu-xs-dry-run-02" and [j["id"] for j in b["jobs"]] == ["eu-xs-dry-run-02-a"]
    for k in ("topology", "region", "pins", "placements", "dataset", "frozen"):
        assert a[k] == b[k], k
    assert dict(a["jobs"][0], id=None) == dict(b["jobs"][0], id=None)
    assert len("p0eu1ea1-eu-xs-dry-run-02-a") <= 36


# ------------------------------------------------------------------ G-15 always deletes its own index
from test_d164_g15_layout import SAMPLE, _sample, domain  # noqa: E402,F401  (the G-15 fake domain fixture)


def _recording(d):
    calls = []
    orig = d.os.json

    def json_(method, path, body=None, **k):
        calls.append((method, path))
        return orig(method, path, body, **k)
    d.os.json = json_
    return calls


@pytest.mark.parametrize("external", [False, True])
def test_g15_deletes_its_index_even_when_the_load_raises(tmp_path, monkeypatch, domain, external):  # noqa: F811
    from obench.loaders import dataset, os_bulk
    from obench.qualify import template_retest
    man = _sample(domain.root, True)
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, dest: {"manifest": man})
    real = dataset.files_for
    monkeypatch.setattr(dataset, "files_for", lambda dd, m, sig: real(str(domain.root), m, sig))

    def boom(job):
        raise RuntimeError("bulk failed")
    monkeypatch.setattr(os_bulk, "_bulk_file", boom)
    calls = _recording(domain)
    env = {"region": "eu-west-1", "os": {"count": 3, **({"external": True} if external else {})}}
    with pytest.raises(RuntimeError, match="bulk failed"):
        template_retest.retest(env, str(tmp_path), SAMPLE)
    dels = [p for m, p in calls if m == "DELETE"]
    logs = [p for m, p in calls if m == "PUT" and p.startswith("/otel-logs-g15-")]
    assert logs and logs[0] in dels                      # the index it created is gone again
    assert ("/_index_template/otel-logs-optimized" in dels) is (not external)
    assert not any(p.startswith("/otel-traces-g15-") for m, p in calls)    # it stopped at the first template


def test_g15_success_path_makes_the_same_calls_plus_a_recorded_delete(tmp_path, monkeypatch, domain):  # noqa: F811
    """No measured unit changes: on success the requests are those of before (create, load, flush, read, delete
    index, delete template, per template, in that order); the record gains `deleted`."""
    from obench.loaders import dataset
    from obench.qualify import template_retest
    man = _sample(domain.root, True)
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, dest: {"manifest": man})
    real = dataset.files_for
    monkeypatch.setattr(dataset, "files_for", lambda dd, m, sig: real(str(domain.root), m, sig))
    calls = _recording(domain)
    out = template_retest.retest({"region": "us-west-2", "os": {"count": 3}}, str(tmp_path), SAMPLE)
    kinds = [(m, p.split("?")[0].split("/")[1] if p.count("/") else p) for m, p in calls]
    for sig in ("logs", "traces"):
        seq = [m for (m, p) in calls if sig in p and "_bulk" not in p and "_cat" not in p and "_cluster" not in p]
        assert seq == ["PUT", "PUT", "POST", "DELETE", "DELETE"], (sig, seq)
    assert kinds and all(r["deleted"] == 200 for r in out["indices"].values()) and out["templates_ok"]


def test_leftovers_lists_and_drops_only_g15_indexes(monkeypatch):
    from obench.qualify import template_retest
    calls = []

    class H:
        def json(self, method, path, body=None, **k):
            calls.append((method, path))
            if method == "GET":
                return 200, [{"index": "otel-logs-g15-1795189698"}, {"index": "otel-traces-g15-17"},
                             {"index": "otel-logs-prod"}, {"index": "otel-logs-g15-x"}]
            return 200, {"acknowledged": True}
    monkeypatch.setattr(template_retest, "os_http", lambda env: H())
    r = template_retest.leftovers({}, drop=False)
    assert r["found"] == ["otel-logs-g15-1795189698", "otel-traces-g15-17"] and r["deleted"] == {}
    assert [m for m, _ in calls] == ["GET"]
    r = template_retest.leftovers({}, drop=True)
    assert sorted(p for m, p in calls if m == "DELETE") == ["/otel-logs-g15-1795189698", "/otel-traces-g15-17"]


# ------------------------------------------------------------------ D-174 failed loads on an external target
def test_failed_load_rows_need_no_aws_on_an_external_target(tmp_path, monkeypatch):
    import boto3
    import test_d174_failed_loads as FL
    from obench import failedexec
    from obench.report import campaign_tests, concise, extos
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("AWS client"))
    monkeypatch.setattr(boto3, "Session", lambda *a, **k: pytest.fail("AWS session"))
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda c, *a, **k: pytest.fail("aws CLI") if str(c[0]).endswith("aws")
                        else real(c, *a, **k))
    fl = failedexec.load_failures(FL._attempt(tmp_path))
    assert fl["failed_total"] == 2
    u = {"round": 1, "test": "TC-ING-01", "system": "os", "run": "p0eu1ea1-eu-xs-dry-run-02-a", "status": "failed",
         "gates_failed": ["G-03"], "failed_loads": fl}
    env = {"os": {"external": True, "label": "OS 3.9 (external)"}}
    full = extos.relabel(campaign_tests.fl_html([u]), extos.label(env))
    short = extos.relabel(concise.failed_html([u]), extos.label(env))
    assert "bulk 41" in full and "bulk 41" in short and "OS-OPT" not in full + short


# ------------------------------------------------------------------ Mission Control's request explanation
def test_mission_control_names_basic_auth_for_an_external_domain(tmp_path):
    import test_mc_publish as MP
    from obench.mc import explain
    from obench.mc import publish as P
    b, _ = MP.home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p.bind["src"] = str(ROOT)
    spec = {"jobs": [{"id": "j", "plan": "plans/p0-XS.yaml"}]}
    assert p.explain_doc(spec)["request"]["os"]["auth"] == "SigV4 (stripped)"          # as before
    p.bind["os"] = {"external": True}
    assert "HTTP Basic" in p.explain_doc(spec)["request"]["os"]["auth"]
    assert explain.REQUEST["os"]["auth"] == "SigV4 (stripped)"                       # the module text is unchanged

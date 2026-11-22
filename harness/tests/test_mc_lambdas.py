# SPDX-License-Identifier: Apache-2.0
"""Mission Control template and its inline Lambda code: the gate fails closed, the allowlist pattern refuses open or
wide ranges, the bucket is private, and the web function serves only app/ and data/ objects read-only."""
import base64
import json
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TPL = ROOT / "infra" / "mission-control" / "template.yaml"


class CfnLoader(yaml.SafeLoader):
    pass


def _any(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


CfnLoader.add_multi_constructor("!", _any)
T = yaml.load(TPL.read_text(), Loader=CfnLoader)


def load_fn(name, fake_boto3):
    code = T["Resources"][name]["Properties"]["Code"]["ZipFile"]
    mod = types.ModuleType("index_" + name)
    old = sys.modules.get("boto3")
    sys.modules["boto3"] = fake_boto3
    try:
        exec(compile(code, name, "exec"), mod.__dict__)
    finally:
        if old is not None:
            sys.modules["boto3"] = old
    return mod


class FakeSM:
    def __init__(self, value="x" * 40, fail=False):
        self.value, self.fail, self.calls = value, fail, 0

    def get_secret_value(self, SecretId):
        self.calls += 1
        if self.fail:
            raise RuntimeError("AccessDenied")
        return {"SecretString": self.value}


def auth_mod(monkeypatch, sm):
    fb = types.SimpleNamespace(client=lambda name: sm)
    m = load_fn("AuthFunction", fb)
    monkeypatch.setenv("SECRET_ARN", "arn:secret")
    monkeypatch.setenv("BASIC_USER", "obench")
    monkeypatch.setenv("ALLOWED_CIDRS", "198.51.100.7/32,192.0.2.0/24")
    return m


def ev(header=None, src="192.0.2.1", extra=None):
    h = {"Authorization": header} if header is not None else {}
    h.update(extra or {})
    ident = {"sourceIp": src} if src is not None else {}
    return {"headers": h, "methodArn": "arn:aws:execute-api:us-west-2:123:abc/mc/GET/api/x",
            "requestContext": {"identity": ident}, "path": "/api/x"}


def basic(u, p):
    return "Basic " + base64.b64encode(("%s:%s" % (u, p)).encode()).decode()


@pytest.mark.parametrize("hdr", [None, "", "Bearer x", "Basic !!!", basic("obench", "wrong"), basic("other", "x" * 40),
                                 "Basic " + base64.b64encode(b"obench").decode(), basic("obench", "x" * 39)])
def test_auth_denies(monkeypatch, hdr):
    m = auth_mod(monkeypatch, FakeSM())
    with pytest.raises(Exception, match="Unauthorized"):
        m.handler(ev(hdr), None)


def test_auth_fails_closed_on_secret_error(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM(fail=True))
    with pytest.raises(Exception, match="Unauthorized"):
        m.handler(ev(basic("obench", "x" * 40)), None)


def test_auth_fails_closed_on_short_secret(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM(value="short"))
    with pytest.raises(Exception, match="Unauthorized"):
        m.handler(ev(basic("obench", "short")), None)


def test_auth_allows_and_scopes_to_the_api_stage(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM())
    r = m.handler(ev(basic("obench", "x" * 40)), None)
    st = r["policyDocument"]["Statement"][0]
    assert st["Effect"] == "Allow" and st["Resource"] == "arn:aws:execute-api:us-west-2:123:abc/mc/*/*"


def _effect(r):
    return r["policyDocument"]["Statement"][0]["Effect"]


@pytest.mark.parametrize("src", ["198.51.100.7", "192.0.2.200"])
def test_auth_admits_a_listed_address_with_the_right_password(monkeypatch, src):
    m = auth_mod(monkeypatch, FakeSM())
    assert _effect(m.handler(ev(basic("obench", "x" * 40), src=src), None)) == "Allow"


@pytest.mark.parametrize("src", ["198.51.100.8", "203.0.113.5", "2001:db8::1", "", None, "not-an-address"])
def test_auth_denies_an_address_outside_the_deployed_allowlist_whatever_its_credentials(monkeypatch, src):
    """D-198: the second check of the resource policy's list. A Deny (403), and the secret is never read."""
    sm = FakeSM()
    m = auth_mod(monkeypatch, sm)
    r = m.handler(ev(basic("obench", "x" * 40), src=src), None)
    assert _effect(r) == "Deny" and r["principalId"] == "address-denied" and sm.calls == 0
    assert r["policyDocument"]["Statement"][0]["Resource"] == "arn:aws:execute-api:us-west-2:123:abc/mc/*/*"


@pytest.mark.parametrize("hdr", ["X-Forwarded-For", "x-forwarded-for", "Forwarded", "X-Real-IP", "True-Client-IP"])
def test_auth_reads_only_the_address_api_gateway_saw_never_a_forwarding_header(monkeypatch, hdr):
    m = auth_mod(monkeypatch, FakeSM())
    spoof = {hdr: "198.51.100.7" if hdr != "Forwarded" else "for=198.51.100.7"}
    r = m.handler(ev(basic("obench", "x" * 40), src="203.0.113.5", extra=spoof), None)
    assert _effect(r) == "Deny"
    # and a listed source address with a forwarding header naming an outside one is still admitted
    r = m.handler(ev(basic("obench", "x" * 40), src="198.51.100.7", extra={hdr: "203.0.113.5"}), None)
    assert _effect(r) == "Allow"


@pytest.mark.parametrize("cidrs", [None, "", "198.51.100.7/32,", "198.51.100.0/16", "0.0.0.0/0",
                                   "198.51.100.7/32,2001:db8::/64", "198.51.100.7/33", "198.51.100.1/24"])
def test_auth_fails_closed_on_a_missing_or_malformed_list(monkeypatch, cidrs):
    m = auth_mod(monkeypatch, FakeSM())
    if cidrs is None:
        monkeypatch.delenv("ALLOWED_CIDRS")
    else:
        monkeypatch.setenv("ALLOWED_CIDRS", cidrs)
    r = m.handler(ev(basic("obench", "x" * 40), src="198.51.100.7"), None)
    assert _effect(r) == "Deny"


def test_auth_wrong_password_from_a_listed_address_is_still_401(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM())
    with pytest.raises(Exception, match="Unauthorized"):
        m.handler(ev(basic("obench", "wrong"), src="198.51.100.7"), None)


def test_authorizer_gets_the_stack_allowlist_and_caches_per_source_address():
    """The function checks the list the resource policy is built from, and a cached result is keyed on the source
    address too, so a result cached for one address never answers a request from another."""
    env = T["Resources"]["AuthFunction"]["Properties"]["Environment"]["Variables"]
    assert env["ALLOWED_CIDRS"] == {"Ref": "AllowedCidrs"}
    pol = T["Resources"]["Api"]["Properties"]["Policy"]["Statement"]
    assert all(s["Condition"][k]["aws:SourceIp"] == {"Split": [",", {"Ref": "AllowedCidrs"}]}
               for s in pol for k in s["Condition"])
    a = T["Resources"]["Authorizer"]["Properties"]
    assert a["IdentitySource"].split(",") == ["method.request.header.Authorization", "context.identity.sourceIp"]
    assert a["Type"] == "REQUEST" and a["AuthorizerResultTtlInSeconds"] <= 60


class FakeS3:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objs):
        self.objs, self.keys = objs, []

    def get_object(self, Bucket, Key):
        self.keys.append(Key)
        if Key not in self.objs:
            raise self.exceptions.NoSuchKey()
        return {"Body": types.SimpleNamespace(read=lambda: self.objs[Key])}


def web(monkeypatch, objs):
    s3 = FakeS3(objs)
    m = load_fn("WebFunction", types.SimpleNamespace(client=lambda name: s3))
    monkeypatch.setenv("BUCKET", "b")
    return m, s3


def req(path, method="GET", full=None):
    return {"path": path, "httpMethod": method, "requestContext": {"path": full or "/mc" + path}}


def test_web_serves_app_and_api(monkeypatch):
    m, s3 = web(monkeypatch, {"app/index.html": b"<html>", "data/campaign.json": b"{}", "app/assets/a.js": b"x",
                              "data/quick-v1/campaign.json": b"{}"})
    assert m.handler(req("/api/quick-v1/campaign"), None)["statusCode"] == 200
    r = m.handler(req("/"), None)
    assert r["statusCode"] == 200 and r["headers"]["Cache-Control"] == "no-store"
    assert "default-src 'self'" in r["headers"]["Content-Security-Policy"]
    assert r["headers"]["Strict-Transport-Security"].startswith("max-age=")
    assert r["headers"]["X-Content-Type-Options"] == "nosniff"
    r = m.handler(req("/api/campaign"), None)
    assert r["statusCode"] == 200 and r["headers"]["Content-Type"].startswith("application/json")
    assert r["headers"]["Cache-Control"] == "no-store"
    r = m.handler(req("/assets/a.js"), None)
    assert r["statusCode"] == 200 and base64.b64decode(r["body"]) == b"x"
    assert s3.keys == ["data/quick-v1/campaign.json", "app/index.html", "data/campaign.json", "app/assets/a.js"]


@pytest.mark.parametrize("path", ["/../data/x.json", "/api/../../x", "/api/a.b", "/missing.js", "/a b", "/api/a/b/c",
                                  "/api/../x/y", "/api/A/x"])
def test_web_refuses_other_keys(monkeypatch, path):
    m, s3 = web(monkeypatch, {"app/index.html": b"x"})
    assert m.handler(req(path), None)["statusCode"] == 404
    assert all(k.startswith(("app/", "data/")) for k in s3.keys)


def test_web_is_read_only_and_redirects_the_stage_root(monkeypatch):
    m, _ = web(monkeypatch, {})
    assert m.handler(req("/", "POST"), None)["statusCode"] == 405
    r = m.handler(req("/", full="/mc"), None)
    assert r["statusCode"] == 301 and r["headers"]["Location"] == "/mc/"


def test_inline_code_fits_the_zipfile_limit():
    for n in ("AuthFunction", "WebFunction", "CmdFunction", "IndexFunction"):
        assert len(T["Resources"][n]["Properties"]["Code"]["ZipFile"]) < 4096


@pytest.mark.parametrize("v,ok", [("192.0.2.10/32", True), ("192.0.2.0/24,198.51.100.7/32", True),
                                  ("0.0.0.0/0", False), ("::/0", False), ("10.0.0.0/16", False), ("", False),
                                  ("0.0.0.0/24", False), ("192.0.2.10", False), ("192.0.2.10/32,", False),
                                  ("2001:db8::/64", False), ("300.1.1.1/32", False)])
def test_allowlist_pattern(v, ok):
    pat = T["Parameters"]["AllowedCidrs"]["AllowedPattern"]
    assert bool(re.fullmatch(pat, v)) is ok
    assert "Default" not in T["Parameters"]["AllowedCidrs"]


def test_bucket_private_and_tls_only():
    b = T["Resources"]["Bucket"]["Properties"]
    assert all(b["PublicAccessBlockConfiguration"].values()) and len(b["PublicAccessBlockConfiguration"]) == 4
    for st in T["Resources"]["BucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]:
        assert st["Effect"] == "Deny"


def test_api_policy_is_ip_conditioned_and_gateway_responses():
    pol = T["Resources"]["Api"]["Properties"]["Policy"]["Statement"]
    assert {s["Effect"] for s in pol} == {"Allow", "Deny"}
    assert all("Condition" in s for s in pol)
    assert T["Resources"]["Api"]["Properties"]["EndpointConfiguration"]["Types"] == ["REGIONAL"]
    u = T["Resources"]["Unauthorized"]["Properties"]
    assert u["StatusCode"] == "401" and "Basic" in u["ResponseParameters"]["gatewayresponse.header.WWW-Authenticate"]
    assert T["Resources"]["AccessDenied"]["Properties"]["StatusCode"] == "403"
    for k in ("RootGet", "ProxyGet"):
        p = T["Resources"][k]["Properties"]
        assert p["AuthorizationType"] == "CUSTOM" and p["HttpMethod"] == "GET"


class FakeS3W:
    def __init__(self, n=0, open_=("quick-v1", "headline-v1")):
        self.put, self.n, self.open = [], n, set(open_)

    def list_objects_v2(self, **kw):
        return {"KeyCount": self.n}

    def head_object(self, Bucket, Key):
        if Key not in {"data/%s/controls.json" % c for c in self.open}:
            raise RuntimeError("Not Found")
        return {}

    def put_object(self, **kw):
        self.put.append(kw)


def cmd(monkeypatch, controls="1", n=0, open_=("quick-v1", "headline-v1")):
    s3 = FakeS3W(n, open_)
    clients = {"s3": s3, "secretsmanager": FakeSM("k" * 48)}
    m = load_fn("CmdFunction", types.SimpleNamespace(client=lambda name: clients[name]))
    monkeypatch.setenv("BUCKET", "b")
    monkeypatch.setenv("CSRF_KEY", "arn:csrf")
    monkeypatch.setenv("CONTROLS", controls)
    return m, s3


def creq(m, body, token=True, headers=None, ip="192.0.2.1", path="/api/commands"):
    h = {"Content-Type": "application/json", "Host": "x.example"}
    if token:
        tok = json.loads(m.handler({"path": "/api/session", "httpMethod": "GET",
                                    "requestContext": {"identity": {"sourceIp": ip}}}, None)["body"])["token"]
        h["X-Obench-CSRF"] = tok if token is True else token
    h.update(headers or {})
    return m.handler({"path": path, "httpMethod": "POST", "headers": h, "body": json.dumps(body),
                      "requestContext": {"identity": {"sourceIp": "192.0.2.1"}}}, None)


HOLD = {"campaign": "quick-v1", "action": "hold", "target": "quick", "params": {}}


def test_commands_disabled_by_default(monkeypatch):
    m, s3 = cmd(monkeypatch, controls="0")
    assert creq(m, HOLD)["statusCode"] == 403 and not s3.put
    assert T["Parameters"]["ControlsEnabled"]["Default"] == "false"


def test_commands_need_a_valid_same_address_csrf_token_and_same_origin(monkeypatch):
    m, s3 = cmd(monkeypatch)
    assert creq(m, HOLD, token=False)["statusCode"] == 403
    assert creq(m, HOLD, token="1.deadbeef")["statusCode"] == 403
    assert creq(m, HOLD, ip="198.51.100.9")["statusCode"] == 403          # a token minted for another address
    assert creq(m, HOLD, headers={"Sec-Fetch-Site": "cross-site"})["statusCode"] == 403
    assert creq(m, HOLD, headers={"Origin": "https://evil.example"})["statusCode"] == 403
    assert creq(m, HOLD, headers={"Content-Type": "text/plain"})["statusCode"] == 415
    assert not s3.put


def test_commands_allowlist_teardown_confirm_rate_limit_and_queue(monkeypatch):
    m, s3 = cmd(monkeypatch)
    assert creq(m, dict(HOLD, action="rm-rf"))["statusCode"] == 400
    assert creq(m, dict(HOLD, campaign="../x"))["statusCode"] == 400
    assert creq(m, dict(HOLD, action="teardown"))["statusCode"] == 400
    assert creq(m, dict(HOLD, action="teardown", params={"confirm": "quick"}))["statusCode"] == 202
    r = creq(m, HOLD, headers={"Origin": "https://x.example", "Sec-Fetch-Site": "same-origin"})
    assert r["statusCode"] == 202
    key = s3.put[-1]["Key"]
    assert key.startswith("commands/quick-v1/") and json.loads(s3.put[-1]["Body"])["action"] == "hold"
    m2, s32 = cmd(monkeypatch, n=10)
    assert creq(m2, HOLD)["statusCode"] == 429 and not s32.put


def test_commands_iam_only_when_enabled():
    pol = T["Resources"]["CmdRole"]["Properties"]["Policies"]
    cond = [p for p in pol if isinstance(p, dict) and "If" in p]
    assert cond, "the write policy must be conditional on ControlsEnabled"
    web = json.dumps(T["Resources"]["WebRole"]["Properties"]["Policies"])
    assert "PutObject" not in web


def test_web_serves_reports_with_their_own_sandbox_csp(monkeypatch):
    m, s3 = web(monkeypatch, {"data/quick-v1/reports/run-20261108T031736/S/index.html": b"<html>r</html>",
                              "data/quick-v1/reports/run-20261108T031736/S/s-g0/report.json": b"{}"})
    r = m.handler(req("/reports/quick-v1/run-20261108T031736/S/index.html"), None)
    assert r["statusCode"] == 200
    csp = r["headers"]["Content-Security-Policy"]
    assert csp.startswith("sandbox allow-scripts") and "allow-same-origin" not in csp and "frame-ancestors 'self'" in csp
    assert "connect-src" not in csp and "default-src 'none'" in csp and r["headers"]["X-Frame-Options"] == "SAMEORIGIN"
    e = req("/reports/quick-v1/run-20261108T031736/S/s-g0/report.json")
    e["queryStringParameters"] = {"download": "1"}
    r = m.handler(e, None)
    assert r["statusCode"] == 200 and "attachment" in r["headers"]["Content-Disposition"]
    for bad in ("/reports/quick-v1/../x.html", "/reports/quick-v1/run-1/S/a/b/c.html", "/reports/Q/x.html",
                "/reports/quick-v1/run-20261108T031736/S/index.js"):
        assert m.handler(req(bad), None)["statusCode"] == 404
    # the app keeps its strict CSP and refuses to be framed
    m2, _ = web(monkeypatch, {"app/index.html": b"x"})
    h = m2.handler(req("/"), None)["headers"]
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and h["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("body", [
    {"campaign": "quick-v1", "action": "hold", "target": "quick", "params": {"reason": "check"}},
    {"campaign": "quick-v1", "action": "release", "target": "quick", "params": {}},
    {"campaign": "quick-v1", "action": "start-campaign", "target": "quick-v1", "params": {}},
    {"campaign": "quick-v1", "action": "run-test", "target": "quick",
     "params": {"tier": "XS", "only": ["TC-SER-01"], "query": "S1", "reuse_load": True}},
    {"campaign": "quick-v1", "action": "stop", "target": "quick", "params": {}},
    {"campaign": "headline-v1", "action": "lease", "target": "hv1c", "params": {}},
    {"campaign": "quick-v1", "action": "teardown", "target": "quick", "params": {"confirm": "quick"}}])
def test_queued_commands_pass_the_engine_schema(monkeypatch, body):
    """What the API queues must pass the engine's own command validator (obench.campaign.commands.validate)."""
    commands = pytest.importorskip("obench.campaign.commands")
    m, s3 = cmd(monkeypatch)
    assert creq(m, body)["statusCode"] == 202
    raw = s3.put[-1]["Body"]
    c = commands.validate(raw)
    assert c["action"] == body["action"] and c["params"] == body["params"]


def test_params_not_known_to_the_engine_are_refused(monkeypatch):
    m, s3 = cmd(monkeypatch)
    assert creq(m, dict(HOLD, params={"reason": "x", "extra": 1}))["statusCode"] == 400
    assert creq(m, dict(HOLD, target="quick@x"))["statusCode"] == 400
    assert not s3.put


def test_mc_allow_update_stack_passes_every_template_parameter():
    """deploy/mc-allow.sh updates the stack with --use-previous-template: a template parameter it does not name
    falls back to its default (ControlsEnabled reset the run controls to false)."""
    params = set(re.findall(r"^  (\w+):", _params_block(TPL.read_text()), re.M))
    sh = (ROOT / "deploy" / "mc-allow.sh").read_text()
    call = sh[sh.index("cloudformation update-stack"):sh.index("> /dev/null", sh.index("cloudformation update-stack"))]
    named = set(re.findall(r"ParameterKey=(\w+),", call))
    assert params and named == params, (sorted(params - named), sorted(named - params))
    assert "ParameterKey=ControlsEnabled,UsePreviousValue=true" in call


def _params_block(text: str) -> str:
    """The top-level Parameters: section of a CloudFormation template, up to the next top-level key."""
    lines = text.split("\n")
    i = lines.index("Parameters:")
    out = []
    for ln in lines[i + 1:]:
        if ln and not ln.startswith((" ", "#")):
            break
        out.append(ln)
    return "\n".join(out)


def test_mc_build_ships_the_tracked_tree_and_runs_the_tests_as_root():
    """infra/mission-control/build.sh ships every tracked file (a hand-kept list missed files the tests read, such as
    deploy/mc-allow.sh and obench.gates), and runs the Python tests as root: a test starts a child interpreter with only
    PYTHONPATH set, which sees system site-packages but not a non-root user's site."""
    sh = (ROOT / "infra" / "mission-control" / "build.sh").read_text()
    tar = next(ln for ln in sh.splitlines() if "src.tgz" in ln and "tar " in ln)
    assert tar.startswith("tracked_files | tar --null") and "-T -" in tar and "git ls-files -z" in sh
    dr = next(ln for ln in sh.splitlines() if ln.startswith("DR="))
    assert "docker run" in dr and " -u " not in dr
    assert next(ln for ln in sh.splitlines() if "pytest==" in ln).startswith("$DR ")


def test_commands_are_refused_for_a_campaign_whose_controls_are_closed(monkeypatch):
    """D-109: without data/<campaign>/controls.json (the campaign ended, or its engine does not read
    commands/<campaign>/ of this bucket) a command is refused instead of being queued where nothing reads it."""
    m, s3 = cmd(monkeypatch, open_=())
    r = creq(m, HOLD)
    assert r["statusCode"] == 409 and not s3.put
    m, s3 = cmd(monkeypatch, open_=("quick-v1",))
    assert creq(m, HOLD)["statusCode"] == 202 and s3.put[-1]["Key"].startswith("commands/quick-v1/")
    assert creq(m, dict(HOLD, campaign="d1-other"))["statusCode"] == 409


def test_commands_role_reads_only_the_controls_markers():
    pol = json.dumps(T["Resources"]["CmdRole"]["Properties"]["Policies"])
    assert "data/*/controls.json" in pol and "data/*\"" not in pol


class FakeS3I:
    def __init__(self, objs):
        self.objs, self.lists = objs, []

    def list_objects_v2(self, Bucket, Prefix, **kw):
        self.lists.append(Prefix)
        return {"Contents": [{"Key": k} for k in sorted(self.objs) if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        if Key not in self.objs:
            raise RuntimeError("NoSuchKey")
        return {"Body": types.SimpleNamespace(read=lambda: self.objs[Key])}


def index(monkeypatch, objs):
    s3 = FakeS3I({k: (v if isinstance(v, bytes) else json.dumps(v).encode()) for k, v in objs.items()})
    m = load_fn("IndexFunction", types.SimpleNamespace(client=lambda name: s3))
    monkeypatch.setenv("BUCKET", "b")
    r = m.handler({"path": "/api/campaigns", "httpMethod": "GET"}, None)
    return r, (json.loads(r["body"]) if r["statusCode"] == 200 else None), s3


def _iso(t):
    import time as _t
    return _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(t))


def test_index_merges_every_deployments_file_current_first_then_past_newest_first(monkeypatch):
    import time as _t
    now = _iso(_t.time())
    objs = {
        "data/index/d1.json": {"generated": now, "campaigns": [
            {"id": "d1-smoke-v1", "deployment": "d1", "status": "running", "last_poll_at": now}]},
        "data/index/d2.json": {"generated": now, "final": True, "campaigns": [
            {"id": "d2-smoke-v1", "deployment": "d2", "status": "ended", "ended_at": "2026-11-01T00:00:00Z"}]},
        "data/index/d3.json": {"generated": now, "final": True, "campaigns": [
            {"id": "d3-full-s-v1", "deployment": "d3", "status": "ended", "ended_at": "2026-11-10T00:00:00Z"}]},
        "data/index/d4.json": {"generated": "2026-01-01T00:00:00Z", "campaigns": [
            {"id": "d4-quick-v1", "deployment": "d4", "status": "done", "last_poll_at": "2026-01-01T00:00:00Z"}],
            "leases": [{"stack": "s1", "leased_to": "quick-v1", "leased_to_key": "d4-quick-v1"}]},
        "data/campaigns.json": {"campaigns": [{"id": "legacy"}]},
    }
    r, d, s3 = index(monkeypatch, objs)
    assert r["statusCode"] == 200 and s3.lists == ["data/index/"]
    assert r["headers"]["Cache-Control"] == "no-store" and r["headers"]["X-Content-Type-Options"] == "nosniff"
    ids = [x["id"] for x in d["campaigns"]]
    assert ids == ["d1-smoke-v1", "d4-quick-v1", "d3-full-s-v1", "d2-smoke-v1"]       # the same campaign id twice
    assert d["default"] == "d1-smoke-v1" and d["refused"] == [] and d["deployments"] == ["d1", "d2", "d3", "d4"]
    st = {x["id"]: x["stale"] for x in d["campaigns"]}
    assert st == {"d1-smoke-v1": False, "d4-quick-v1": True, "d3-full-s-v1": False, "d2-smoke-v1": False}
    assert d["leases"] == [{"stack": "s1", "leased_to": "quick-v1", "leased_to_key": "d4-quick-v1", "deployment": "d4"}]


def test_index_refuses_key_collisions_and_keys_of_another_deployment(monkeypatch):
    objs = {
        "data/index/d1.json": {"campaigns": [{"id": "d1-x", "deployment": "d1", "status": "running"},
                                             {"id": "d2-y", "deployment": "d1", "status": "running"},
                                             {"id": "d1-ok", "deployment": "d1", "status": "running"}]},
        "data/index/d1-x.json": {"campaigns": [{"id": "d1-x-a", "deployment": "d1-x", "status": "running"}]},
        "data/index/d1-y.json": {"campaigns": [{"id": "d1-y-a", "deployment": "d1-y", "status": "running"}]},
        "data/index/d1y.json": {"campaigns": [{"id": "d1-y-a", "deployment": "d1", "status": "running"}]},
        "data/index/BAD.json": {"campaigns": [{"id": "BAD-a", "deployment": "BAD"}]},
        "data/index/d5.json": b"{not json",
    }
    # two files claiming one key: both refused
    objs["data/index/d6.json"] = {"campaigns": [{"id": "d6-a-b", "deployment": "d6", "status": "running"}]}
    objs["data/index/d6-a.json"] = {"campaigns": [{"id": "d6-a-b", "deployment": "d6-a", "status": "running"}]}
    r, d, _ = index(monkeypatch, objs)
    ids = {x["id"] for x in d["campaigns"]}
    assert ids == {"d1-x", "d1-ok", "d6-a-b"}
    why = {(x["id"], x["deployment"]): x["why"] for x in d["refused"]}
    assert why[("d2-y", "d1")] == "not a key of this deployment" and why[("d1-y-a", "d1y")]
    # a hub deployment id has no '-': the files named d1-x, d1-y and d6-a are not read, so no key can be claimed by
    # two deployments (d6-a-b belongs to d6, the part before its first '-')
    assert d["deployments"] == ["d1", "d1y", "d6"] and not [x for x in d["refused"] if "-" in x["deployment"]]
    assert "BAD" not in json.dumps(d["deployments"])


def test_index_falls_back_to_the_single_controller_list(monkeypatch):
    r, d, _ = index(monkeypatch, {"data/campaigns.json": {"campaigns": [{"id": "c1"}], "default": "c1"}})
    assert r["statusCode"] == 200 and d["default"] == "c1"
    r, d, _ = index(monkeypatch, {})
    assert r["statusCode"] == 404


def test_index_role_lists_only_the_index_prefix_and_reads_only_index_files():
    st = T["Resources"]["IndexRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    lst = [x for x in st if x["Action"] == "s3:ListBucket"][0]
    assert lst["Condition"] == {"StringEquals": {"s3:prefix": "data/index/"}}
    get = [x for x in st if x["Action"] == "s3:GetObject"][0]
    assert json.dumps(get["Resource"]).count("data/index/*") == 1 and "data/campaigns.json" in json.dumps(get["Resource"])
    assert "PutObject" not in json.dumps(st)
    m = T["Resources"]["CampaignsGet"]["Properties"]
    assert m["AuthorizationType"] == "CUSTOM" and m["HttpMethod"] == "GET"
    assert "CampaignsGet" in T["Resources"]["Deployment"]["DependsOn"]


def test_mc_build_skips_tracked_files_missing_from_the_tree(tmp_path):
    """build.sh archives every tracked file that exists and skips, with a warning, one deleted from the working tree (as
    deploy/oneclick.py does), with GNU tar and with bsdtar (macOS), which has no --ignore-failed-read, and on macOS
    without an AppleDouble ._ entry for a file with extended attributes. A fake `git` lists the files: the build host's
    test image has no git. tarfile lists the entries: bsdtar -t hides the ._ ones."""
    import subprocess
    import tarfile
    lines = (ROOT / "infra" / "mission-control" / "build.sh").read_text().splitlines()
    start = lines.index("tracked_files() {")
    func = "\n".join(lines[start:lines.index("}", start) + 1])
    no_appledouble = next(ln for ln in lines if ln.startswith("export COPYFILE_DISABLE="))
    tar = next(ln for ln in lines if "src.tgz" in ln and "tar " in ln)
    work, out, bin_ = tmp_path / "w", tmp_path / "out", tmp_path / "bin"
    for d in (work / "sub", out, bin_):
        d.mkdir(parents=True)
    (work / "a").write_text("a")
    (work / "sub" / "c").write_text("c")
    git = bin_ / "git"
    git.write_text("#!/bin/sh\nprintf 'a\\0gone\\0sub/c\\0gone-last\\0'\n")    # the last file missing as well
    git.chmod(0o755)
    script = "set -euo pipefail\n%s\n%s\n%s\n" % (func, no_appledouble, tar)
    env = {"PATH": "%s:/usr/bin:/bin" % bin_, "OUT": str(out)}
    p = subprocess.run(["bash", "-c", script], cwd=work, env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "skipped gone (" in p.stderr and "skipped gone-last (" in p.stderr
    with tarfile.open(out / "src.tgz") as t:
        assert sorted(t.getnames()) == ["a", "sub/c"]


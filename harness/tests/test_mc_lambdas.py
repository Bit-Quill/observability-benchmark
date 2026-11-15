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
    return m


def ev(header=None):
    h = {"Authorization": header} if header is not None else {}
    return {"headers": h, "methodArn": "arn:aws:execute-api:us-west-2:123:abc/mc/GET/api/x",
            "requestContext": {"identity": {"sourceIp": "192.0.2.1"}}, "path": "/api/x"}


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
    for n in ("AuthFunction", "WebFunction", "CmdFunction"):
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
    def __init__(self, n=0):
        self.put, self.n = [], n

    def list_objects_v2(self, **kw):
        return {"KeyCount": self.n}

    def put_object(self, **kw):
        self.put.append(kw)


def cmd(monkeypatch, controls="1", n=0):
    s3 = FakeS3W(n)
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
    assert tar.startswith("git ls-files -z | tar --null") and "-T -" in tar
    dr = next(ln for ln in sh.splitlines() if ln.startswith("DR="))
    assert "docker run" in dr and " -u " not in dr
    assert next(ln for ln in sh.splitlines() if "pytest==" in ln).startswith("$DR ")

# SPDX-License-Identifier: Apache-2.0
"""The Mission Control template and its inline Lambda code: the gate fails closed and admits only a listed address with
the right password, the web function serves only app/ and data/ objects, the bucket is private, commands need
controls, a same-address CSRF token, the same origin and an allowed action, and the index function refuses keys of
another deployment."""
import base64
import json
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


def _load_template(text):
    loader = CfnLoader(text)   # a SafeLoader that also reads CloudFormation tags
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


T = _load_template(TPL.read_text())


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


def test_auth_denies(monkeypatch):
    """No header, another scheme, a malformed or wrong user or password, or a secret that cannot be read:
    Unauthorized."""
    m = auth_mod(monkeypatch, FakeSM())
    for hdr in (None, "", "Bearer x", "Basic !!!", basic("obench", "wrong"), basic("other", "x" * 40),
                "Basic " + base64.b64encode(b"obench").decode(), basic("obench", "x" * 39)):
        with pytest.raises(Exception, match="Unauthorized"):
            m.handler(ev(hdr), None)
    m = auth_mod(monkeypatch, FakeSM(fail=True))              # the secret cannot be read: fail closed
    with pytest.raises(Exception, match="Unauthorized"):
        m.handler(ev(basic("obench", "x" * 40)), None)


def test_auth_allows_and_scopes_to_the_api_stage(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM())
    r = m.handler(ev(basic("obench", "x" * 40)), None)
    st = r["policyDocument"]["Statement"][0]
    assert st["Effect"] == "Allow" and st["Resource"] == "arn:aws:execute-api:us-west-2:123:abc/mc/*/*"


def _effect(r):
    return r["policyDocument"]["Statement"][0]["Effect"]


def test_auth_denies_an_address_outside_the_deployed_allowlist_whatever_its_credentials(monkeypatch):
    """D-198: the second check of the resource policy's list. A Deny (403), and the secret is never read."""
    for src in ("198.51.100.8", "203.0.113.5", "2001:db8::1", "", None, "not-an-address"):
        sm = FakeSM()
        m = auth_mod(monkeypatch, sm)
        r = m.handler(ev(basic("obench", "x" * 40), src=src), None)
        assert _effect(r) == "Deny" and r["principalId"] == "address-denied" and sm.calls == 0, src
        assert r["policyDocument"]["Statement"][0]["Resource"] == "arn:aws:execute-api:us-west-2:123:abc/mc/*/*"


def test_auth_reads_only_the_address_api_gateway_saw_never_a_forwarding_header(monkeypatch):
    m = auth_mod(monkeypatch, FakeSM())
    for hdr in ("X-Forwarded-For", "x-forwarded-for", "Forwarded", "X-Real-IP", "True-Client-IP"):
        spoof = {hdr: "198.51.100.7" if hdr != "Forwarded" else "for=198.51.100.7"}
        r = m.handler(ev(basic("obench", "x" * 40), src="203.0.113.5", extra=spoof), None)
        assert _effect(r) == "Deny", hdr
        # and a listed source address with a forwarding header naming an outside one is still admitted
        r = m.handler(ev(basic("obench", "x" * 40), src="198.51.100.7", extra={hdr: "203.0.113.5"}), None)
        assert _effect(r) == "Allow", hdr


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


def test_web_refuses_other_keys(monkeypatch):
    m, s3 = web(monkeypatch, {"app/index.html": b"x"})
    for path in ("/../data/x.json", "/api/../../x", "/api/a.b", "/missing.js", "/a b", "/api/a/b/c", "/api/../x/y",
                 "/api/A/x"):
        assert m.handler(req(path), None)["statusCode"] == 404, path
    assert all(k.startswith(("app/", "data/")) for k in s3.keys)


def test_bucket_private_and_tls_only():
    b = T["Resources"]["Bucket"]["Properties"]
    assert all(b["PublicAccessBlockConfiguration"].values()) and len(b["PublicAccessBlockConfiguration"]) == 4
    for st in T["Resources"]["BucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]:
        assert st["Effect"] == "Deny"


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

# SPDX-License-Identifier: Apache-2.0
"""Resource attributes from the seed capture carry no capture-host identity."""
import re

from obgen import __version__
from obgen.gen import sanitize_resource


def test_capture_identity_replaced_or_dropped():
    res = {"service.name": "frontend", "cloud.account.id": "9" * 12, "cloud.provider": "aws",
           "cloud.platform": "aws_ec2", "cloud.availability_zone": "us-west-2a", "cloud.region": "us-west-2",
           "host.name": "ip-10-0-0-1", "host.id": "i-0abc", "host.arch": "arm64", "os.type": "linux",
           "os.description": "Linux 0a1b2c3d4e5f 6.0.0-0000-generic", "process.pid": 7,
           "process.creation.time": "2026-11-06T19:34:19Z", "container.id": "0a1b2c3d4e5f",
           "service.instance.id": "x", "telemetry.sdk.name": "opentelemetry"}
    out = sanitize_resource(res)
    assert out["cloud.account.id"] == "000000000000" and out["os.description"] == "Linux"
    for k in ("host.name", "host.id", "process.pid", "process.creation.time", "container.id", "service.instance.id"):
        assert k not in out
    assert out["host.arch"] == "arm64" and out["os.type"] == "linux" and out["telemetry.sdk.name"] == "opentelemetry"
    assert not any(re.search(r"\b\d{12}\b", str(v)) and v != "000000000000" for v in out.values())
    assert __version__ == "0.3.0"


# ------------------------------------------------------------------ seed-stage scrub and the identity check (D-72)
def test_scrubber_maps_capture_identity_deterministically():
    from obgen.scrub import Scrubber, scan
    s = Scrubber()
    d = dict(s.attrs([("cloud.account.id", "4" * 12), ("host.id", "i-0" + "123456789abcdef0"),
                      ("host.name", "ip-10-1-2-3"), ("os.description", "Linux 0a1b2c3d4e5f 6.0.0-0000-generic"),
                      ("cloud.provider", "aws")]))
    assert d["cloud.account.id"] == "000000000000" and d["host.id"] == "i-00000000000000000"
    assert d["host.name"] == "capture-host" and d["os.description"] == "Linux" and d["cloud.provider"] == "aws"
    raw = '"172.18.0.22:8080" frontend 172.18.0.24:50 ip-172-31-1-2 4f0e2a10-0000-11f1-8000-0a1b2c3d4e5f'
    b = s.value(raw)
    assert "172.18" not in b and "192.0.2.22:8080" in b and "192.0.2.24:50" in b and "capture-host-" in b
    assert "0a1b2c3d4e5f" not in b and "4f0e2a10-0000-11f1-8000-" in b
    assert Scrubber().value(raw) == b                                     # deterministic
    v4 = "v4-uuid 2f903184-ec9e-4290-b6cd-1ab13421d3a9"
    assert s.value(v4) == v4
    for v in d.values():
        assert not scan(v, resource=True)
    assert not scan(b)


def test_scan_rules():
    from obgen.scrub import scan
    assert "account_id" in scan("4" * 12, resource=True, key="cloud.account.id")
    assert "twelve_digits_in_resource" in scan("acct %s" % ("4" * 12), resource=True)
    assert "arn" in scan("arn:" + "aws:iam::x:role/r") and "compute_internal" in scan("h.us-west-2.compute.internal")
    assert "instance_id" in scan("i-0" + "123456789abcdef0") and not scan("i-00000000000000000")
    assert "private_ipv4" in scan("peer 10.1.2.3") and not scan("true_client_ip=10.1.2.3 request_id=ab")
    assert not scan("2f903184-ec9e-4290-b6cd-123456789012")              # a UUID tail is not an account id


def test_arrow_findings_matches_scan():
    import pyarrow as pa

    from obgen.scrub import arrow_findings, scan
    vals = ["ok", "peer 10.1.2.3", "true_client_ip=10.1.2.3 x", "arn:" + "aws:s3:::b", "i-0" + "123456789abcdef0",
            "i-00000000000000000", "2f903184-ec9e-4290-b6cd-123456789012", "Linux"]
    assert arrow_findings(pa.array(vals)) == sum(1 for v in vals if scan(v))
    assert arrow_findings(pa.array(["000000000000", "4" * 12]), resource=True) == 1


def test_account_id_is_replaced_in_every_string(tmp_path):
    import json
    from obgen.scrub import ACCOUNT_PLACEHOLDER, scrub_capture
    acct = "".join(str((i * 7 + 3) % 10) for i in range(12))
    cap, out = tmp_path / "cap", tmp_path / "out"
    cap.mkdir()
    cmd = {"key": "process.command_line", "value": {"stringValue": "mon --bucket data-x-%s --prefix runs" % acct}}
    # the metrics line names the account before any resource carries cloud.account.id
    (cap / "metrics.jsonl").write_text(json.dumps({"resourceMetrics": [{"resource": {"attributes": [cmd]}}]}) + "\n")
    res = {"attributes": [{"key": "cloud.account.id", "value": {"stringValue": acct}}]}
    (cap / "traces.jsonl").write_text(json.dumps({"resourceSpans": [{"resource": res, "scopeSpans": []}]}) + "\n")
    r = scrub_capture(str(cap), str(out))
    text = (out / "metrics.jsonl").read_text() + (out / "traces.jsonl").read_text()
    assert acct not in text and ("data-x-" + ACCOUNT_PLACEHOLDER) in text and r["identity_findings"] == {}
    # an id given by hand is replaced in a capture whose resources carry the placeholder only
    (cap / "traces.jsonl").unlink()
    r = scrub_capture(str(cap), str(tmp_path / "out2"), [acct])
    assert acct not in (tmp_path / "out2" / "metrics.jsonl").read_text()
    assert r["replaced"]["account_id_in_value"] == 1


def _acct(m):
    return "".join(str((i * m + 5) % 10) for i in range(12))


def test_identity_collected_from_parsed_attributes_in_any_member_order(tmp_path):
    from obgen.scrub import ACCOUNT_PLACEHOLDER, capture_identity, scrub_capture
    acct, inst = _acct(3), "i-0" + "fedcba9876543210"
    cap, out = tmp_path / "cap", tmp_path / "out"
    cap.mkdir()
    # an earlier trace string names the account and the instance; only a later log resource carries them as
    # attributes, serialised with `value` ahead of `key`
    span = {"name": "s", "attributes": [{"key": "aws.s3.bucket", "value": {"stringValue": "data-%s-x" % acct}}],
            "status": {"message": "on %s" % inst}}
    line = '{"resourceSpans":[{"resource":{"attributes":[]},"scopeSpans":[{"spans":[%s]}]}]}\n' % _dumps(span)
    (cap / "traces.jsonl").write_text(line)
    res = ('{"attributes":[{"value":{"stringValue":"%s"},"key":"cloud.account.id"},'
           '{"value":{"stringValue":"%s"},"key":"host.id"}]}' % (acct, inst))
    (cap / "logs.jsonl").write_text('{"resourceLogs":[{"resource":%s,"scopeLogs":[]}]}\n' % res)
    assert capture_identity(str(cap)) == {acct: "cloud.account.id", inst: "host.id"}
    r = scrub_capture(str(cap), str(out))
    text = (out / "traces.jsonl").read_text() + (out / "logs.jsonl").read_text()
    assert acct not in text and inst not in text and r["identity_findings"] == {}
    assert ("data-%s-x" % ACCOUNT_PLACEHOLDER) in text and "on i-00000000000000000" in text
    assert r["replaced"]["account_id_in_value"] == 1 and r["replaced"]["host.id_in_value"] == 1
    assert scrub_capture(str(cap), str(tmp_path / "out2")) == r                     # deterministic
    assert (tmp_path / "out2" / "traces.jsonl").read_text() == (out / "traces.jsonl").read_text()


def _dumps(o):
    import json
    return json.dumps(o, separators=(",", ":"))


def test_empty_or_malformed_identity_value_is_never_a_pattern(tmp_path):
    import json
    from obgen.scrub import Scrubber, scrub_capture
    s = Scrubber(identity={"": "cloud.account.id", "1234": "cloud.account.id"})
    assert s.identity == {}
    for bad in ("", "12345", "4" * 13, "abcdefabcdef", " " + "4" * 11):
        assert s.attr("cloud.account.id", bad) == "000000000000"
    assert s.attr("host.id", "") == "i-00000000000000000" and s.attr("container.id", "x") == "0" * 64
    assert s.identity == {}
    for v in ("frontend", "GET /api/cart", "a", "data-bucket-x"):
        assert s.value(v) == v
    # the same through a capture: an empty cloud.account.id first, other strings after it stay as they are
    cap, out = tmp_path / "cap", tmp_path / "out"
    cap.mkdir()
    res = {"attributes": [{"key": "cloud.account.id", "value": {"stringValue": ""}},
                          {"key": "service.name", "value": {"stringValue": "cart"}}]}
    rec = {"body": {"stringValue": "User viewing cart"},
           "attributes": [{"key": "user_id", "value": {"stringValue": "u-42"}}]}
    (cap / "logs.jsonl").write_text(_dumps({"resourceLogs": [{"resource": res, "scopeLogs": [
        {"logRecords": [rec, rec]}]}]}) + "\n")
    r = scrub_capture(str(cap), str(out))
    got = json.loads((out / "logs.jsonl").read_text())["resourceLogs"][0]
    assert got["resource"]["attributes"][1]["value"]["stringValue"] == "cart"
    for lr in got["scopeLogs"][0]["logRecords"]:
        assert lr == rec
    assert r["identity_values"] == 0 and "account_id_in_value" not in r["replaced"]
    import pytest
    with pytest.raises(SystemExit):
        scrub_capture(str(cap), str(tmp_path / "out3"), [""])


def test_final_scan_does_not_depend_on_the_collected_set(tmp_path):
    import pytest
    from obgen.scrub import capture_findings, scan, scrub_capture
    acct = _acct(7)
    assert scan(acct, key="aws.account.id") == ["account_id"] and scan(acct, key="accountId") == ["account_id"]
    assert not scan(acct, key="accounting.total") and not scan("000000000000", key="account_id")
    cap = tmp_path / "cap"
    cap.mkdir()
    # an account-like key that `IDENTITY_SHAPES` does not collect, and an ARN: neither is in the collected set
    rec = {"attributes": [{"value": {"stringValue": acct}, "key": "aws.account.id"}],
           "body": {"stringValue": "assumed arn:" + "aws:iam::%s:role/r" % acct}}
    (cap / "logs.jsonl").write_text(_dumps({"resourceLogs": [{"resource": {"attributes": []},
                                                              "scopeLogs": [{"logRecords": [rec]}]}]}) + "\n")
    f = capture_findings(str(cap))
    assert f == {"account_id": 1, "arn": 1}
    assert capture_findings(str(cap), [acct])["known_identity"] == 2
    with pytest.raises(SystemExit, match="account_id"):
        scrub_capture(str(cap), str(tmp_path / "out"))

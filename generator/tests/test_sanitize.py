# SPDX-License-Identifier: Apache-2.0
"""Resource attributes from the seed capture carry no capture-host identity."""
import re

from obgen import __version__
from obgen.gen import sanitize_resource


def test_capture_identity_replaced_or_dropped():
    res = {"service.name": "frontend", "cloud.account.id": "9" * 12, "cloud.provider": "aws",
           "cloud.platform": "aws_ec2", "cloud.availability_zone": "us-west-2a", "cloud.region": "us-west-2",
           "host.name": "ip-10-0-0-1", "host.id": "i-0abc", "host.arch": "arm64", "os.type": "linux",
           "os.description": "Linux f62f3f93a75e 7.0.0-1014-aws", "process.pid": 7,
           "process.creation.time": "2026-11-06T19:34:19Z", "container.id": "f62f3f93a75e",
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
    d = dict(s.attrs([("cloud.account.id", "4" * 12), ("host.id", "i-0" + "2ccb6e89e147967e"),
                      ("host.name", "ip-10-1-2-3"), ("os.description", "Linux f62f3f93a75e 7.0.0-1014-aws"),
                      ("cloud.provider", "aws")]))
    assert d["cloud.account.id"] == "000000000000" and d["host.id"] == "i-00000000000000000"
    assert d["host.name"] == "capture-host" and d["os.description"] == "Linux" and d["cloud.provider"] == "aws"
    raw = '"172.18.0.22:8080" frontend 172.18.0.24:50 ip-172-31-39-216 51081d5c-da19-11f1-8a4c-e6da95d69bbb'
    b = s.value(raw)
    assert "172.18" not in b and "192.0.2.22:8080" in b and "192.0.2.24:50" in b and "capture-host-" in b
    assert "e6da95d69bbb" not in b and "51081d5c-da19-11f1-8a4c-" in b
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
    assert "instance_id" in scan("i-0" + "2ccb6e89e147967e") and not scan("i-00000000000000000")
    assert "private_ipv4" in scan("peer 10.1.2.3") and not scan("true_client_ip=10.1.2.3 request_id=ab")
    assert not scan("2f903184-ec9e-4290-b6cd-123456789012")              # a UUID tail is not an account id


def test_arrow_findings_matches_scan():
    import pyarrow as pa

    from obgen.scrub import arrow_findings, scan
    vals = ["ok", "peer 10.1.2.3", "true_client_ip=10.1.2.3 x", "arn:" + "aws:s3:::b", "i-0" + "2ccb6e89e147967e",
            "i-00000000000000000", "2f903184-ec9e-4290-b6cd-123456789012", "Linux"]
    assert arrow_findings(pa.array(vals)) == sum(1 for v in vals if scan(v))
    assert arrow_findings(pa.array(["000000000000", "4" * 12]), resource=True) == 1

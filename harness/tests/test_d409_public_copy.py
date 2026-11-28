# SPDX-License-Identifier: Apache-2.0
"""D-409: the repository copy of a results page (obench report --public-copy). Bucket names, ARNs and AWS endpoints
are masked; anything still left (an account id, an ARN, an amazonaws.com host, an instance id, an IPv4 that is not a
version string of the page) refuses the copy and writes nothing; a dataset literal such as a pod name is kept."""
import json
import time

import pytest

from obench.report import publiccopy as P

ACCT = "000000000000"     # placeholder account, as in the other tests


def _page(body, versions=("26.10.5.57",)):
    model = {"jobs": [{"versions": {"ch": list(versions)}}], "n": 1234}
    return ('<html><body>%s<script id="model" type="application/json">%s</script></body></html>'
            % (body, json.dumps(model)))


def test_bucket_masked_whole_name():
    page = _page("raw records under <code>s3://obench-data-dep1-%s/runs/</code>" % ACCT)
    out, reps, accts = P.mask(page)
    assert "s3://<bucket>/runs/" in out and ACCT not in out and "obench-data" not in out
    assert reps == {"obench-data-dep1-%s" % ACCT: 1} and accts == [ACCT]


@pytest.mark.parametrize("name", ["obench-mc-hub-%s" % ACCT, "obench-archive-%s" % ACCT,
                                  "obench-data-dep2-%s" % ACCT])
def test_other_buckets_masked(name):
    out, reps, _ = P.mask(_page("bucket %s and s3://%s/x" % (name, name)))
    assert name not in out and out.count("<bucket>") == 2


def test_arn_masked_first():
    arn = "arn:aws:es:eu-west-1:%s:domain/dom-x" % ACCT
    out, reps, accts = P.mask(_page("domain %s here" % arn))
    assert "<arn>" in out and "arn:aws" not in out and ACCT not in out and accts == [ACCT]


def test_endpoints_masked():
    body = ("url https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com/_cat/indices and host "
            "example.s3.eu-west-1.amazonaws.com, end")
    out, reps, _ = P.mask(_page(body))
    assert "amazonaws" not in out and out.count("<endpoint>") == 2
    assert "url <endpoint> and host <endpoint>, end" in out


def test_pod_literal_is_not_an_endpoint():
    body = "where pod = 'search-23bp6ymygy-ez4q1' | stats count() as n"
    out, reps, _ = P.mask(_page(body))
    assert out == _page(body) and reps == {}


def test_version_ip_kept_other_ip_refused():
    assert P.mask(_page("ClickHouse 26.10.5.57"))[0] == _page("ClickHouse 26.10.5.57")
    with pytest.raises(P.Refused, match="IPv4"):
        P.mask(_page("node 10.1.2.3"))


@pytest.mark.parametrize("body,what", [
    ("bucket obench-data-x-%s and the account %s alone" % (ACCT, ACCT), "account id"),
    ("instance i-00000000000000c0", "instance"),
    ("ARN-like arn:aws:", "ARN"),
])
def test_refused_when_left(body, what):
    with pytest.raises(P.Refused, match=what):
        P.mask(_page(body))


def test_main_refuses_and_writes_nothing(tmp_path, capsys):
    src, dst = tmp_path / "in.html", tmp_path / "out.html"
    src.write_text(_page("instance i-00000000000000c0"))
    assert P.main(["--public-copy", str(src), str(dst)]) == 2
    assert not dst.exists() and not (tmp_path / "out.html.tmp").exists()


def test_main_writes_and_reports(tmp_path, capsys):
    src, dst = tmp_path / "in.html", tmp_path / "out.html"
    src.write_text(_page("s3://obench-data-dep1-%s/runs/" % ACCT))
    assert P.main(["--public-copy", str(src), str(dst)]) == 0
    assert json.loads(capsys.readouterr().out)["replaced"] == {"<bucket>": 1}
    assert dst.read_text() == _page("s3://<bucket>/runs/")


def test_linear_on_long_base64_runs():
    # a page with megabytes of host characters (inlined fonts) and the suffix far away must not backtrack
    blob = "A" * 3_000_000
    page = _page(blob + " x.amazonaws.com " + blob)
    t = time.time()
    out, _, _ = P.mask(page)
    assert time.time() - t < 5 and "amazonaws" not in out

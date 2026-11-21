# SPDX-License-Identifier: Apache-2.0
"""D-188: the reports print the systems' identity in full: the ClickHouse version is never taken for an address, and
the OpenSearch endpoint and domain ARN (account included) appear in the identity block of the full and concise
reports, campaign-report.json and Mission Control, while every other ARN, account id and address is still masked.
Placeholder values only: account 123456789012, documentation addresses 192.0.2.0/24 and 198.51.100.0/24."""
import json

from obench import redact
from obench.mc import publish as P
from obench.report import osident

ACCT = "123456789012"
EP = "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com"
ARN = "arn:aws:es:eu-west-1:%s:domain/bench-dom" % ACCT


def _pub():
    return P.Publisher.__new__(P.Publisher)


# ------------------------------------------------------------------ versions are not addresses

def test_error_text_keeps_versions_and_replaces_addresses():
    s = ("ClickHouse 26.10.5.57 answered; v26.10.5.57-stable; SQL plugin at tag 3.7.0.0; failed to connect to all "
         "addresses; last error: ipv4:192.0.2.17:3550; peer 198.51.100.4 refused")
    out = redact.scrub_addresses_str(s)
    assert "ClickHouse 26.10.5.57" in out and "v26.10.5.57-stable" in out and "tag 3.7.0.0" in out
    assert "192.0.2.17" not in out and "198.51.100.4" not in out
    assert out.count(redact.ADDRESS_PLACEHOLDER) == 2


def test_publisher_keeps_versions_and_replaces_addresses():
    page = ('<tr><th>CH</th><td><b>ClickHouse 26.10.5.57, open source (git 25ea79f784e1)</b></td></tr>'
            '<p>The open-source SQL plugin at tag 3.7.0.0 agrees.</p>'
            '<td>failed to connect: ipv4:192.0.2.17:3550</td><td>10.0.1.5</td>')
    out = _pub().redact_report(page)
    assert "ClickHouse 26.10.5.57" in out and "tag 3.7.0.0" in out
    assert "192.0.2.17" not in out and "10.0.1.5" not in out
    assert P.denied(out) == []
    doc = P.deny_scrub({"ch": "ClickHouse 26.10.5.57", "ip": "192.0.2.9", "err": "connect to 192.0.2.10 failed"})
    assert doc == {"ch": "ClickHouse 26.10.5.57", "ip": P.REDACTED, "err": P.REDACTED}


# ------------------------------------------------------------------ the domain ARN

def test_arn_is_derived_from_the_cluster_name_and_never_made_up():
    assert osident.derive_arn("eu-west-1", ACCT + ":bench-dom") == ARN
    assert osident.derive_arn("cn-north-1", ACCT + ":bench-dom").startswith("arn:aws-cn:es:")
    assert osident.derive_arn("eu-west-1", "bench-dom") is None           # the account was scrubbed: no ARN
    assert osident.derive_arn(None, ACCT + ":bench-dom") is None
    assert osident.domain_of_endpoint(EP) == "bench-dom"


def _ext_run(tmp_path, cluster_name=ACCT + ":bench-dom", **os_extra):
    run = tmp_path / "rid-a1"
    (run / "r1-COMPAT-os" / "a1" / "compat").mkdir(parents=True)
    env = {"region": "eu-west-1", "az_id": "euw1-az3",
           "os": dict({"external": True, "endpoint": EP, "label": "OS 3.9 (external, dedicated managers)",
                       "instance_type": "or2.4xlarge.search", "count": 3,
                       "masters": {"instance_type": "m7g.large.search", "count": 3}}, **os_extra),
           "ch": {"version": "26.10.5.57"}}
    (run / "env.redacted.json").write_text(json.dumps(env))
    (run / "r1-COMPAT-os" / "a1" / "health-before.json").write_text(json.dumps({"cluster_name": cluster_name}))
    return run, env


def test_identity_of_an_external_domain(tmp_path):
    run, env = _ext_run(tmp_path, az_choice="lowest latency of the AZ probe")
    i = osident.identity(str(run), env, {"os_version_number": "3.9.0", "ch_versions": ["26.10.5.57"]})
    assert i["arn"] == ARN and i["arn_source"] == osident.SRC_DERIVED and i["endpoint"] == EP
    assert i["masters"].startswith("3 x m7g.large.search dedicated") and i["az_id"] == "euw1-az3"
    page = osident.html({"rid-a1": i})
    for want in (EP, ARN, "derived from the domain&#x27;s cluster name", "3.9.0", "26.10.5.57", "euw1-az3",
                 "lowest latency of the AZ probe"):
        assert want in page, want


def test_identity_prefers_the_given_arn_and_says_not_known_without_one(tmp_path):
    given = "arn:aws:es:eu-west-1:%s:domain/bench-dom" % "210987654321"
    run, env = _ext_run(tmp_path, domain_arn=given)
    assert osident.identity(str(run), env)["arn_source"] == osident.SRC_GIVEN
    assert osident.identity(str(run), env)["arn"] == given
    run2, env2 = _ext_run(tmp_path / "x", cluster_name="bench-dom")        # only the scrubbed name was recorded
    i = osident.identity(str(run2), env2)
    assert i["arn"] is None and osident.NOT_KNOWN in osident.html({"r": i})
    run3, env3 = _ext_run(tmp_path / "y", cluster_name=ACCT + ":other-dom")   # another domain's name: not used
    assert osident.identity(str(run3), env3)["arn"] is None


def test_the_account_scrub_keeps_only_the_identity_blocks_domain_arn():
    page = ("<p>arn:aws:iam::%s:role/host</p>" % ACCT + osident.html({"r": {"system": "OS", "arn": ARN,
                                                                          "endpoint": EP}})
            + "<p>%s outside</p>" % ARN)
    kept_page, kept = osident.protect(page)
    out = osident.restore(redact.scrub_str(kept_page, (ACCT,)), kept)
    blk = out[out.index(osident.OPEN):out.index(osident.CLOSE)]
    assert ARN in blk and EP in blk
    assert "role/host" in out and "arn:aws:iam::%s:" % ACCT not in out
    assert "%s outside" % ARN not in out


def test_mission_control_keeps_the_domain_arn_only_in_the_identity_block():
    blk = osident.html({"r": {"system": "OS", "arn": ARN, "endpoint": EP, "ch_versions": ["26.10.5.57"]}})
    page = "<p>role arn:aws:iam::%s:role/host</p>%s<p>%s again</p>" % (ACCT, blk, ARN)
    out = _pub().redact_report(page)
    assert "<td><code>%s</code></td>" % ARN in out and EP in out and "26.10.5.57" in out
    assert "role/host" in out and ("arn:aws:iam::%s" % ACCT) not in out
    assert out.count(ARN) == 1                          # the copy outside the block is redacted
    assert P.denied(out) == []
    # a block that holds anything else the denylist matches gets no exception
    bad = _pub().redact_report(blk.replace("not known", "peer 192.0.2.44"))
    assert ARN not in bad
    # two blocks: no exception either
    assert ARN not in _pub().redact_report(blk + blk)


def test_mission_control_keeps_the_domain_arn_in_campaign_report_json():
    doc = {"systems": {"os_identity": {"r": {"arn": ARN, "endpoint": EP}},
                       "hardware": {"r": {"os": {"role_arn": "arn:aws:iam::%s:role/host" % ACCT}}},
                       "versions": {"r": {"ch_versions": ["26.10.5.57"]}}}}
    out = _pub().redact_report(json.dumps(doc))
    back = json.loads(out)
    assert back["systems"]["os_identity"]["r"]["arn"] == ARN
    assert back["systems"]["versions"]["r"]["ch_versions"] == ["26.10.5.57"]
    assert ACCT not in json.dumps(back["systems"]["hardware"])
    assert P.denied(out) == []
    # a value that is not a domain ARN gets no exception
    doc["systems"]["os_identity"]["r"]["arn"] = "arn:aws:iam::%s:role/host" % ACCT
    assert ACCT not in _pub().redact_report(json.dumps(doc))


def test_merged_reports_print_identity_and_ch_version(tmp_path, monkeypatch):
    """The full and concise merged reports and campaign-report.json of an external-domain campaign carry the identity
    block with the CH version, the endpoint and the derived ARN, and keep them through Mission Control's redaction;
    a private address in the same page is still replaced there."""
    import test_report_viz
    from test_report_concise import _build
    orig = test_report_viz.main_run

    def main_run(tmp, rid, rnd, k):
        out = orig(tmp, rid, rnd, k)
        run = out[0]
        env = json.loads((run / "env.redacted.json").read_text())
        env.update(region="eu-west-1", az_id="euw1-az3", os={"external": True, "endpoint": EP, "label": "OS ext",
                                                              "instance_type": "or2.4xlarge.search", "count": 3},
                   ch={"version": "26.10.5.57"})
        (run / "env.redacted.json").write_text(json.dumps(env))
        (run / "compat").mkdir(exist_ok=True)
        (run / "compat" / "g01-baseline.json").write_text(json.dumps(
            {"os_version_number": "3.9.0", "ch_versions": ["26.10.5.57"], "ch_git_hashes": ["25ea79f784e1" + "0" * 28]}))
        d = run / ("r%d-COMPAT-os" % rnd) / "a1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "health-before.json").write_text(json.dumps({"cluster_name": ACCT + ":bench-dom"}))
        return out
    monkeypatch.setattr(test_report_viz, "main_run", main_run)
    import test_report_concise
    monkeypatch.setattr(test_report_concise, "main_run", main_run)
    out = _build(tmp_path)
    for f in ("index.html", "concise.html", "campaign-report.json"):
        txt = (out / f).read_text()
        assert ARN in txt and EP in txt and "26.10.5.57" in txt, f
        pub = _pub().redact_report(txt + ("" if f.endswith(".json") else "<p>peer 10.0.1.5</p>"))
        assert ARN in pub and EP in pub and "26.10.5.57" in pub, f
        assert "10.0.1.5" not in pub
        assert P.denied(pub) == [] or set(P.denied(pub)) == {"64-hex id"}, (f, P.denied(pub))
    doc = json.loads((out / "campaign-report.json").read_text())
    assert {i["arn_source"] for i in doc["systems"]["os_identity"].values()} == {osident.SRC_DERIVED}


def test_declared_dedicated_managers_with_words_after_the_type_are_read():
    from obench.env import _declared_nodes
    assert _declared_nodes("3 x m7g.large.search dedicated cluster managers") == {"count": 3,
                                                                                   "instance_type": "m7g.large.search"}
    assert _declared_nodes("3 x or2.4xlarge.search") == {"count": 3, "instance_type": "or2.4xlarge.search"}
    assert _declared_nodes("none (all 3 nodes data, ingest and cluster-manager eligible)") == {}

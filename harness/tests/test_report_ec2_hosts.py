# SPDX-License-Identifier: Apache-2.0
"""The full merged report lists the self-managed EC2 hosts of each round run (instance id, ARN with the account
masked, type, AZ, AZ ID); only that one table of the full report keeps them when Mission Control publishes it."""
import json
import re
import shutil

from obench.catalog import REPO_ROOT
from obench.mc import publish as P
from obench.report import concise as C
from obench.report import envinfo
from test_d117_envinfo import _run
from test_mc_publish import home
from test_report_viz import main_run

# fake ids: the zero-padded shape of an instance id, never a real one
IDS = ["i-00000000000000c0%d" % k for k in (1, 2, 3)] + ["i-00000000000000c1a", "i-00000000000000c1b"]
IID = re.compile(r"\bi-[0-9a-f]{8,17}\b")
ACCOUNT = "111122223333"


def _hosts_env(ids=IDS):
    return {"region": "us-west-2", "az": "us-west-2a", "az_id": "usw2-az1",
            "ch": {"count": 3, "instance_type": "r8g.4xlarge",
                   "hosts": [{"name": "ch-%d" % (k + 1), "instance_id": i, "instance_type": "r8g.4xlarge",
                              "private_ip": "10.0.0.%d" % (k + 1), "private_dns": "ip-10-0-0-%d.x.internal" % (k + 1)}
                             for k, i in enumerate(ids[:3])]},
            "clients": [{"name": "cli-%s" % c, "instance_id": i, "instance_type": "c7g.8xlarge",
                         "private_ip": "10.0.1.%d" % k} for k, (c, i) in enumerate(zip("ab", ids[3:]))],
            "client_spec": {"count": 2, "instance_type": "c7g.8xlarge", "root_gb": 400},
            "resources": {"instances": list(ids)}}


def _with_hosts(run_path, env_extra):
    p = "%s/env.redacted.json" % run_path
    env = json.load(open(p))
    env.update(env_extra)
    json.dump(env, open(p, "w"))


def _table(html):
    return html[html.index(envinfo.EC2_OPEN):html.index(envinfo.EC2_CLOSE) + len(envinfo.EC2_CLOSE)]


def test_table_renders_one_row_per_host_from_the_recorded_env(tmp_path):
    a = _run(tmp_path, "r1")
    _with_hosts(a, _hosts_env())
    html, doc = envinfo.campaign_section([a], REPO_ROOT)
    t = _table(html)
    rows = re.findall(r"<tr><td>(.*?)</td></tr>", t)
    assert len(rows) == 5
    assert rows[0].split("</td><td>") == [
        "r1", "ClickHouse node 1", "<code>%s</code>" % IDS[0],
        "<code>arn:aws:ec2:us-west-2:&lt;account&gt;:instance/%s</code>" % IDS[0], "r8g.4xlarge", "us-west-2a",
        "usw2-az1"]
    assert [r.split("</td><td>")[1] for r in rows] == ["ClickHouse node 1", "ClickHouse node 2", "ClickHouse node 3",
                                                       "client A", "client B"]
    assert rows[4].split("</td><td>")[2:5] == ["<code>%s</code>" % IDS[4], "<code>arn:aws:ec2:us-west-2:&lt;account&gt;"
                                               ":instance/%s</code>" % IDS[4], "c7g.8xlarge"]
    # no address and no host name anywhere in the section
    assert "10.0." not in html and "ip-10-" not in html and "ch-1" not in html and "cli-a" not in html
    # the table sits in the hardware part, after the per-round hardware table, outside the OS-OPT tables
    assert html.index("Hardware per round") < html.index(envinfo.EC2_OPEN) < html.index("<h3>Data</h3>")
    assert html.count(envinfo.EC2_OPEN) == 1
    # the data behind it, in campaign-report.json's systems
    assert [h["instance_id"] for h in doc["ec2_hosts"]["r1"]] == IDS
    assert doc["ec2_hosts"]["r1"][3] == {"role": "client A", "instance_id": IDS[3],
                                         "arn": "arn:aws:ec2:us-west-2:<account>:instance/%s" % IDS[3],
                                         "instance_type": "c7g.8xlarge", "az": "us-west-2a", "az_id": "usw2-az1"}


def test_hosts_without_recorded_ids_show_not_recorded(tmp_path):
    env = _hosts_env()
    for h in env["ch"]["hosts"] + env["clients"]:
        del h["instance_id"]
    rows = envinfo.ec2_rows("r1", envinfo.ec2_hosts(env))
    assert len(rows) == 5 and all(r[2] == r[3] == envinfo.NOT_RECORDED for r in rows)
    assert rows[0][4:] == ["r8g.4xlarge", "us-west-2a", "usw2-az1"]
    # an id the stack's launched instances do not list, or one that is not an instance id, is not shown
    env = _hosts_env()
    env["resources"]["instances"] = IDS[1:]
    env["clients"][0]["instance_id"] = "i-<account>c1a"
    got = [r[2] for r in envinfo.ec2_rows("r1", envinfo.ec2_hosts(env))]
    assert got[0] == got[3] == envinfo.NOT_RECORDED and got[1] == "<code>%s</code>" % IDS[1]
    # only counts (an env from before the hosts were recorded): one row per host, not recorded
    rows = envinfo.ec2_rows("r1", envinfo.ec2_hosts({"ch": {"count": 3, "instance_type": "r8g.4xlarge"},
                                                     "client_spec": {"count": 2, "instance_type": "c7g.8xlarge"}}))
    assert [r[1] for r in rows][-1] == "client B" and all(r[2] == envinfo.NOT_RECORDED for r in rows)
    # nothing at all: one row that says so
    a = _run(tmp_path, "r2")
    html, _ = envinfo.campaign_section([a], REPO_ROOT)
    t = _table(html)
    assert t.count(envinfo.NOT_RECORDED) >= 2 and not IID.search(t)


def test_arn_has_the_envs_account():
    """D-191: the instance ARN carries the account the env records; `<account>` only when it records none."""
    assert envinfo.instance_arn("us-west-2", IDS[0]) == "arn:aws:ec2:us-west-2:<account>:instance/%s" % IDS[0]
    assert envinfo.instance_arn("us-west-2", IDS[0], ACCOUNT) == "arn:aws:ec2:us-west-2:%s:instance/%s" % (
        ACCOUNT, IDS[0])
    assert envinfo.instance_arn("cn-north-1", IDS[0]).startswith("arn:aws-cn:ec2:cn-north-1:<account>:")
    assert envinfo.instance_arn("us-gov-west-1", IDS[0]).startswith("arn:aws-us-gov:ec2:us-gov-west-1:<account>:")
    for region, iid in (("us-west-2", None), ("us-west-2", "vol-0000000000000000a"), (None, IDS[0]),
                        ("<region>", IDS[0])):
        assert envinfo.instance_arn(region, iid) is None
    env = _hosts_env()
    env["account"] = ACCOUNT
    html = envinfo.ec2_html(envinfo.ec2_rows("r1", envinfo.ec2_hosts(env)))
    assert html.count(ACCOUNT) == 5 and html.count("&lt;account&gt;") == 1      # five ARNs; the note


def test_notes_name_who_manages_each_role(tmp_path):
    r = _run(tmp_path, "r1")
    env, aud = json.load(open("%s/env.redacted.json" % r)), envinfo.audits(r)
    for audit in (aud, {}):
        notes = {r[0]: r[4] for r in envinfo.hardware_rows(env, audit)}
        assert notes["OS-OPT data nodes"].startswith("managed by the service; replicas 0")
        assert notes["OS-OPT dedicated masters"] == "managed by the service; cluster manager only, no data"
        assert notes["ClickHouse nodes"].startswith("self-managed EC2")
        assert notes["ClickHouse nodes"].endswith("; one shard per node, no replicas")
        assert notes["Load clients"].startswith("self-managed EC2")
        assert notes["Load clients"].endswith("; drive both systems")
        assert not any("managed by the service" in notes[k] for k in ("ClickHouse nodes", "Load clients"))
    notes = {r[0]: r[4] for r in envinfo.hardware_rows(env, aud)}
    assert notes["ClickHouse nodes"] == ("self-managed EC2, Ubuntu 24.04.5 LTS, kernel 7.0.0-1014-aws; one shard per "
                                         "node, no replicas")
    notes = {r[0]: r[4] for r in envinfo.hardware_rows(env, {})}
    assert notes["Load clients"] == "self-managed EC2; drive both systems"


def _page(extra_in="", extra_out="", env=None):
    rows = envinfo.ec2_rows("r1", envinfo.ec2_hosts(env or _hosts_env()))
    t = envinfo.ec2_html(rows).replace("</table>", extra_in + "</table>")
    return "<html><body><h2>Systems</h2><p>%s</p>%s<p>after</p></body></html>" % (extra_out, t)


def _pub(tmp_path):
    b, _ = home(tmp_path)
    return P.Publisher(str(b), None, str(tmp_path / "out"))


def test_publisher_keeps_the_table_of_the_full_report_only(tmp_path):
    assert (P.EC2_OPEN, P.EC2_CLOSE) == (envinfo.EC2_OPEN, envinfo.EC2_CLOSE)
    pub, txt = _pub(tmp_path), _page()
    assert P.denied(txt) and P.denied(txt, ec2=True) == []
    out = pub.redact_report(txt, ec2=True)
    assert out == txt and set(IID.findall(out)) == set(IDS)
    # the same page as any other report (a round report, the concise view, a JSON document): every id is replaced
    plain = pub.redact_report(txt)
    assert not IID.search(plain) and P.denied(plain) == []
    # two marked blocks: no exception at all
    two = txt + _page()
    assert not IID.search(pub.redact_report(two, ec2=True)) and P.denied(two, ec2=True)


def test_publisher_still_refuses_ids_outside_the_table_and_account_ids_anywhere(tmp_path):
    pub = _pub(tmp_path)
    # an instance id outside the table (a data sample, an answer, evidence) is denied and replaced
    txt = _page(extra_out="host.id i-00000000000000c09 in a sample")
    assert P.denied(txt, ec2=True) == [r"\bi-[0-9a-f]{8,17}\b"]
    out = pub.redact_report(txt, ec2=True)
    assert "i-00000000000000c09" not in out and set(IID.findall(out)) == set(IDS) and P.denied(out, ec2=True) == []
    # a cell in the table that is not exactly an instance id or a masked instance ARN
    for bad in ("<tr><td><code>%s</code> 10.0.0.1</td></tr>" % IDS[0], "<tr><td>%s</td></tr>" % IDS[0]):
        txt = _page(extra_in=bad)
        assert P.denied(txt, ec2=True)
        out = pub.redact_report(txt, ec2=True)
        assert not IID.search(out) and "10.0.0.1" not in out
    # D-191: an account id outside the table, inside it, and in an instance ARN is kept, and keeps the exception
    for txt in (_page(extra_out="account %s" % ACCOUNT), _page(extra_in="<tr><td>%s</td></tr>" % ACCOUNT),
                _page(extra_in="<tr><td><code>arn:aws:ec2:us-west-2:%s:instance/%s</code></td></tr>" % (
                    ACCOUNT, IDS[0]))):
        assert P.denied(txt, ec2=True) == []
        out = pub.redact_report(txt, ec2=True)
        assert out == txt
    # an address inside the table cancels the exception for the whole table
    out = pub.redact_report(_page(extra_in="<tr><td>10.0.0.9</td></tr>"), ec2=True)
    assert not IID.search(out) and "10.0.0.9" not in out


def _build(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    _with_hosts(a[0], _hosts_env())
    _with_hosts(b[0], _hosts_env(["i-00000000000000d0%d" % k for k in range(1, 6)]))
    out = tmp_path / "out-built"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    return out


def test_full_report_has_the_table_concise_view_and_published_documents_do_not(tmp_path):
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / C.FILE).read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    t = _table(full)
    assert len(set(IID.findall(t))) == 10 and "rs-a1" in t and "rs-b1" in t
    assert set(IID.findall(full)) == set(IID.findall(t))      # the ids appear in the table only
    assert not IID.search(page) and envinfo.EC2_OPEN not in page and "&lt;account&gt;:instance" not in page
    assert [h["instance_id"] for h in doc["systems"]["ec2_hosts"]["rs-a1"]] == IDS
    # publish it as Mission Control does
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    shutil.copytree(out, h / "www" / "reports" / "c1")
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert pub.publish_merged_reports(camp, st) == []
    m = camp["merged_reports"][0]
    assert m["html"] == "reports/c1/merged-c1.html" and m["concise"] == "reports/c1/merged-c1--concise.html"
    pub_dir = tmp_path / "out" / "reports"
    body = (pub_dir / "merged-c1.html").read_text()
    assert _table(body) == t and P.denied(body, ec2=True) in ([], ["64-hex id"])
    assert set(IID.findall(body)) == set(IID.findall(t))
    # every other document the publisher wrote (the merged JSON, the concise view, the round reports, the campaign
    # listing) has no instance id and no instance ARN
    others = [f for f in sorted(pub_dir.rglob("*")) if f.is_file() and f.name != "merged-c1.html"]
    assert any(f.name == "merged-c1.json" for f in others) and any(f.name == "merged-c1--concise.html" for f in others)
    for f in others:
        txt = f.read_text()
        assert not IID.search(txt) and not re.search(r"arn:aws[^\"<\s]*:instance/", txt), f.name
    assert not IID.search(json.dumps(camp))


def test_published_full_report_is_redacted_as_before_when_the_table_is_not_clean(tmp_path):
    out = _build(tmp_path)
    p = out / "index.html"
    p.write_text(p.read_text().replace(envinfo.EC2_CLOSE, "<p>10.0.0.9</p>%s" % envinfo.EC2_CLOSE))
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    shutil.copytree(out, h / "www" / "reports" / "c1")
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert pub.publish_merged_reports(camp, st) == []
    body = (tmp_path / "out" / "reports" / "merged-c1.html").read_text()
    assert "10.0.0.9" not in body and not IID.search(body)

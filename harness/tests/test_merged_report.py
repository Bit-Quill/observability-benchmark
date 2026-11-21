# SPDX-License-Identifier: Apache-2.0
"""The merged full quick report (obench.report.merge, obench.campaign.quickreport) and account ids out of every
report and the JSON it embeds (obench.redact)."""
import json
import os
import re
from pathlib import Path

import pytest

from obench import catalog, cli
from obench.campaign import quickreport
from obench.conductor import redact as env_redact
from obench.redact import find, scrub, scrub_str
from obench.report.build import build
from obench.report.merge import merge

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
ACCT = "123456789012"


def test_scrub_shapes():
    """D-191: account ids are kept in every shape; a fill map from an unmasked source fills what a capture masked."""
    for t in ("%s:obench-hv1c" % ACCT, "arn:aws:iam::%s:role/obench-hv1c-host" % ACCT, "s3://obench-data-%s/runs/x/" % ACCT,
              "rows %d bytes %d" % (10 ** 11, 3426 * 10 ** 8)):
        assert scrub_str(t) == t and scrub_str(t, [ACCT]) == t
    d = {"account": ACCT, "health": {"cluster_name": "%s:dom" % ACCT}, "n": 3426 * 10 ** 8, "k-%s" % ACCT: 1}
    assert scrub(d, [ACCT]) == d
    assert find(json.dumps(d), [ACCT])                    # the check helper still finds them
    from obench.redact import fills
    f = fills({"bucket": "obench-data-%s" % ACCT})
    assert scrub_str("s3://obench-data-<account>/runs/x/", f) == "s3://obench-data-%s/runs/x/" % ACCT


def test_env_redacted_keeps_account_ids_and_drops_secrets():
    env = {"account": ACCT, "bucket": "obench-%s" % ACCT, "role_arn": "arn:aws:iam::%s:role/r" % ACCT,
           "os": {"password": "p", "domain": "d"}}
    out = env_redact(env)
    assert out == dict(env, os={"password": "<redacted>", "domain": "d"})          # D-191


@pytest.fixture(scope="module")
def two_groups(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("qruns"))
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only", "TC-SER-01,TC-CON-01",
                     "--env", "fake", "--runs", runs, "--run-id", "g0"]) == 0
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-ING-01,TC-STO-01,TC-VAL-01", "--env", "fake", "--runs", runs, "--run-id", "g1"]) == 0
    # account ids as the live evidence carries them
    g0 = Path(runs) / "g0"
    e = json.loads((g0 / "env.redacted.json").read_text())
    e.update(account=ACCT, data_bucket="obench-data-%s" % ACCT, role_arn="arn:aws:iam::%s:role/x" % ACCT)
    (g0 / "env.redacted.json").write_text(json.dumps(e))
    ad = g0 / "r1-TC-CON-01-os" / "a1"
    (ad / "health-before.json").write_text(json.dumps({"health": {"cluster_name": "%s:obench-x" % ACCT}}))
    r = json.loads((ad / "result.json").read_text())
    r["note"] = "archived to s3://obench-data-%s/runs/x/" % ACCT
    (ad / "result.json").write_text(json.dumps(r))
    return runs


def _groups(runs):
    return [{"id": "xs-g0", "stack": "A", "conductor_run": "g0", "run_dir": os.path.join(runs, "g0")},
            {"id": "xs-g1", "stack": "D", "conductor_run": "g1", "run_dir": os.path.join(runs, "g1")}]


def test_merged_full_report(two_groups, tmp_path):
    md = str(tmp_path / "merged")
    m = merge(md, "XS", _groups(two_groups), QUICK, known=[ACCT])
    o = m["origins"]
    assert o["r1-TC-CON-01-os"]["stack"] == "A" and o["r1-TC-ING-01-os"]["stack"] == "D"
    assert o["r1-TC-SER-01-os"]["group"] == "xs-g0" and o["r1-TC-SER-01-os"]["also"][0]["group"] == "xs-g1"
    out = str(tmp_path / "out")
    build(md, out, known_accounts=[ACCT])
    html = open(os.path.join(out, "index.html")).read()
    for a in ('id="summary"', 'id="queries"', 'id="sweeps"', 'id="ingest"', 'id="answers"', 'id="validity"',
              'id="method"', 'id="origins"', 'id="q-Q7"', 'id="t-TC-CON-01"', 'id="t-TC-ING-01"', "<svg",
              "QUICK MODE: functional check", "Where each unit ran", "conductor runs of tier XS"):
        assert a in html, a
    assert "r1-TC-ING-01-os</a> <span class=\"note\">(D)</span>" in html
    for root, _, files in os.walk(str(tmp_path)):
        for f in files:
            txt = open(os.path.join(root, f), errors="replace").read()
            assert not re.search(r"[a-z]{2}-[a-z]+-\d:(?:<account>|&lt;account&gt;):", txt), os.path.join(root, f)    # D-191


def test_quickreport_builds_copies_and_keeps_the_last_runs(two_groups, tmp_path):
    www = tmp_path / "www"
    www.mkdir()
    for k in range(3):
        work = tmp_path / ("work%d" % k)
        task = {"www": str(www), "work": str(work), "run_label": "run-%d" % (k + 1), "known": [ACCT],
                "plan": QUICK, "keep": 2, "status_s3": None,
                "tiers": {"XS": [dict(g, local_dir=g["run_dir"]) for g in _groups(two_groups)]}}
        (tmp_path / "t.json").write_text(json.dumps(task))
        assert quickreport.main([str(tmp_path / "t.json")]) == 0
        os.utime(www / "runs" / ("run-%d" % (k + 1)), (1e9 + k, 1e9 + k))
    prog = json.loads((work / "progress.json").read_text())
    assert prog["state"] == "ready" and prog["step"] == "uploading" and prog["ended"]
    f = next(x for x in prog["files"] if x["path"] == "quick-XS/index.html")
    assert f["bytes"] > 10000 and len(f["sha256"]) == 64 and f["tier"] == "XS"
    assert (www / "quick-XS" / "index.html").exists()
    assert sorted(os.listdir(www / "runs")) == ["run-2", "run-3"]
    assert (www / "runs" / "run-3" / "quick-XS" / "index.html").exists()


def test_quickreport_failure_is_reported(tmp_path):
    task = {"www": str(tmp_path / "www"), "work": str(tmp_path / "w"), "run_label": "run-1",
            "tiers": {"S": [{"id": "s-g0", "stack": "C", "conductor_run": "x", "local_dir": str(tmp_path / "nope")}]}}
    (tmp_path / "t.json").write_text(json.dumps(task))
    assert quickreport.main([str(tmp_path / "t.json")]) == 1
    prog = json.loads((tmp_path / "w" / "progress.json").read_text())
    assert prog["state"] == "failed" and prog["step"] == "merging" and "no run directory" in prog["error"]
    assert not (tmp_path / "www" / "quick-S").exists()


def test_a_small_sample_p99_is_labelled_close_to_the_max():
    from obench.report.build import p99_label
    assert p99_label([float(x) for x in range(1, 21)]).endswith("(n=20, ~max)")
    assert "~max" not in p99_label([float(x) for x in range(1, 201)])


def test_merged_events_are_in_time_order(two_groups, tmp_path):
    import shutil
    runs = tmp_path / "runs"
    shutil.copytree(two_groups, runs)
    # group g0's events happen a day after g1's: the merged events.jsonl follows `ts`, not the group order
    p = runs / "g0" / "events.jsonl"
    evs = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    assert evs and all(e.get("ts") for e in evs)
    p.write_text("".join(json.dumps(dict(e, ts="2099" + e["ts"][4:])) + "\n" for e in evs))
    md = str(tmp_path / "merged")
    merge(md, "XS", _groups(str(runs)), QUICK, known=[ACCT])
    out = [json.loads(x) for x in Path(md, "events.jsonl").read_text().splitlines()]
    ts = [e["ts"] for e in out]
    assert ts == sorted(ts) and out[0]["group"] == "xs-g1" and out[-1]["group"] == "xs-g0"

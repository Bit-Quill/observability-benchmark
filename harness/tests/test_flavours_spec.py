# SPDX-License-Identifier: Apache-2.0
"""campaigns/flv1-*.yaml (D-190): per OpenSearch flavour one P0 S round and then one P0 M round on one kept stack, at
the datasets, pins and frozen loader settings of the campaigns that ran on those stacks before; the M round needs the
S round, both are round 1, each tier gets its own merged report, and the spec's os_label names the system."""
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.report import extos

ROOT = Path(__file__).resolve().parents[2]
C = ROOT / "campaigns"
# name -> (S reference, M reference, label, AZ ID, stack, an 8-character run id of the shape the kept stacks have)
FLAVOURS = {
    "flv1-os37": ("s-dry-run-04", "m-dry-run-03", "OS 3.7", "usw2-az1", "MB", "ssssssb5"),
    "flv1-os39-nomgr": ("eu-s-dry-run-02", "eu-m-dry-run-01", "OS 3.9 (external, no dedicated managers)", "euw1-az2",
                        "EA1", "sssssea1"),
    "flv1-os39-mgr": ("eu-s-dry-run-03", "eu-m-dry-run-01", "OS 3.9 (external, dedicated managers)", "euw1-az3",
                      "EA1", "sssssea1"),
}


def _y(name):
    return yaml.safe_load(open(C / (name + ".yaml")))


@pytest.mark.parametrize("name", sorted(FLAVOURS))
def test_flavour_is_s_then_m_on_one_kept_stack(name):
    sref, mref, lab, az, stack, run = FLAVOURS[name]
    s = load_spec(str(C / (name + ".yaml")))
    rs, rm = _y(sref), _y(mref)
    assert s.doc["name"] == name
    for k in ("topology", "region"):
        assert s.doc[k] == rs[k] == rm[k], k
    assert s.doc["placements"] == {az: [stack]}
    pins = dict(s.doc["pins"])
    assert pins.pop("os_label") == lab
    want = {k: v for k, v in rm["pins"].items() if k not in ("os_label", "az_id", "az_choice")}
    assert {k: v for k, v in pins.items() if k not in ("az_id", "az_choice")} == want
    if s.doc["topology"] == "headline-v2":
        assert pins["az_id"] == rm["pins"]["az_id"]                     # the controller's AZ ID
    else:
        assert pins["az_id"] == az and pins["az_choice"].startswith("the probe's pick")
    ds = s.doc["dataset"]
    assert ds["tiers"] == {"S": rs["dataset"]["tiers"]["S"], "M": rm["dataset"]["tiers"]["M"]}
    assert ds["pins"] == {"S": rs["dataset"]["pins"]["S"], "M": rm["dataset"]["pins"]["M"]}
    assert ds["tier"] == "M" and ds["manifest_sha256"] == ds["pins"]["M"]
    assert ds["prebuilt"] == rm["dataset"]["prebuilt"] and ds["samples"] == rm["dataset"]["samples"]
    assert s.doc["frozen"] == rm["frozen"] and s.doc["frozen"]["sweep"] == rs["frozen"]["sweep"]
    a, b = s.jobs
    assert (a.id, a.kind, a.stack, a.round, a.plan) == (name + "-s", "round", stack, 1, "plans/p0-S.yaml")
    assert (b.id, b.kind, b.stack, b.round, b.plan) == (name + "-m", "round", stack, 1, "plans/p0-M.yaml")
    assert a.loader_from == ["sweep"] and b.loader_from == ["sweep", "sweep-pb"]
    assert a.params["tiers"] == ["S"] and b.params["tiers"] == ["M"]
    assert not a.needs and b.needs == [a.id] and not b.run_needs
    assert not a.teardown and not b.teardown                            # the stack is kept after both (D-118)
    assert a.post_plan is None and b.post_plan is None                  # both plans carry TC-SER-06 (D-185)
    assert abs(s.doc["estimate_h"] - (a.estimate_h + b.estimate_h)) < 1e-9
    assert campreport.groups(type("E", (), {"spec": s})()) == ["S", "M"]   # one merged report per tier (D-117)
    for j in (a, b):
        rid = "%s-%s" % (run, j.id)
        assert RUN_RX.match(run) and len(rid) <= 36                     # the conductor run id is not cut
    text = (C / (name + ".yaml")).read_text()
    assert "D-176" in text and "needs the S round" in text


def test_both_plans_carry_the_over_limit_probe():
    m = _y("../plans/p0-M")
    assert any(t["id"] == "TC-SER-06" for t in m["tests"])
    assert _y("../plans/p0-S")["extends"] == "p0-M.yaml"


def test_the_flavour_labels_differ_and_the_external_hardware_is_declared():
    labs = {n: _y(n)["pins"]["os_label"] for n in FLAVOURS}
    assert len(set(labs.values())) == 3
    assert "m7g.large.search" in (C / "flv1-os39-mgr.yaml").read_text()
    t = (C / "flv1-os39-nomgr.yaml").read_text()
    assert "no dedicated cluster managers" in t and "gp3 1,000 GiB" in t


# ------------------------------------------------------------------ engine: S then M on the same existing stack
def _engine(tmp_path):
    """The flv1-os37 spec on a fake engine whose stack MB is an existing stack in usw2-az1."""
    from test_campaign import FakeEngine, fake_env

    class E(FakeEngine):
        def aws(self, acct_key):
            call = super().aws(acct_key)

            def az1(*args, **kw):
                if args[:2] == ("ec2", "describe-availability-zones"):
                    return {"AvailabilityZones": [{"ZoneName": "us-west-2a", "ZoneId": "usw2-az1"}]}
                return call(*args, **kw)
            az1.must = az1.exists = az1
            return az1
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {"MB": {"run_id": "rmb", "account": "a", "existing": True, "az_id": "usw2-az1"}}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    p = home / "stacks" / "rmb" / "env.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    e = dict(fake_env("rmb"), az_id="usw2-az1")
    e["ch"] = dict(e["ch"], tag="v26.10.5.57-stable")
    p.write_text(json.dumps(e))
    eng = E(str(C / "flv1-os37.yaml"), str(bp), log=lambda m: None)
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    return eng, home


def test_m_round_starts_on_the_same_existing_stack_when_the_s_round_is_done(tmp_path):
    eng, home = _engine(tmp_path)
    s, m = eng.spec.jobs
    for _ in range(6):
        eng.step(s)
        eng.step(m)
    jss, jsm = eng.state["jobs"][s.id], eng.state["jobs"][m.id]
    assert jss["phase"] == "running", jss.get("note") or jss.get("failures")
    assert jsm["phase"] == "pending"                                    # M waits for S, with no signal
    assert jss["conductor_run"] == "rmb-flv1-os37-s"
    upd = [c for c in eng.ssh_log if "env-run.json" in c and "loader" in c][-1]
    assert '"os_label": "OS 3.7"' in upd
    jss["phase"] = "done"                                               # the S round ended done (stack kept)
    for _ in range(6):
        eng.step(m)
    assert jsm["run"] == jss["run"] == "rmb" and jsm["phase"] == "running", jsm.get("note") or jsm.get("failures")
    assert jsm["conductor_run"] == "rmb-flv1-os37-m" and "deploy" not in jsm   # never deployed (D-170)
    run_sh = (home / "stacks" / "rmb" / "run-flv1-os37-m.sh").read_text()
    assert "--round-index 1" in run_sh and "plans/p0-M.yaml" in run_sh
    prep = (home / "stacks" / "rmb" / "prep.sh").read_text()
    assert "--tier M=datasets/v5/M/42" in prep and "--tier S=" not in prep   # the M round installs tier M only


def test_halted_s_round_leaves_the_m_round_pending(tmp_path):
    eng, _ = _engine(tmp_path)
    s, m = eng.spec.jobs
    eng.state["jobs"][s.id]["phase"] = "halted"
    for _ in range(3):
        eng.step(m)
    assert eng.state["jobs"][m.id]["phase"] == "pending"


def _merge(cmd: str, tmp_path, start: dict) -> dict:
    """Run the env-run merge the engine sends to client A against a local file."""
    argv = shlex.split(cmd.split(" && ")[0])
    assert argv[:2] == ["python3", "-c"]
    f = tmp_path / "env-run.json"
    f.write_text(json.dumps(start))
    code = argv[2].replace("/home/ubuntu/run/env-run.json", str(f))
    subprocess.run([sys.executable, "-c", code, argv[3]], check=True)
    return json.loads(f.read_text())


def test_write_run_env_puts_os_label_into_os_and_keeps_the_rest(tmp_path):
    from test_campaign import FakeEngine, fake_env
    sent = []

    class E(FakeEngine):
        def __init__(self):        # no spec or bindings needed for write_run_env
            self.ssh_log = []

        def ssh(self, env, cmd, timeout=120):
            sent.append(cmd)
            return subprocess.CompletedProcess([], 0, "", "")
    env = fake_env("rmb")
    E().write_run_env(env, {"loader": {"os_procs": 96}, "os_label": "OS 3.7"})
    out = _merge(sent[-1], tmp_path, {"os": {"domain": "obench-rmb", "count": 3}, "loader": {"old": 1}})
    assert out["os"] == {"domain": "obench-rmb", "count": 3, "label": "OS 3.7"}
    assert out["loader"] == {"os_procs": 96} and "os_label" not in out
    E().write_run_env(env, {"loader": {"os_procs": 144}})
    out2 = _merge(sent[-1], tmp_path, {"os": {"external": True, "label": "OS 3.9 (external)"}})
    assert out2["os"]["label"] == "OS 3.9 (external)"                    # no os_label: the os block is untouched


# ------------------------------------------------------------------ reports
def test_a_domain_of_the_stack_is_named_by_its_pinned_label_only():
    html = "<p>OS-OPT (Amazon OpenSearch Service, Optimized engine) and OS-OPT data nodes</p>"
    own = {"os": {"domain": "obench-x", "label": "OS 3.7"}}
    assert extos.label(own) == "OS 3.7" and not extos.is_external(own)
    out = extos.relabel(html, extos.label(own), extos.is_external(own))
    assert out == "<p>OS 3.7 (Amazon OpenSearch Service, Optimized engine) and OS 3.7 data nodes</p>"
    assert extos.DECLARED not in out and "external" not in out
    assert extos.label({"os": {"domain": "obench-x"}}) is None            # no label: unchanged, as before
    doc = {"OS-OPT": {"name": "OS-OPT"}}
    assert extos.relabel_obj(doc, "OS 3.7", False) == {"OS 3.7": {"name": "OS 3.7"}}
    ext = {"os": {"external": True, "label": "OS 3.9 (external, no dedicated managers)"}}
    assert extos.is_external(ext) and extos.DECLARED in extos.relabel(html, extos.label(ext))


def test_run_report_of_an_own_domain_gets_the_label_and_no_banner(tmp_path):
    from obench.report.build import _relabel_external
    run = tmp_path / "run"
    out = tmp_path / "out"
    run.mkdir()
    out.mkdir()
    (run / "env.redacted.json").write_text(json.dumps({"os": {"domain": "obench-x", "label": "OS 3.7"}}))
    (out / "index.html").write_text("<header>h</header><p>OS-OPT p50</p>")
    _relabel_external(str(run), [str(out)])
    assert (out / "index.html").read_text() == "<header>h</header><p>OS 3.7 p50</p>"

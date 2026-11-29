# SPDX-License-Identifier: Apache-2.0
"""Report fixes for the recovered tier M rounds (D-184, D-185): the sensitivity reading uses the over-limit probe of
the round's post-plan run (`<run>-tp`), in the round report and the merged report; a TC-SER-02 figure a `campaign
rerun` measured after TC-SER-01 on the same load is labelled "after the hot pass"; the attempts table names a
unit by its own folder (a ClickStack unit `-cs`, not `-ch`)."""
import json
import os
import shutil

from obench import catalog, cli, conductor, serialfail
from obench.backends import fake
from obench.report.build import build
from obench.rundir import RunDir, read_json, write_json
from obench.select import Selection

PLANS = os.path.join(catalog.REPO_ROOT, "plans")
QUICK = os.path.join(os.path.dirname(__file__), "fixtures", "plans", "p0-quick.yaml")
OVERLIMIT = os.path.join(os.path.dirname(__file__), "fixtures", "plans", "p0-M-overlimit.yaml")


def _run(tmp_path, name, only, serial_fail=None, queries="Q7,Q11,Q14,Q17"):
    os.environ["OBENCH_BOOT"] = "300"
    cat = catalog.load()
    plan, _ = cli.load_plan(QUICK, cat)
    env = fake.fake_env()
    if serial_fail:
        env["fake"] = {"serial_fail": serial_fail}
    runs = str(tmp_path / "runs")
    conductor.run(plan, cat, env, Selection.from_args(only=only, query=queries), runs, run_id=name)
    return RunDir(runs, name)


def _post_probe(rd, queries):
    cat = catalog.load()
    plan, _ = cli.load_plan(OVERLIMIT, cat)
    env = dict(fake.fake_env(), results_from=rd.path)
    pid = os.path.basename(rd.path.rstrip("/")) + "-tp"
    conductor.run(plan, cat, env, Selection.from_args(query=queries, reuse_load=True, round_index=1), rd.root,
                  run_id=pid)
    return RunDir(rd.root, pid)


# ------------------------------------------------------------------ (1) the probe of the post-plan run
def test_the_sensitivity_reading_uses_the_probe_of_the_post_plan_run(tmp_path):
    from obench.report.campaign import build_campaign
    rd = _run(tmp_path, "sp", "TC-VAL-01,TC-SER-02,TC-SER-01", {"Q14@os": "timeout/2"})
    assert not os.path.isdir(rd.p("r1-TC-SER-06-os"))                       # the main run has no probe
    before = json.load(open(rd.p("report", "report.json")))["sensitivity"]
    assert all(" s limit" in x for x in before["values"]["Q14"]), before["values"]
    post = _post_probe(rd, "Q7,Q14")
    res = read_json(os.path.join(post.attempt_dir("r1-TC-SER-06-os"), "result.json"))
    assert res["queries"]["Q14"]["median_ms"] > 0
    # the round report built again: the probe median of the post-plan, for the same round and system
    out = tmp_path / "round"
    build(rd.path, str(out), recorded_gates=True)
    sv = json.load(open(out / "report.json"))["sensitivity"]
    assert sv["values"]["Q14"] and all("probe median" in x for x in sv["values"]["Q14"]), sv["values"]
    assert "probe median" in (out / "index.html").read_text()
    # the merged report, from the run's own report.json written before the post-plan ran
    mo = tmp_path / "merged"
    build_campaign([rd.path], str(mo), name="synthetic", post_paths=[post.path])
    doc = json.loads((mo / "campaign-report.json").read_text())
    vals = doc["merged"]["sensitivity"]["values"]["Q14"]
    assert vals and all("probe median" in x for x in vals), vals
    assert serialfail.probe_results_with_post(type("M", (), {"path": rd.path, "units": {}})())[(1, "os")]["Q14"]


# ------------------------------------------------------------------ (2) first run after the hot pass
def _man(d, atts, cur=None):
    os.makedirs(d, exist_ok=True)
    write_json(os.path.join(d, "manifest.json"), {"attempts": [{"attempt": i + 1, "status": "done", "started": t}
                                                               for i, t in enumerate(atts)],
                                                  "current": cur or len(atts)})


def test_after_hot_pass_needs_a_hot_pass_on_the_same_load(tmp_path):
    r = str(tmp_path / "run")
    _man(os.path.join(r, "r1-TC-ING-01-os"), ["2026-11-21T01:00:00Z"])
    _man(os.path.join(r, "r1-TC-SER-02-os"), ["2026-11-21T02:00:00Z", "2026-11-21T15:48:00Z"])
    _man(os.path.join(r, "r1-TC-SER-01-os"), ["2026-11-21T02:05:00Z", "2026-11-21T15:51:00Z"])
    _man(os.path.join(r, "r1-TC-SER-02-cs"), ["2026-11-21T02:00:00Z"])          # the plan order: no label
    _man(os.path.join(r, "r1-TC-SER-01-cs"), ["2026-11-21T02:05:00Z"])
    assert serialfail.after_hot_pass(r) == {(1, "os")}
    _man(os.path.join(r, "r1-TC-ING-01-os"), ["2026-11-21T01:00:00Z", "2026-11-21T10:00:00Z"])   # a new load
    assert serialfail.after_hot_pass(r) == set()
    shutil.rmtree(os.path.join(r, "r1-TC-ING-01-os"))
    _man(os.path.join(r, "r1-LOAD-os"), ["2026-11-21T10:00:00Z"])                              # a LOAD unit too
    assert serialfail.after_hot_pass(r) == set()


def _rerun_first_run_after_hot(rd):
    """A copy of a campaign rerun: TC-SER-02 of OS-OPT gets a second attempt started after TC-SER-01."""
    u = rd.p("r1-TC-SER-02-os")
    top = read_json(os.path.join(u, "manifest.json"))
    hm = read_json(rd.p("r1-TC-SER-01-os", "manifest.json"))
    hm["attempts"][-1].update(started="2026-11-21T06:37:21Z", ended="2026-11-21T07:19:56Z")   # the hot pass, then
    write_json(rd.p("r1-TC-SER-01-os", "manifest.json"), hm)
    shutil.copytree(os.path.join(u, "a1"), os.path.join(u, "a2"))
    a2 = dict(top["attempts"][-1], attempt=2, started="2026-11-21T15:48:39Z")         # the rerun of TC-SER-02
    top["attempts"].append(a2)
    top["current"] = 2
    write_json(os.path.join(u, "manifest.json"), top)
    return u


def test_a_first_run_rerun_after_the_hot_pass_is_labelled(tmp_path):
    from obench.report.campaign import build_campaign
    a = _run(tmp_path, "fa", "TC-VAL-01,TC-SER-02,TC-SER-01")
    b = _run(tmp_path, "fb", "TC-VAL-01,TC-SER-02,TC-SER-01")
    plain = tmp_path / "plain"
    build_campaign([a.path, b.path], str(plain), name="synthetic")
    for f in ("index.html", "concise.html", "campaign-report.json"):
        assert "after the hot pass" not in (plain / f).read_text(), f
    _rerun_first_run_after_hot(a)
    assert serialfail.after_hot_pass(a.path) == {(1, "os")}
    out = tmp_path / "round"
    build(a.path, str(out), recorded_gates=True)
    page = (out / "index.html").read_text()
    assert "First-run latency (TC-SER-02), after the hot pass" in page and "OS-OPT round 1" in page
    mo = tmp_path / "merged"
    build_campaign([a.path, b.path], str(mo), name="synthetic")
    doc = json.loads((mo / "campaign-report.json").read_text())
    assert doc["tests"]["first_run_after_hot_pass"] == ["r1-os"]
    full, con = (mo / "index.html").read_text(), (mo / "concise.html").read_text()
    sec = full[full.index('id="test-TC-SER-02"'):]
    assert "round 1 ms, OS-OPT after the hot pass" in sec[:20000] and "OS-OPT round 1" in sec[:20000]
    assert "first run, after the hot pass (" in full                  # each query's latency table
    assert "first run after the hot pass (OS-OPT round 1), OS-OPT / CH" in con


# ------------------------------------------------------------------ (3) the attempts table names the unit's folder
def test_the_attempts_table_names_a_clickstack_unit_by_its_own_folder(tmp_path):
    from obench.report.campaign import build_campaign
    a = _run(tmp_path, "ca", "TC-VAL-01,TC-SER-02,TC-SER-01")
    u = a.p("r1-TC-SER-02-cs")
    top = read_json(os.path.join(u, "manifest.json"))
    shutil.copytree(os.path.join(u, "a1"), os.path.join(u, "a2"))
    top["attempts"].append(dict(top["attempts"][-1], attempt=2))
    top["current"] = 2
    write_json(os.path.join(u, "manifest.json"), top)
    mo = tmp_path / "merged"
    build_campaign([a.path], str(mo), name="synthetic")
    full = (mo / "index.html").read_text()
    i = full.index("Every attempt is kept.")
    sec = full[i:full.index("</table>", i)]
    assert "r1-TC-SER-02-cs" in sec and "r1-TC-SER-02-ch" not in sec

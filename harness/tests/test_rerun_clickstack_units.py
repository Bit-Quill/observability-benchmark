# SPDX-License-Identifier: Apache-2.0
"""A ClickStack unit (`-cs`, ClickHouse with the ClickStack schema) is rerun like a `-ch` unit on every part of the
rerun path: `obench campaign rerun` writes the signal for it (an unknown suffix is refused), the engine starts the
rerun of a halted job or of one between steps, and `obench rerun` runs it on the client the round assigns to
ClickHouse (client A in even rounds, client B in odd rounds), the OS-OPT unit of the same step on the other client.
Names and values are synthetic; fake engines only."""
import json
import os

from obench import catalog, cli, conductor, remote
from obench.backends import fake
from obench.campaign import cli as ccli, rerun as rr
from obench.select import Selection, client_for

from test_campaign import _to_running, eng  # noqa: F401  (fixture)
from test_campaign_rerun import _halt, _probe, _signal

SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")
CS = "r1-TC-SER-01-cs"
MIXED = ["r1-TC-SER-01-os", CS, "r2-TC-SER-01-cs"]


def _idle(units):
    return {"cpu_a": 1.0, "cpu_b": 0.5, "busy": False, "done": None,
            "units": {u: {"attempt": 1, "status": "invalid"} for u in units}}


def test_cli_accepts_a_clickstack_unit_and_refuses_an_unknown_suffix(eng, capsys):
    assert ccli.main(["rerun", "--bindings", eng._bp, "t0-r1", CS, "--reason", "fault", "--tag", "cs1"]) == 0
    assert json.loads((eng.home / "signals" / "rerun-t0-r1@cs1").read_text()) == {"units": [CS], "reason": "fault"}
    assert ccli.main(["rerun", "--bindings", eng._bp, "t0-r1", ",".join(MIXED), "--reason", "fault",
                      "--tag", "mix"]) == 0
    assert json.loads((eng.home / "signals" / "rerun-t0-r1@mix").read_text())["units"] == MIXED
    for bad in ("r1-TC-SER-01-xx", "r1-TC-SER-01-os,r1-TC-SER-01-cx", "r1-TC-SER-01-CS"):
        assert ccli.main(["rerun", "--bindings", eng._bp, "t0-r1", bad, "--reason", "x", "--tag", "bad"]) == 2
        assert "-cs" in capsys.readouterr().err
    assert not (eng.home / "signals" / "rerun-t0-r1@bad").exists()


def test_engine_reruns_a_clickstack_unit_of_a_halted_job_and_resumes(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    _signal(eng, "t0-r1", MIXED)
    passed = {"done": "".join("%s rc=0\n" % u for u in MIXED) + "END\n",
              "units": {u: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                            "ended": "2026-01-01T00:20:00Z"} for u in MIXED}}
    monkeypatch.setattr(rr, "_probe", _probe([_idle(MIXED), passed]))
    eng.step(j)
    assert js["phase"] == "rerunning" and [u["unit"] for u in js["rerun"]["units"]] == MIXED
    sh = (eng.home / "stacks" / js["run"] / "rerun-t0-r1-1.sh").read_text()
    for u in MIXED:
        assert "obench.cli rerun %s %s --env" % (js["conductor_run"], u) in sh
    eng.step(j)
    assert js["phase"] == "running" and js["rerun"]["resume"]["result"] == "yes"
    assert not js.get("reruns_refused")


def test_engine_reruns_a_clickstack_unit_of_a_job_between_steps(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "running" and js.get("conductor_run")
    _signal(eng, "t0-r1", [CS], tag="between")
    monkeypatch.setattr(rr, "_probe", _probe([_idle([CS])]))
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["from_phase"] == "running"
    assert [u["unit"] for u in js["rerun"]["units"]] == [CS]


def _two_round_plan(tmp_path):
    p = tmp_path / "smoke-2r.yaml"
    p.write_text("schema: obench-plan/1\nextends: %s\nname: smoke-2r\nrounds: 2\n" % SMOKE)
    return str(p)


def test_obench_rerun_runs_a_clickstack_unit_on_the_client_the_round_assigns_to_clickhouse(tmp_path):
    runs = str(tmp_path / "runs")
    cat = catalog.load()
    plan, _ = cli.load_plan(_two_round_plan(tmp_path), cat)
    env = fake.fake_env()
    assert [c["name"] for c in env["clients"]] == ["cli-a", "cli-b"]
    conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True), runs,
                  run_id="cs2", report=False)
    want = {"r1-TC-SER-01-os": "cli-a", "r1-TC-SER-01-cs": "cli-b",      # odd round: client A drives OS-OPT
            "r2-TC-SER-01-os": "cli-b", "r2-TC-SER-01-cs": "cli-a"}      # even round: client A drives ClickHouse
    for u in MIXED + ["r2-TC-SER-01-os"]:
        r = conductor.rerun(runs, "cs2", u, env=fake.fake_env(), reason="client fault")
        assert r["unit"] == u and r["status"] == "done"
        man = json.loads(open(os.path.join(runs, "cs2", u, "manifest.json")).read())
        last = man["attempts"][-1]
        assert last["attempt"] == 2 and last["system"] == u.rsplit("-", 1)[1] and last["client"] == want[u]
        assert man["attempts"][0]["client"] == want[u] and man["attempts"][0]["superseded"]["reason"] == "client fault"
    st = json.loads(open(os.path.join(runs, "cs2", "state.json")).read())
    rec = [s for s in st["steps"] if CS in s["units"]][0]
    assert [x["unit"] for x in rec["reruns"]] == ["r1-TC-SER-01-os", CS]


def test_a_clickstack_unit_runs_remotely_on_the_clickhouse_client_like_a_ch_unit():
    env = {"clients": [{"name": "cli-a", "private_dns": "a.x"}, {"name": "cli-b", "private_dns": "b.x"}],
           "_local_client": "cli-a"}
    for rnd, ch_client, host in ((1, "cli-b", "b.x"), (2, "cli-a", None)):
        assert client_for(env, rnd, "cs") == client_for(env, rnd, "ch") == ch_client != client_for(env, rnd, "os")
        assert remote.remote_host(env, client_for(env, rnd, "cs")) == host

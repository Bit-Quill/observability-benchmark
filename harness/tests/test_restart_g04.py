# SPDX-License-Identifier: Apache-2.0
"""G-04 phase rule on ClickHouse, sample copy to a stack account, and the engine's restart-<job>@<tag> signal."""
import json
import subprocess

import pytest

from obench.campaign import dropattempt, engine as eng_mod
from obench.qualify import hooks

from test_campaign import _to_running, eng  # noqa: F401  (fixture)


# ------------------------------------------------------------------ G-04
class FakeCh:
    merges = 2
    down = ()

    def __init__(self, env):
        self.hosts = ["h1", "h2", "h3"]

    def query(self, sql, host=None, **k):
        if host in self.down:
            raise ConnectionError("refused")
        return {"rows": [[self.merges, 0, 100]]}


@pytest.fixture
def fake_ch(monkeypatch):
    import obench.backends.chhttp as chh
    FakeCh.merges, FakeCh.down = 2, ()
    monkeypatch.setattr(chh, "ChHttp", FakeCh)
    return FakeCh


@pytest.mark.parametrize("phase", ["after", "probe-after"])
def test_g04_after_records_merges_without_failing(fake_ch, phase):
    r = hooks.g04({}, "ch", phase, settle_s=0)
    assert r["status"] == "pass" and r["problems"] == []
    assert len(r["background"]) == 3 and "2 merges" in r["background"][0]
    assert r["nodes"]["h1"]["merges"] == 2


def test_g04_before_still_requires_no_merges(fake_ch):
    r = hooks.g04({}, "ch", "before", settle_s=0)
    assert r["status"] == "fail" and "merges" in r["detail"]
    fake_ch.merges = 0
    assert hooks.g04({}, "ch", "before", settle_s=0)["status"] == "pass"


def test_g04_after_fails_on_a_node_that_does_not_answer(fake_ch):
    fake_ch.down = ("h2",)
    r = hooks.g04({}, "ch", "after", settle_s=0)
    assert r["status"] == "fail" and r["problems"] == ["h2: no answer"]


def test_g04_os_after_unchanged(monkeypatch):
    monkeypatch.setattr(hooks, "os_health", lambda env: {"problems": ["status yellow"], "health": {}})
    assert hooks.g04({}, "os", "after", settle_s=0)["status"] == "fail"


# ------------------------------------------------------------------ samples in the stack account
def test_spec_lists_the_g15_sample(eng):  # noqa: F811
    import inspect

    from obench import qualify
    smp = eng.spec.doc["dataset"]["samples"]
    assert any(s["prefix"] in inspect.getsource(qualify) for s in smp.values())
    assert all(len(s["manifest_sha256"]) == 64 for s in smp.values())


def test_round_in_second_account_copies_samples_first(eng):  # noqa: F811
    ready = set()
    orig = eng.aws

    def aws(ak):
        call = orig(ak)

        def exists(*args, **k):
            key = args[args.index("--key") + 1] if "--key" in args else ""
            if key.startswith("samples/"):
                return key in ready
            return call(*args, **k)
        exists.must = call.must
        exists.exists = exists
        return exists
    eng.aws = aws
    j = eng.spec.job("t0-r2")
    eng.cap = {"a": 0, "b": 200}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(3):
        eng.step(j)
    js = eng.state["jobs"]["t0-r2"]
    assert js["account"] == "b" and js["phase"] == "checking"
    bgdir = eng.home / "bg"
    sc = [p for p in bgdir.iterdir() if p.name.startswith("samples-")]
    assert sc and any(e["kind"] == "samples_copy" for e in eng.state["events"])
    ready.add("samples/v3/XS-sortbug-repro/_READY")
    eng.step(j)
    eng.step(j)
    assert js["phase"] in ("preparing", "ready")


def test_samples_copy_command(eng):  # noqa: F811
    seen = {}
    eng.bg = lambda name, cmd, cwd=None: seen.setdefault("cmd", cmd) and {"name": name, "pid": 1, "dir": "/x"}
    orig = eng.aws

    def aws(ak):
        call = orig(ak)

        def exists(*a, **k):
            return False if "samples/v3/XS-sortbug-repro/_READY" in a else call(*a, **k)
        exists.must = call.must
        exists.exists = exists
        return exists
    eng.aws = aws
    js = {"account": "b", "run": "rd"}
    assert eng.samples_ready(eng.spec.job("t0-r2"), js) is False
    c = seen["cmd"]
    assert "obench.campaign.dscopy --src s3://d1/samples/v3/XS-sortbug-repro/ --dst s3://d2/samples/v3/XS-sortbug-repro/" in c
    assert "--src-profile -" in c and "--profile pb" in c and "--pinned a71a12b5141e" in c and "samples/v3/XS-sortbug-repro/" in c
    assert eng.samples_ready(eng.spec.job("t0-r2"), {"account": "a", "run": "rc"}) is True


# ------------------------------------------------------------------ restart-<job>@<tag>
def _restart(eng, jid, sig="restart-%s@x"):  # noqa: F811
    eng.state["signals"][sig % jid] = eng_mod.iso()


def test_restart_running_round_makes_a_new_attempt(eng):  # noqa: F811
    j = _to_running(eng, "t0-r2")
    js = eng.state["jobs"]["t0-r2"]
    assert js["conductor_run"] == "rd-t0-r2"
    _restart(eng, "t0-r2")
    eng.step(j)
    assert js["phase"] == "aborting" and js["restart"]["conductor_run"] == "rd-t0-r2"
    sh = (eng.home / "stacks" / "rd" / "abort-t0-r2-1.sh").read_text()
    assert "CR=rd-t0-r2" in sh and "s3://d2/runs/rd/aborted-1/rd-t0-r2/" in sh and "--round 2" in sh
    assert subprocess.run(["bash", "-n", "-c", sh]).returncode == 0
    assert 'PAT="[${CR:0:1}]${CR:1}"' in sh and "for p in \\$(pgrep -f -- '$PAT')" in sh
    assert "tar -xzf ~/camp/code-" in sh and "cd ~/camp/abort-code-1/harness" in sh
    eng.step(j)
    assert js["phase"] == "aborting"                       # not done yet
    eng.remote = {"abort-t0-r2-1.done": "ABORT=ok archived"}
    eng.step(j)
    assert js["phase"] == "checking" and js["attempt"] == 2 and len(js["aborted"]) == 1
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.step(j)
    assert js["phase"] == "preparing"
    eng.step(j)
    eng.step(j)
    assert js["phase"] == "running" and js["conductor_run"] == "rd-t0-r2-a2"
    assert js["record"]["attempt"] == 2 and js["record"]["aborted_attempts"][0]["conductor_run"] == "rd-t0-r2"
    run_sh = (eng.home / "stacks" / "rd" / "run-t0-r2.sh").read_text()
    assert "--run-id rd-t0-r2-a2" in run_sh
    eng.step(j)                                            # the same signal is not applied twice
    assert js["phase"] == "running" and js["restarts_done"] == ["restart-t0-r2@x"]


def test_restart_halted_round_and_ignore_others(eng):  # noqa: F811
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    eng.set_phase("t0-r1", "halted", "conductor ended: qual_failed; TC-ENV-03 did not pass")
    eng.step(j)
    assert js["phase"] == "halted"
    _restart(eng, "t0-r1")
    eng.step(j)
    assert js["phase"] == "aborting" and "TC-ENV-03" in js["restart"]["reason"]
    _restart(eng, "sweep")
    eng.step(eng.spec.job("sweep"))
    assert any(e["kind"] == "restart_ignored" for e in eng.state["events"])
    assert eng.state["jobs"]["sweep"]["phase"] != "aborting"


def test_restart_failure_halts(eng):  # noqa: F811
    j = _to_running(eng, "t0-r3")
    _restart(eng, "t0-r3")
    eng.step(j)
    eng.remote = {"abort-t0-r3-1.done": "ABORT=fail archive"}
    eng.step(j)
    assert eng.state["jobs"]["t0-r3"]["phase"] == "halted"


def test_dropattempt_names():
    env = {"round_targets": {"2": {"load": "r2", "os_logs": "obench-logs-r2", "os_spans": "obench-spans-r2",
                                   "os_qlogs": "obench-qlogs-r2", "clickhouse_database": "obench_r2"}}}
    ns = dropattempt.names_of(env, "rd-t0-r2", 2)
    assert ns[0]["os_logs"] == "obench-logs-r2"
    assert any(n["os_logs"].endswith("-scl") for n in ns) and len(ns) == 3
    ns = dropattempt.names_of({}, "rd-t0-r2", 1)
    assert ns[0]["os_logs"] == "obench-logs-rdt0r2-r1"


# ------------------------------------------------------------------ archive cache is per destination
def test_archive_to_a_second_prefix_uploads_everything(tmp_path, monkeypatch):
    import boto3

    from obench import archive
    store = {}

    class S3:
        def upload_file(self, p, b, k):
            store[k] = len(open(p, "rb").read())

        def get_paginator(self, _):
            class Pg:
                def paginate(self, Bucket, Prefix):
                    return [{"Contents": [{"Key": k, "Size": v} for k, v in store.items() if k.startswith(Prefix)]}]
            return Pg()
    monkeypatch.setattr(boto3, "client", lambda *a, **k: S3())
    rd = tmp_path / "run"
    (rd / "u").mkdir(parents=True)
    (rd / "u" / "result.json").write_text("{}")
    (rd / "run.json").write_text("{}")
    assert archive.archive(str(rd), "s3://b/runs/x/conductor/c/")["ok"]
    r = archive.archive(str(rd), "s3://b/runs/x/aborted-1/c/")
    assert r["ok"] and r["uploaded"] == 2 and "runs/x/aborted-1/c/u/result.json" in store
    assert archive.archive(str(rd), "s3://b/runs/x/aborted-1/c/")["uploaded"] == 0


def test_restart_tune_aborts_the_trial_and_starts_over(eng):  # noqa: F811
    from test_tuning import _run_dir  # noqa: F401
    eng.state["jobs"]["rehearsal"]["phase"] = "done"
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    eng.remote = {"prep.done": "PREP=ok code abc", "tune-preflight.json": "{}"}
    for _ in range(3):
        eng.step(t)
    assert js["phase"] == "trials" and js["current_trial"]["conductor_run"] == "ra-tune-t0"
    eng.state["signals"]["restart-tune@x"] = eng_mod.iso()
    eng.step(t)
    assert js["phase"] == "aborting" and js["restart"]["conductor_run"] == "ra-tune-t0"
    sh = (eng.home / "stacks" / "ra" / "abort-tune-1.sh").read_text()
    assert "CR=ra-tune-t0" in sh and "--round 1" in sh
    eng.remote = {"abort-tune-1.done": "ABORT=ok archived"}
    eng.step(t)
    assert js["phase"] == "pending" and js["attempt"] == 2 and not js.get("trials") and not js.get("current_trial")
    eng.remote = {"prep.done": "PREP=ok code abc", "tune-preflight.json": "{}"}
    for _ in range(3):
        eng.step(t)
    assert js["phase"] == "trials" and js["current_trial"]["conductor_run"] == "ra-tune-t0-a2"


def test_hold_and_release(eng):  # noqa: F811
    import time as _t
    j = eng.spec.job("t0-r2")
    js = eng.state["jobs"]["t0-r2"]
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    (d / "hold-all@q").write_text("M work held: XS/S quick-mode phase")
    eng.state["signals"]["hold-all@q"] = eng_mod.iso()
    eng.cap = {"a": 0, "b": 200}
    eng.step(j)
    assert js["phase"] == "pending" and js["held"]["reason"] == "M work held: XS/S quick-mode phase"
    from obench.campaign.status import build
    out = build(eng)
    row = next(x for x in out["jobs"] if x["id"] == "t0-r2")
    assert row["phase"] == "held" and row["underlying_phase"] == "pending"
    _t.sleep(1.1)
    eng.state["signals"]["release-t0-r2@q"] = eng_mod.iso()
    eng.step(j)
    assert "held" not in js and js["phase"] == "deploying"
    assert not str(js.get("note") or "").startswith("held: ")       # the hold's note goes with the hold

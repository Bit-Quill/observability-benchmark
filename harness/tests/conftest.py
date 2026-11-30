# SPDX-License-Identifier: Apache-2.0
"""Shared fake runs for the end-to-end checks.

Each fixture runs once per test session (once per worker in a parallel run) on the fake backend:

- `w1_run`: a W1 quick run of tier XS (plans/quick.yaml, round 1) with every query, load, sweep and open-loop test
  the merged report reads, and its round report;
- `w1_run2`: a second, short W1 run (answer check and serial test), so a merged report has two rounds;
- `w1_merged`: the merged campaign report of the two W1 runs;
- `w2_run`: a W2 run of tier S (plans/w2-S.yaml) on the W2 sample data, with its round report.

Tests read these folders and never change them. A test that changes a run works on a copy (`copy_run`)."""
import shutil
from pathlib import Path

import pytest

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.report.campaign import build_campaign
from obench.select import Selection

REPO = Path(catalog.REPO_ROOT)
QUICK = str(REPO / "plans" / "quick.yaml")
W2_SAMPLE = REPO / "samples" / "w2"
BOOT = "200"          # bootstrap resamples: enough for the checks, and fast
W1_UNITS = ("COMPAT,TC-CAL-01,TC-ING-01,TC-STO-01,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,TC-SER-04,TC-AA-01,"
            "TC-CON-01,TC-CON-02,TC-MIX-01,TC-FRS-01,TC-DSH-01,TC-ALR-01,TC-WIN-01")
W1_SHORT_UNITS = "TC-VAL-01,TC-SER-01"
W2_UNITS = "TC-CAL-01,COMPAT,TC-ING-01,TC-STO-01,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,TC-SER-04,TC-AA-01"


def quick_run(runs, run_id, only):
    """A W1 quick run of tier XS, round 1, of the tests in `only`, with its round report."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OBENCH_BOOT", BOOT)
        assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only", only,
                         "--env", "fake", "--runs", str(runs), "--run-id", run_id]) == 0
    return Path(runs) / run_id


def w2_env():
    """The fake env with the W2 sample dataset as the tier S dataset."""
    env = fake.fake_env()
    env["datasets_w2"] = {"S": {"manifest": str(W2_SAMPLE / "XS.manifest.json"), "root": "fake://w2/S",
                                "pools": str(W2_SAMPLE / "XS.pools.json")}}
    return env


@pytest.fixture(scope="session")
def w1_run(tmp_path_factory):
    return quick_run(tmp_path_factory.mktemp("w1"), "w1", W1_UNITS)


@pytest.fixture(scope="session")
def w1_run2(tmp_path_factory):
    return quick_run(tmp_path_factory.mktemp("w1b"), "w1b", W1_SHORT_UNITS)


@pytest.fixture(scope="session")
def w1_merged(tmp_path_factory, w1_run, w1_run2):
    out = tmp_path_factory.mktemp("w1merged") / "m"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OBENCH_BOOT", BOOT)
        build_campaign([str(w1_run), str(w1_run2)], str(out), name="w1-XS")
    return out


@pytest.fixture(scope="session")
def w2_run(tmp_path_factory):
    d = tmp_path_factory.mktemp("w2")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OBENCH_BOOT", BOOT)
        p, cat = cli.load_plan(str(REPO / "plans" / "w2-S.yaml"))
        r = conductor.run(p, cat, w2_env(), Selection.from_args(only=W2_UNITS), str(d), run_id="w2s")
    assert r["state"] in ("archived", "reported"), r.get("halted")
    return d / "w2s"


@pytest.fixture
def copy_run(tmp_path):
    """copy_run(run, name="run"): a copy of a shared run under tmp_path, without its report, to change."""
    def _copy(run, name="run"):
        dst = tmp_path / name
        shutil.copytree(run, dst)
        shutil.rmtree(dst / "report", ignore_errors=True)
        return dst
    return _copy

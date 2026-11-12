# SPDX-License-Identifier: Apache-2.0
"""Every deploy/ script answers --help with its usage header and exits 0 before it checks arguments, creates a state
directory or calls AWS; `obench --help` lists every command; `python -m obench.archive` without arguments prints
its usage."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ["up.sh", "down.sh", "account-add.sh", "mc-up.sh", "mc-allow.sh", "mc.sh"]


@pytest.mark.parametrize("name", SCRIPTS)
@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_usage_and_touches_nothing(tmp_path, name, flag):
    env = dict(os.environ, HOME=str(tmp_path), PATH="/usr/bin:/bin")   # no aws on PATH: a call to it would fail
    r = subprocess.run(["bash", str(ROOT / "deploy" / name), "--campaign-id", "x", flag], capture_output=True,
                       text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "deploy/%s" % name in r.stdout                 # the usage line names the script
    assert not r.stdout.startswith("#") and "SPDX" not in r.stdout
    assert list(tmp_path.iterdir()) == []                  # no ~/.obench/<id> state directory, no venv


def test_obench_help_lists_every_command():
    r = subprocess.run([sys.executable, "-m", "obench.cli", "--help"], capture_output=True, text=True,
                       cwd=ROOT / "harness", timeout=60)
    assert r.returncode == 0, r.stderr
    for word in ("obench run", "obench rerun", "--round-index", "--tier", "--results-from", "report --campaign",
                 "obench campaign", "obench deploy", "ingest-sweep", "OBENCH_RUNS"):
        assert word in r.stdout, word


def test_archive_without_arguments_prints_usage():
    r = subprocess.run([sys.executable, "-m", "obench.archive"], capture_output=True, text=True,
                       cwd=ROOT / "harness", timeout=60)
    assert r.returncode == 2 and "usage: python -m obench.archive" in r.stderr


def test_operator_modules_are_obench_subcommands():
    """prepare, archive, revalidate, rederive-d77 and rederive-g06 run as `obench <cmd>` and as `python -m`."""
    from obench import cli
    assert {"prepare": "obench.prepare", "archive": "obench.archive", "revalidate": "obench.revalidate",
            "rederive-d77": "obench.rederive_d77", "rederive-g06": "obench.rederive_g06"}.items() <= \
        cli.MODULE_COMMANDS.items()
    r = subprocess.run([sys.executable, "-m", "obench.cli", "archive"], capture_output=True, text=True,
                       cwd=ROOT / "harness", timeout=60)
    assert r.returncode == 2 and "usage: python -m obench.archive" in r.stderr
    for cmd in ("prepare", "revalidate", "rederive-d77", "rederive-g06"):
        r = subprocess.run([sys.executable, "-m", "obench.cli", cmd, "--help"], capture_output=True, text=True,
                           cwd=ROOT / "harness", timeout=60)
        assert r.returncode == 0 and "usage:" in r.stdout, (cmd, r.stderr)

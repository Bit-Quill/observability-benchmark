# SPDX-License-Identifier: Apache-2.0
"""Every deploy/ script answers --help with its usage header and exits 0 before it checks arguments, creates a state
directory or calls AWS."""
import os
import subprocess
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

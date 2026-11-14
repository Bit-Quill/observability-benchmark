# SPDX-License-Identifier: Apache-2.0
"""G-08 restart detail and the host bootstrap's upgrade policy."""
import os
import re

from obench import gates
from obench.catalog import REPO_ROOT
from obench.rundir import write_json


def test_g08_names_the_restarted_host(tmp_path):
    ad = str(tmp_path)
    write_json(os.path.join(ad, "g08-before.json"), {"start_times": {"h1": 1000, "h2": 1000, "h3": 1000}})
    write_json(os.path.join(ad, "g08-after.json"), {"start_times": {"h1": 1001, "h2": 9000, "h3": 1000}})
    r = {x["gate"]: x for x in gates.evaluate(ad, {"type": "dashboard"})}["G-08"]
    assert r["status"] == "fail" and r["detail"] == "process start times changed: h2"
    assert r["changed"] == {"h2": {"before": 1000, "after": 9000}}


def test_bootstrap_turns_off_automatic_upgrades_before_the_package_step():
    s = open(os.path.join(REPO_ROOT, "infra", "deploy", "host", "bootstrap.sh")).read()
    off, pkg = s.index("STEP=no-auto-upgrades"), s.index("STEP=packages")
    assert off < pkg
    block = s[off:pkg]
    assert re.search(r"systemctl disable --now apt-daily\.timer apt-daily-upgrade\.timer", block)
    assert "unattended-upgrades.service" in block and "APT::Periodic::Unattended-Upgrade \"0\"" in block
    assert "$nrconf{restart} = 'l';" in block

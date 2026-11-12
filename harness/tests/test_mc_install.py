# SPDX-License-Identifier: Apache-2.0
"""infra/mission-control/publisher-install.sh: every unit that runs from lib/ is stopped before lib/ is swapped, and a
redeploy without URL removes the truth-check unit and timer of an earlier deploy with URL."""
from pathlib import Path

SH = (Path(__file__).resolve().parents[2] / "infra" / "mission-control" / "publisher-install.sh").read_text()


def _cmds():
    """The script's commands, with backslash-continued lines joined."""
    return SH.replace("\\\n", " ").splitlines()


def test_units_stop_before_the_lib_swap():
    lines = _cmds()
    swap = next(i for i, x in enumerate(lines) if x.startswith('if [ -d "$D/lib" ]; then mv "$D/lib"'))
    stops = " ".join(x for x in lines[:swap] if x.startswith("sudo systemctl stop "))
    for unit in ("obench-mc-publisher.service", "obench-mc-tunnel.service", "obench-mc-truth.timer",
                 "obench-mc-truth.service"):
        assert unit in stops, unit


def test_a_redeploy_without_url_removes_the_truth_units():
    head, _, rest = SH.partition('if [ -n "$URL" ]; then\n  # truth check')
    branch = rest[rest.index("\nelse\n"):rest.index("\nfi\n")]
    assert "systemctl disable obench-mc-truth.timer" in branch
    assert "rm -f /etc/systemd/system/obench-mc-truth.service /etc/systemd/system/obench-mc-truth.timer" in branch
    assert SH.index("sudo systemctl daemon-reload") > SH.index(branch)

# SPDX-License-Identifier: Apache-2.0
"""An extra Mission Control publisher instance (publisher-install.sh INSTANCE, mc-up.sh --instance): its own
directory and units, no tunnel unit, and a read-only stack."""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "infra" / "mission-control" / "publisher-install.sh"
STUB = """#!/bin/bash
n=$(basename "$0")
echo "$n $*" >> "$LOG"
if [ "$n" = id ]; then echo ubuntu; fi
if [ "$n" = sudo ] && [ "$1" = tee ]; then echo "TEE $2" >> "$LOG"; cat >> "$LOG"; fi
exit 0
"""


def _install(tmp_path, *extra):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for n in ("sudo", "aws", "systemctl", "install", "tar", "find", "mkdir", "mv", "rm", "sleep", "chown", "id"):
        (bin_ / n).write_text(STUB)
        (bin_ / n).chmod(0o755)
    log = tmp_path / "log"
    env = dict(os.environ, PATH="%s:%s" % (bin_, os.environ["PATH"]), LOG=str(log))
    r = subprocess.run(["bash", str(INSTALL), "obench-mc-x-1", "/opt/c/bindings.yaml", "/opt/c/venv/bin/python",
                        "https://example.invalid/mc/", "obench-mc-x-basic", "us-west-2", *extra],
                       env=env, capture_output=True, text=True)
    return r, log.read_text() if log.exists() else ""


def test_default_install_keeps_its_paths_and_the_tunnel(tmp_path):
    r, log = _install(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "TEE /etc/systemd/system/obench-mc-publisher.service" in log
    assert "TEE /etc/systemd/system/obench-mc-truth.timer" in log
    assert "TEE /etc/systemd/system/obench-mc-tunnel.service" in log
    assert "--out /opt/obench-mc/out" in log
    assert "systemctl restart obench-mc-tunnel.service" in log


def test_extra_instance_gets_its_own_directory_and_units_and_no_tunnel(tmp_path):
    r, log = _install(tmp_path, "fr834r4")
    assert r.returncode == 0, r.stderr
    assert "TEE /etc/systemd/system/obench-mc-publisher-fr834r4.service" in log
    assert "TEE /etc/systemd/system/obench-mc-truth-fr834r4.service" in log
    assert "TEE /etc/systemd/system/obench-mc-truth-fr834r4.timer" in log
    assert "--out /opt/obench-mc-fr834r4/out" in log
    assert "--out /opt/obench-mc-fr834r4/truth" in log
    assert "obench-mc-tunnel.service" not in log
    # the controller's own publisher is never stopped or rewritten by an extra instance
    assert "stop obench-mc-publisher.service" not in log
    assert "TEE /etc/systemd/system/obench-mc-publisher.service" not in log


def test_bad_instance_name_is_refused(tmp_path):
    r, log = _install(tmp_path, "../etc")
    assert r.returncode == 2
    assert "TEE" not in log


def test_mc_up_refuses_controls_on_an_extra_instance():
    r = subprocess.run(["bash", str(ROOT / "deploy" / "mc-up.sh"), "--campaign-id", "x", "--allow-cidr", "10.0.0.1/32",
                        "--ttl", "2030-01-01T00:00:00Z", "--app", "a.tgz", "--ssh-key", "k", "--ssh-host", "u@10.0.0.1",
                        "--known-hosts", "kh", "--bindings-remote", "b", "--python-remote", "p",
                        "--instance", "x2", "--controls", "true"], capture_output=True, text=True)
    assert r.returncode == 2
    assert "read-only" in r.stderr

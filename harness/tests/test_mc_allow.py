# SPDX-License-Identifier: Apache-2.0
"""deploy/mc-allow.sh against a fake `aws` and a fake gate check (no network): the deny check is polled until the
resource-policy change has taken effect."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FAKE_AWS = """#!/bin/sh
echo "$*" >> "$LOG/aws.log"
case "$*" in *describe-stacks*) echo "https://mc.example/";; esac
exit 0
"""
# fails the first $FAIL_<phase> calls of each phase, then passes
FAKE_VERIFY = """#!/bin/sh
echo "$1" >> "$LOG/verify.log"
n=$(grep -c "^$1$" "$LOG/verify.log")
eval "f=\\${FAIL_$1:-0}"
[ "$n" -gt "$f" ] && { echo "VERIFY $1=ok"; exit 0; }
echo "VERIFY $1=fail"; exit 1
"""


def _exe(p: Path, text: str):
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def run_allow(tmp_path, cidrs, **env):
    tree = tmp_path / "tree"
    (tree / "deploy").mkdir(parents=True)
    (tree / "mission-control").mkdir()
    for f in ("mc-allow.sh", "allowlist.py"):
        if (ROOT / "deploy" / f).exists():
            shutil.copy(ROOT / "deploy" / f, tree / "deploy" / f)
    _exe(tree / "mission-control" / "verify.sh", FAKE_VERIFY)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _exe(bin_ / "aws", FAKE_AWS)
    log = tmp_path / "log"
    log.mkdir()
    (log / "verify.log").write_text("")
    cf = tmp_path / "cidrs.txt"
    cf.write_text("\n".join(cidrs) + "\n")
    e = dict(os.environ, PATH="%s%s%s" % (bin_, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             OBENCH_PROBE_IP="198.51.100.200", **env)
    r = subprocess.run(["bash", str(tree / "deploy" / "mc-allow.sh"), "--campaign-id", "c1", "--cidrs-file", str(cf),
                        "--ssh-key", "k", "--ssh-host", "u@h", "--known-hosts", "kh"], capture_output=True, text=True,
                       env=e, timeout=60)
    calls = (log / "verify.log").read_text().split()
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    return r, calls, lists


def test_mc_allow_polls_the_deny_check_until_the_policy_applies(tmp_path):
    r, calls, lists = run_allow(tmp_path, ["203.0.113.5/32"], FAIL_deny="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == ["deny"] * 4 and "attempt 3 of 12" in r.stdout and "MC-ALLOW=ok" in r.stdout
    assert lists == ["203.0.113.5/32"]


def test_mc_allow_fails_when_the_deny_check_never_passes(tmp_path):
    r, calls, _ = run_allow(tmp_path, ["203.0.113.5/32"], FAIL_deny="99", MC_ALLOW_POLL_N="4")
    assert r.returncode == 1 and calls == ["deny"] * 4 and "MC-ALLOW=fail" in r.stderr

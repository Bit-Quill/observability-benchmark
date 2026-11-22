# SPDX-License-Identifier: Apache-2.0
"""deploy/mc-allow.sh against a fake `aws` and a fake gate check (no network): anonymous probes are polled until the
new resource policy is served, then the deny check runs once (D-198)."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CTL = "203.0.113.5"          # the controller (--ssh-host); the allowed checks run from it

FAKE_AWS = """#!/bin/sh
echo "$*" >> "$LOG/aws.log"
case "$*" in *describe-stacks*) echo "https://mc.example/";; esac
case "$*" in *update-stack*"ParameterValue='$NOOP_LIST'"*)
  echo "An error occurred (ValidationError) when calling the UpdateStack operation: No updates are to be performed." >&2
  exit 254;; esac
case "$*" in *update-stack*) [ -n "$UPDATE_ERR" ] && { echo "$UPDATE_ERR" >&2; exit 254; };; esac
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
    (log / "aws.log").write_text("")
    cf = tmp_path / "cidrs.txt"
    cf.write_text("\n".join(cidrs) + "\n")
    e = dict(os.environ, PATH="%s%s%s" % (bin_, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             MC_GATE_POLL_S="0", OBENCH_PROBE_IP="198.51.100.200", **env)
    r = subprocess.run(["bash", str(tree / "deploy" / "mc-allow.sh"), "--campaign-id", "c1", "--cidrs-file", str(cf),
                        "--ssh-key", "k", "--ssh-host", "u@" + CTL, "--known-hosts", "kh"], capture_output=True, text=True,
                       env=e, timeout=60)
    calls = (log / "verify.log").read_text().split()
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    return r, calls, lists


SETTLED = ["outside"] * 3          # three anonymous probes in a row got the resource policy's 403


def test_mc_allow_waits_with_anonymous_probes_then_proves_the_deny_once(tmp_path):
    r, calls, lists = run_allow(tmp_path, ["203.0.113.5/32"], FAIL_outside="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == ["outside"] * 3 + SETTLED + ["deny"] and "MC-ALLOW=ok" in r.stdout
    assert "anonymous probe 3 of 18" in r.stdout and "is served: 3 anonymous probes" in r.stdout
    assert lists == ["203.0.113.5/32"]


def test_mc_allow_refuses_when_the_first_deny_proof_fails(tmp_path):
    """No retry into success: a deny proof that fails once the new list is served stops the command."""
    r, calls, _ = run_allow(tmp_path, ["203.0.113.5/32"], FAIL_deny="99")
    assert r.returncode == 1 and calls == SETTLED + ["deny"] and "MC-ALLOW=refused" in r.stderr


def test_mc_allow_refuses_when_the_new_list_is_never_served(tmp_path):
    r, calls, _ = run_allow(tmp_path, ["203.0.113.5/32"], FAIL_outside="99", MC_GATE_POLL_N="4")
    assert r.returncode == 1 and calls == ["outside"] * 4 and "MC-ALLOW=refused" in r.stderr


def test_allowlist_split_and_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location("allowlist", ROOT / "deploy" / "allowlist.py")
    al = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(al)
    assert al.split("198.51.100.7", ["203.0.113.5/32", "198.51.100.0/24", "198.51.100.7/32"]) == (
        ["203.0.113.5/32"], ["198.51.100.0/24", "198.51.100.7/32"])
    assert al.split("192.0.2.1", ["203.0.113.5/32"]) == (["203.0.113.5/32"], [])
    for bad in ("0.0.0.0/0", "10.0.0.0/16", "10.0.0.1/24"):
        try:
            al.check([bad])
            raise AssertionError(bad)
        except ValueError:
            pass
    assert al.main(["split", "198.51.100.7", "0.0.0.0/0"]) == 2


def test_mc_allow_proves_the_deny_on_the_controllers_entries_before_adding_the_others(tmp_path):
    """The operator's own address is in the new list: the deny check (probing from here) runs on the controller's
    entries alone, then the full list is applied and this host is checked to be allowlisted."""
    r, calls, lists = run_allow(tmp_path, [CTL + "/32", "198.51.100.200/32"], FAIL_outside="1", FAIL_listed="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert lists == [CTL + "/32", CTL + "/32,198.51.100.200/32"]
    assert calls == ["outside"] + SETTLED + ["deny", "listed", "listed"]
    assert "proven on the controller's entries (%s/32)" % CTL in r.stdout


def test_mc_allow_with_a_nat_pool_proves_the_deny_without_any_pool_address(tmp_path):
    """Behind a NAT pool the probe can leave through any pool address: every pool entry is held back during the deny
    check, not only the one checkip reports."""
    pool = ["198.51.100.200/32", "198.51.100.201/32", "198.51.100.202/32"]
    r, calls, lists = run_allow(tmp_path, [CTL + "/32"] + pool)
    assert r.returncode == 0, r.stdout + r.stderr
    assert lists == [CTL + "/32", ",".join([CTL + "/32"] + pool)]
    assert calls == SETTLED + ["deny", "listed"]


def test_mc_allow_skips_the_listed_check_when_this_host_is_not_on_the_list(tmp_path):
    r, calls, lists = run_allow(tmp_path, [CTL + "/32", "192.0.2.10/32"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert lists == [CTL + "/32", CTL + "/32,192.0.2.10/32"] and calls == SETTLED + ["deny"]


def test_mc_allow_refuses_a_list_without_the_controller(tmp_path):
    r, calls, lists = run_allow(tmp_path, ["198.51.100.0/24"])
    assert r.returncode == 2 and calls == [] and lists == [] and "controller's address" in r.stderr


def test_mc_up_deploys_the_controllers_entries_first_and_adds_the_others_last():
    sh = (ROOT / "deploy" / "mc-up.sh").read_text()
    assert '"AllowedCidrs=$DEPLOYED"' in sh and "DEPLOYED=$KEEP" in sh and 'split "$CTL_IP"' in sh
    deny, allow, add = sh.index('"${V[0]}" deny'), sh.index('"${V[0]}" allow'), sh.index("deploy/mc-allow.sh --campaign-id")
    assert deny < allow < add


def test_mc_allow_does_not_wait_for_an_update_that_did_not_start(tmp_path):
    """The stack already holds the controller's entries (the state mc-up.sh creates it in): update-stack reports no
    updates, so no update is waited for (the waiter would block until it gives up, about an hour)."""
    r, calls, lists = run_allow(tmp_path, [CTL + "/32", "192.0.2.10/32"], NOOP_LIST=CTL + "/32")
    assert r.returncode == 0, r.stdout + r.stderr
    log = (tmp_path / "log" / "aws.log").read_text().splitlines()
    ups = [i for i, ln in enumerate(log) if "update-stack" in ln]
    waits = [i for i, ln in enumerate(log) if "stack-update-complete" in ln]
    assert len(ups) == 2 and waits == [ups[1] + 1]          # only the update that started is waited for
    assert lists == [CTL + "/32", CTL + "/32,192.0.2.10/32"]


def test_mc_allow_stops_on_any_other_update_error(tmp_path):
    r, calls, _ = run_allow(tmp_path, [CTL + "/32"], UPDATE_ERR="AccessDenied")
    assert r.returncode == 1 and "AccessDenied" in r.stderr and calls == []

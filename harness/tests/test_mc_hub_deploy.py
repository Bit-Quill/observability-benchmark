# SPDX-License-Identifier: Apache-2.0
"""deploy/mc-hub.sh, deploy/mc-allow.sh and deploy/mc-up.sh for the hub (D-109), against a fake `aws`, `ssh`, `scp`
and gate check (no network): attaching a controller proves the denial on the controllers' entries before the operator
entries are added, detaching proves from the removed controller that it is denied, the kept list is written only
after the checks passed, and the hub publisher cleans only its own deployment's documents."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CTL = "203.0.113.5"
OTHER = "203.0.113.77"

FAKE_AWS = r"""#!/usr/bin/env python3
import hashlib, os, pathlib, shutil, sys
log = pathlib.Path(os.environ["LOG"])
a, i = [], 1
while i < len(sys.argv):                       # drop --region R and --profile P
    if sys.argv[i] in ("--region", "--profile"):
        i += 2
        continue
    a.append(sys.argv[i]); i += 1
with open(log / "aws.log", "a") as f:
    f.write(" ".join(a) + "\n")
s3 = log / "s3"
def opt(n):
    return a[a.index(n) + 1] if n in a else None
def etag(f):
    return '"%s"' % hashlib.md5(f.read_bytes()).hexdigest()
if a[:2] == ["s3api", "get-object"]:            # s3api get-object --bucket B --key K OUTFILE [--query ETag ...]
    f = s3 / opt("--bucket") / opt("--key")
    rest, j = a[2:], 0
    while rest[j].startswith("--"):
        j += 2
    if not f.exists():
        sys.stderr.write("An error occurred (NoSuchKey) when calling the GetObject operation\n")
        sys.exit(254)
    shutil.copy(f, rest[j])
    print(etag(f))
    if os.environ.get("CHANGE_AFTER_READ") and f.name == "allowlist.txt":    # a writer that holds no lock
        with open(f, "a") as w:
            w.write("198.51.100.99/32 # operator\n")
    sys.exit(0)
if a[:2] == ["s3api", "put-object"]:
    if os.environ.get("OLD_CLI") and "--if-none-match" in a:
        sys.stderr.write("Unknown options: --if-none-match, *\n")
        sys.exit(252)
    f = s3 / opt("--bucket") / opt("--key")
    if (opt("--if-none-match") == "*" and f.exists()) or (opt("--if-match") and (not f.exists() or
                                                                                  etag(f) != opt("--if-match"))):
        sys.stderr.write("An error occurred (PreconditionFailed) when calling the PutObject operation\n")
        sys.exit(254)
    f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(opt("--body"), f)
    print(etag(f))
    sys.exit(0)
if a[:2] == ["s3api", "delete-object"]:
    f = s3 / opt("--bucket") / opt("--key")
    if f.exists():
        f.unlink()
    sys.exit(0)
if "describe-stacks" in a:
    if os.environ.get("NO_STACK"):
        sys.exit(255)
    q = a[a.index("--query") + 1] if "--query" in a else ""
    vals = {"Bucket": "hubb", "Url": "https://mc.example/mc/", "SecretId": "obench-mc-hub-basic", "ApiId": "api1",
            "PasswordCommand": "aws secretsmanager get-secret-value --secret-id obench-mc-hub-basic",
            "AllowedCidrs": os.environ.get("STACK_CIDRS", ""), "Ttl": "2030-01-01T00:00:00Z",
            "ControlsEnabled": os.environ.get("STACK_CONTROLS", "false")}
    for k, v in vals.items():
        if "'%s'" % k in q:
            print(v)
    sys.exit(0)
if a[:2] == ["s3", "cp"]:
    src, dst = a[2], a[3]
    if src.startswith("s3://"):
        f = s3 / src[5:]
        if not f.exists():
            sys.exit(1)
        if dst == "-":
            sys.stdout.write(f.read_text())
        else:
            shutil.copy(f, dst)
    else:
        f = s3 / dst[5:]
        f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, f)
    sys.exit(0)
if a[:2] == ["s3", "sync"] and a[2].startswith("s3://"):
    srcd = s3 / a[2][5:]
    for f in (srcd.rglob("*") if srcd.is_dir() else []):    # no copytree(dirs_exist_ok): any python3 runs this
        if f.is_file():
            d = pathlib.Path(a[3]) / f.relative_to(srcd)
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(f, d)
    sys.exit(0)
if "update-stack" in a and os.environ.get("UPDATE_ERR"):
    sys.stderr.write(os.environ["UPDATE_ERR"] + "\n")
    sys.exit(254)
sys.exit(0)
"""
FAKE_VERIFY = """#!/bin/sh
echo "$1" >> "$LOG/verify.log"
n=$(grep -c "^$1$" "$LOG/verify.log")
eval "f=\\${FAIL_$1:-0}"
[ "$n" -gt "$f" ] && { echo "VERIFY $1=ok"; exit 0; }
echo "VERIFY $1=fail"; exit 1
"""
FAKE_MCUP = """#!/bin/bash
echo "$*" >> "$LOG/mcup.log"
while [ $# -gt 0 ]; do [ "$1" = --cidrs-file ] && cp "$2" "$LOG/mcup-cidrs.txt"; shift; done
exit ${MCUP_RC:-0}
"""
FAKE_SSH = """#!/bin/bash
echo "ssh $*" >> "$LOG/ssh.log"
case "$*" in *"mktemp -d"*) echo /tmp/obench-x1; exit 0;; esac
case "$*" in *"bash -s"*) cat >> "$LOG/ssh-stdin.log"; exit ${PUBLISH_RC:-0};; esac
exit 0
"""
FAKE_SCP = """#!/bin/bash
echo "scp $*" >> "$LOG/scp.log"
"""


def _exe(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def tree(tmp_path, real_mc_up=False):
    t = tmp_path / "tree"
    for f in ("mc-hub.sh", "mc-allow.sh", "allowlist.py") + (("mc-up.sh",) if real_mc_up else ()):
        (t / "deploy").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "deploy" / f, t / "deploy" / f)
    if not real_mc_up:
        _exe(t / "deploy" / "mc-up.sh", FAKE_MCUP)
    _exe(t / "mission-control" / "verify.sh", FAKE_VERIFY)
    _exe(t / "tools" / "workloads_appendix.py",
         "import sys\nopen(sys.argv[sys.argv.index('--json') + 1], 'w').write('{}')\n")
    _exe(t / "tools" / "mc_publisher_lib.py", "import sys\nopen(sys.argv[1], 'w').write('')\n")
    for f in ("harness/obench/mc/publish.py", "harness/obench/mc/explain.py", "harness/obench/mc/truthcheck.py",
              "harness/obench/campaign/status.py"):
        (t / f).parent.mkdir(parents=True, exist_ok=True)
        (t / f).write_text("")
    b = tmp_path / "bin"
    _exe(b / "aws", FAKE_AWS)
    _exe(b / "ssh", FAKE_SSH)
    _exe(b / "scp", FAKE_SCP)
    log = tmp_path / "log"
    (log / "s3").mkdir(parents=True)
    for n in ("verify.log", "aws.log", "mcup.log", "ssh.log", "ssh-stdin.log"):
        (log / n).write_text("")
    return t, b, log


def hub(tmp_path, t, b, log, *args, **env):
    e = dict(os.environ, PATH="%s%s%s" % (b, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             MC_GATE_POLL_S="0", OBENCH_PROBE_IP="198.51.100.200", **env)
    return subprocess.run(["bash", str(t / "deploy" / "mc-hub.sh"), *args], capture_output=True, text=True, env=e,
                          timeout=60)


CTL_ARGS = ["--ssh-key", "k", "--ssh-host", "ubuntu@" + CTL, "--known-hosts", "kh", "--bindings-remote",
            "/opt/c/bindings.yaml", "--python-remote", "/opt/c/venv/bin/python"]


def kept(log):
    f = log / "s3" / "hubb" / "admin" / "allowlist.txt"
    return f.read_text() if f.exists() else None


def test_attach_adds_the_controller_and_holds_the_other_controllers_during_the_proof(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(
        "%s/32 # controller d0\n198.51.100.0/24 # operator\n" % OTHER)
    (log / "s3" / "hubb" / "app").mkdir(parents=True)
    (log / "s3" / "hubb" / "app" / "index.html").write_text("<html>")
    r = hub(tmp_path, t, b, log, "attach", "--deployment", "d1", "--allow-cidr", "192.0.2.10/32", *CTL_ARGS)
    assert r.returncode == 0, r.stdout + r.stderr
    call = (log / "mcup.log").read_text()
    assert "--campaign-id hub --deployment d1" in call and "--keep-cidr %s/32" % OTHER in call
    assert "--ttl 2030-01-01T00:00:00Z" in call and "--controls false" in call      # the hub's own settings kept
    assert set((log / "mcup-cidrs.txt").read_text().split()) == {CTL + "/32", OTHER + "/32", "198.51.100.0/24",
                                                                   "192.0.2.10/32"}
    k = kept(log)
    assert "%s/32 # controller d1" % CTL in k and "%s/32 # controller d0" % OTHER in k
    assert "192.0.2.10/32 # operator" in k and "MC-HUB=ok attached d1" in r.stdout


def test_attach_keeps_the_old_list_when_the_gate_checks_fail(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    old = "%s/32 # controller d0\n" % OTHER
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(old)
    r = hub(tmp_path, t, b, log, "attach", "--deployment", "d1", "--app", "a.tgz", *CTL_ARGS, MCUP_RC="1")
    assert r.returncode != 0 and kept(log) == old
    assert not (log / "s3" / "hubb" / "admin" / "allowlist.lock").exists()      # released on a failed exit too


def test_attach_creates_a_missing_hub_only_with_an_app(tmp_path):
    t, b, log = tree(tmp_path)
    r = hub(tmp_path, t, b, log, "attach", "--deployment", "d1", *CTL_ARGS, NO_STACK="1")
    assert r.returncode == 2 and "--app is required" in r.stderr and not (log / "mcup.log").read_text()
    r = hub(tmp_path, t, b, log, "attach", "--deployment", "hub", "--app", "a.tgz", *CTL_ARGS, NO_STACK="1")
    assert r.returncode == 2 and "bad --deployment" in r.stderr


def test_a_hub_deployment_id_with_a_dash_is_refused_everywhere(tmp_path):
    """The key <deployment>-<campaign> splits at its first '-', so a hub deployment id has none."""
    t, b, log = tree(tmp_path)
    for cmd in (["attach", "--app", "a.tgz", *CTL_ARGS], ["backfill", *CTL_ARGS], ["detach", *CTL_ARGS],
                ["forget", "--confirm", "prod-full"]):
        r = hub(tmp_path, t, b, log, cmd[0], "--deployment", "prod-full", *cmd[1:])
        assert r.returncode == 2 and "no '-'" in r.stderr, cmd
    assert not (log / "aws.log").read_text() and not (log / "mcup.log").read_text()
    args = ["--allow-cidr", "10.0.0.1/32", "--ttl", "2030-01-01T00:00:00Z", "--app", "a.tgz", "--ssh-key", "k",
            "--ssh-host", "u@10.0.0.1", "--known-hosts", "kh", "--bindings-remote", "b", "--python-remote", "p"]
    r = subprocess.run(["bash", str(ROOT / "deploy" / "mc-up.sh"), "--campaign-id", "hub", "--deployment", "prod-full",
                        *args], capture_output=True, text=True)
    assert r.returncode == 2 and "bad --deployment" in r.stderr
    f = tmp_path / "l.txt"
    r = subprocess.run(["python3", str(ROOT / "deploy" / "allowlist.py"), "edit", str(f), "--controller", "prod-full",
                        CTL + "/32"], capture_output=True, text=True)
    assert r.returncode == 2 and "bad deployment id" in r.stderr


def run_detach(tmp_path, listed, **env):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(listed)
    r = hub(tmp_path, t, b, log, "detach", "--deployment", "d1", *CTL_ARGS, **env)
    return r, log


def test_detach_publishes_final_then_removes_the_entry_and_proves_the_denial_from_that_controller(tmp_path):
    r, log = run_detach(tmp_path, "%s/32 # controller d1\n%s/32 # controller d0\n198.51.100.0/24 # operator\n"
                        % (CTL, OTHER), FAIL_revoked="2")
    assert r.returncode == 0, r.stdout + r.stderr
    ssh = (log / "ssh.log").read_text()
    stdin = (log / "ssh-stdin.log").read_text()
    assert ssh.index("disable --now obench-mc-publisher.service") < ssh.index("bash -s")
    assert "--once $FINAL" in stdin and "--final" in ssh
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    assert lists == ["198.51.100.0/24,%s/32" % OTHER] or lists == ["%s/32,198.51.100.0/24" % OTHER]
    assert (log / "verify.log").read_text().split() == ["revoked"] * 3 + ["listed"]   # this host is in the /24
    assert CTL not in kept(log) and "%s/32 # controller d0" % OTHER in kept(log)


def test_detach_of_the_last_controller_closes_the_hub_with_the_placeholder(tmp_path):
    r, log = run_detach(tmp_path, "%s/32 # controller d1\n" % CTL)
    assert r.returncode == 0, r.stdout + r.stderr
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    assert lists == ["192.0.2.1/32"]                                  # never empty: the never-routed placeholder
    assert (log / "verify.log").read_text().split() == ["revoked"]    # the denial is proven from the removed host
    assert kept(log) == "192.0.2.1/32 # closed\n"
    assert "the hub is closed" in r.stdout and "deploy/mc-hub.sh allow --add <your /32>" in r.stdout
    assert "MC-HUB=ok detached d1" in r.stdout


def test_allow_add_on_a_closed_hub_drops_the_placeholder(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text("192.0.2.1/32 # closed\n")
    r = hub(tmp_path, t, b, log, "allow", "--add", "198.51.100.200/32", "--add", CTL + "/32", "--ssh-key", "k",
            "--ssh-host", "ubuntu@" + CTL, "--known-hosts", "kh")
    assert r.returncode == 0, r.stdout + r.stderr
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    assert lists[0] == CTL + "/32" and set(lists[1].split(",")) == {CTL + "/32", "198.51.100.200/32"}
    assert "192.0.2.1" not in kept(log) and "198.51.100.200/32 # operator" in kept(log)


def test_attach_to_a_closed_hub_drops_the_placeholder(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text("192.0.2.1/32 # closed\n")
    r = hub(tmp_path, t, b, log, "attach", "--deployment", "d2", "--app", "a.tgz", *CTL_ARGS)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (log / "mcup-cidrs.txt").read_text().split() == [CTL + "/32"]
    assert kept(log) == "%s/32 # controller d2\n" % CTL


def test_the_allowlist_edit_closes_only_an_emptied_list(tmp_path):
    f = tmp_path / "l.txt"
    py = ["python3", str(ROOT / "deploy" / "allowlist.py"), "edit", str(f)]
    f.write_text("%s/32 # controller d1\n198.51.100.0/24 # operator\n" % CTL)
    assert subprocess.run(py + ["--remove", CTL + "/32", "--close"], capture_output=True).returncode == 0
    assert f.read_text() == "198.51.100.0/24 # operator\n"                     # not closed: an entry is left
    assert subprocess.run(py + ["--remove", "198.51.100.0/24"], capture_output=True).returncode == 0
    assert f.read_text() == ""                                                 # without --close it stays empty
    f.write_text("%s/32 # controller d1\n" % CTL)
    assert subprocess.run(py + ["--remove", CTL + "/32", "--close"], capture_output=True).returncode == 0
    assert f.read_text() == "192.0.2.1/32 # closed\n"
    assert subprocess.run(["python3", str(ROOT / "deploy" / "allowlist.py"), "check", "192.0.2.1/32"]).returncode == 0
    assert subprocess.run(py + ["--operator", "198.51.100.7/32"], capture_output=True).returncode == 0
    assert f.read_text() == "198.51.100.7/32 # operator\n"


def test_detach_keeps_the_entry_when_the_removed_host_is_not_denied(tmp_path):
    r, log = run_detach(tmp_path, "%s/32 # controller d1\n198.51.100.0/24 # operator\n" % CTL,
                        FAIL_revoked="99", MC_ALLOW_POLL_N="3")
    assert r.returncode == 1 and "not denied" in r.stderr and CTL in kept(log)


def test_detach_stops_before_the_allowlist_when_the_final_publish_fails(tmp_path):
    r, log = run_detach(tmp_path, "%s/32 # controller d1\n198.51.100.0/24 # operator\n" % CTL, PUBLISH_RC="1")
    assert r.returncode != 0 and "update-stack" not in (log / "aws.log").read_text() and CTL in kept(log)


def test_allow_adds_operator_entries_after_the_proof_on_the_controllers(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text(
        "%s/32 # controller d1\n%s/32 # controller d0\n192.0.2.10/32 # operator\n" % (CTL, OTHER))
    r = hub(tmp_path, t, b, log, "allow", "--add", "198.51.100.200/32", "--add", "198.51.100.0/24", "--remove",
            "192.0.2.10/32", "--ssh-key", "k", "--ssh-host", "ubuntu@" + CTL, "--known-hosts", "kh",
            FAIL_outside="1")
    assert r.returncode == 0, r.stdout + r.stderr
    lists = [ln.split("ParameterValue='")[1].split("'")[0] for ln in (log / "aws.log").read_text().splitlines()
             if "update-stack" in ln]
    # first the controllers' entries only (the denial proven from here), then everything
    assert set(lists[0].split(",")) == {CTL + "/32", OTHER + "/32"}
    assert set(lists[1].split(",")) == {CTL + "/32", OTHER + "/32", "198.51.100.200/32", "198.51.100.0/24"}
    assert (log / "verify.log").read_text().split() == ["outside"] * 4 + ["deny", "listed"]
    assert "192.0.2.10" not in kept(log) and "198.51.100.0/24 # operator" in kept(log)


def test_allow_refuses_wide_or_open_entries(tmp_path):
    t, b, log = tree(tmp_path)
    for bad in ("0.0.0.0/0", "10.0.0.0/16"):
        r = hub(tmp_path, t, b, log, "allow", "--add", bad, "--ssh-key", "k", "--ssh-host", "ubuntu@" + CTL,
                "--known-hosts", "kh", STACK_CIDRS=CTL + "/32")
        assert r.returncode == 2 and "update-stack" not in (log / "aws.log").read_text()


def test_forget_and_down_need_confirmation(tmp_path):
    t, b, log = tree(tmp_path)
    r = hub(tmp_path, t, b, log, "forget", "--deployment", "d1")
    assert r.returncode == 2 and "--confirm d1" in r.stderr
    r = hub(tmp_path, t, b, log, "down")
    assert r.returncode == 2 and "--confirm obench-mc-hub" in r.stderr
    assert "delete-stack" not in (log / "aws.log").read_text()


def test_down_refuses_while_a_deployment_feeds_the_hub(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "data" / "index").mkdir(parents=True)
    (log / "s3" / "hubb" / "data" / "index" / "d1.json").write_text('{"final": false}')
    (log / "s3" / "hubb" / "data" / "index" / "d0.json").write_text('{"final": true}')
    r = hub(tmp_path, t, b, log, "down", "--confirm", "obench-mc-hub")
    assert r.returncode == 1 and "d1" in r.stderr and "d0" not in r.stderr
    assert "delete-stack" not in (log / "aws.log").read_text()


def test_mc_allow_removed_host_mode(tmp_path):
    t, b, log = tree(tmp_path)
    cf = tmp_path / "c.txt"
    cf.write_text("%s/32\n" % OTHER)
    e = dict(os.environ, PATH="%s%s%s" % (b, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             MC_GATE_POLL_S="0", OBENCH_PROBE_IP="198.51.100.200")
    base = ["bash", str(t / "deploy" / "mc-allow.sh"), "--campaign-id", "hub", "--cidrs-file", str(cf), "--ssh-key", "k",
            "--known-hosts", "kh"]
    r = subprocess.run(base + ["--removed-host", "u@" + CTL], capture_output=True, text=True, env=e, timeout=60)
    assert r.returncode == 0 and (log / "verify.log").read_text().split() == ["revoked"], r.stdout + r.stderr
    cf.write_text("%s/32\n%s/32\n" % (OTHER, CTL))
    r = subprocess.run(base + ["--removed-host", "u@" + CTL], capture_output=True, text=True, env=e, timeout=60)
    assert r.returncode == 2 and "still contains" in r.stderr


def test_mc_up_refuses_the_hub_without_a_deployment_and_a_deployment_without_the_hub():
    args = ["--allow-cidr", "10.0.0.1/32", "--ttl", "2030-01-01T00:00:00Z", "--app", "a.tgz", "--ssh-key", "k",
            "--ssh-host", "u@10.0.0.1", "--known-hosts", "kh", "--bindings-remote", "b", "--python-remote", "p"]
    r = subprocess.run(["bash", str(ROOT / "deploy" / "mc-up.sh"), "--campaign-id", "hub", *args],
                       capture_output=True, text=True)
    assert r.returncode == 2 and "needs --deployment" in r.stderr
    r = subprocess.run(["bash", str(ROOT / "deploy" / "mc-up.sh"), "--campaign-id", "c1", "--deployment", "d1", *args],
                       capture_output=True, text=True)
    assert r.returncode == 2 and "--campaign-id hub" in r.stderr


INSTALL = ROOT / "infra" / "mission-control" / "publisher-install.sh"
STUB = """#!/bin/bash
n=$(basename "$0")
echo "$n $*" >> "$LOG"
if [ "$n" = id ]; then echo ubuntu; fi
if [ "$n" = sudo ] && [ "$1" = tee ]; then echo "TEE $2" >> "$LOG"; cat >> "$LOG"; fi
exit 0
"""


def _install(tmp_path, *extra):
    bin_ = tmp_path / "ibin"
    bin_.mkdir()
    for n in ("sudo", "aws", "systemctl", "install", "tar", "find", "mkdir", "mv", "rm", "sleep", "chown", "id", "python"):
        (bin_ / n).write_text(STUB)
        (bin_ / n).chmod(0o755)
    log = tmp_path / "ilog"
    env = dict(os.environ, PATH="%s:%s" % (bin_, os.environ["PATH"]), LOG=str(log))
    r = subprocess.run(["bash", str(INSTALL), "obench-mc-hub-1", "/opt/c/bindings.yaml", "python",
                        "https://example.invalid/mc/", "obench-mc-hub-basic", "us-west-2", *extra],
                       env=env, capture_output=True, text=True)
    return r, log.read_text() if log.exists() else ""


def test_hub_install_cleans_only_its_deployment_and_passes_the_deployment_everywhere(tmp_path):
    r, log = _install(tmp_path, "", "d1")
    assert r.returncode == 0, r.stderr
    assert "aws s3 rm" not in log
    assert "--deployment d1 --clean-only" in log
    for unit in ("publish.py", "truthcheck.py", "tunnel_server.py"):
        line = [x for x in log.splitlines() if x.startswith("ExecStart=") and unit in x][0]
        assert line.endswith("--deployment d1"), line
    assert log.index("--clean-only") < log.index("systemctl restart obench-mc-publisher.service")


def test_plain_install_still_clears_its_own_bucket(tmp_path):
    r, log = _install(tmp_path)
    assert r.returncode == 0 and "aws s3 rm s3://obench-mc-hub-1/data/ --recursive" in log and "--clean-only" not in log


def test_install_refuses_a_bad_deployment_id(tmp_path):
    r, log = _install(tmp_path, "", "hub")
    assert r.returncode == 2 and "TEE" not in log
    (tmp_path / "dash").mkdir()
    r, log = _install(tmp_path / "dash", "", "prod-full")
    assert r.returncode == 2 and "TEE" not in log


def test_a_held_lock_stops_the_change_before_the_stack(tmp_path):
    """Two commands that read and wrote the list at once dropped each other's entries."""
    t, b, log = tree(tmp_path)
    adm = log / "s3" / "hubb" / "admin"
    adm.mkdir(parents=True)
    (adm / "allowlist.txt").write_text("%s/32 # controller d0\n" % OTHER)
    (adm / "allowlist.lock").write_text('{"by": "elsewhere", "command": "attach"}\n')
    for cmd in (["allow", "--add", "198.51.100.7/32", "--ssh-key", "k", "--ssh-host", "ubuntu@" + OTHER,
                 "--known-hosts", "kh"], ["attach", "--deployment", "d1", "--app", "a.tgz", *CTL_ARGS]):
        r = hub(tmp_path, t, b, log, *cmd, MC_HUB_LOCK_WAIT_S="0")
        assert r.returncode == 1 and "locked by another command" in r.stderr and "elsewhere" in r.stderr, cmd
    assert "update-stack" not in (log / "aws.log").read_text() and not (log / "mcup.log").read_text()
    assert (adm / "allowlist.lock").exists()                       # another holder's lock is never removed
    assert kept(log) == "%s/32 # controller d0\n" % OTHER


def test_the_kept_list_is_written_only_over_the_version_read(tmp_path):
    """A writer without the lock (an older checkout) changed the list meanwhile: the save is refused."""
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text("%s/32 # controller d0\n" % OTHER)
    r = hub(tmp_path, t, b, log, "allow", "--add", "198.51.100.7/32", "--ssh-key", "k", "--ssh-host",
            "ubuntu@" + OTHER, "--known-hosts", "kh", CHANGE_AFTER_READ="1")
    assert r.returncode == 1 and "changed by another command" in r.stderr
    assert "198.51.100.99/32" in kept(log) and "198.51.100.7/32" not in kept(log)
    put = [ln for ln in (log / "aws.log").read_text().splitlines() if "put-object" in ln and "allowlist.txt" in ln]
    assert put and all("--if-match" in ln for ln in put)
    assert not (log / "s3" / "hubb" / "admin" / "allowlist.lock").exists()


def test_a_cli_without_conditional_writes_is_named(tmp_path):
    t, b, log = tree(tmp_path)
    (log / "s3" / "hubb" / "admin").mkdir(parents=True)
    (log / "s3" / "hubb" / "admin" / "allowlist.txt").write_text("%s/32 # controller d0\n" % OTHER)
    r = hub(tmp_path, t, b, log, "allow", "--add", "198.51.100.7/32", "--ssh-key", "k", "--ssh-host",
            "ubuntu@" + OTHER, "--known-hosts", "kh", OLD_CLI="1")
    assert r.returncode == 1 and "no S3 conditional writes" in r.stderr
    assert "update-stack" not in (log / "aws.log").read_text()

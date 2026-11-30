# SPDX-License-Identifier: Apache-2.0
"""deploy/mc-hub.sh, deploy/mc-allow.sh, deploy/mc-up.sh and the publisher installer, against a fake `aws`, `ssh` and
`scp`: attach proves the deny before the new list is kept, wide or open entries are refused, forget and down need
confirmation, and the hub install cleans only its own deployment."""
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


CTL_mc_allow = "203.0.113.5"          # the controller (--ssh-host); the allowed checks run from it


FAKE_AWS_mc_allow = """#!/bin/sh
echo "$*" >> "$LOG/aws.log"
case "$*" in *describe-stacks*) echo "https://mc.example/";; esac
case "$*" in *update-stack*"ParameterValue='$NOOP_LIST'"*)
  echo "An error occurred (ValidationError) when calling the UpdateStack operation: No updates are to be performed." >&2
  exit 254;; esac
case "$*" in *update-stack*) [ -n "$UPDATE_ERR" ] && { echo "$UPDATE_ERR" >&2; exit 254; };; esac
exit 0
"""


# fails the first $FAIL_<phase> calls of each phase, then passes
FAKE_VERIFY_mc_allow = """#!/bin/sh
echo "$1" >> "$LOG/verify.log"
n=$(grep -c "^$1$" "$LOG/verify.log")
eval "f=\\${FAIL_$1:-0}"
[ "$n" -gt "$f" ] && { echo "VERIFY $1=ok"; exit 0; }
echo "VERIFY $1=fail"; exit 1
"""


def _exe_mc_allow(p: Path, text: str):
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def run_allow(tmp_path, cidrs, **env):
    tree = tmp_path / "tree"
    (tree / "deploy").mkdir(parents=True)
    (tree / "mission-control").mkdir()
    for f in ("mc-allow.sh", "allowlist.py"):
        if (ROOT / "deploy" / f).exists():
            shutil.copy(ROOT / "deploy" / f, tree / "deploy" / f)
    _exe_mc_allow(tree / "mission-control" / "verify.sh", FAKE_VERIFY_mc_allow)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _exe_mc_allow(bin_ / "aws", FAKE_AWS_mc_allow)
    log = tmp_path / "log"
    log.mkdir()
    (log / "verify.log").write_text("")
    (log / "aws.log").write_text("")
    cf = tmp_path / "cidrs.txt"
    cf.write_text("\n".join(cidrs) + "\n")
    e = dict(os.environ, PATH="%s%s%s" % (bin_, os.pathsep, os.environ["PATH"]), LOG=str(log), MC_ALLOW_POLL_S="0",
             MC_GATE_POLL_S="0", OBENCH_PROBE_IP="198.51.100.200", **env)
    r = subprocess.run(["bash", str(tree / "deploy" / "mc-allow.sh"), "--campaign-id", "c1", "--cidrs-file", str(cf),
                        "--ssh-key", "k", "--ssh-host", "u@" + CTL_mc_allow, "--known-hosts", "kh"], capture_output=True, text=True,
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

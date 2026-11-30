# SPDX-License-Identifier: Apache-2.0
"""The deploy and tool scripts without AWS: every deploy/ script answers --help, deploy/oneclick.py with the hub and
deploy/start.sh, the controller policy, tools/regen, tools/run_status.py, the code tree the engine ships, and the
refusal of a spec with unbuilt tiers."""
import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest
import yaml

from obench.campaign import engine, provision


ROOT = Path(__file__).resolve().parents[2]


SCRIPTS = ["up.sh", "down.sh", "start.sh", "campaign-add.sh", "account-add.sh", "mc-up.sh", "mc-allow.sh", "mc.sh", "mc-hub.sh",
           "az-probe.sh"]


def test_help_prints_usage_and_touches_nothing(tmp_path):
    """Every deploy/ script answers --help and -h before it checks arguments or creates a state."""
    env = dict(os.environ, HOME=str(tmp_path), PATH="/usr/bin:/bin")   # no aws on PATH: a call to it would fail
    for name in SCRIPTS:
        for flag in ("--help", "-h"):
            r = subprocess.run(["bash", str(ROOT / "deploy" / name), "--campaign-id", "x", flag], capture_output=True,
                               text=True, env=env, timeout=30)
            assert r.returncode == 0, (name, r.stderr)
            assert "deploy/%s" % name in r.stdout                 # the usage line names the script
            assert not r.stdout.startswith("#") and "SPDX" not in r.stdout
            assert list(tmp_path.iterdir()) == []                  # no ~/.obench/<id> state directory, no venv


ACCT = "000000000000"


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_hub", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_hub"] = m
    spec.loader.exec_module(m)
    return m


def env(oc, tmp_path, **kw):
    a = argparse.Namespace(campaign_id="d1", spec="campaigns/p1-os39-np2.yaml", profile=None, region="us-west-2",
                           mc="hub", controls="false", app=None, allow_cidr=[], owner="o", controller_type="c7g.large",
                           ttl="2030-01-01T00:00:00Z", account_profile=[], no_start=True)
    for k, v in kw.items():
        setattr(a, k, v)
    e = object.__new__(oc.Env)
    e.a, e.cid, e.region, e.account = a, a.campaign_id, a.region, ACCT
    e.state = tmp_path / "state"
    (e.state / "keys").mkdir(parents=True)
    e.bpath = e.state / "bindings.yaml"
    e.key = e.state / "keys" / "obench-d1-ctl.pem"
    e.key.write_text("k")
    return e


NAME = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2.yaml"))["name"]


def test_up_writes_commands_s3_for_the_hub_only_with_controls(oc, tmp_path):
    e = env(oc, tmp_path, controls="true")
    assert e.mc_bindings() == {"mc_hub": True,
                               "commands_s3": "s3://obench-mc-hub-%s/commands/d1-%s/" % (ACCT, NAME)}
    assert env(oc, tmp_path / "x", controls="false").mc_bindings() == {"mc_hub": True}
    own = env(oc, tmp_path / "y", controls="true", mc="own").mc_bindings()
    assert own == {"mc_hub": False, "commands_s3": "s3://obench-mc-d1-%s/commands/%s/" % (ACCT, NAME)}
    b = e.bindings({"ControllerIp": "203.0.113.5", "ControllerIpAllocation": "eipalloc-1", "DataBucket": "bk"},
                   "subnet-1", ["192.0.2.1/32"])
    assert b["commands_s3"].endswith("/commands/d1-%s/" % NAME) and b["mc_hub"] is True
    # the engine's reader takes exactly this prefix
    from obench.mc.publish import campaign_key
    assert b["commands_s3"] == "s3://obench-mc-hub-%s/commands/%s/" % (ACCT, campaign_key("d1", NAME))


class NoSuchKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


ATTACHED = "203.0.113.5/32 # controller d1\n"


def _down(oc, tmp_path, monkeypatch, hub=True, detach_fails=False, index=None, allowlist=ATTACHED, hub_exists=True):
    e = env(oc, tmp_path)
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "d1", "mc_hub": hub, "controller": {"account": "a"},
                                       "accounts": {"a": {"account_id": ACCT}}}))
    e.stack_exists = lambda name: hub_exists
    ssh, runs, deleted = [], [], []

    def run(cmd, **k):
        runs.append(cmd)
        if detach_fails and "detach" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(oc, "run", run)
    e.ssh = lambda ip, cmd, **k: ssh.append(cmd) or types.SimpleNamespace(returncode=0)

    def outputs(name):
        if name == "obench-d1-base":
            return {"ControllerIp": "203.0.113.5", "DataBucket": "bk"}
        raise RuntimeError("stack %s does not exist" % name)
    e.stack_outputs = outputs
    e.builder_down = lambda: None
    e.empty_bucket = lambda *a: None
    e.delete_stack = lambda name: deleted.append(name)
    e.verify_empty = lambda *a: 0
    sm = mock.MagicMock()
    s3 = mock.MagicMock()
    objs = {"admin/allowlist.txt": allowlist, "data/index/d1.json": index}

    def get_object(Bucket, Key):
        assert Bucket == "obench-mc-hub-" + ACCT
        if objs.get(Key) is None:
            raise NoSuchKey(Key)
        return {"Body": types.SimpleNamespace(read=lambda: objs[Key].encode())}
    s3.get_object.side_effect = get_object
    e.sess = types.SimpleNamespace(client=lambda n: s3 if n == "s3" else sm)
    monkeypatch.setattr(oc.provision, "down", lambda *a: {})
    return e, ssh, runs, deleted


def test_down_detaches_from_the_hub_and_never_deletes_it(oc, tmp_path, monkeypatch):
    e, ssh, runs, deleted = _down(oc, tmp_path, monkeypatch)
    assert e.down() == 0
    assert "obench-mc-publisher.service" not in ssh[1]          # the hub publisher keeps publishing during teardown
    assert "obench-campaign.service" in ssh[1]
    det = [c for c in runs if "detach" in c]
    assert det and det[0][det[0].index("--deployment") + 1] == "d1"
    assert "obench-mc-hub" not in deleted and deleted == ["obench-mc-d1", "obench-d1-base"]


@pytest.fixture(scope="module")
def oc_oneclick_start():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_start", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_start"] = m
    spec.loader.exec_module(m)
    return m


class FakeEc2:
    def __init__(self, state="stopped", ip="203.0.113.5", n=1):
        self.state, self.ip, self.n, self.calls, self.age = state, ip, n, [], 0

    def describe_instances(self, Filters):
        self.calls.append(("describe", Filters[0]["Values"]))
        if self.state == "pending":
            self.age += 1
            if self.age >= 2:
                self.state = "running"
        inst = [{"InstanceId": "i-ctl%d" % k, "State": {"Name": self.state},
                 "PublicIpAddress": self.ip if self.state == "running" else None} for k in range(self.n)]
        return {"Reservations": [{"Instances": inst}]}

    def start_instances(self, InstanceIds):
        self.calls.append(("start", InstanceIds))
        assert self.state == "stopped"
        self.state = "pending"

    def describe_instance_status(self, InstanceIds, IncludeAllInstances):
        self.calls.append(("status", InstanceIds))
        ok = "ok" if self.state == "running" else "initializing"
        return {"InstanceStatuses": [{"InstanceId": InstanceIds[0], "InstanceStatus": {"Status": ok},
                                      "SystemStatus": {"Status": ok}}]}


def _env(oc_oneclick_start, tmp_path, ec2, eip="203.0.113.5"):
    a = argparse.Namespace(campaign_id="d1", profile=None, region="us-west-2")
    e = object.__new__(oc_oneclick_start.Env)
    e.a, e.cid, e.region, e.account = a, "d1", "us-west-2", "000000000000"
    e.state = tmp_path
    e.bpath = tmp_path / "bindings.yaml"
    e.bpath.write_text(yaml.safe_dump({"campaign_id": "d1", "controller": {"eip": eip}}))
    e.key = tmp_path / "k.pem"
    e.sess = types.SimpleNamespace(client=lambda n: ec2)
    e.ssh_cmds, e.waited = [], []
    e.wait_ssh = lambda ip: e.waited.append(ip)
    e.ssh = lambda ip, cmd, **k: e.ssh_cmds.append((ip, cmd))
    return e


def test_start_starts_the_controller_then_only_the_listed_stacks(oc_oneclick_start, tmp_path):
    ec2 = FakeEc2()
    e = _env(oc_oneclick_start, tmp_path, ec2)
    r = e.start(["s1a", "s1b"], poll_s=0)
    assert r == {"controller": "i-ctl0", "started": True, "ip": "203.0.113.5", "stacks": ["s1a", "s1b"]}
    assert ec2.calls[0] == ("describe", ["obench-d1-ctl"])           # found by its Name tag
    assert [c for c in ec2.calls if c[0] == "start"] == [("start", ["i-ctl0"])]
    assert any(c[0] == "status" for c in ec2.calls) and e.waited == ["203.0.113.5"]
    assert len(e.ssh_cmds) == 2
    for (ip, cmd), run in zip(e.ssh_cmds, ("s1a", "s1b")):
        env = "/opt/obench-campaign/stacks/%s/env.json" % run
        assert ip == "203.0.113.5" and "-m obench.env start --env %s" % env in cmd and "test -f %s" % env in cmd


ACCT_controller_policy = "111122223333"


def _match(pats, value, case=True):
    pats = [pats] if isinstance(pats, str) else pats
    return any(fnmatch.fnmatchcase(value.lower() if not case else value, p.lower() if not case else p)
               for p in pats)


def _applies(st, action, resource):
    act = _match(st["Action"], action, case=False) if "Action" in st else not _match(st["NotAction"], action, False)
    return act and _match(st["Resource"], resource)


def allowed(pol, action, resource) -> bool:
    st = pol["Statement"]
    if any(s["Effect"] == "Deny" and _applies(s, action, resource) for s in st):
        return False
    return any(s["Effect"] == "Allow" and _applies(s, action, resource) for s in st)


@pytest.fixture(scope="module")
def pol():
    return provision.scoped_policy(ACCT_controller_policy, "us-west-2", ["arn:aws:iam::444455556666:role/obench-d1-xacct"])


def test_the_deny_statements_apply_in_every_account_and_the_policy_fits_iam(pol):
    other = provision.scoped_policy("444455556666", "us-west-2", [])
    assert not allowed(other, "iam:PutRolePolicy", "arn:aws:iam::444455556666:role/obench-d1-xacct")
    assert {s["Sid"] for s in pol["Statement"] if s["Effect"] == "Deny"} == {
        "DenyOperatorRoles", "DenyMcBucketsButData", "DenyBucketControls", "DenyMcPasswordButRead", "DenyMcCsrfKeys"}
    # an inline role policy may hold at most 10,240 characters, whitespace not counted
    assert len(json.dumps(pol, separators=(",", ":"))) < 10240


FAKE_PY = """#!/bin/bash
echo "py $*" >> "$LOG"
if [ "$1" = -m ] && [ "$2" = obgen.cli ]; then
  cmd=$3; shift 3; out=""; tier=""
  while [ $# -gt 0 ]; do case $1 in --out|--dir) out=$2; shift 2;; --tier) tier=$2; shift 2;; *) shift;; esac; done
  if [ "$cmd" = generate ]; then
    mkdir -p "$out"
    echo '{"rows": {"logs": 1}, "version": "t", "files": [], "numpy": "2.1.3", "pyarrow": "18.1.0"}' > "$out/manifest.json"
    echo '{}' > "$out/pools.json"; echo '{}' > "$out/gen-report.json"
  fi
  echo '{}'; exit 0
fi
[ "$1" = -m ] && exit 0
[ "$1" = -c ] && { echo t; exit 0; }
if [ "$1" = - ]; then case "${3:-}" in s3://*) cat > /dev/null; exit 0;; esac; fi
exec "$REAL_PY" "$@"
"""


def _exe(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


FAKE_AWS = """#!/bin/sh
echo "aws $*" >> "$LOG"
# `aws s3 cp <prefix>manifest.json DEST`: the manifest a prefix already holds (REMOTE_MANIFEST names its content)
if [ "$1" = s3 ] && [ "$2" = cp ] && [ -n "${REMOTE_MANIFEST:-}" ]; then
  for a in "$@"; do case $a in s3://*manifest.json) src=$a;; esac; last=$a; done
  [ -n "${src:-}" ] && [ "$last" != "$src" ] && printf %s "$REMOTE_MANIFEST" > "$last"
fi
exit 0
"""


GEN_MANIFEST = '{"rows": {"logs": 1}, "version": "t", "files": [], "numpy": "2.1.3", "pyarrow": "18.1.0"}\n'


V5 = {"samples/v5/XS.manifest.json": GEN_MANIFEST, "samples/v5/S.manifest.json": GEN_MANIFEST}


def run_regen(tmp_path, pb, refs=None, **env):
    home = tmp_path / "home"
    for v, c in (("v3", "u200"), ("v3", "u50"), ("v4", "u200")):
        d = home / "obench" / "generator" / "seed" / v / c
        d.mkdir(parents=True)
        (d / "seed_x.parquet").write_bytes((v + c).encode())
        (d / "SHA256SUMS").write_text("%s  seed_x.parquet\n" % hashlib.sha256((v + c).encode()).hexdigest())
    (home / "obench" / "harness").mkdir(parents=True)  # step 4 runs the pre-built build from there
    for rel, text in (refs or {}).items():       # repository references (samples/...)
        (home / "obench" / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / "obench" / rel).write_text(text)
    _exe(home / "venv" / "bin" / "python", FAKE_PY)
    _exe(tmp_path / "bin" / "aws", FAKE_AWS)
    # the venv of a version pair (regen.sh mkvenv): a fake python, the call logged
    (tmp_path / "fakepy").write_text(FAKE_PY)
    _exe(tmp_path / "bin" / "mkvenv", '#!/bin/sh\necho "mkvenv $*" >> "$LOG"\nmkdir -p "$1/bin" && '
                                      'cp "%s" "$1/bin/python" && chmod +x "$1/bin/python"\n' % (tmp_path / "fakepy"))
    env.setdefault("MKVENV", str(tmp_path / "bin" / "mkvenv"))
    log = tmp_path / "calls.log"
    log.write_text("")
    e = dict(os.environ, HOME=str(home), LOG=str(log), REAL_PY=sys.executable,
             PATH="%s%s%s" % (tmp_path / "bin", os.pathsep, os.environ["PATH"]), **env)
    r = subprocess.run(["bash", str(ROOT / "tools" / "regen" / "regen.sh"), "data-bkt", pb, "4"], capture_output=True,
                       text=True, env=e, timeout=120)
    done = home / "regen" / "regen.done"
    return r, (done.read_text().strip() if done.exists() else None), log.read_text(), home


def test_regen_builds_only_the_named_tiers_from_the_repo_seed(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", refs=V5, SEED="repo", TIERS="XS S")
    assert r.returncode == 0 and done == "EXIT=0", (r.stderr, (home / "regen" / "regen.log").read_text())
    gens = [ln.split("--tier ")[1].split()[0] for ln in calls.splitlines() if "obgen.cli generate" in ln]
    assert gens == ["XS", "S", "XS-sortbug-repro"]                # XS, S, then the G-15 sample (u50, D-123)
    assert "--out %s/regen/out/XSR" % home in calls and "/out/M" not in calls
    assert "obench.loaders.prebuilt" not in calls and "s3://-" not in calls and "capture" not in calls
    assert "s3://data-bkt/datasets/v5/S/42/" in calls and "s3://data-bkt/datasets/v5/XS/42/" in calls  # D-164
    assert "datasets/v4/" not in calls
    seeds = {ln.split("--tier ")[1].split()[0]: ln.split("--seed-dir ")[1].split()[0] for ln in calls.splitlines()
             if "obgen.cli generate" in ln}
    assert seeds == {"XS": "%s/regen/seed/v4-u200" % home, "S": "%s/regen/seed/v4-u200" % home,
                     "XS-sortbug-repro": "%s/regen/seed/u50" % home}
    assert "s3://data-bkt/samples/v3/XS-sortbug-repro/" in calls and "datasets/v3/S/" not in calls
    summary = json.loads((home / "regen" / "regen-summary.json").read_text())
    assert summary["tiers"] == ["XS", "S"] and set(summary["datasets"]) == {"XS", "S", "XS-sortbug-repro"}
    assert set(summary["seeds"]) == {"u200", "u50", "v4-u200"}
    assert "XS: datasets/v5/XS/42" in (home / "regen" / "spec-pins.yaml").read_text()


def test_regen_never_overwrites_a_prefix_holding_another_manifest(tmp_path):
    r, done, calls, home = run_regen(tmp_path, "-", refs=V5, SEED="repo", TIERS="S", REMOTE_MANIFEST='{"pinned": 1}\n')
    assert r.returncode == 1 and done == "EXIT=guard-S"
    assert "s3://data-bkt/datasets/v5/S/42/ holds manifest" in (home / "regen" / "regen.log").read_text()
    assert "s3 sync" not in calls
    r, done, calls, home = run_regen(tmp_path / "same", "-", refs=V5, SEED="repo", TIERS="S",
                                     REMOTE_MANIFEST=GEN_MANIFEST)
    assert done == "EXIT=0" and "s3://data-bkt/datasets/v5/S/42/" in calls         # the same bytes: allowed


TOOL = ROOT / "tools" / "run_status.py"


spec = importlib.util.spec_from_file_location("run_status", TOOL)


RS = importlib.util.module_from_spec(spec)


spec.loader.exec_module(RS)


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _status(phase="running", failed=(), age=30, alerts=()):
    return {"campaign": "smoke-v1", "checked": _iso(time.time() - age), "spend_usd": 1.5,
            "campaign_eta": {"eta_utc": "2030-01-01T10:00Z"}, "alerts": list(alerts),
            "jobs": [{"id": "smoke", "phase": phase, "units": 53, "units_done": 10, "failed_units": list(failed),
                      "current": "r1-TC-SER-01-os", "eta_utc": "2030-01-01T10:00Z", "note": "conductor running",
                      "last_error": None, "guard_problems": None}]}


def _run(tmp_path, args):
    return subprocess.run([sys.executable, str(TOOL)] + args, capture_output=True, text=True, timeout=60)


def test_campaign_states_and_exit_codes(tmp_path):
    f = tmp_path / "campaign-status.json"
    cases = [(_status(), "running", 0), (_status(phase="halted"), "attention", 1),
             (_status(failed=["r1-TC-SER-01-os"]), "attention", 1), (_status(age=3600), "attention", 1),
             (_status(phase="done", age=3600), "done", 3), (_status(phase="teardown_unverified"), "attention", 1)]
    for doc, state, rc in cases:
        f.write_text(json.dumps(doc))
        r = _run(tmp_path, ["campaign", str(f)])
        assert r.returncode == rc, (doc["jobs"][0]["phase"], r.stdout)
        assert r.stdout.strip().splitlines()[-1] == "STATE=" + state
        assert "job smoke %s units 10/53" % doc["jobs"][0]["phase"] in r.stdout


def test_engine_and_client_tree_hash_cover_the_same_files(tmp_path):
    """The engine and tools/treehash.py hash the same files. Both hash one copy of the code tree, so a file that
    another test or a coverage run writes into the checkout meanwhile does not change the result."""
    root = tmp_path / "r"
    for top in engine.CODE_TREE:
        src = ROOT / top
        if src.is_file():
            root.mkdir(exist_ok=True)
            shutil.copy2(src, root / top)
        elif src.is_dir():
            shutil.copytree(src, root / top, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc",
                                                                           ".coverage*"))
    h, n = engine.treehash(str(root))
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "treehash.py"), str(root)], capture_output=True,
                         text=True, check=True).stdout.split()
    assert out == [h, str(n)] and n > 100
    import ast
    tree = ast.parse((ROOT / "tools" / "treehash.py").read_text())
    lists = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
             and any(getattr(t, "id", None) == "CODE_TREE" for t in n.targets)]
    assert lists == [engine.CODE_TREE]


@pytest.fixture(scope="module")
def oc_d123_tiers():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick"] = m
    spec.loader.exec_module(m)
    return m


def _unbuilt_quick(tmp_path):
    """campaigns/p1-os39-np2.yaml with its tier XS pin not built yet (every committed spec is built)."""
    import re
    s = (ROOT / "campaigns" / "p1-os39-np2.yaml").read_text()
    s = re.sub(r"(?m)^(    XS: )[0-9a-f]{64}$", r"\1unbuilt", s)
    p = tmp_path / "p1-os39-np2-unbuilt.yaml"
    p.write_text(s)
    return str(p)


def test_up_refuses_an_unbuilt_spec_before_anything_else(oc_d123_tiers, monkeypatch, tmp_path):
    e = oc_d123_tiers.Env.__new__(oc_d123_tiers.Env)
    e.a = type("A", (), {"spec": _unbuilt_quick(tmp_path), "ssh_cidr": ["192.0.2.0/24"], "dataset_root": None})()
    monkeypatch.setattr(e, "preflight", lambda *a: pytest.fail("preflight ran"), raising=False)
    with pytest.raises(SystemExit, match=r"dataset.pins.XS.* not built yet"):
        e.up()

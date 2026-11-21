# SPDX-License-Identifier: Apache-2.0
"""D-191: account ids are kept everywhere (reports, campaign-report.json, Mission Control) while credentials, secrets,
addresses and host names are still masked, and a published JSON report is always valid JSON. D-192: the publisher
runs installed the way infra/mission-control/publisher-install.sh installs it, with the obench modules it imports
(tools/mc_publisher_lib.py). Placeholder values only: account 123456789012, documentation addresses 192.0.2.0/24;
the 12-digit sizes and checksums and the credentials are made up."""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import yaml

from obench import mergefail
from obench.mc import publish as P
from obench.report import floor, osident

ROOT = Path(__file__).resolve().parents[2]
ACCT = "123456789012"
ARN = "arn:aws:es:eu-west-1:%s:domain/bench-dom" % ACCT
MASKED = "arn:aws:es:us-west-2:<account>:domain/obench-sx"
SUM, STORE, TOTAL = 10 ** 11 + 17, 2 * 10 ** 11 + 29, 3 * 10 ** 11 + 31     # 12-digit checksum and sizes (tier M)
IID = "i-%s" % "0123456789abcdef0"                                       # a placeholder instance id


def _pub():
    return P.Publisher.__new__(P.Publisher)


def m_report(arn=ARN):
    """The parts of a tier M campaign-report.json that hold 12-digit numbers, as report.campaign writes it."""
    return {"systems": {
        "datasets": {"M": {"checksums": {"logs": {"count": 400000000, "sum_rid_mod_p": 12345, "sum_body_chars": SUM},
                                         "spans": {"count": 300000000, "sum_duration_mod_p": 777}}}},
        "os_identity": {"r1": {"arn": arn, "endpoint": "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com"}},
        "os_live": {"r1": {"indices": {"obench-logs-r1": {"store_bytes": STORE, "docs": 400000000}}}},
        "schemas": {"ch_live": {"r1": {"tables": {"otel_logs_local": {"total_bytes": TOTAL, "rows": 400000000}}}}},
        "versions": {"r1": {"ch_versions": ["26.10.5.57"]}},
        "hardware": {"r1": {"os": {"secret_arn": "<redacted>"}}}},
        "merged": {"headline": {"geomean": 2.14}}}


# ------------------------------------------------------------------ account ids pass, JSON stays JSON
def test_an_m_report_is_published_as_written_and_stays_json():
    txt = json.dumps(m_report(), indent=1)
    out = _pub().redact_report(txt)
    assert out == txt and P.json_kept(txt, out) and P.denied(out) == []      # sizes and checksums, ARN, versions


def test_a_placeholder_account_passes_in_strings_arns_keys_and_numbers():
    doc = m_report(MASKED)
    doc["systems"]["hardware"]["r1"]["os"].update(
        owner=ACCT, note="account %s in a sentence" % ACCT, role_arn="arn:aws:iam::%s:role/host" % ACCT,
        bucket="obench-data-sx-%s" % ACCT, kms="arn:aws:kms:us-west-2:%s:key/abc" % ACCT,
        instance_arn="arn:aws:ec2:us-west-2:%s:instance/%s" % (ACCT, IID),
        other_domain="arn:aws:es:us-west-2:%s:domain/not-ours" % ACCT)
    doc["systems"]["accounts"] = {ACCT: {"profile": "p"}}
    doc["systems"]["owner_id"] = int(ACCT)
    txt = json.dumps(doc, indent=1)
    out = _pub().redact_report(txt)
    back = json.loads(out)
    h = back["systems"]["hardware"]["r1"]["os"]
    assert h["role_arn"] == "arn:aws:iam::%s:role/host" % ACCT and h["kms"].endswith(":%s:key/abc" % ACCT)
    assert h["bucket"] == "obench-data-sx-%s" % ACCT and h["note"] == "account %s in a sentence" % ACCT
    assert h["other_domain"] == "arn:aws:es:us-west-2:%s:domain/not-ours" % ACCT and h["owner"] == ACCT
    assert h["instance_arn"] == "arn:aws:ec2:us-west-2:%s:instance/%s" % (ACCT, P.REDACTED)   # instance ids: as before
    assert back["systems"]["accounts"] == {ACCT: {"profile": "p"}} and back["systems"]["owner_id"] == int(ACCT)
    assert back["systems"]["os_identity"]["r1"]["arn"] == MASKED                # an old report's placeholder: as written
    assert P.denied(out) == [] and P.json_kept(txt, out)
    page = "<p>%s</p>" % ARN + osident.html({"r": {"system": "OS", "arn": MASKED, "endpoint": "https://x.example"}})
    out = _pub().redact_report(page)
    assert ARN in out and "[redacted]aws" not in out and MASKED.replace("<", "&lt;").replace(">", "&gt;") in out
    # dashboard documents: an ARN under role_arn and a 12-digit number are kept too
    d = P.deny_scrub(P.scrub({"role_arn": "arn:aws:iam::%s:role/x" % ACCT, "n": int(ACCT), "s": ACCT}))
    assert d == {"role_arn": "arn:aws:iam::%s:role/x" % ACCT, "n": int(ACCT), "s": ACCT}


def test_credentials_secrets_addresses_and_host_names_are_still_masked():
    t = P.redact_text("password=hunter2 token: abc.def key AKIAABCDEFGHIJKLMNOP Authorization: Basic b2JlbmNoOng= "
                      "arn:aws:iam::%s:role/x peer 192.0.2.44 ip-10-1-2-3.example host-a.compute.internal" % ACCT)
    for bad in ("hunter2", "abc.def", "AKIAABCDEFGHIJKLMNOP", "b2JlbmNoOng=", "192.0.2.44", "ip-10-1-2-3",
                "compute.internal"):
        assert bad not in t, bad
    assert "arn:aws:iam::%s:role/x" % ACCT in t
    d = P.scrub({"password": "x", "secret": "y", "secret_arn": "arn:aws:secretsmanager:us-west-2:%s:secret:s" % ACCT,
                 "private_ip": "10.0.0.1", "ssh": "k", "ok": 1})
    assert d == {"ok": 1}
    from obench import conductor
    e = conductor.redact({"account": ACCT, "os": {"password": "p", "domain_arn": ARN}, "secret_arn": "s",
                          "token": "t", "bucket": "obench-data-%s" % ACCT})
    assert e == {"account": ACCT, "os": {"password": "<redacted>", "domain_arn": ARN}, "secret_arn": "<redacted>",
                 "token": "<redacted>", "bucket": "obench-data-%s" % ACCT}


def test_a_json_report_is_never_published_as_something_else():
    assert P.json_kept('{"a": "10.0.0.1"}', '{"a": "[redacted]"}')
    assert not P.json_kept('{"a": 1}', '{"a": [redacted]}')
    assert P.json_kept("<p>x</p>", "<p>[redacted]")                          # not JSON: not this check's business
    doc = m_report()
    doc["systems"]["hosts"] = {"10.0.0.7": {"name": "ip-10-0-0-7.us-west-2.compute.internal",
                                            "container": "c" * 64, "id": IID}}
    txt = json.dumps(doc, indent=1)
    out = _pub().redact_report(txt)
    assert P.json_kept(txt, out) and "10.0.0.7" not in out and IID not in out and "c" * 64 not in out


def test_the_report_side_keeps_account_ids_and_fills_what_a_capture_masked():
    from obench import redact
    assert redact.scrub({"account": ACCT, ACCT: "arn:aws:iam::%s:role/x" % ACCT}, [ACCT]) == {
        "account": ACCT, ACCT: "arn:aws:iam::%s:role/x" % ACCT}
    env = {"account": ACCT, "region": "us-west-2", "bucket": "obench-data-sx-%s" % ACCT,
           "os": {"domain": "obench-sx"}, "ch": {"hosts": [{"instance_id": IID}]},
           "role": "arn:aws:iam::%s:role/obench-sx" % ACCT}
    f = redact.fills(env)
    old = ("domain %s in s3://obench-data-sx-<account>/runs, host arn:aws:ec2:us-west-2:<account>:instance/"
           + IID + ", role arn:aws:iam::<account>:role/obench-sx; other arn:aws:iam::<account>:role/else; "
           "account <account>") % MASKED
    got = redact.scrub_str(old, f)
    assert ("arn:aws:es:us-west-2:%s:domain/obench-sx" % ACCT) in got and ("obench-data-sx-%s/" % ACCT) in got
    assert ("arn:aws:ec2:us-west-2:%s:instance/%s" % (ACCT, IID)) in got
    assert ("arn:aws:iam::%s:role/obench-sx" % ACCT) in got
    assert got.endswith("other arn:aws:iam::<account>:role/else; account <account>")     # no recorded source: kept
    assert redact.scrub_str(old, [ACCT]) == old                                # an id alone fills nothing
    assert redact.fills({"account": ACCT, "region": "us-west-2", "os": {"domain": "ext", "external": True}}) == {}


# ------------------------------------------------------------------ D-192: the installed publisher
STUB_BOTO3 = r'''
"""A local stand-in for boto3 in the installed-publisher test: S3 reads from FAKE_S3/<bucket>/<key>, writes there."""
import datetime as _dt
import hashlib as _h
import os as _os

_ROOT = _os.environ["FAKE_S3"]


class _Body:
    def __init__(self, b):
        self.b = b

    def read(self, *a):
        return self.b


class _S3:
    def _objs(self, bucket, prefix):
        base = _os.path.join(_ROOT, bucket)
        for d, _, fs in _os.walk(base):
            for f in fs:
                k = _os.path.relpath(_os.path.join(d, f), base)
                if k.startswith(prefix):
                    p = _os.path.join(base, k)
                    b = open(p, "rb").read()
                    yield {"Key": k, "Size": len(b), "ETag": _h.md5(b).hexdigest(),
                           "LastModified": _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)}

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, **kw):
        return {"Contents": [o for o in self._objs(Bucket, Prefix)
                             if not (Delimiter and Delimiter in o["Key"][len(Prefix):])]}

    def get_paginator(self, name):
        s3 = self
        return type("P", (), {"paginate": lambda self, **kw: [s3.list_objects_v2(**kw)]})()

    def get_object(self, Bucket, Key, **kw):
        p = _os.path.join(_ROOT, Bucket, Key)
        if not _os.path.isfile(p):
            raise KeyError(Key)
        return {"Body": _Body(open(p, "rb").read())}

    def head_object(self, Bucket, Key, **kw):
        return {"ContentLength": len(self.get_object(Bucket, Key)["Body"].read())}

    def put_object(self, Bucket, Key, Body=b"", **kw):
        p = _os.path.join(_ROOT, Bucket, Key)
        _os.makedirs(_os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(Body if isinstance(Body, bytes) else Body.encode())
        return {}

    def delete_object(self, Bucket, Key, **kw):
        return {}


class Session:
    def __init__(self, profile_name=None, region_name=None):
        pass

    def client(self, name, **kw):
        if name == "s3":
            return _S3()
        raise RuntimeError("no %s in this test" % name)
'''

# publisher-install.sh's commands: the file ones write under a temporary root instead of /opt/obench-mc and read the
# staged files instead of /tmp/obench-mc-*; the system ones (sudo tee of a unit, systemctl, aws) are recorded only
WRAP = """#!/bin/bash
a=(); for x in "$@"; do x=${x//\\/opt\\/obench-mc/$ROOT_D}; a+=("${x//\\/tmp\\/obench-mc-/$STAGE/obench-mc-}"); done
exec %s "${a[@]}"
"""
SUDO = """#!/bin/bash
echo "sudo $*" >> "$LOG"
if [ "$1" = tee ]; then echo "TEE $2" >> "$LOG"; cat >> "$LOG"; exit 0; fi
if [ "$1" = mkdir ]; then shift; exec "$BIN/mkdir" "$@"; fi
exit 0
"""
NOOP = """#!/bin/bash
echo "$(basename "$0") $*" >> "$LOG"
[ "$(basename "$0")" = id ] && echo ubuntu
[ "$(basename "$0")" = systemctl ] && [ "$1" = is-active ] && echo active
exit 0
"""


def _staged(stage: Path, tmp: Path):
    """The files deploy/mc-up.sh copies to /tmp/obench-mc-* on the controller, made as mc-up.sh makes them."""
    lines = re.findall(r'^"\$\{SCP\[@\]\}" (\S+) "\$HOST":/tmp/(obench-mc-\S+)$', (ROOT / "deploy" / "mc-up.sh")
                       .read_text(), re.M)
    assert lines
    for src, name in lines:
        if src == '"$APP"':
            (tmp / "app").mkdir()
            (tmp / "app" / "index.html").write_text("<html></html>")
            with tarfile.open(stage / name, "w:gz") as t:
                t.add(tmp / "app" / "index.html", "index.html")
        elif src == '"$T/explain-static.json"':
            (stage / name).write_text("{}")
        elif src == '"$T/obench-mc-lib.tgz"':
            subprocess.run([sys.executable, str(ROOT / "tools" / "mc_publisher_lib.py"), str(stage / name)],
                           check=True, capture_output=True)
        else:
            assert src.startswith("harness/"), src
            shutil.copy(ROOT / src, stage / name)
    return [n for _, n in lines]


def _campaign(tmp: Path, s3: Path) -> Path:
    """A campaign whose stack is down and whose archived round has a TC-CAL-02 result and a TC-ING-01 unit that
    failed with failed merges recorded (D-179)."""
    h = tmp / "home"
    for d in ("state", "www", "stacks/sx"):
        (h / d).mkdir(parents=True)
    job = {"kind": "round", "phase": "done", "run": "sx", "stack": "X", "account": "a", "conductor_run": "sx-r1",
           "conductor": {"rounds": {"1": [1, 2]}, "state": "reported", "steps": 2, "steps_done": 2}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": "c1", "jobs": {"j1": job}, "events": [], "stacks": {}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": "c1", "checked": "2026-01-01T02:00:00Z", "jobs": [{"id": "j1", "phase": "done"}],
         "stacks": [{"run": "sx", "down": "2026-01-01T02:00:00Z"}]}))
    (h / "stacks" / "sx" / "env.json").write_text(json.dumps({"run_id": "sx", "bucket": "b", "data_bucket": "b"}))
    steps = [{"key": "r1-TC-ING-01", "test": "TC-ING-01", "round": 1, "type": "ingest", "status": "failed",
              "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:30:00Z", "units": ["r1-TC-ING-01-os"],
              "units_result": [{"unit": "r1-TC-ING-01-os", "status": "failed", "error": "load failed"}]},
             {"key": "r1-TC-CAL-02", "test": "TC-CAL-02", "round": 1, "type": "serial", "status": "done",
              "started": "2026-01-01T00:31:00Z", "ended": "2026-01-01T00:40:00Z", "units": ["r1-TC-CAL-02-os"],
              "units_result": [{"unit": "r1-TC-CAL-02-os", "status": "done", "error": None}]}]
    pre = s3 / "b" / "runs" / "sx" / "conductor" / "sx-r1"
    (pre / "r1-TC-ING-01-os" / "a1").mkdir(parents=True)
    (pre / "r1-TC-CAL-02-os" / "a1").mkdir(parents=True)
    (pre / "state.json").write_text(json.dumps({"state": "reported", "steps": steps}))
    (pre / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"kind": "unit_start", "unit": "r1-TC-ING-01-os", "ts": "2026-01-01T00:00:00Z"},
        {"kind": "unit_end", "unit": "r1-TC-ING-01-os", "ts": "2026-01-01T00:30:00Z", "status": "failed"},
        {"kind": "unit_start", "unit": "r1-TC-CAL-02-os", "ts": "2026-01-01T00:31:00Z"},
        {"kind": "unit_end", "unit": "r1-TC-CAL-02-os", "ts": "2026-01-01T00:40:00Z", "status": "done"})))
    mf = {"obench-logs-r1": {"failed": 3, "total": 10811, "share_pct": 0.0277, "segments": 138}}
    (pre / "r1-TC-ING-01-os" / "a1" / "result.json").write_text(json.dumps(
        {"status": "failed", "error": "load failed", "merge_failures": mf, "rows": 10, "targets": {}}))
    cal = {"kinds": {"frontend": {"p50": 1.5, "n": 10, "errors": 0}, "engine": {"p50": 2.0, "n": 10},
                     "pull_unique": {"p50": 4.0, "n": 10}},
           "differences": {"engine_minus_frontend_p50_ms": 0.5, "pull_unique_minus_engine_p50_ms": 2.0},
           "status": "done"}
    (pre / "r1-TC-CAL-02-os" / "a1" / "result.json").write_text(json.dumps(cal))
    b = tmp / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b, mf, cal


def test_the_installed_publisher_runs_as_its_unit_runs_it(tmp_path):
    """publisher-install.sh, with its file commands writing into a temporary root, then one cycle of the publisher
    exactly as the systemd unit starts it (plus --once): the TC-CAL-02 line and the failed merges are published, and
    no cycle error (before D-191: ImportError, attempted relative import with no known parent package)."""
    root, stage, bin_ = (tmp_path / x for x in ("opt", "stage", "bin"))
    for d in (root, stage, bin_):
        d.mkdir()
    names = _staged(stage, tmp_path)
    for n in ("install", "tar", "mkdir", "mv", "rm", "find"):
        assert shutil.which(n), n
        (bin_ / n).write_text(WRAP % shutil.which(n))
    (bin_ / "sudo").write_text(SUDO)
    for n in ("systemctl", "aws", "sleep", "id", "venv-python"):    # venv-python: the unit's $PY (not run here)
        (bin_ / n).write_text(NOOP)
    for f in bin_.iterdir():
        f.chmod(0o755)
    py = bin_ / "venv-python"
    log = tmp_path / "install.log"
    env = dict(os.environ, PATH="%s:%s" % (bin_, os.environ["PATH"]), LOG=str(log), ROOT_D=str(root / "obench-mc"),
               STAGE=str(stage), BIN=str(bin_))
    b, mf, cal = _campaign(tmp_path, tmp_path / "s3")
    r = subprocess.run(["bash", str(ROOT / "infra" / "mission-control" / "publisher-install.sh"), "mcb", str(b),
                        str(py)], env=env, capture_output=True, text=True, cwd=str(tmp_path))
    assert r.returncode == 0 and "PUBLISHER=ok" in r.stdout, r.stdout + r.stderr
    d = root / "obench-mc"
    assert sorted(p.name for p in stage.iterdir() if p.name in names) == []     # every staged file was consumed
    assert (d / "obench_mc_lib" / "report" / "floor.py").is_file() and (d / "obench_mc_lib" / "mergefail.py").is_file()
    unit = log.read_text().split("TEE /etc/systemd/system/obench-mc-publisher.service")[1]
    cmd = re.search(r"^ExecStart=(.+)$", unit, re.M).group(1).replace("/opt/obench-mc", str(d)).split()
    assert cmd[0] == str(py)
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "boto3.py").write_text(STUB_BOTO3)
    # the unit's environment: no PYTHONPATH but the boto3 stand-in, working directory /
    penv = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(stub), "FAKE_S3": str(tmp_path / "s3")}
    r = subprocess.run([sys.executable] + cmd[1:] + ["--once"], env=penv, capture_output=True, text=True, cwd="/",
                       timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    camp = json.loads((d / "out" / "c1" / "campaign.json").read_text())
    assert camp["publisher"]["errors"] == [], camp["publisher"]["errors"]
    res = json.dumps(json.loads((d / "out" / "c1" / "results.json").read_text()))
    assert json.dumps(floor.line(cal))[1:-1] in res                       # D-181: the floor line, from obench_mc_lib
    assert json.dumps(P.redact_text(mergefail.mc_line(mf)))[1:-1] in res  # D-179: in the TC-ING-01 unit's line
    fails = json.loads((d / "out" / "c1" / "failures.json").read_text())
    rec = [x for x in fails["records"] if x["unit"] == "r1-TC-ING-01-os"]
    assert rec and P.redact_text(mergefail.mc_line(mf)) in rec[0]["cause"]
    assert "ImportError" not in r.stdout


def test_every_way_a_publisher_runs_ships_the_package():
    """mc-up.sh (the installed publisher) and mc-hub.sh publish_once (backfill, detach) both send obench_mc_lib and
    publisher-install.sh unpacks it; the package holds every obench module publish.py imports from it."""
    up, hub = ((ROOT / "deploy" / f).read_text() for f in ("mc-up.sh", "mc-hub.sh"))
    assert "tools/mc_publisher_lib.py" in up and "/tmp/obench-mc-lib.tgz" in up
    assert "tools/mc_publisher_lib.py" in hub and 'tar -xzf "$R/obench-mc-lib.tgz"' in hub
    assert "/tmp/obench-mc-lib.tgz" in (ROOT / "infra" / "mission-control" / "publisher-install.sh").read_text()
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import mc_publisher_lib as L
    finally:
        sys.path.pop(0)
    assert L.modules() == ["mergefail", "report.floor", "report.html"]
    src = (ROOT / "harness" / "obench" / "mc" / "publish.py").read_text()
    assert not re.search(r"^\s*from \.+[\w.]* import", src, re.M)          # no relative import left in the script

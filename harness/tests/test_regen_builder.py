# SPDX-License-Identifier: Apache-2.0
"""tools/regen/builder.py: a named AWS profile, and a clear error off EC2 without --ssh-from (no AWS calls)."""
import argparse
import importlib.util
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def bld():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("regen_builder", ROOT / "tools" / "regen" / "builder.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["regen_builder"] = m
    spec.loader.exec_module(m)
    return m


def test_ssh_source_off_ec2_needs_ssh_from(bld, monkeypatch):
    def no_imds(path):
        raise urllib.error.URLError("timed out")
    monkeypatch.setattr(bld, "_imds", no_imds)
    with pytest.raises(SystemExit) as e:
        bld.ssh_source(argparse.Namespace(ssh_from=None))
    assert "--ssh-from" in str(e.value) and "instance metadata" in str(e.value)
    assert bld.ssh_source(argparse.Namespace(ssh_from="203.0.113.7/32")) == "203.0.113.7/32"
    monkeypatch.setattr(bld, "_imds", lambda path: "10.0.0.5")
    assert bld.ssh_source(argparse.Namespace(ssh_from=None)) == "10.0.0.5/32"


def test_profile_option_selects_the_session(bld, monkeypatch):
    seen = []
    monkeypatch.setattr(bld.boto3, "Session", lambda **kw: seen.append(kw) or object())
    bld._session(argparse.Namespace(profile="bench", region="us-west-2"))
    bld._session(argparse.Namespace(profile=None, region="us-west-2"))
    assert seen == [{"profile_name": "bench", "region_name": "us-west-2"},
                    {"profile_name": None, "region_name": "us-west-2"}]
    called = []
    monkeypatch.setattr(bld, "down", lambda a: called.append(a))
    bld.main(["down", "--state", "/nonexistent", "--profile", "bench"])
    assert called[0].profile == "bench"


def test_ip_public_reads_the_recorded_public_address(bld, tmp_path, capsys):
    (tmp_path / "builder.json").write_text('{"private_ip": "10.0.0.5", "public_ip": "203.0.113.9"}')
    bld.main(["ip", "--state", str(tmp_path)])
    bld.main(["ip", "--state", str(tmp_path), "--public"])
    assert capsys.readouterr().out.split() == ["10.0.0.5", "203.0.113.9"]
    (tmp_path / "builder.json").write_text('{"private_ip": "10.0.0.5"}')      # written before public_ip was recorded
    with pytest.raises(SystemExit) as e:
        bld.main(["ip", "--state", str(tmp_path), "--public"])
    assert "no public address" in str(e.value)


def test_build_datasets_checks_its_arguments_before_any_aws_call(tmp_path):
    """tools/regen/build-datasets.sh refuses bad arguments with exit 2 before it calls AWS (no aws on PATH here)."""
    import subprocess
    sh = ROOT / "tools" / "regen" / "build-datasets.sh"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

    def run(*args):
        return subprocess.run(["bash", str(sh), *args], capture_output=True, text=True, env=env)
    h = run("--help")
    assert h.returncode == 0 and "--bucket BUCKET" in h.stdout and "DATASETS=ok" in h.stdout
    assert "--az-id ID" in h.stdout
    assert run().returncode == 2 and "--bucket is required" in run().stderr
    bad = run("--bucket", "b", "--tiers", "XS Q")
    assert bad.returncode == 2 and "unknown tier Q" in bad.stderr
    assert run("--bucket", "b", "--nope").returncode == 2
    assert not (tmp_path / ".obench").exists()                                   # nothing created


def test_build_datasets_looks_up_the_default_subnet_in_the_az_id_given(tmp_path):
    """--az-id picks the AZ of the default subnet (usw2-az2 only exists in us-west-2). A fake `aws` finds no subnet; a
    fake venv python stands in for the boto3 venv, so nothing is installed and no builder is started."""
    import subprocess
    bin_, venv = tmp_path / "bin", tmp_path / ".obench" / "datasets-datasets" / "venv" / "bin"
    for d in (bin_, venv):
        d.mkdir(parents=True)
    (bin_ / "aws").write_text('#!/bin/sh\necho "$*" >> "$HOME/aws.log"\n'
                              'case "$*" in *describe-subnets*) echo None;; esac\n')
    (venv / "python").write_text("#!/bin/sh\nexit 1\n")
    for f in (bin_ / "aws", venv / "python"):
        f.chmod(0o755)
    env = {"PATH": "%s:/usr/bin:/bin" % bin_, "HOME": str(tmp_path)}
    p = subprocess.run(["bash", str(ROOT / "tools" / "regen" / "build-datasets.sh"), "--bucket", "b", "--region",
                        "eu-west-1", "--az-id", "euw1-az1"], capture_output=True, text=True, env=env)
    assert p.returncode == 2 and "no default subnet in AZ ID euw1-az1 of eu-west-1" in p.stderr
    assert "Name=availability-zone-id,Values=euw1-az1" in (tmp_path / "aws.log").read_text()
    assert not (tmp_path / ".obench" / "datasets-datasets" / "builder.json").exists()

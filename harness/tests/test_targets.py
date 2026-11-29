# SPDX-License-Identifier: Apache-2.0
"""infra/deploy/targets.yaml is the one source of the default target versions, and `obench targets` (read-only)
prints them next to the specs' pins and what is available (network calls stubbed here)."""
import json
import subprocess

from obench import env as E
from obench import targets as T
from obench.backends import fake

ROOT = T.REPO


def test_defaults_are_read_by_env_fake_and_the_pilot_scripts():
    d = T.defaults()
    assert d["ch_tag"] == "v%s-%s" % (d["ch_version"], d["ch_channel"])
    src = (ROOT / "harness" / "obench" / "env.py").read_text()
    assert d["ch_version"] not in src and d["os_engine_version"] not in src
    ev = fake.qualify(fake.fake_env(), "G-01", "both", {}, None)
    assert ev["versions"] == {"os": d["os_engine_version"] + " (fake)", "ch": d["ch_version"] + " (fake)"}
    for script, key in (("bootstrap-host.sh", "ch_version"), ("provision.sh", "os_engine_version")):
        s = (ROOT / "infra" / "pilot" / script).read_text()
        expr = next(ln for ln in s.splitlines() if "sed -n 's/^%s:" % key in ln)
        sed = expr[expr.index("sed -n '") + 8:].split("'")[0]
        out = subprocess.run(["sed", "-n", sed, str(T.TARGETS_FILE)], capture_output=True, text=True).stdout.strip()
        assert out == d[key], (script, sed, out)


def test_env_deploy_defaults_come_from_targets(monkeypatch):
    import pytest
    seen = {}

    class Stop(Exception):
        pass

    def fake_deploy(a):
        seen.update(vars(a))
        raise Stop
    monkeypatch.setattr(E, "deploy", fake_deploy)
    with pytest.raises(Stop):
        E.cli("deploy", ["--topology", "dev", "--run-id", "t1", "--env", "/nonexistent/env.json", "--bucket", "b",
                         "--subnet", "s", "--ssh-cidr", "203.0.113.7/32", "--ttl", "2026-11-08T18:00Z",
                         "--key-dir", "k"])
    d = T.defaults()
    assert (seen["ch_version"], seen["ch_channel"], seen["os_version"]) == (
        d["ch_version"], d["ch_channel"], d["os_engine_version"])


class _Aws:
    def __call__(self, *args):
        if args[:2] == ("opensearch", "list-versions"):
            return {"Versions": ["OpenSearch_3.8", "OpenSearch_3.7", "Elasticsearch_7.10"]}
        if args[:2] == ("opensearch", "list-domain-names"):
            return {"DomainNames": [{"DomainName": "obench-a"}]}
        if args[:2] == ("opensearch", "describe-domains"):
            assert list(args[3:]) == ["obench-a"]
            return {"DomainStatusList": [{"DomainName": "obench-a", "EngineVersion": "OpenSearch_3.7",
                                          "ServiceSoftwareOptions": {"CurrentVersion": "OpenSearch_3_7_R1",
                                                                     "NewVersion": "OpenSearch_3_7_R2",
                                                                     "UpdateAvailable": True}}]}
        raise AssertionError(args)


def test_targets_report_shows_newer_releases_and_domain_builds():
    d = T.defaults()
    ch = T.latest_ch(lambda url: json.dumps({"tag_name": "v99.1.1.1-stable", "published_at": "2026-11-13T22:19:00Z"}))
    assert ch == {"tag": "v99.1.1.1-stable", "published": "2026-11-13T22:19:00Z"}
    aws = _Aws()
    lines = T.report(d, {"smoke-v1": {"ch_tag": d["ch_tag"], "os_service_software": d["os_service_software"]}}, ch,
                     T.os_versions(aws), T.os_service_software(aws))
    text = "\n".join(lines)
    assert "ClickHouse latest release: v99.1.1.1-stable (published 2026-11-13T22:19:00Z); not pinned anywhere" in text
    assert "OpenSearch versions offered: OpenSearch_3.8, OpenSearch_3.7; newest is not the default" in text
    assert "OpenSearch domain obench-a: OpenSearch_3.7, service software OpenSearch_3_7_R1 (update available: " \
           "OpenSearch_3_7_R2)" in text
    assert lines[0].startswith("defaults (infra/deploy/targets.yaml): ClickHouse " + d["ch_tag"])


def test_obench_targets_offline_lists_every_spec(capsys):
    from obench import cli
    assert cli.main(["targets", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "defaults (infra/deploy/targets.yaml)" in out and "spec p1-os39-np2: ch_tag" in out
    assert "spec p1-os39-np2-w2:" in out and "ClickHouse latest" not in out

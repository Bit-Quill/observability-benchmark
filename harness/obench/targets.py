# SPDX-License-Identifier: Apache-2.0
"""Target versions: the defaults in infra/deploy/targets.yaml, the campaign specs' pins, and what is available now.

    obench targets [--profile P] [--region R] [--offline]

Read-only. Prints the default targets and every campaign spec's pins, then (unless --offline) the newest ClickHouse
release (GitHub `releases/latest` of ClickHouse/ClickHouse), the OpenSearch engine versions the region offers
(`aws opensearch list-versions`) and the service-software build of each OpenSearch domain in the account
(`describe-domains`). A new domain's service-software build is only known once a domain of that version exists; to
check it before a campaign, create a one-node probe domain of the pinned version, read its build here, and delete it
(docs/design.md section 4).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TARGETS_FILE = REPO / "infra" / "deploy" / "targets.yaml"
GITHUB_LATEST = "https://api.github.com/repos/ClickHouse/ClickHouse/releases/latest"
KEYS = ("ch_version", "ch_channel", "os_engine_version", "os_service_software")


def defaults(path: Path = TARGETS_FILE) -> dict:
    """The default targets ({ch_version, ch_channel, os_engine_version, os_service_software, ch_tag})."""
    import yaml
    d = yaml.safe_load(open(path)) or {}
    missing = [k for k in KEYS if not d.get(k)]
    if missing:
        raise ValueError("%s: missing %s" % (path, ", ".join(missing)))
    out = {k: str(d[k]) for k in KEYS}
    out["ch_tag"] = "v%s-%s" % (out["ch_version"], out["ch_channel"])
    return out


def spec_pins(root: Path = REPO) -> dict:
    """campaign spec name -> its pins (ch_tag, os_service_software)."""
    import yaml
    out = {}
    for f in sorted((root / "campaigns").glob("*.yaml")):
        d = yaml.safe_load(open(f)) or {}
        p = d.get("pins") or {}
        out[d.get("name") or f.stem] = {k: p.get(k) for k in ("ch_tag", "os_service_software")}
    return out


def latest_ch(fetch=None) -> dict:
    """The newest ClickHouse release: {tag, published}."""
    fetch = fetch or (lambda url: urllib.request.urlopen(urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "obench-targets"}), timeout=20).read())
    d = json.loads(fetch(GITHUB_LATEST))
    return {"tag": d.get("tag_name"), "published": d.get("published_at")}


def os_versions(aws) -> list:
    """OpenSearch engine versions the region offers, as the service lists them (newest first)."""
    return [v for v in (aws("opensearch", "list-versions") or {}).get("Versions", []) if v.startswith("OpenSearch_")]


def os_service_software(aws) -> list:
    """Each OpenSearch domain of the account in the region: engine version and service-software build."""
    names = [d["DomainName"] for d in (aws("opensearch", "list-domain-names") or {}).get("DomainNames", [])]
    out = []
    for i in range(0, len(names), 5):          # describe-domains takes up to 5 names
        for st in (aws("opensearch", "describe-domains", "--domain-names", *names[i:i + 5]) or {}).get(
                "DomainStatusList", []):
            so = st.get("ServiceSoftwareOptions") or {}
            out.append({"domain": st.get("DomainName"), "engine_version": st.get("EngineVersion"),
                        "current": so.get("CurrentVersion"), "new": so.get("NewVersion") or None,
                        "update_available": bool(so.get("UpdateAvailable"))})
    return out


def report(dflt: dict, pins: dict, ch=None, versions=None, domains=None) -> list:
    lines = ["defaults (%s): ClickHouse %s, OpenSearch %s, service software %s" % (
        TARGETS_FILE.relative_to(REPO), dflt["ch_tag"], dflt["os_engine_version"], dflt["os_service_software"])]
    for name, p in pins.items():
        lines.append("spec %s: ch_tag %s, os_service_software %s" % (name, p.get("ch_tag") or "-",
                                                                    p.get("os_service_software") or "-"))
    if ch is not None:
        newer = ch.get("tag") not in [dflt["ch_tag"]] + [p.get("ch_tag") for p in pins.values()]
        lines.append("ClickHouse latest release: %s (published %s)%s" % (
            ch.get("tag"), ch.get("published"), "; not pinned anywhere" if newer else ""))
    if versions is not None:
        lines.append("OpenSearch versions offered: %s%s" % (", ".join(versions[:6]) or "-", (
            "; newest is not the default" if versions and versions[0] != dflt["os_engine_version"] else "")))
    if domains is not None:
        if not domains:
            lines.append("OpenSearch domains in the account: none (a new domain's build is known once one exists)")
        for d in domains:
            lines.append("OpenSearch domain %s: %s, service software %s%s" % (
                d["domain"], d["engine_version"], d["current"],
                " (update available: %s)" % d["new"] if d["update_available"] else ""))
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench targets", description=__doc__.split("\n\n")[0])
    ap.add_argument("--profile")
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--offline", action="store_true", help="print the defaults and pins only (no network)")
    a = ap.parse_args(argv)
    dflt, pins = defaults(), spec_pins()
    if a.offline:
        print("\n".join(report(dflt, pins)))
        return 0
    from .env import Aws
    aws = Aws(a.profile, a.region)
    rc, ch, versions, domains = 0, None, None, None
    try:
        ch = latest_ch()
    except Exception as e:  # noqa: BLE001  report what could be read
        print("ClickHouse latest release: not read (%s: %s)" % (type(e).__name__, e), file=sys.stderr)
        rc = 1
    try:
        versions, domains = os_versions(aws), os_service_software(aws)
    except Exception as e:  # noqa: BLE001
        print("OpenSearch: not read (%s: %s)" % (type(e).__name__, str(e)[:300]), file=sys.stderr)
        rc = 1
    print("\n".join(report(dflt, pins, ch, versions, domains)))
    return rc


if __name__ == "__main__":
    sys.exit(main())

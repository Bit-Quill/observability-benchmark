# SPDX-License-Identifier: Apache-2.0
"""Capture scrubbing and the identity check (D-72).

A capture of the demo runs on a cloud host, so its resource attributes, some span and log attributes and some log
bodies describe that host: its account, instance, host name, container, kernel build and the container network.
`obgen seed` passes every string of the capture through `Scrubber` before anything is stored, so no later stage
(seed tables, generated data, pre-built bodies, loaded indexes) can carry them. Every mapping is deterministic, so the
same capture always gives the same seed tables, and keeps the shape of the value (an IPv4 stays an IPv4 in a
documentation range, a version 1 UUID stays a version 1 UUID with a synthetic node field).

`scan` finds what must never appear in test data; it runs on the seed tables (seed fails), on every generated file
(`obgen check` fails) and on every load (G-17 I-7 on ClickHouse).
"""
from __future__ import annotations

import hashlib
import re

ACCOUNT_PLACEHOLDER = "000000000000"
# resource keys whose value describes the capture host, replaced by fixed values
KEY_PLACEHOLDERS = {
    "cloud.account.id": ACCOUNT_PLACEHOLDER,
    "host.id": "i-00000000000000000",
    "host.name": "capture-host",
    "host.image.id": "ami-00000000000000000",
    "os.description": "Linux",
    "container.id": "0" * 64,
    "k8s.node.name": "capture-node",
    "k8s.node.uid": "00000000-0000-0000-0000-000000000000",
}
DOC_NET = "192.0.2."                                   # IPv4 documentation range (TEST-NET-1)
RX_IPV4 = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
RX_PRIVATE = re.compile(r"^(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.)")
RX_EC2_HOST = re.compile(r"\bip-(\d{1,3})-(\d{1,3})-(\d{1,3})-(\d{1,3})\b")
RX_UUID1 = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-1[0-9a-f]{3}-[0-9a-f]{4}-)([0-9a-f]{12})\b", re.I)

# what `scan` reports
RULES = {
    "arn": re.compile(r"\barn:(aws|aws-cn|aws-us-gov):"),
    "ec2_host_name": RX_EC2_HOST,
    "compute_internal": re.compile(r"compute\.internal|ec2\.internal"),
    "instance_id": re.compile(r"\bi-(?!0{17}\b)[0-9a-f]{8}(?:[0-9a-f]{9})?\b"),
    "private_ipv4": re.compile(r"(?<![\d.])(10\.\d{1,3}|172\.(1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])"),
}
RX_D12 = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z-])")
RX_CLIENT_IP = re.compile(r"true_client_ip=\S+")      # generated access lines: a synthetic client address


def _h(*parts) -> bytes:
    return hashlib.blake2b("|".join(parts).encode(), digest_size=8, person=b"obgen-scrub").digest()


class Scrubber:
    """Deterministic rewrite of capture strings; `counts` records what was replaced (per rule)."""

    def __init__(self, accounts=()):
        self.ips: dict = {}
        self.counts: dict = {}
        # the capture host's account ids: replaced wherever they appear in a string (a bucket name in a process
        # command line of the host metrics, for one), not only as the value of `cloud.account.id`
        self.accounts: set = {a for a in accounts if a and a != ACCOUNT_PLACEHOLDER}

    def _n(self, k):
        self.counts[k] = self.counts.get(k, 0) + 1

    def ip(self, a: str) -> str:
        if a.startswith(DOC_NET) or not RX_PRIVATE.match(a):
            return a
        if a not in self.ips:
            last = int(a.rsplit(".", 1)[1])
            cand = DOC_NET + str(last)
            if cand in self.ips.values():          # another subnet's address with the same last octet
                cand = DOC_NET + str(1 + int.from_bytes(_h("ip", a), "big") % 254)
            self.ips[a] = cand
        self._n("ipv4")
        return self.ips[a]

    def value(self, s: str) -> str:
        if not s:
            return s
        out = RX_IPV4.sub(lambda m: self.ip(m.group(1)), s)
        out = RX_EC2_HOST.sub(self._host, out)
        out = RX_UUID1.sub(self._uuid1, out)
        for a in self.accounts:
            if a in out:
                out = out.replace(a, ACCOUNT_PLACEHOLDER)
                self._n("account_id_in_value")
        if out != s:
            self._n("values")
        return out

    def _host(self, m) -> str:
        self._n("ec2_host_name")
        return "capture-host-" + self.ip(".".join(m.groups())).rsplit(".", 1)[1]

    def _uuid1(self, m) -> str:
        if m.group(2).lower().startswith(NODE_PREFIX):      # already synthetic: the scrubber is idempotent
            return m.group(0)
        self._n("uuid1_node")
        return m.group(1) + _node(m.group(2))

    def attr(self, key: str, val: str) -> str:
        if key in KEY_PLACEHOLDERS:
            if key == "cloud.account.id" and val != ACCOUNT_PLACEHOLDER:
                self.accounts.add(val)
            if val != KEY_PLACEHOLDERS[key]:
                self._n(key)
            return KEY_PLACEHOLDERS[key]
        return self.value(val)

    def attrs(self, kvs: list) -> list:
        return [(k, self.attr(k, v)) for k, v in kvs]


NODE_PREFIX = "0e5c"


def _node(node: str) -> str:
    # a version 1 UUID's node field holds the MAC address of the generating host: a synthetic one (fixed
    # locally-administered prefix, so a second pass leaves it alone), the same for the same input
    return NODE_PREFIX + _h("node", node.lower())[:4].hex()


def scan(value: str, resource: bool = False, key: str = "") -> list:
    """Rule names `value` breaks (empty when it is clean)."""
    if not value:
        return []
    hits = []
    if key == "cloud.account.id" and value != ACCOUNT_PLACEHOLDER:
        hits.append("account_id")
    if resource and RX_D12.search(value) and value != ACCOUNT_PLACEHOLDER:
        hits.append("twelve_digits_in_resource")
    v = RX_CLIENT_IP.sub("true_client_ip=", value)
    for name, rx in RULES.items():
        if rx.search(v):
            hits.append(name)
    return hits


# the same rules in RE2 syntax (no look-around) for vectorised checks over generated files (pyarrow) and on loaded
# data (ClickHouse `match`); `RE2_RESOURCE_D12` applies to resource attribute values after the placeholder is removed
RE2 = {
    "arn": r"arn:(aws|aws-cn|aws-us-gov):",
    "ec2_host_name": r"ip-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3}-[0-9]{1,3}",
    "compute_internal": r"compute\.internal|ec2\.internal",
    "instance_id": r"(^|[^0-9A-Za-z_-])i-[0-9a-f]{8}([0-9a-f]{9})?($|[^0-9A-Za-z_-])",
    "private_ipv4": r"(^|[^0-9.])(10\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.[0-9]{1,3}\.[0-9]{1,3}($|[^0-9.])",
}
RE2_ANY = "|".join("(%s)" % v for v in RE2.values())
RE2_RESOURCE_D12 = r"(^|[^0-9A-Za-z-])[0-9]{12}($|[^0-9A-Za-z-])"
RE2_CLIENT_IP = r"true_client_ip=[^ ]+"
ZERO_INSTANCE = "i-00000000000000000"


def arrow_findings(values, resource: bool = False) -> int:
    """Count of values (a pyarrow string array) that break a rule."""
    import pyarrow.compute as pc
    v = pc.replace_substring_regex(values, RE2_CLIENT_IP, "true_client_ip=")
    v = pc.replace_substring(v, ZERO_INSTANCE, "")
    bad = pc.match_substring_regex(v, RE2_ANY)
    if resource:
        bad = pc.or_(bad, pc.match_substring_regex(pc.replace_substring(v, ACCOUNT_PLACEHOLDER, ""),
                                                   RE2_RESOURCE_D12))
    return int(pc.sum(pc.cast(pc.fill_null(bad, False), "int64")).as_py() or 0)


# ------------------------------------------------------------------ scrubbed capture (the stored capture)
CAPTURE_SIGNALS = ("traces", "logs", "metrics")


def _walk(obj, scr: Scrubber):
    """Every OTLP key-value pair (attributes, exemplar filteredAttributes, kvlist values) through `attr`, every other
    AnyValue string (bodies, array items) and every status message through `value`."""
    if isinstance(obj, dict):
        if isinstance(obj.get("key"), str) and isinstance(obj.get("value"), dict):
            _scrub_kv(obj, scr)
            return
        if "stringValue" in obj or "arrayValue" in obj or "kvlistValue" in obj:
            _scrub_any(obj, scr, "")
            return
        for k, v in obj.items():
            if k == "message" and isinstance(v, str):
                obj[k] = scr.value(v)
            else:
                _walk(v, scr)
    elif isinstance(obj, list):
        for x in obj:
            _walk(x, scr)


def _scrub_kv(kv, scr):
    if isinstance(kv, dict) and isinstance(kv.get("value"), dict):
        _scrub_any(kv["value"], scr, kv.get("key", ""))


def _scrub_any(v: dict, scr: Scrubber, key: str):
    if "stringValue" in v:
        v["stringValue"] = scr.attr(key, v["stringValue"]) if key else scr.value(v["stringValue"])
    elif "intValue" in v and key in KEY_PLACEHOLDERS:
        v.pop("intValue")
        v["stringValue"] = KEY_PLACEHOLDERS[key]
    elif "arrayValue" in v:
        for x in v["arrayValue"].get("values", []) or []:
            _scrub_any(x, scr, "")
    elif "kvlistValue" in v:
        for kv in v["kvlistValue"].get("values", []) or []:
            _scrub_kv(kv, scr)


RX_ACCOUNT_ATTR = re.compile(r'"cloud\.account\.id"\s*,\s*"value"\s*:\s*\{\s*"stringValue"\s*:\s*"([0-9]{12})"')


def capture_accounts(cap_dir: str) -> set:
    """The `cloud.account.id` values of a capture (every file, read once before scrubbing, so a string that names
    the account ahead of the first resource that carries it is replaced too)."""
    import glob
    import os
    out = set()
    for sig in CAPTURE_SIGNALS:
        for p in sorted(glob.glob(os.path.join(cap_dir, sig + "*.jsonl"))):
            with open(p) as fi:
                for line in fi:
                    out.update(RX_ACCOUNT_ATTR.findall(line))
    out.discard(ACCOUNT_PLACEHOLDER)
    return out


def scrub_capture(cap_dir: str, out_dir: str, accounts=()) -> dict:
    """Write a scrubbed copy of a collector `file` exporter capture: every OTLP JSON line of traces*, logs* and
    metrics* with its attributes, bodies and status messages passed through `Scrubber`; run.json copied with a
    `scrubbed` record. Host-side files of the capture (process lists, container stats, collector logs) are not
    copied. Every account id of the capture (`capture_accounts`, plus `accounts`) is replaced in every string. Fails
    if anything `scan` reports, or an account id, is left in any string."""
    import glob
    import json
    import os
    os.makedirs(out_dir, exist_ok=True)
    scr = Scrubber(set(accounts) | capture_accounts(cap_dir))
    acc = sorted(scr.accounts)
    files, found = {}, {}

    def look(obj):
        if isinstance(obj, dict):
            for vv in obj.values():
                look(vv)
        elif isinstance(obj, list):
            for vv in obj:
                look(vv)
        elif isinstance(obj, str):
            for h in scan(obj) + ["account_id"] * any(a in obj for a in acc):
                found[h] = found.get(h, 0) + 1
    for sig in CAPTURE_SIGNALS:
        for p in sorted(glob.glob(os.path.join(cap_dir, sig + "*.jsonl"))):
            n = 0
            with open(p) as fi, open(os.path.join(out_dir, os.path.basename(p)), "w") as fo:
                for line in fi:
                    req = json.loads(line)
                    _walk(req, scr)
                    look(req)
                    fo.write(json.dumps(req, separators=(",", ":")) + "\n")
                    n += 1
            files[os.path.basename(p)] = n
    run = {}
    rp = os.path.join(cap_dir, "run.json")
    if os.path.exists(rp):
        run = json.load(open(rp))
    from . import __version__
    run["scrubbed"] = {"by": "obgen %s" % __version__, "replaced": dict(sorted(scr.counts.items())),
                       "files": files, "identity_findings": found}
    with open(os.path.join(out_dir, "run.json"), "w") as f:
        json.dump(run, f, indent=1, sort_keys=True)
    if found:
        raise SystemExit("scrub-capture: identity left: %s" % found)
    return run["scrubbed"]

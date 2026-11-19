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
# identity keys whose values have a fixed shape: a value of that shape, collected from the parsed capture before any
# string is scrubbed, is replaced by the key's placeholder wherever it appears (a bucket name in a process command line,
# an id in a log body), not only as the value of its key. Empty values and values of another shape are never collected,
# so they can never become a replacement pattern.
IDENTITY_SHAPES = {
    "cloud.account.id": re.compile(r"[0-9]{12}"),
    "host.id": re.compile(r"i-[0-9a-f]{8}(?:[0-9a-f]{9})?"),
    "host.image.id": re.compile(r"ami-[0-9a-f]{8}(?:[0-9a-f]{9})?"),
    "container.id": re.compile(r"[0-9a-f]{64}"),
    "k8s.node.uid": re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
}
# attribute keys that name an account (cloud.account.id, aws.account.id, account_id, accountId, ...)
RX_ACCOUNT_KEY = re.compile(r"accounts?([._-]?(id|number))?$", re.I)


def identity_value(key: str, val) -> str:
    """`val` as a collectable identity value of `key` (a string of the key's shape other than its placeholder), else
    an empty string."""
    rx = IDENTITY_SHAPES.get(key)
    if rx is None or isinstance(val, bool) or not isinstance(val, (str, int)):
        return ""
    v = str(val)
    if v == KEY_PLACEHOLDERS[key] or not rx.fullmatch(v):
        return ""
    return v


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

    def __init__(self, accounts=(), identity=None):
        self.ips: dict = {}
        self.counts: dict = {}
        self._order = None
        # the capture host's identity values (value -> key, `IDENTITY_SHAPES`): replaced wherever they appear in a
        # string (a bucket name in a process command line of the host metrics, for one), not only as the value of
        # their key. Only validated values are kept.
        self.identity: dict = {}
        for a in accounts:
            self.add_identity("cloud.account.id", a)
        for v, k in (identity or {}).items():
            self.add_identity(k, v)

    def add_identity(self, key: str, val) -> bool:
        v = identity_value(key, val)
        if not v:
            return False
        if v not in self.identity:
            self.identity[v] = key
            self._order = None
        return True

    @property
    def accounts(self) -> set:
        return {v for v, k in self.identity.items() if k == "cloud.account.id"}

    def _patterns(self) -> list:
        if self._order is None:      # longest first, then by value: one fixed order
            self._order = sorted(self.identity.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        return self._order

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
        for v, k in self._patterns():
            if v in out:
                out = out.replace(v, KEY_PLACEHOLDERS[k])
                self._n("account_id_in_value" if k == "cloud.account.id" else k + "_in_value")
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
            self.add_identity(key, val)            # validated: an empty or malformed value is never a pattern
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
    elif key and RX_ACCOUNT_KEY.search(key) and RX_D12.search(value.replace(ACCOUNT_PLACEHOLDER, "")):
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


def _kv_pairs(obj):
    """Every OTLP key-value pair of a parsed request as (key, scalar value): attributes, exemplar filteredAttributes,
    kvlist values at any depth. A pair is an object with a string `key` and an object `value`, in either member
    order."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            k, v = o.get("key"), o.get("value")
            if isinstance(k, str) and isinstance(v, dict):
                for t in ("stringValue", "intValue"):
                    if t in v:
                        yield k, v[t]
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)


def _capture_files(cap_dir: str) -> list:
    import glob
    import os
    return [p for sig in CAPTURE_SIGNALS for p in sorted(glob.glob(os.path.join(cap_dir, sig + "*.jsonl")))]


def capture_identity(cap_dir: str) -> dict:
    """The identity values (value -> key, `IDENTITY_SHAPES`) of a capture, from the parsed attributes of every file of
    every signal, read once before anything is scrubbed, so a string that names a value ahead of the first attribute
    that carries it (an earlier trace, another signal) is replaced too. Only values of the key's shape are kept."""
    import json
    names = tuple(IDENTITY_SHAPES)
    scr = Scrubber()
    for p in _capture_files(cap_dir):
        with open(p) as fi:
            for line in fi:
                if not any(n in line for n in names):
                    continue
                for k, v in _kv_pairs(json.loads(line)):
                    scr.add_identity(k, v)
    return dict(scr.identity)


def capture_findings(out_dir: str, known=()) -> dict:
    """Rule -> count over every string of a capture (`scan`, with the key of every key-value pair, so an account-like
    key with a 12-digit value is found whatever the collected set holds), plus `known_identity` for each string that
    holds one of `known` (the collected identity values)."""
    import json
    known = sorted({k for k in known if k})
    found = {}

    def add(hits):
        for h in hits:
            found[h] = found.get(h, 0) + 1

    def look(obj, key=""):
        if isinstance(obj, dict):
            k, v = obj.get("key"), obj.get("value")
            if isinstance(k, str) and isinstance(v, dict):
                add(scan(k))
                for t in ("stringValue", "intValue"):
                    if t in v and not isinstance(v[t], bool):
                        add(scan(str(v[t]), key=k) + ["known_identity"] * any(a in str(v[t]) for a in known))
                for kk, vv in obj.items():
                    if kk != "key" and not (kk == "value" and isinstance(vv, dict)):
                        look(vv)
                for t, vv in v.items():
                    if t not in ("stringValue", "intValue"):
                        look(vv)
                return
            for vv in obj.values():
                look(vv)
        elif isinstance(obj, list):
            for vv in obj:
                look(vv)
        elif isinstance(obj, str):
            add(scan(obj) + ["known_identity"] * any(a in obj for a in known))
    for p in _capture_files(out_dir):
        with open(p) as fi:
            for line in fi:
                look(json.loads(line))
    return found


def scrub_capture(cap_dir: str, out_dir: str, accounts=()) -> dict:
    """Write a scrubbed copy of a collector `file` exporter capture: every OTLP JSON line of traces*, logs* and
    metrics* with its attributes, bodies and status messages passed through `Scrubber`; run.json copied with a
    `scrubbed` record. Host-side files of the capture (process lists, container stats, collector logs) are not
    copied. Every identity value of the capture (`capture_identity`, plus the account ids `accounts`) is replaced in
    every string. Then the written copy is scanned on its own (`capture_findings`: the `scan` rules with each
    attribute's key, plus every identity value the scrubber holds at the end); fails on any finding."""
    import json
    import os
    bad = [a for a in accounts if not identity_value("cloud.account.id", a) and a != ACCOUNT_PLACEHOLDER]
    if bad:
        raise SystemExit("scrub-capture: not a 12-digit account id: %r" % bad)
    os.makedirs(out_dir, exist_ok=True)
    scr = Scrubber(accounts, capture_identity(cap_dir))
    files = {}
    for p in _capture_files(cap_dir):
        n = 0
        with open(p) as fi, open(os.path.join(out_dir, os.path.basename(p)), "w") as fo:
            for line in fi:
                req = json.loads(line)
                _walk(req, scr)
                fo.write(json.dumps(req, separators=(",", ":")) + "\n")
                n += 1
        files[os.path.basename(p)] = n
    found = capture_findings(out_dir, scr.identity)
    run = {}
    rp = os.path.join(cap_dir, "run.json")
    if os.path.exists(rp):
        run = json.load(open(rp))
    from . import __version__
    run["scrubbed"] = {"by": "obgen %s" % __version__, "replaced": dict(sorted(scr.counts.items())),
                       "identity_values": len(scr.identity), "files": files, "identity_findings": found}
    with open(os.path.join(out_dir, "run.json"), "w") as f:
        json.dump(run, f, indent=1, sort_keys=True)
    if found:
        raise SystemExit("scrub-capture: identity left: %s" % found)
    return run["scrubbed"]

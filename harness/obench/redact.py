# SPDX-License-Identifier: Apache-2.0
"""Account ids out of everything a report shows or embeds.

AWS account ids are 12 digits. They reach the evidence in a few known shapes: ARNs (`arn:aws:iam::<id>:role/...`),
the OpenSearch `cluster_name` (`<id>:<domain>`), bucket names that end in the account id (`obench-data-<id>`) and
fields named `account`/`account_id`/`owner_id`. `scrub` replaces each with the placeholder `<account>` (the
`cluster_name` becomes the domain name only), plus any id passed in `known` wherever it occurs. Other 12-digit
numbers (byte counts, row counts) are kept unless they equal a known id."""
from __future__ import annotations

import re

PLACEHOLDER = "<account>"
ACCOUNT_KEYS = ("account", "account_id", "accountid", "owner_id", "ownerid", "aws_account", "aws_account_id")
_ARN = re.compile(r"(arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:)([0-9]{12})(?=:)")
_CLUSTER = re.compile(r"(?<![0-9])[0-9]{12}:(?=[a-z][a-z0-9-]{2,27}(?![a-z0-9-]))")
_BUCKET = re.compile(r"(?<=[a-z0-9])-[0-9]{12}(?![0-9])")
_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")


def scrub_str(s: str, known=()) -> str:
    s = _ARN.sub(lambda m: m.group(1) + PLACEHOLDER, s)
    s = _CLUSTER.sub("", s)
    s = _BUCKET.sub("-" + PLACEHOLDER, s)
    for k in known:
        if k:
            s = s.replace(str(k), PLACEHOLDER)
    return s


def scrub(obj, known=()):
    """A copy of `obj` (JSON-like) with account ids replaced, in keys and values."""
    known = tuple(str(k) for k in known if k)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kk = scrub_str(str(k), known) if isinstance(k, str) else k
            if isinstance(k, str) and k.lower() in ACCOUNT_KEYS and _ID.fullmatch(str(v).strip()):
                out[kk] = PLACEHOLDER
            else:
                out[kk] = scrub(v, known)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub(x, known) for x in obj]
    if isinstance(obj, str):
        return scrub_str(obj, known)
    return obj


def find(text: str, known=()) -> list:
    """Account-id occurrences left in `text`: ARN/cluster/bucket shapes and known ids (for tests and checks)."""
    hits = [m.group(2) for m in _ARN.finditer(text)]
    hits += [m.group(0)[:12] for m in _CLUSTER.finditer(text)]
    hits += [m.group(0)[1:] for m in _BUCKET.finditer(text)]
    hits += [k for k in known if k and str(k) in text]
    return hits


# D-125: host names and addresses out of a live capture (ClickHouse server settings, cluster definitions)
HOST_PLACEHOLDER = "<host>"
ADDRESS_PLACEHOLDER = "<address>"
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_EC2_HOST = re.compile(r"\bip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}(?:\.[\w-]+)*")
_INTERNAL = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:compute\.internal|ec2\.internal|amazonaws\.com)\b")
_INSTANCE = re.compile(r"\bi-[0-9a-f]{8,17}\b")
_SECRET_NAME = re.compile(r"password|secret|token|credential|private_key", re.I)


# D-188: a four-part version (ClickHouse 26.10.5.57, an OpenSearch plugin tag 3.7.0.0) has the shape of an IPv4
# address. It is a version where the text marks it as one: a version word, `v` or `tag` right before it, or a release
# suffix (`-stable`, `-lts`, ...) right after it. Such a value is kept; every other dotted quad is an address.
_VERSION_BEFORE = re.compile(r"(?:\b(?:clickhouse|opensearch|version|versions|ver|tag|release|build|plugin)\b"
                             r"[\s:=\"'(]{0,3}|(?<![\w.])v)$", re.I)
_VERSION_AFTER = re.compile(r"^-(?:stable|lts|prestable|testing)\b")


def is_version(s: str, m) -> bool:
    """True when the dotted quad `m` of `s` is marked as a version by the text around it (D-188)."""
    return bool(_VERSION_BEFORE.search(s[max(0, m.start() - 24):m.start()]) or _VERSION_AFTER.match(s[m.end():]))


def scrub_addresses_str(s: str, hosts=()) -> str:
    for h in sorted((str(x) for x in hosts if x), key=len, reverse=True):
        s = s.replace(h, HOST_PLACEHOLDER)
    s = _EC2_HOST.sub(HOST_PLACEHOLDER, s)
    s = _INTERNAL.sub(HOST_PLACEHOLDER, s)
    s = _INSTANCE.sub(HOST_PLACEHOLDER, s)
    return _IPV4.sub(lambda m: m.group(0) if is_version(s, m) else ADDRESS_PLACEHOLDER, s)


def scrub_addresses(obj, hosts=(), keep_keys=()):
    """A copy of `obj` with host names (the given ones, EC2 internal names), IPv4 addresses and instance ids
    replaced by `<host>` / `<address>`, and the value of any setting named like a secret replaced by `<hidden>`.
    Values under `keep_keys` (e.g. a dotted-quad `version`) are kept as they are."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in keep_keys:
                out[k] = v
            elif k == "value" and _SECRET_NAME.search(str(obj.get("name") or "")):
                out[k] = "<hidden>"
            else:
                out[scrub_addresses_str(k, hosts) if isinstance(k, str) else k] = scrub_addresses(v, hosts, keep_keys)
        return out
    if isinstance(obj, (list, tuple)):
        return [scrub_addresses(x, hosts, keep_keys) for x in obj]
    if isinstance(obj, str):
        return scrub_addresses_str(obj, hosts)
    return obj

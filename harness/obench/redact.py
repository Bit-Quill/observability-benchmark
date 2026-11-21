# SPDX-License-Identifier: Apache-2.0
"""Account ids are kept (D-191); a value a capture already masked is filled back from a recorded source.

Before D-191 this module replaced every AWS account id a report showed or embedded with the placeholder `<account>`
(ARNs, the OpenSearch `cluster_name`, bucket names that end in the account id, fields named `account`/`account_id`/
`owner_id`, and any id passed in `known`). An account id is an identifier, not a credential, and a reader needs the
full ARNs, so `scrub` and `scrub_str` no longer change an account id. Captures recorded before D-191 may still hold
`<account>`: where `known` is a fill map (`fills`, from an unmasked recorded source such as the run's env.json),
each masked value it names is replaced by the recorded one; a list of account ids fills nothing (an id alone does
not say which `<account>` was its own). Secrets are removed elsewhere, by key name (obench.conductor.redact), and
host names and addresses here (scrub_addresses, D-125), as before."""
from __future__ import annotations

import re

PLACEHOLDER = "<account>"
ACCOUNT_KEYS = ("account", "account_id", "accountid", "owner_id", "ownerid", "aws_account", "aws_account_id")
_ARN = re.compile(r"(arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:)([0-9]{12})(?=:)")
_CLUSTER = re.compile(r"(?<![0-9])[0-9]{12}:(?=[a-z][a-z0-9-]{2,27}(?![a-z0-9-]))")
_BUCKET = re.compile(r"(?<=[a-z0-9])-[0-9]{12}(?![0-9])")
_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")


def masked_str(s: str) -> str:
    """What the pre-D-191 scrub wrote for `s` (ARN account and bucket suffix as `<account>`), for `fills` only."""
    s = _ARN.sub(lambda m: m.group(1) + PLACEHOLDER, s)
    return _BUCKET.sub("-" + PLACEHOLDER, s)


def _strings(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for x in obj:
            yield from _strings(x)
    elif isinstance(obj, str):
        yield obj


def _partition(region: str) -> str:
    return "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"


def fills(*envs) -> dict:
    """{masked value: recorded value} from unmasked recorded sources (a run's env.json, bindings): every ARN and
    bucket name they hold, and the ARNs of the stack's own OpenSearch domain and EC2 instances, which the env
    records by region, account, domain name and instance id. A masked value two sources fill differently is left
    out (it stays as recorded)."""
    out, bad = {}, set()

    def add(t):
        m = masked_str(t)
        for a, b in ([(m, t)] if m != t else []) + [(x.group(0), y.group(0)) for x, y in zip(
                re.finditer(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:%s:[^\s\"'<>,;)]+" % re.escape(PLACEHOLDER), m),
                re.finditer(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:[0-9]{12}:[^\s\"'<>,;)]+", t))]:
            if out.get(a, b) != b:
                bad.add(a)
            out[a] = b
    for env in envs:
        if not isinstance(env, dict):
            continue
        for t in _strings(env):
            if _ID.search(t):
                add(t)
        acct, region = str(env.get("account") or ""), str(env.get("region") or "")
        if not (_ID.fullmatch(acct) and acct != "000000000000" and region):
            continue
        o = env.get("os") if isinstance(env.get("os"), dict) else {}
        if o.get("domain") and not o.get("external"):
            add("arn:%s:es:%s:%s:domain/%s" % (_partition(region), region, acct, o["domain"]))
        for t in _strings(env):
            if re.fullmatch(r"i-[0-9a-f]{8,17}", t):
                add("arn:%s:ec2:%s:%s:instance/%s" % (_partition(region), region, acct, t))
    return {a: b for a, b in out.items() if a not in bad}


def scrub_str(s: str, known=()) -> str:
    """`s` with account ids kept; each masked value a fill map (`fills`) names replaced by its recorded value."""
    if isinstance(known, dict) and PLACEHOLDER in s:
        for a in sorted(known, key=len, reverse=True):
            s = s.replace(a, known[a])
    return s


def scrub(obj, known=()):
    """A copy of `obj` (JSON-like) with account ids kept, keys and values filled as scrub_str does."""
    if isinstance(obj, dict):
        return {(scrub_str(k, known) if isinstance(k, str) else k): scrub(v, known) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(x, known) for x in obj]
    if isinstance(obj, str):
        return scrub_str(obj, known)
    return obj


def find(text: str, known=()) -> list:
    """Account-id occurrences in `text` (ARN/cluster/bucket shapes and known ids): a check helper; since D-191 no
    report is refused for one."""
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

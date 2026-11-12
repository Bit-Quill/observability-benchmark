# SPDX-License-Identifier: Apache-2.0
"""What never leaves the controller in a dashboard document: the denylist (account ids and ARNs, capture-host names and
addresses, instance and container ids), secrets in error and log text, and sensitive keys. A matching value is
replaced before writing; a document that still matches after that is refused."""
from __future__ import annotations

import re


SENSITIVE = re.compile(r"(^|_)(ip|ips|public_ip|private_ip|private_dns|host|hosts|ssh|key|intra_key|secret|"
                       r"secret_arn|password|endpoint|role_arn|ca_file|ca_s3|instance_id)$", re.I)


# Values that must never leave the controller in a dashboard document: account ids and ARNs, capture-host names and
# addresses, instance and container ids. A matching string value is replaced before writing; a document that still
# matches after that is refused (not written at all).
DENY = [re.compile(x) for x in (r"cloud\.account\.id", r"arn:", r"ip-\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}(?!\d)",
                                 r"compute\.internal", r"(?<!\d)(?<!\d\.)\d{12}(?!\d)", r"\bi-[0-9a-f]{8,17}\b",
                                 r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")]


CONTAINER_ID = re.compile(r"\b[0-9a-f]{64}\b")
HASH_KEY = re.compile(r"(hash|sha256|sha|digest)$", re.I)   # 64-hex values under these keys are content hashes
REDACTED = "[redacted]"


def deny_scrub(x, key=""):
    if isinstance(x, dict):
        return {k: deny_scrub(v, str(k)) for k, v in x.items() if not any(d.search(str(k)) for d in DENY)}
    if isinstance(x, list):
        return [deny_scrub(v, key) for v in x]
    if isinstance(x, str):
        if any(d.search(x) for d in DENY) or (CONTAINER_ID.search(x) and not HASH_KEY.search(key)):
            return REDACTED
        return x
    if isinstance(x, int) and not isinstance(x, bool) and len(str(abs(x))) == 12:
        return REDACTED
    if isinstance(x, float):   # 4 decimals are enough for the dashboard and keep long digit runs out of the body
        return REDACTED if len(str(int(abs(x)))) == 12 else round(x, 4)
    return x


def denied(body: str) -> list:
    """Denylist matches left in a serialized document (content hashes under hash keys excepted)."""
    hits = [d.pattern for d in DENY if d.search(body)]
    for m in CONTAINER_ID.finditer(body):
        pre = body[max(0, m.start() - 40):m.start()]
        if not re.search(r'(hash|sha256|sha|digest)":"?$', pre, re.I):
            hits.append("64-hex id")
            break
    return hits


def scrub(x):
    """Drop addresses, host names, keys and credential references from anything shown on the dashboard."""
    if isinstance(x, dict):
        return {k: scrub(v) for k, v in x.items() if not SENSITIVE.search(str(k))}
    if isinstance(x, list):
        return [scrub(v) for v in x]
    return x


# Values never published beyond the DENY list: access keys, secrets after a keyword, private keys, AWS host names.
SECRETS = [re.compile(x, re.I) for x in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b",
    r"\b[\w.-]+\.(?:compute\.amazonaws\.com|es\.amazonaws\.com|aoss\.amazonaws\.com|compute\.internal|ec2\.internal)\b",
)]


SECRET_KV = re.compile(r"((?:aws_secret_access_key|aws_session_token|secret_access_key|session_token|x-amz-security-token|"
                       r"password|passwd|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?)"
                       r"(?:(?:Basic|Bearer|AWS4-HMAC-SHA256)\s+)?[^\s\"',}]+", re.I)


def redact_text(s) -> str:
    """Error and log text with every denylisted or secret value replaced in place (the rest of the text stays)."""
    s = str(s)
    for r in SECRETS:
        s = r.sub(REDACTED, s)
    s = SECRET_KV.sub(lambda m: m.group(1) + REDACTED, s)
    for d in DENY:
        s = d.sub(REDACTED, s)
    return CONTAINER_ID.sub(REDACTED, s)


ARN_TOKEN = re.compile(r"\barn:[^\s\"',;)\]}]+")


def redact_event_text(s) -> str:
    """An event line with each sensitive value replaced in place: whole ARNs, then every denylisted or secret value
    (redact_text). `engine started (spec 111122223333, ...)` keeps its words; only the 12-digit value is replaced."""
    return redact_text(ARN_TOKEN.sub(REDACTED, str(s)))


HASH_CTX = re.compile(r"(sha-?256|hash|manifest|tree|digest|commit)[^<]{0,60}$", re.I)


def redact_report(txt):
    """Denylisted values replaced in a report: account ids, ARNs, host names and addresses, instance ids; a
    64-hex value is kept only when the text just before it names it a hash (sha256, tree, manifest...)."""
    for d in DENY:
        txt = d.sub(REDACTED, txt)
    out, last = [], 0
    for m in CONTAINER_ID.finditer(txt):
        keep = HASH_CTX.search(txt[max(0, m.start() - 80):m.start()])
        out.append(txt[last:m.start()] + (m.group(0) if keep else REDACTED))
        last = m.end()
    return "".join(out) + txt[last:]


def refused(txt) -> bool:
    """A report text that still matches the denylist after redact_report (64-hex values were decided by it)."""
    hits = denied(txt)
    return bool(hits) and not all(h == "64-hex id" for h in hits)

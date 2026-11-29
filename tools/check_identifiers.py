#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Find environment identifiers in the repository (CONTRIBUTING.md, "No environment identifiers").

    check_identifiers.py [--commits RANGE] [--no-tree] [--allowlist FILE] [--values]

With no option, the script scans every tracked file (`git ls-files`). `--commits RANGE` (for example `BASE..HEAD`)
also scans the lines that each commit of the range adds and the message of each commit. `--no-tree` skips the
tracked files. Each finding prints as `PATH:LINE:COLUMN: KIND`. A line that a commit adds prints as
`COMMIT PATH:LINE:COLUMN: KIND`, and a commit message prints with the path `COMMIT_MSG`. The script prints no value,
because a CI log can be public. `--values` adds the matched value, for a local run. Exit codes: 0 when there is no
finding, 1 when there are findings, 2 when git fails or an argument is wrong. Python 3.12 standard library only.

Kinds:
  account-id     a 12-digit AWS account id: next to the word "account" or "owner", in an ECR registry or sign-in
                 host, at the end of a name (`<name>-<account>`), as a quoted string in code and data files, and as
                 any separate 12-digit number in Markdown, plain text and commit messages. In other files (for
                 example HTML pages) a separate 12-digit number is a measurement (a byte count) and passes.
  arn            an ARN with a 12-digit account (the value is the account).
  bucket         an S3 bucket name after `s3://` or `arn:aws:s3:::`, or as the value of a key that ends in
                 "bucket" or "bucket name". Code and Markdown files need the value in quotes; YAML, JSON, TOML,
                 INI and shell files also accept it unquoted.
  resource-id    an EC2 id: i-, ami-, vol-, eni-, sg-, subnet-, vpc- or snap- and 8 or 17 hex digits.
  ipv4           an IPv4 address outside the always-allowed ranges below.
  aws-endpoint   an AWS host with a resource name: `<name>.<region>.es.amazonaws.com`, `<bucket>.s3.amazonaws.com`,
                 an EC2 private DNS name (`*.compute.internal`), a CloudFront or `on.aws` host.
  internal-host  a host under an internal company domain (INTERNAL_DOMAINS) or with a `corp` label.
  internal-name  the name of an internal document tool (INTERNAL_WORDS).
  email          an e-mail address.

Always allowed (no allowlist line needed):
  - placeholders in angle brackets (`<account>`, `<bucket>`) and template values (`%s`, `${...}`, `{name}`, `$VAR`);
  - an all-zero account id or resource id;
  - IPv4 addresses in 192.0.2.0/24, 198.51.100.0/24 and 203.0.113.0/24 (documentation), 127.0.0.0/8, 0.0.0.0,
    255.255.255.255 and 169.254.0.0/16 (link-local: the instance metadata and time service addresses);
  - a private network in CIDR form with a prefix length of 28 or less (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16):
    a template's network layout is the same in every account. A single private address (no prefix, or a prefix
    of 29 to 32) names a host and is a finding;
  - a four-part number after `v` or after `Name/` (a product version, `Chrome/136.0.1.2`);
  - an AWS service host or service principal (`ec2.amazonaws.com`, `es.<region>.amazonaws.com`) and the public AWS
    web site and documentation hosts;
  - e-mail addresses in the reserved documentation domains (RFC 2606: example, example.com, .test, .invalid) and
    systemd unit instance names (`name@instance.service`).

Allowed values: the allowlist file (default: check_identifiers.allow beside this script). Each line is
`PATH_GLOB | PATTERN | REASON`. A finding passes when its path matches PATH_GLOB (fnmatch: `*` also matches `/`)
and its value fully matches PATTERN (a Python regular expression). REASON must say why the value is fake or public.
The allowlist file itself is not scanned.

Files: a file with a NUL byte in its first 8 KiB is binary and is skipped. A `.gz` file is decompressed and its text
is scanned (lines are numbered in the decompressed text); in `--commits` mode, the script reads each `.gz` blob that
a commit adds. Parquet seed files are binary and skipped: generator/obgen/check.py checks the seed data. Fonts and
other binary assets are skipped.
"""
import argparse
import fnmatch
import gzip
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

ALLOWLIST = Path(__file__).with_name("check_identifiers.allow")
COMMIT_MSG = "COMMIT_MSG"

# The domains are written as label tuples (and the tool names split in two), so that this file has no host name or
# tool name in it and passes its own scan.
INTERNAL_DOMAINS = (("amazon", "dev"), ("a2z", "com"), ("amazon", "work"), ("slack", "com"), ("qu" "ip", "com"),
                    ("qu" "ip-amazon", "com"))
INTERNAL_LABELS = ("corp",)                      # a host label that names a company network
INTERNAL_WORDS = ("bun" "sho", "qu" "ip")        # internal document tools, as whole words
AMAZON = ("amazon", "com")
PUBLIC_AMAZON = ("aws", "amazon", "com")          # the AWS web site, docs, console and sign-in hosts end in this

CODE_EXT = {".py", ".ts", ".tsx", ".js", ".mjs", ".md"}
CONFIG_EXT = {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".sh", ".service", ".txt"}
QUOTED_ID_EXT = CODE_EXT | CONFIG_EXT | {".sql"}
PROSE_EXT = {".md", ".txt", ".rst", ""}

RESOURCE_SERVICES = {"es", "es-test", "aoss", "rds", "elb", "execute-api", "cache", "redshift", "eks", "s3",
                     "s3-website", "s3-accelerate", "kafka", "mq", "elasticbeanstalk", "ecr", "lambda-url"}
SERVICE_LABELS = {"s3", "s3-control", "s3-accelerate", "dualstack", "fips", "api", "ec2", "sts", "iam", "es",
                  "aoss", "logs", "monitoring", "ssm", "ssmmessages", "ec2messages", "kms", "secretsmanager",
                  "cloudformation", "lambda", "sqs", "sns", "dynamodb", "athena", "glue", "ecr", "autoscaling",
                  "elasticloadbalancing", "route53", "pricing", "servicequotas", "scheduler", "events", "checkip",
                  "awscli", "opensearchservice", "apigateway", "health", "tagging", "xray", "ebs", "ecs", "eks",
                  "states", "sso", "oidc", "portal", "signin", "console", "cloudfront"}
REGION = re.compile(r"[a-z]{2}(?:-gov|-iso[a-z]?)?-[a-z]+-\d")

NUM12 = r"(?<![\w.+-])(\d{12})(?!\w|\.\d)"
RX_ARN = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:(\d{12}):")
RX_S3 = re.compile(r"(?:s3://|arn:aws[a-z-]*:s3:::)([^\s/\"'`()\[\],;|\\]+)")
RX_ACCT_WORD = re.compile(r"(?i)(?:account|owner)")
RX_NUM12 = re.compile(NUM12)
RX_ACCT_HOST = re.compile(r"(?<![\w.-])(\d{12})(?=\.dkr\.ecr\.|\.signin\.aws\.)")
RX_ACCT_SUFFIX = re.compile(r"(?<![\w.-])[a-z0-9][a-z0-9.]*(?:-[a-z0-9.]+)*-(\d{12})(?![\w-])")
RX_QUOTED12 = re.compile(r"(?<=[\"'])(\d{12})(?=[\"'])")
RX_BUCKET_KEY = re.compile(r"(?i)(?:(?<![\w-])--[\w-]*bucket(?:-name)?(?:=|\s+)|(?<![\w-])[\w-]*?bucket(?:[_-]?name)?"
                           r"[\"']?\s*[:=]\s*)([\"'`]?)([^\s\"'`,}\]\)]+)([\"'`]?)")
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
RX_RESOURCE = re.compile(r"(?<![\w-])((?:i|ami|vol|eni|sg|subnet|vpc|snap)-([0-9a-f]{17}|[0-9a-f]{8}))(?![\w-])")
RX_IPV4 = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?:/(\d{1,2}))?(?![\w-]|\.\d)")
RX_HOST = re.compile(r"(?i)(?<![\w.@-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63})(?![\w-])")
RX_EMAIL = re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63})(?![\w-])")
RX_WORDS = re.compile(r"(?i)\b(?:%s)\b" % "|".join(INTERNAL_WORDS))
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8",
                                               "169.254.0.0/16")]
PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
RESERVED_MAIL = ("example", "test", "invalid", "localhost")
UNIT_SUFFIXES = ("service", "socket", "timer", "target", "mount", "path", "slice")


def _zero(digits):
    return set(digits) <= {"0"}


def _ipv4_allowed(addr, prefix, before):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True                                   # an octet over 255: not an address
    if str(ip) in ("0.0.0.0", "255.255.255.255") or any(ip in n for n in DOC_NETS):
        return True
    if re.search(r"[A-Za-z]/$", before):              # Product/1.2.3.4: a version
        return True
    if prefix is not None and int(prefix) <= 28 and any(ip in n for n in PRIVATE_NETS):
        return True
    return False


def _aws_host(host):
    """True when `host` names an AWS resource (not a service host)."""
    labels = host.lower().split(".")
    if labels[-2:] == ["amazonaws", "com"] or labels[-3:] == ["amazonaws", "com", "cn"]:
        left = labels[:-2] if labels[-1] == "com" else labels[:-3]
        if len(left) <= 1:
            return False                              # a service host or a service principal
        return not (REGION.fullmatch(left[0]) or left[0] in SERVICE_LABELS)
    if labels[-2:] in (["compute", "internal"], ["ec2", "internal"]):
        return len(labels) > 2 and not REGION.fullmatch(labels[0])
    if labels[-2:] in (["on", "aws"], ["cloudfront", "net"]):
        return len(labels) > 2
    return False


def _internal_host(host):
    labels = tuple(host.lower().split("."))
    if any(labels[-len(d):] == d for d in INTERNAL_DOMAINS) or any(x in INTERNAL_LABELS for x in labels):
        return True
    if any("bun" "sho" in x for x in labels):
        return True
    if labels[-2:] == AMAZON:
        return labels[-3:] != PUBLIC_AMAZON
    return False


def scan_line(line, ext, prose):
    """Findings of one line: [(column, kind, value)]. `ext` is the file suffix; `prose` treats any separate 12-digit
    number as an account id (Markdown, plain text, commit messages)."""
    out = []
    taken = []

    def add(start, end, kind, value):
        if any(s < end and start < e for s, e in taken):
            return
        taken.append((start, end))
        out.append((start + 1, kind, value))

    for m in RX_ARN.finditer(line):
        if not _zero(m.group(1)):
            add(m.start(), m.end(), "arn", m.group(1))
        else:
            taken.append((m.start(), m.end()))
    for m in RX_S3.finditer(line):
        name = m.group(1).rstrip(".")
        if BUCKET_NAME.fullmatch(name):
            add(m.start(1), m.start(1) + len(name), "bucket", name)
    loose = ext in CONFIG_EXT
    for m in RX_BUCKET_KEY.finditer(line):
        q1, val, q2 = m.group(1), m.group(2), m.group(3)
        if (q1 and q1 == q2) or (loose and not q1 and not q2):
            if BUCKET_NAME.fullmatch(val):
                add(m.start(2), m.end(2), "bucket", val)
    for m in RX_ACCT_HOST.finditer(line):
        if not _zero(m.group(1)):
            add(m.start(1), m.end(1), "account-id", m.group(1))
    for m in RX_ACCT_SUFFIX.finditer(line):
        if not _zero(m.group(1)):
            add(m.start(1), m.end(1), "account-id", m.group(1))
    for m in RX_NUM12.finditer(line):
        d = m.group(1)
        if _zero(d):
            continue
        near = RX_ACCT_WORD.search(line[max(0, m.start() - 40):m.start()])
        if near or prose:
            add(m.start(1), m.end(1), "account-id", d)
    if ext in QUOTED_ID_EXT:
        for m in RX_QUOTED12.finditer(line):
            if not _zero(m.group(1)):
                add(m.start(1), m.end(1), "account-id", m.group(1))
    for m in RX_RESOURCE.finditer(line):
        if not _zero(m.group(2)):
            add(m.start(1), m.end(1), "resource-id", m.group(1))
    for m in RX_IPV4.finditer(line):
        if not _ipv4_allowed(m.group(1), m.group(2), line[max(0, m.start() - 2):m.start()]):
            add(m.start(1), m.end(1), "ipv4", m.group(1))
    for m in RX_EMAIL.finditer(line):
        dom = m.group(1).lower().split(".")
        if dom[-1] in RESERVED_MAIL or dom[-2:] in (["example", "com"], ["example", "org"], ["example", "net"]):
            continue
        if dom[-1] in UNIT_SUFFIXES:
            continue
        add(m.start(), m.end(), "email", m.group(0))
    for m in RX_HOST.finditer(line):
        host = m.group(1)
        if _aws_host(host):
            add(m.start(1), m.end(1), "aws-endpoint", host)
        elif _internal_host(host):
            add(m.start(1), m.end(1), "internal-host", host)
    for m in RX_WORDS.finditer(line):
        add(m.start(), m.end(), "internal-name", m.group(0))
    return sorted(out)


def scan_text(path, text, commit=""):
    """[(commit, path, line, column, kind, value)] for a whole text."""
    ext = Path(path[:-3] if path.endswith(".gz") else path).suffix.lower()
    prose = path == COMMIT_MSG or ext in PROSE_EXT
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        for col, kind, value in scan_line(line, ext, prose):
            found.append((commit, path, n, col, kind, value))
    return found


def decode(path, data):
    """Text of a file's bytes, or None for a binary file. A `.gz` file is decompressed first."""
    if path.endswith(".gz"):
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError):
            return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def load_allowlist(path):
    rules = []
    for n, raw in enumerate(Path(path).read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) != 3 or not all(parts):
            raise SystemExit("%s:%d: want 'PATH_GLOB | PATTERN | REASON'" % (path, n))
        rules.append((parts[0], re.compile(parts[1]), n))
    return rules


def allowed(rules, path, value, used):
    for glob, rx, n in rules:
        if fnmatch.fnmatchcase(path, glob) and rx.fullmatch(value):
            used.add(n)
            return True
    return False


def git(*args, binary=False):
    r = subprocess.run(["git", "-c", "core.quotePath=false", *args], capture_output=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr.decode("utf-8", "replace"))
        raise SystemExit(2)
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def scan_tree(skip):
    found = []
    for path in git("ls-files", "-z").split("\0"):
        if not path or path in skip:
            continue
        try:
            data = Path(path).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue                                  # deleted in the working tree, or a submodule
        text = decode(path, data)
        if text is not None:
            found += scan_text(path, text)
    return found


def scan_commits(rng, skip):
    found = []
    log = git("log", "--format=%H%x00%B%x01", "--end-of-options", rng, "--")
    for rec in log.split("\x01"):
        rec = rec.lstrip("\n")
        if rec:
            sha, _, msg = rec.partition("\0")
            found += scan_text(COMMIT_MSG, msg, sha[:12])
    diff = git("log", "-p", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--format=commit %H", "--end-of-options", rng, "--")
    sha = path = None
    n = 0
    for line in diff.splitlines():
        if line.startswith("commit ") and len(line) == 47:
            sha, path = line[7:], None
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("Binary files ") and line.endswith(" differ") and " and b/" in line:
            p = line[line.rindex(" and b/") + 7:-7]
            if p.endswith(".gz") and p not in skip:
                text = decode(p, git("cat-file", "blob", "%s:%s" % (sha, p), binary=True))
                if text is not None:
                    found += scan_text(p, text, sha[:12])
        elif line.startswith("@@ "):
            m = re.match(r"@@ -\S+ \+(\d+)", line)
            n = int(m.group(1)) if m else 0
        elif line.startswith("+") and path and path not in skip:
            ext = Path(path).suffix.lower()
            for col, kind, value in scan_line(line[1:], ext, ext in PROSE_EXT):
                found.append((sha[:12], path, n, col, kind, value))
            n += 1
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--commits", metavar="RANGE", help="also scan the added lines and messages of RANGE (BASE..HEAD)")
    ap.add_argument("--no-tree", action="store_true", help="do not scan the tracked files")
    ap.add_argument("--allowlist", default=str(ALLOWLIST), help="allowlist file (default: %(default)s)")
    ap.add_argument("--values", action="store_true", help="print the matched values (local runs only)")
    ap.add_argument("--unused", action="store_true", help="also list the allowlist lines that allowed nothing")
    a = ap.parse_args(argv)
    if a.commits is not None and (not a.commits or a.commits.startswith("-")):
        ap.error("--commits wants a revision range such as BASE..HEAD")
    allow = Path(a.allowlist).resolve()
    rules = load_allowlist(allow)
    top = Path(git("rev-parse", "--show-toplevel").strip()).resolve()
    os.chdir(top)
    skip = {allow.relative_to(top).as_posix()} if allow.is_relative_to(top) else set()
    found = [] if a.no_tree else scan_tree(skip)
    if a.commits:
        found += scan_commits(a.commits, skip)
    used = set()
    left = [f for f in found if not allowed(rules, f[1], f[5], used)]
    for commit, path, n, col, kind, value in left:
        print("%s%s:%d:%d: %s%s" % (commit + " " if commit else "", path, n, col, kind,
                                    ": " + value if a.values else ""))
    if a.unused:
        for _, _, ln in rules:
            if ln not in used:
                print("unused allowlist line %d" % ln)
    print("identifier findings: %d (allowed: %d)" % (len(left), len(found) - len(left)))
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())

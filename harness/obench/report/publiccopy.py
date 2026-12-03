# SPDX-License-Identifier: Apache-2.0
"""D-409: the repository copy of a generated results page.

    obench report --public-copy IN.html OUT.html

The generated pages (combined summaries, Mission Control, the pages sent to people) are not masked. The copy kept in
the repository under `results/` is made from one of them by this step, which replaces three kinds of string and
nothing else:

- each ARN (`arn:aws…:…`) by `<arn>`;
- each bucket name `obench-data-…`, `obench-mc-…` or `obench-archive-…` (a name that ends in a 12-digit account id) by
  `<bucket>`;
- each AWS endpoint: an http(s) URL whose host ends in `.amazonaws.com`, then any bare `*.amazonaws.com` host, by
  `<endpoint>`.

Outside the page's `<script>` elements a placeholder is written HTML-escaped (`&lt;bucket&gt;`), so that it shows as
text and is not read as a tag (D-413); inside them it is written as is.

Then it refuses to write (exit 2, nothing written) when anything is still left: an account id (the 12-digit suffix
of a bucket name found, or the account field of an ARN found), an ARN, an `*.amazonaws.com` host, an EC2 instance id,
or an IPv4 address that is not one of the version strings the page's embedded model declares (`jobs[].versions`).
A dataset literal such as a pod name `search-…` is no endpoint: only a host ending in `.amazonaws.com` is one.
The result lists each replacement and its count.

A page built before D-413 has no licence texts of the software it inlines (d3 and the Plex font); the copy gets the
block a current build writes (`combined.build.licences_html`), before the page's build line, and the result says so."""
from __future__ import annotations

import html
import json
import re
import sys

BUCKET = re.compile(r"\bobench-(?:data|mc|archive)(?:-[a-z0-9]+)*?-([0-9]{12})\b")
URL = re.compile(r"https?://[A-Za-z0-9.-]+\.amazonaws\.com(?::[0-9]+)?(?:/[^\s\"'<>)]*)?")
SUFFIX = re.compile(r"\.amazonaws\.com\b")
HOSTCH = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")


def hosts(text: str) -> list:
    """(start, end) of every bare `*.amazonaws.com` host, found from each literal suffix and walked back over host
    characters: linear in the page size (a backtracking host pattern is quadratic over the page's long base64 runs)."""
    out, last = [], 0
    for m in SUFFIX.finditer(text):
        i = m.start()
        while i > last and text[i - 1] in HOSTCH:
            i -= 1
        while i < m.start() and text[i] in ".-":
            i += 1
        if i < m.start():
            out.append((i, m.end()))
        last = m.end()
    return out
ARN = re.compile(r"\barn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:([0-9]{12})?:[^\s\"'<>,;)]+")
INSTANCE = re.compile(r"\bi-[0-9a-f]{8,17}\b")
IPV4 = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
MODEL = re.compile(r'<script id="model" type="application/json">(.*?)</script>', re.S)
SCRIPT = re.compile(r"(<script\b[^>]*>.*?</script>)", re.S)
BUILT_LINE = '<p class="cap">Built '


class Refused(Exception):
    pass


def with_licences(page: str) -> tuple:
    """(page, added): D-413's licence block added before the build line of a page built without it."""
    if 'id="licences"' in page or BUILT_LINE not in page:
        return page, False
    from .combined.build import licences_html
    i = page.rfind(BUILT_LINE)
    return page[:i] + licences_html() + "\n  " + page[i:], True


def versions(page: str) -> set:
    """Every version string the page's embedded model declares, at any depth: jobs[].versions of a two-system page,
    and the model's own versions of a three-way or multi-system page (D-465), whose model has no jobs."""
    m = MODEL.search(page)
    if not m:
        return set()
    out = set()

    def walk(x):
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, str):
            out.add(x)
    model = json.loads(m.group(1).replace("<\\/", "</"))
    for j in model.get("jobs") or []:
        walk(j.get("versions"))
    walk(model.get("versions"))
    return out


def mask(page: str) -> tuple:
    """(copy, replacements {original: count}, accounts). Raises Refused when something is left."""
    accounts, reps = set(), {}

    def sub(rx, token, text, acct_group=None):
        def f(m):
            reps[m.group(0)] = reps.get(m.group(0), 0) + 1
            if acct_group and m.group(acct_group):
                accounts.add(m.group(acct_group))
            return token
        return rx.sub(f, text)
    def mask_part(text, in_script):
        tok = (lambda t: t) if in_script else html.escape
        text = sub(ARN, tok("<arn>"), text, 1)            # first, so a bucket inside an ARN goes with its ARN
        text = sub(BUCKET, tok("<bucket>"), text, 1)
        text = sub(URL, tok("<endpoint>"), text)
        parts, prev = [], 0
        for a, b in hosts(text):
            reps[text[a:b]] = reps.get(text[a:b], 0) + 1
            parts += [text[prev:a], tok("<endpoint>")]
            prev = b
        return "".join(parts + [text[prev:]])
    # SCRIPT.split keeps the script elements at the odd positions
    out = "".join(mask_part(p, i % 2 == 1) for i, p in enumerate(SCRIPT.split(page)))
    left = []
    for a in sorted(accounts):
        if a in out:
            left.append("account id %s… (%d times)" % (a[:3], out.count(a)))
    if ARN.search(out) or re.search(r"\barn:aws", out):
        left.append("an ARN")
    if hosts(out):
        left.append("an amazonaws.com host")
    ins = INSTANCE.findall(out)
    if ins:
        left.append("%d EC2 instance id(s)" % len(ins))
    ok = versions(page)
    ips = sorted({x for x in IPV4.findall(out) if x not in ok})
    if ips:
        left.append("%d IPv4 address(es) that are not version strings of the page" % len(ips))
    if left:
        raise Refused("; ".join(left))
    return out, reps, sorted(accounts)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --public-copy", description=__doc__.split("\n\n")[0])
    ap.add_argument("--public-copy", nargs=2, required=True, metavar=("IN", "OUT"))
    a = ap.parse_args(argv)
    src, dst = a.public_copy
    with open(src, encoding="utf-8") as f:
        page = f.read()
    try:
        out, reps, _ = mask(page)
    except Refused as e:
        print("public copy refused, nothing written: %s" % e, file=sys.stderr)
        return 2
    out, added = with_licences(out)
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    import os
    os.replace(tmp, dst)
    kinds = {}
    for k, n in reps.items():
        kind = "<bucket>" if BUCKET.fullmatch(k) else "<arn>" if k.startswith("arn:") else "<endpoint>"
        kinds[kind] = kinds.get(kind, 0) + n
    print(json.dumps({"written": dst, "replaced": kinds, "licences_added": added}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Mission Control allowlist helper for deploy/mc-up.sh and deploy/mc-allow.sh (standard library only).

  allowlist.py check CIDR...           exit 2 unless every entry is IPv4 /24 or narrower and not 0.0.0.0
  allowlist.py split PROBE_IP CIDR...  two lines: the entries that do not contain PROBE_IP (comma-separated, may be
                                       empty), then those that do
  allowlist.py hold PROBE_IP HOLD CIDR...
                                       as split, but the entries in HOLD (comma-separated, may be empty) go to the
                                       second line too (the hub's other controllers, D-109)
  allowlist.py edit FILE [--controller DEPLOYMENT CIDR] [--operator CIDR] [--remove CIDR] ... [--close]
                                       the hub's annotated list (deploy/mc-hub.sh): adds or removes entries, writes
                                       FILE again and prints it ("CIDR # controller DEPLOYMENT" or "CIDR # operator").
                                       --close: when the edit leaves no entry, the hub is closed instead: the list
                                       holds only CLOSED ("192.0.2.1/32 # closed"). The closed entry is dropped as
                                       soon as the list holds any other entry.

The gate's deny check proves from the host that runs it (the probing host) that an address outside the allowlist
gets 403; the allowed checks run from the controller. When the probing host's requests leave through an allowlisted
address (the operator's browser and shell share an egress address, or one of a NAT pool's addresses is listed), the
probe gets 401 from the authorizer instead, and with a NAT pool the address it leaves through cannot be told in
advance. The scripts therefore split the list by the controller's address: they apply the entries that contain it
first, prove the deny on that list, and add the other entries afterwards.
"""
from __future__ import annotations

import ipaddress
import re
import sys


def check(cidrs: list) -> list:
    """The entries as networks; ValueError for an entry that is not IPv4 /24 or narrower, or is 0.0.0.0."""
    out = []
    for c in cidrs:
        n = ipaddress.ip_network(c, strict=True)
        if n.version != 4 or n.prefixlen < 24 or n.network_address == ipaddress.ip_address("0.0.0.0"):
            raise ValueError("refusing allowlist entry %s: IPv4 /24 or narrower only, never 0.0.0.0/0 or ::/0" % c)
        out.append(n)
    return out


def split(probe_ip: str, cidrs: list) -> tuple[list, list]:
    """(entries that do not contain probe_ip, entries that do), each in the given order."""
    ip = ipaddress.ip_address(probe_ip)
    nets = check(cidrs)
    return [c for c, n in zip(cidrs, nets) if ip not in n], [c for c, n in zip(cidrs, nets) if ip in n]


def hold(probe_ip: str, held: list, cidrs: list) -> tuple[list, list]:
    """split(), with the entries in `held` kept with those that contain probe_ip. The deny check probes from this
    host, so an entry is safe to keep during it when it is not this host's: the controller's own entry and, in the
    hub, the entries of its other controllers. Keeping an entry that does hold this host's address can only make the
    deny check fail (401 instead of 403), never pass by mistake."""
    hs = {str(n) for n in check([h for h in held if h])}
    outside, holding = split(probe_ip, cidrs)
    return [c for c in outside if str(ipaddress.ip_network(c)) not in hs], \
        [c for c in cidrs if c in holding or str(ipaddress.ip_network(c)) in hs]


DEPLOYMENT = re.compile(r"^[a-z0-9]{2,21}$")     # a hub deployment id (no '-', harness/obench/mc/publish.py)
# The entry of a closed hub (D-109): the allowlist is mandatory, so when its last entry is removed it holds this one
# instead. 192.0.2.0/24 is TEST-NET-1 (RFC 5737), reserved for documentation and never routed on the internet, so
# no request can come from it and every request to the hub gets 403.
CLOSED = "192.0.2.1/32"


def read_entries(text: str) -> list:
    """[(cidr, kind, owner)] of the hub's annotated list; an entry without a kind is an operator entry."""
    out = []
    for line in text.splitlines():
        body, _, note = line.partition("#")
        c = body.strip()
        if not c:
            continue
        check([c])
        w = note.split()
        kind = w[0] if w and w[0] in ("controller", "operator", "closed") else "operator"
        owner = w[1] if kind == "controller" and len(w) > 1 and DEPLOYMENT.match(w[1]) else ""
        out.append((str(ipaddress.ip_network(c)), kind, owner))
    return out


def edit(entries: list, args: list) -> list:
    """Apply --controller DEPLOYMENT CIDR, --operator CIDR and --remove CIDR in order; one entry per CIDR (a later
    addition replaces the kind and owner of an earlier one). The closed entry goes once any other entry is listed;
    with --close, a list the edit leaves empty gets it."""
    cur = {c: (k, o) for c, k, o in entries}
    close = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--controller" and i + 2 < len(args):
            if not DEPLOYMENT.match(args[i + 1]):
                raise ValueError("bad deployment id %s" % args[i + 1])
            cur[str(check([args[i + 2]])[0])] = ("controller", args[i + 1])
            i += 3
        elif a == "--operator" and i + 1 < len(args):
            cur[str(check([args[i + 1]])[0])] = ("operator", "")
            i += 2
        elif a == "--remove" and i + 1 < len(args):
            cur.pop(str(check([args[i + 1]])[0]), None)
            i += 2
        elif a == "--close":
            close = True
            i += 1
        else:
            raise ValueError("bad edit argument %s" % a)
    if any(k != "closed" for k, _ in cur.values()):
        cur = {c: v for c, v in cur.items() if v[0] != "closed"}
    elif close and not cur:
        cur = {CLOSED: ("closed", "")}
    return [(c, k, o) for c, (k, o) in sorted(cur.items(), key=lambda x: (x[1][0], x[0]))]


def render(entries: list) -> str:
    return "".join("%s # %s%s\n" % (c, k, " " + o if o else "") for c, k, o in entries)


def main(argv: list) -> int:
    try:
        if argv[:1] == ["check"]:
            check(argv[1:])
            return 0
        if argv[:1] == ["split"] and len(argv) >= 2:
            outside, holding = split(argv[1], argv[2:])
            print(",".join(outside))
            print(",".join(holding))
            return 0
        if argv[:1] == ["hold"] and len(argv) >= 3:
            outside, holding = hold(argv[1], argv[2].split(","), argv[3:])
            print(",".join(outside))
            print(",".join(holding))
            return 0
        if argv[:1] == ["edit"] and len(argv) >= 2:
            f = argv[1]
            try:
                text = open(f).read()
            except FileNotFoundError:
                text = ""
            out = render(edit(read_entries(text), argv[2:]))
            with open(f, "w") as fh:
                fh.write(out)
            sys.stdout.write(out)
            return 0
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

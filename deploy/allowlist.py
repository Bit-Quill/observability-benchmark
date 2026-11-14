#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Mission Control allowlist helper for deploy/mc-up.sh and deploy/mc-allow.sh (standard library only).

  allowlist.py check CIDR...           exit 2 unless every entry is IPv4 /24 or narrower and not 0.0.0.0
  allowlist.py split PROBE_IP CIDR...  two lines: the entries that do not contain PROBE_IP (comma-separated, may be
                                       empty), then those that do

The gate's deny check proves from the host that runs it (the probing host) that an address outside the allowlist
gets 403; the allowed checks run from the controller. When the probing host's requests leave through an allowlisted
address (the operator's browser and shell share an egress address, or one of a NAT pool's addresses is listed), the
probe gets 401 from the authorizer instead, and with a NAT pool the address it leaves through cannot be told in
advance. The scripts therefore split the list by the controller's address: they apply the entries that contain it
first, prove the deny on that list, and add the other entries afterwards.
"""
from __future__ import annotations

import ipaddress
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
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

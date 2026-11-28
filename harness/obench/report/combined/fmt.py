# SPDX-License-Identifier: Apache-2.0
"""Number formats of the combined summary (D-406). app.js formats the charts with the same rules; combinedcheck
repeats them independently. Every number on the page is written by Numbers.n(): data-k names it, data-v holds the
exact value it was formatted from, and the manifest (page-numbers.json) lists each one."""
from __future__ import annotations

import html
import math
from decimal import Decimal, ROUND_HALF_UP

e = html.escape
MINUS = "\u2212"


def rhu(v, nd):
    """Round half up on the exact binary value, as JavaScript's toFixed and Math.round do for these values."""
    q = Decimal(1).scaleb(-nd)
    return Decimal(v).quantize(q, rounding=ROUND_HALF_UP)


def fms(v):
    a = abs(v)
    return "%s" % rhu(a, 1) if a < 100 else "{:,}".format(int(rhu(a, 0)))


def fmsU(v):
    return fms(v) + " ms"


def fmsS(v):
    return ("" if abs(v) < 0.05 else ("+" if v > 0 else MINUS)) + fms(v) + " ms"


def fpct(r):
    p = (r - 1) * 100
    a = abs(p)
    s = str(rhu(a, 1)) if a < 10 else "{:,}".format(int(rhu(a, 0)))
    return ("" if s == "0.0" else ("+" if p > 0 else MINUS if p < 0 else "")) + s + "%"


def fpct1(r):
    """Percent with one decimal at any size, for comparing two close overall results."""
    p = (r - 1) * 100
    return ("+" if p > 0 else MINUS if p < 0 else "") + str(rhu(abs(p), 1)) + "%"


def fx2(r):
    return "%s\u00d7" % rhu(r, 2)


def fgb(b):
    return "%s GB" % rhu(b / 1e9, 2)


def frows(n):
    return "{:,}".format(n)


def frate(v):
    return "{:,}".format(int(rhu(v, 0)))


def chg(lr):
    """exp(lr) - 1 as an unsigned percent, by the page's rounding rule."""
    return fpct(math.exp(lr)).lstrip("+")


def lim(r):
    """A noise limit as a symmetric percent."""
    return "\u00b1" + fpct(1 + r).lstrip("+")


def ms1(v):
    return "%s ms" % rhu(abs(v), 1)


def frows_short(n):
    """Rows in words, with no decimals left that could be misread (2,001,683,408 is "2 billion")."""
    def w(v):
        return str(int(v)) if v == int(v) else str(v)
    if n >= 1e9:
        return "%s billion" % w(rhu(n / 1e9, 1))
    return "%s million" % (w(rhu(n / 1e6, 1)) if n < 1e8 else int(rhu(n / 1e6, 0)))


def fbytes_chg(d, base):
    return "%s%s B (%s%s%%)" % ("+" if d > 0 else MINUS if d < 0 else "", "{:,}".format(abs(d)),
                                "+" if d > 0 else MINUS if d < 0 else "", rhu(abs(d) / base * 100, 3))


def gap_v(j):
    """The difference of the two typical times as shown (one decimal each)."""
    return float(rhu(j["gm"]["os"], 1) - rhu(j["gm"]["ch"], 1))


def gap_s(j, signed):
    """OpenSearch minus ClickHouse typical time, from the two times as shown (one decimal), so they subtract."""
    d = rhu(j["gm"]["os"], 1) - rhu(j["gm"]["ch"], 1)
    return ("" if not signed or d == 0 else "+" if d > 0 else MINUS) + str(abs(d)) + " ms"


def geo_(xs):
    return math.exp(sum(math.log(x) for x in xs) / len(xs))


def words_list(xs):
    """'a', 'a and b', 'a, b and c'."""
    xs = list(xs)
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1] if xs else ""


NUMW = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine"}


def cap1(s):
    return s[:1].upper() + s[1:]


class Numbers:
    """Collects every (key, value, text) written to the page."""

    def __init__(self):
        self.kv = []

    def n(self, key, val, text, cls=None):
        self.kv.append({"k": key, "v": val, "text": text})
        vv = val if isinstance(val, str) else repr(val)
        return '<span class="n%s" data-k="%s" data-v="%s">%s</span>' % (" " + cls if cls else "", e(key), e(vv),
                                                                        e(text))

    def pct(self, key, r):
        return self.n(key, r, fpct(r))

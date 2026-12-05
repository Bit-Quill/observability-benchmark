#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Draw the blog post's figures from a combined-summary results page.

    tools/figures/figures.py OUT                        the post's figures
    tools/figures/figures.py OUT --page PAGE --config CONFIG
    tools/figures/figures.py OUT --plain [--page PAGE]  data figures with the repository's labels

With no option the script draws the post's figures: PAGE defaults to the p1-os39-gen2 results page and CONFIG to
`results/p1-os39-gen2/blog-figures.yaml`, so what it writes is what the post shows. Every number comes from the model
the page embeds (`<script id="model">`), so the figures cannot drift from the published results. CONFIG (YAML)
chooses the stack and questions, the name printed for each system, and the text of each figure. `--plain` ignores
the config and draws the data figures (1 to 4) for stack M-A with the repository's labels (OS-OPT,
OS-GEN (or2.4xlarge), ClickHouse), the catalog titles and every question the three systems all have a median for;
those are not the post's figures, and their file names say so.

Figures:
  1  headline: total time of the questions, disk used, and an optional text panel (the config's `figure1.panel`)
  2  every question on a log scale, against the 0.1 s, 1 s and 10 s response-time limits
  3  the OS-OPT median minus the ClickHouse median, per question
  4  disk used
  5  a box-and-arrow diagram drawn from the config (`figure5`); no benchmark numbers
  6  two columns of labelled rows drawn from the config (`figure6`); no benchmark numbers

Rounding: a value is rounded half up at the precision it is shown with (totals in seconds to 2 decimals, below 10 s;
gaps and sizes to whole numbers), as the results page rounds, so a figure agrees with the page and with any table
copied from it. The general engine is OS-GEN on or2.4xlarge (`gen` on the page).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from decimal import ROUND_HALF_UP, Decimal

import matplotlib
import yaml

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch, Patch  # noqa: E402

OPT = "#2a78d6"        # OS-OPT
CH = "#eb6834"         # ClickHouse
GEN = "#1baf7a"        # OS-GEN
INK = "#0b0b0b"        # titles and labels
MUTED = "#52514e"      # subtitles and notes
FAINT = "#767572"      # axis tick labels
GRID = "#e4e3df"
PANEL = "#f5f4f1"      # Figure 1 panels and the outside boxes of Figure 5
PANEL_EDGE = "#e2e0da"
CONNECT = "#e4e3df"    # the line between OS-OPT and ClickHouse in Figure 2
BLUE_FILL = "#cfe1f7"  # Figure 6, the first column
GRAY_FILL = "#d9d7d1"  # Figure 6, the second column
BLUE_SOFT = "#eef4fc"  # the large box of Figure 5
ARROW_COLOURS = {"ink": "#4a4946", "accent": OPT}
NOTE_COLOURS = {"ink": INK, "muted": MUTED, "accent": OPT}

DPI = 200
# Arial where it is installed (the post's figures); DejaVu Sans, which ships with Matplotlib, elsewhere.
plt.rcParams.update({"font.family": ["Arial", "DejaVu Sans"], "font.size": 11, "axes.edgecolor": GRID,
                     "axes.linewidth": 1.0, "xtick.color": FAINT, "ytick.color": INK, "xtick.major.size": 0,
                     "ytick.major.size": 0})
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

NUMBER_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight", 9: "Nine",
                10: "Ten", 11: "Eleven", 12: "Twelve", 13: "Thirteen", 14: "Fourteen", 15: "Fifteen",
                16: "Sixteen", 17: "Seventeen", 18: "Eighteen", 19: "Nineteen", 20: "Twenty"}
SMALL_WORDS = {k: v.lower() for k, v in NUMBER_WORDS.items()}


def half_up(v, places):
    """Round as the results page does (2.855 -> 2.86); Python's round() works on the binary value (2.85)."""
    return str(Decimal(repr(v)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


def shown_median(ms):
    """A median as the results page shows it: 3 significant figures (one decimal below 100 ms, whole ms above)."""
    return Decimal(half_up(ms, 0 if ms >= 100 else 1))


def gap_label(opt_ms, ch_ms):
    """Figure 3's label: the difference of the two medians as the page shows them, so a reader who subtracts the
    shown values gets the label (the bar is the exact gap)."""
    gap = shown_median(opt_ms) - shown_median(ch_ms)
    return "%s%s ms" % ("-" if gap < 0 else "+", half_up(float(abs(gap)), 0))


# ------------------------------------------------------------------ inputs
def read_model(page):
    html = open(page, encoding="utf8", errors="replace").read()
    m = re.search(r'<script id="model" type="application/json">(.*?)</script>', html, flags=re.S)
    if not m:
        raise SystemExit("%s: no embedded model (<script id=\"model\">); is it a combined-summary page?" % page)
    return json.loads(m.group(1))


def build(model, cfg):
    """The figures' input: the chosen stack's medians and sizes, the questions in figure order, the names."""
    w1 = [b for b in model["blocks"] if "sto" in b and any(q.startswith("Q") for q in b["queries"])]
    campaign = cfg.get("campaign") or w1[0]["campaign"]
    stack = cfg.get("stack", "M-A")
    block = next((b for b in w1 if b["campaign"] == campaign and b["label"] == stack), None)
    if block is None:
        raise SystemExit("no W1 stack %s of campaign %s on the page" % (stack, campaign))
    if cfg.get("questions"):
        chosen = [(q["id"], q.get("label")) for q in cfg["questions"]]
    else:
        # every question all three systems have a median for, in catalog order
        chosen = [(q, None) for q in sorted(block["queries"], key=lambda k: int(k[1:]))
                  if all(block["queries"][q]["med"].get(s) is not None for s in ("opt", "ch", "gen"))]
    queries = []
    for qid, label in chosen:
        if qid not in block["queries"]:
            raise SystemExit("question %s is not on the page for stack %s" % (qid, stack))
        q = block["queries"][qid]
        queries.append({"id": qid, "label": label or q["title"], "optimized_ms": q["med"]["opt"],
                        "clickhouse_ms": q["med"]["ch"], "general_ms": q["med"].get("gen")})
    names = {"opt": "OS-OPT", "gen": "OS-GEN (or2.4xlarge)", "ch": "ClickHouse"}
    names.update(cfg.get("names") or {})
    return {"queries": queries, "names": names, "timeout_s": cfg.get("timeout_s", 60),
            "storage_gb": {s: block["sto"][s]["total"] / 1e9 for s in ("opt", "gen", "ch")},
            "stack": stack, "cfg": cfg}


def line(name):
    """A name on one line (a configured name may hold a line break for narrow places)."""
    return name.replace("\n", " ")


def summary(d):
    qs = d["queries"]
    answered = [q for q in qs if q["general_ms"] is not None]
    opt_total = sum(q["optimized_ms"] for q in qs)
    ch_total = sum(q["clickhouse_ms"] for q in qs)
    gaps = [(q, q["optimized_ms"] - q["clickhouse_ms"]) for q in qs]
    st = d["storage_gb"]
    return {
        "opt_total_s": opt_total / 1000, "ch_total_s": ch_total / 1000,
        "gen_total_s": sum(q["general_ms"] for q in answered) / 1000, "gen_answered": len(answered),
        "gen_missing": len(qs) - len(answered), "n": len(qs),
        "gap_per_question_ms": (opt_total - ch_total) / len(qs),
        "small_gaps": sum(1 for _, g in gaps if abs(g) <= 100), "large_gaps": [g for g in gaps if abs(g[1]) > 100],
        "gen_beyond_1s": sum(1 for q in qs if q["general_ms"] is None or q["general_ms"] >= 1000),
        "opt_vs_gen_less": 1 - st["opt"] / st["gen"],
    }


def inch_from_top(frac, base_height, height):
    """A position given as a figure fraction at base_height, kept at the same distance from the top at height."""
    return frac if height == base_height else 1 - (1 - frac) * base_height / height


def line_top(n, frac, pad):
    """The axes fraction at which a vertical line stops: frac with 20 rows (the layout the post's figures were tuned
    at), and the same distance above the first row with any other number of rows (y runs from n - 0.4 up to -pad)."""
    if n == 20:
        return frac
    top = (20 - 0.4) - frac * (20 - 0.4 + pad)
    return ((n - 0.4) - top) / (n - 0.4 + pad)


def text(d, figure, key, default):
    return (d["cfg"].get(figure) or {}).get(key, default)


def save(fig, out, name):
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, name)
    fig.savefig(path, dpi=DPI, facecolor="white", bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    return path


# ------------------------------------------------------------------ Figure 1: the headline results
def panel(fig, x, w, title, subtitle):
    ax = fig.add_axes([x, 0.06, w, 0.78])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    ax.add_patch(FancyBboxPatch((0.0, 0.0), 1.0, 1.0, boxstyle="round,pad=0,rounding_size=0.012",
                                transform=ax.transAxes, facecolor=PANEL, edgecolor=PANEL_EDGE, linewidth=1.2,
                                clip_on=False))
    ax.text(0.05, 0.92, title, fontsize=13.5, fontweight="bold", color=INK, va="center")
    ax.text(0.05, 0.815, subtitle, fontsize=9.45, color=MUTED, va="center")
    return ax


def fig1(d, out):
    """Speed and storage panels from the page, with the config's text panel (`figure1.panel`) between them."""
    s = summary(d)
    st = d["storage_gb"]
    nm = d["names"]
    cfg = d["cfg"].get("figure1") or {}
    middle = cfg.get("panel")
    fig = plt.figure(figsize=(11, 4.1))
    fig.text(0.012, 0.965, cfg.get("title", "Stack %s: all %d questions and disk used" % (d["stack"], s["n"])),
             fontsize=13.95, fontweight="bold", color=INK, va="top")
    gap = 0.02
    w = 0.316 if middle else 0.484
    xs = [0.012 + i * (w + gap) for i in range(3 if middle else 2)]
    rows_y = (0.625, 0.43, 0.235)

    def bars(ax, rows, unit, fmt):
        mx = max(r[1] for r in rows)
        for (lab, v, col, note), y in zip(rows, rows_y):
            ax.add_patch(plt.Rectangle((0.47, y - 0.06), 0.33 * v / mx, 0.12, color=col))
            ax.text(0.445, y + (0.025 if note else 0), lab, ha="right", va="center", fontsize=9.6, color=INK,
                    linespacing=1.05)
            if note:
                ax.text(0.445, y - 0.058, note, ha="right", va="center", fontsize=8.4, color=MUTED)
            ax.text(0.47 + 0.33 * v / mx + 0.02, y, fmt(v) + unit, va="center", fontsize=11.7, fontweight="bold",
                    color=INK)

    # Speed
    ax = panel(fig, xs[0], w, "Speed", cfg.get("speed_subtitle", "all %d questions, median time" % s["n"]))
    missing = s["gen_missing"]
    gen_note = ("%d of %d; %s timed out" % (s["gen_answered"], s["n"], "one" if missing == 1 else missing)
                if missing else None)
    bars(ax, [(nm["gen"], s["gen_total_s"], GEN, gen_note), (nm["opt"], s["opt_total_s"], OPT, None),
              (nm["ch"], s["ch_total_s"], CH, None)], " s",
         lambda v: half_up(v, 1) if v >= 10 else half_up(v, 2))
    ax.text(0.05, 0.085, cfg.get("speed_footer", "%s ms apart per question on average" %
                                 half_up(s["gap_per_question_ms"], 0)), fontsize=10.8, color=OPT, va="center")

    # Text panel (no benchmark numbers)
    if middle:
        ax = panel(fig, xs[1], w, middle["title"], middle["subtitle"])
        left, right = middle["columns"]
        ax.text(0.645, 0.715, left, ha="center", va="center", fontsize=9.0, color=MUTED, linespacing=1.0)
        ax.text(0.879, 0.715, right, ha="center", va="center", fontsize=9.0, color=MUTED, linespacing=1.0)
        mark_left, mark_right = middle["marks"]
        for i, row in enumerate(middle["rows"]):
            y = 0.62 - i * 0.068
            ax.text(0.05, y, row, fontsize=9.6, color=INK, va="center")
            ax.text(0.657, y, mark_left, fontsize=9.6, color=OPT, ha="center", va="center")
            ax.text(0.879, y, mark_right, fontsize=9.6, color=CH, ha="center", va="center")
        ax.text(0.05, 0.085, middle["footer"], fontsize=10.8, color=OPT, va="center")

    # Storage
    ax = panel(fig, xs[-1], w, "Storage", cfg.get("storage_subtitle", "disk used, primary data and search indexes"))
    bars(ax, [(nm["gen"], st["gen"], GEN, None), (nm["opt"], st["opt"], OPT, None),
              (nm["ch"], st["ch"], CH, None)], " GB", lambda v: half_up(v, 0))
    ax.text(0.05, 0.085, cfg.get("storage_footer", "%s%% less than %s" % (
        str(int(100 * s["opt_vs_gen_less"])), line(nm["gen"]))), fontsize=10.8, color=OPT, va="center",
        linespacing=1.15)
    return save(fig, out, "figure1-headline.png")


# ------------------------------------------------------------------ Figure 2: every question, three systems
def fig2(d, out):
    s = summary(d)
    nm = d["names"]
    qs = d["queries"]
    n = len(qs)
    sub = text(d, "figure2", "subtitle", "Median time of each question; %s answered %d of the %d within 1 second."
               % (line(nm["opt"]), sum(1 for q in qs if q["optimized_ms"] < 1000), n))
    height = max(4.0, 0.35 * n + 1.4)
    fig, ax = plt.subplots(figsize=(10, height))
    # The header keeps its size in inches whatever the number of questions (the fractions are those of 20 rows).
    top, legend_y = (0.80, 0.875) if "\n" in sub else (0.83, 0.9)
    top, legend_y, sub_y, title_y = (inch_from_top(f, 8.4, height) for f in (top, legend_y, 0.952, 0.985))
    fig.subplots_adjust(left=0.235, right=0.975, top=top, bottom=0.075 * 8.4 / height)
    fig.text(0.065, title_y, text(d, "figure2", "title", "Every question, stack %s" % d["stack"]), fontsize=16,
             fontweight="bold", color=INK, va="top")
    fig.text(0.065, sub_y, sub, fontsize=12, color=MUTED, va="top")
    ax.set_xscale("log")
    ax.set_xlim(9, 100000)
    ax.set_ylim(n - 0.4, -1.6)
    timeout_ms = d["timeout_s"] * 1000
    for i, q in enumerate(qs):
        o, c, g = q["optimized_ms"], q["clickhouse_ms"], q["general_ms"]
        ax.plot([min(o, c), max(o, c)], [i, i], color=CONNECT, lw=3.2, zorder=1, solid_capstyle="butt")
        ax.scatter([o], [i], s=95, color=OPT, edgecolor="white", linewidth=1.2, zorder=3, marker="o")
        ax.scatter([c], [i], s=95, color=CH, edgecolor="white", linewidth=1.2, zorder=3, marker="s")
        if g is None:
            ax.scatter([timeout_ms], [i], s=150, facecolor="white", edgecolor=GEN, linewidth=2.2, zorder=3,
                       marker="^")
            ax.text(timeout_ms / 1.12, i, "timed out at %d s" % d["timeout_s"], ha="right", va="center",
                    fontsize=10.5, color=MUTED)
        else:
            ax.scatter([g], [i], s=75, color=GEN, edgecolor="white", linewidth=0.8, zorder=2, marker="^")
    for x, a, b in ((100, "0.1 s", "feels instant"), (1000, "1 s", "thought stays intact"),
                    (10000, "10 s", "attention drifts")):
        ax.axvline(x, color="#55524e", lw=1.6, zorder=0, ymax=line_top(n, 0.935, 1.6))
        ax.text(x * 1.035, -1.25, "%s\n%s" % (a, b), fontsize=10.5, color=MUTED, va="center", linespacing=1.05)
    ax.axvline(10, color=GRID, lw=1, zorder=0, ymax=line_top(n, 0.935, 1.6))
    ax.axvline(100000, color=GRID, lw=1, zorder=0, ymax=line_top(n, 0.935, 1.6))
    ax.set_yticks(range(n))
    ax.set_yticklabels([q["label"] for q in qs], fontsize=12)
    ax.set_xticks([10, 100, 1000, 10000, 100000])
    ax.set_xticklabels(["10 ms", "100 ms", "1 s", "10 s", "100 s"], fontsize=12.5)
    ax.tick_params(axis="x", colors=MUTED)
    ax.minorticks_off()
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_xlabel("Median query time, log scale", fontsize=12.5, color=MUTED, labelpad=6)
    handles = [Line2D([], [], marker="o", ls="", color=OPT, markersize=11, label=line(nm["opt"])),
               Line2D([], [], marker="s", ls="", color=CH, markersize=11, label=line(nm["ch"])),
               Line2D([], [], marker="^", ls="", color=GEN, markersize=12, label=line(nm["gen"]))]
    fig.legend(handles=handles, loc="upper right", bbox_to_anchor=(0.985, legend_y), ncol=3, frameon=False,
               fontsize=12, handletextpad=0.6, columnspacing=2.4)
    return save(fig, out, "figure2-every-question.png")


# ------------------------------------------------------------------ Figure 3: gap to ClickHouse per question
def fig3(d, out):
    s = summary(d)
    nm = d["names"]
    qs = d["queries"]
    n = len(qs)
    gaps = [q["optimized_ms"] - q["clickhouse_ms"] for q in qs]
    sub = "%s of %d gaps sit under 0.1 second." % (NUMBER_WORDS.get(s["small_gaps"], s["small_gaps"]), n)
    sub = text(d, "figure3", "subtitle", sub)
    title = text(d, "figure3", "title", "%s median minus %s median, per question" % (line(nm["opt"]),
                                                                                       line(nm["ch"])))
    shift = 0.035 if "\n" in title else 0.0
    height = max(4.0, 0.33 * n + 1.2)
    fig, ax = plt.subplots(figsize=(9.7, height))
    top, legend_y, sub_y, title_y = (inch_from_top(f, 7.8, height) for f in (0.835 - shift, 0.905 - shift,
                                                                               0.952 - shift, 0.985))
    fig.subplots_adjust(left=0.235, right=0.985, top=top, bottom=0.08 * 7.8 / height)
    fig.text(0.065, title_y, title, fontsize=16, fontweight="bold", color=INK, va="top", linespacing=1.15)
    fig.text(0.065, sub_y, sub, fontsize=12, color=MUTED, va="top")
    lo = min(-150, min(gaps) - 60)
    hi = max(470, max(gaps) + 70)
    ax.set_xlim(lo, hi)
    ax.set_ylim(n - 0.4, -1.5)
    ymax = line_top(n, 0.94, 1.5)
    for x in range(-100, int(hi), 100):
        ax.axvline(x, color=GRID, lw=1, zorder=0, ymax=ymax)
    ax.axvline(0, color="#55524e", lw=1.6, zorder=2, ymax=ymax)
    ax.axvline(100, color="#55524e", lw=1.6, zorder=2, ymax=ymax)
    ax.text(103, -1.05, "0.1 s: below this, a person\ncan't tell the difference", fontsize=10.5, color=MUTED,
            va="center", linespacing=1.0)
    for i, (q, g) in enumerate(zip(qs, gaps)):
        ax.barh(i, g, height=0.56, color=OPT if g < 0 else CH, zorder=3)
        if g < 0:
            ax.text(g - 8, i, gap_label(q["optimized_ms"], q["clickhouse_ms"]), ha="right", va="center",
                    fontsize=10.5, color=INK)
        elif g > 100:
            ax.text(g + 6, i, gap_label(q["optimized_ms"], q["clickhouse_ms"]), ha="left", va="center",
                    fontsize=10.5, color=INK)
    ax.set_yticks(range(n))
    ax.set_yticklabels([q["label"] for q in qs], fontsize=12)
    ax.tick_params(axis="x", colors=MUTED, labelsize=12.5)
    ax.set_xticks(range(-100, int(hi), 100))
    ax.set_xticklabels(["\u2212100" if x == -100 else str(x) for x in range(-100, int(hi), 100)])
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_xlabel("%s median minus %s median, ms" % (line(nm["opt"]), line(nm["ch"])), fontsize=12.5,
                  color=MUTED, labelpad=6)
    handles = [Patch(color=CH, label="%s faster" % line(nm["ch"])), Patch(color=OPT, label="%s faster" %
                                                                          line(nm["opt"]))]
    fig.legend(handles=handles, loc="upper right", bbox_to_anchor=(0.985, legend_y), ncol=2, frameon=False,
               fontsize=12, handlelength=2.0, columnspacing=2.2)
    return save(fig, out, "figure3-gap-to-clickhouse.png")


# ------------------------------------------------------------------ Figure 4: storage
def fig4(d, out):
    s = summary(d)
    nm = d["names"]
    st = d["storage_gb"]
    sub = text(d, "figure4", "subtitle", "Primary data and search indexes, no replicas. %s used %s%% less than %s."
               % (line(nm["opt"]), half_up(100 * s["opt_vs_gen_less"], 0), line(nm["gen"])))
    two_line = any("\n" in nm[k] for k in ("opt", "gen", "ch"))
    fig, ax = plt.subplots(figsize=(7.5, 3.25 if two_line else 2.95))
    fig.subplots_adjust(left=0.21 if two_line else 0.15, right=0.97, top=0.70 if two_line else 0.73,
                        bottom=0.18 if two_line else 0.2)
    fig.text(0.012, 0.985, text(d, "figure4", "title", "Disk used, stack %s" % d["stack"]), fontsize=14,
             fontweight="bold", color=INK, va="top")
    fig.text(0.012, 0.90, sub, fontsize=10.5, color=MUTED, va="top", linespacing=1.25)
    rows = [(nm["gen"], st["gen"], GEN), (nm["opt"], st["opt"], OPT), (nm["ch"], st["ch"], CH)]
    for i, (_, v, col) in enumerate(rows):
        ax.barh(i, v, height=0.5, color=col, zorder=3)
        ax.text(v + 8, i, "%s GB" % half_up(v, 0), va="center", fontsize=11, color=INK)
    top = max(700, (int(max(v for _, v, _ in rows) / 100) + 1) * 100)
    ax.set_xlim(0, top + 20)
    ax.set_ylim(2.5, -0.5)
    ax.set_yticks(range(3))
    ax.set_yticklabels([r[0] for r in rows], fontsize=11)
    ax.set_xticks(range(0, top + 1, 100))
    ax.tick_params(axis="x", colors=MUTED, labelsize=11)
    ax.grid(axis="x", color=GRID, lw=1, zorder=0)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_xlabel("Disk used, GB", fontsize=11, color=MUTED)
    return save(fig, out, "figure4-storage.png")


# ------------------------------------------------------------------ Figures 5 and 6: drawn from the config
def box(ax, b):
    face, edge, lw = {"outside": (PANEL, PANEL_EDGE, 1.5), "highlight": ("white", OPT, 1.8)}.get(
        b.get("style"), ("white", PANEL_EDGE, 1.5))
    x, y, w, h = b["box"]
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=0.12", facecolor=face,
                                edgecolor=edge, linewidth=lw))
    sub = b.get("sub")
    ty = y + h * b.get("title_y", 0.64 if sub else 0.5)
    ax.text(x + w / 2, ty, b["title"], ha="center", va="center", fontsize=b.get("size", 10), color=INK,
            fontweight="bold" if b.get("bold", True) else "normal", linespacing=1.1)
    if sub:
        ax.text(x + w / 2, y + h * b.get("sub_y", 0.28), sub, ha="center", va="center", fontsize=8.5, color=MUTED)


def fig5(d, out):
    """A box-and-arrow diagram: `figure5` holds the title, one large frame, the boxes, the arrows and the notes,
    in the coordinates of a 20.86 x 7.7 canvas."""
    spec = d["cfg"]["figure5"]
    fig = plt.figure(figsize=(10.4, 4.3))
    fig.text(0.01, 0.97, spec["title"], fontsize=13.5, fontweight="bold", color=INK, va="top")
    ax = fig.add_axes([0, 0, 1, 0.86])
    ax.set_xlim(0, 20.86)
    ax.set_ylim(0, 7.7)
    ax.axis("off")
    x, y, w, h = spec["frame"]["box"]
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=0.15", facecolor=BLUE_SOFT,
                                edgecolor=OPT, linewidth=2))
    for t in spec.get("notes", []):
        ax.text(t["at"][0], t["at"][1], t["text"], fontsize=t.get("size", 8.5), color=NOTE_COLOURS[t.get(
            "colour", "muted")], ha=t.get("ha", "left"), va=t.get("va", "center"),
            fontweight="bold" if t.get("bold") else "normal")
    for b in spec["boxes"]:
        box(ax, b)
    for a in spec["arrows"]:
        ax.add_patch(FancyArrowPatch(tuple(a["from"]), tuple(a["to"]), arrowstyle="-|>", mutation_scale=13,
                                     color=ARROW_COLOURS[a.get("colour", "ink")], lw=1.6,
                                     connectionstyle="arc3,rad=%s" % a.get("rad", 0.0), shrinkA=0, shrinkB=0))
    return save(fig, out, "figure5-observability-stack.png")


def fig6(d, out):
    """Two columns of labelled rows: `figure6` holds the title, the subtitle and each column's heading, rows and
    the word printed at the end of every row."""
    spec = d["cfg"]["figure6"]
    fig = plt.figure(figsize=(8.65, 4.42))
    fig.text(0.01, 0.97, spec["title"], fontsize=13.5, fontweight="bold", color=INK, va="top")
    fig.text(0.01, 0.905, spec["subtitle"], fontsize=10.5, color=MUTED, va="top")
    ax = fig.add_axes([0, 0, 1, 0.82])
    ax.set_xlim(0, 17.3)
    ax.set_ylim(0, 7.25)
    ax.axis("off")
    for x0, col, face in zip((2.83, 10.19), spec["columns"], (BLUE_FILL, GRAY_FILL)):
        ax.text(x0, 6.9, col["title"], fontsize=12.5, fontweight="bold", color=INK, va="center")
        for i, r in enumerate(col["rows"]):
            y = 6.05 - i * 0.65
            ax.add_patch(FancyBboxPatch((x0, y), 6.33, 0.5, boxstyle="round,pad=0,rounding_size=0.06", facecolor=face,
                                        edgecolor="none"))
            ax.text(x0 + 0.27, y + 0.25, r, fontsize=10, color=INK, va="center")
            ax.text(x0 + 6.07, y + 0.25, col["who"], fontsize=9, color=MUTED, va="center", ha="right")
    return save(fig, out, "figure6-operating-work.png")


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
POST_PAGE = os.path.join(ROOT, "results", "p1-os39-gen2", "rr-p1-os39-gen2-gen2-w2-combined-summary.html")
POST_CONFIG = os.path.join(ROOT, "results", "p1-os39-gen2", "blog-figures.yaml")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", help="the folder to write the PNG files to")
    ap.add_argument("--page", default=POST_PAGE, help="a combined-summary results page (default: the post's run)")
    ap.add_argument("--config", default=POST_CONFIG,
                    help="YAML: stack, questions, names and the text of each figure (default: the post's)")
    ap.add_argument("--plain", action="store_true",
                    help="ignore the config: data figures with the repository's labels, not the post's figures")
    a = ap.parse_args(argv)
    cfg = {} if a.plain else yaml.safe_load(open(a.config))
    d = build(read_model(a.page), cfg)
    figures = [fig1, fig2, fig3, fig4] + [f for f, key in ((fig5, "figure5"), (fig6, "figure6")) if key in cfg]
    for f in figures:
        path = f(d, a.out)
        if a.plain:
            # a plain figure must not pass for one of the post's
            plain = path.replace(".png", "-plain.png")
            os.replace(path, plain)
            path = plain
        print(path)
    s = summary(d)
    print("totals: %s %s s, %s %s s, %s %s s for %d; %s ms apart per question; %d gaps within 0.1 s; "
          "%s%% less disk than %s" % (
              line(d["names"]["opt"]), half_up(s["opt_total_s"], 2), line(d["names"]["ch"]),
              half_up(s["ch_total_s"], 2), line(d["names"]["gen"]), half_up(s["gen_total_s"], 1), s["gen_answered"],
              half_up(s["gap_per_question_ms"], 0), s["small_gaps"], int(100 * s["opt_vs_gen_less"]),
              line(d["names"]["gen"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0
"""Tests of tools/figures/figures.py: rounding, the inputs it reads from a results page, and that every figure draws.

Run from tools/figures: python -m pytest -q -p no:cacheprovider .
"""
import json
from pathlib import Path

import pytest
import yaml

import figures

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "results/p1-os39-gen2/rr-p1-os39-gen2-gen2-w2-combined-summary.html"
BLOG = ROOT / "results/p1-os39-gen2/blog-figures.yaml"


def fake_page(tmp_path, queries):
    """A page whose embedded model has one W1 stack, M-A, with the given medians (None: no median)."""
    model = {"blocks": [{"campaign": "c1", "label": "M-A",
                         "queries": {q: {"title": "title of " + q, "med": {s: v for s, v in m.items() if v is not None}}
                                     for q, m in queries.items()},
                         "sto": {"opt": {"total": 234e9}, "gen": {"total": 622e9}, "ch": {"total": 193e9}}}]}
    page = tmp_path / "page.html"
    page.write_text('<html><script id="model" type="application/json">%s</script></html>' % json.dumps(model))
    return page


def test_half_up_rounds_like_the_results_page():
    assert figures.half_up(2.855, 2) == "2.86"
    assert figures.half_up(62.5, 0) == "63"
    assert figures.half_up(2.948144, 2) == "2.95"


def test_gap_label_is_the_difference_of_the_shown_medians():
    # 198.557 shows as 199 and 92.196 as 92.2: the label is 106.8 rounded, not the exact 106.36
    assert figures.gap_label(198.557, 92.196) == "+107 ms"
    assert figures.gap_label(61.065, 89.814) == "-29 ms"


def test_the_blog_config_gives_the_numbers_the_post_prints():
    d = figures.build(figures.read_model(PAGE), yaml.safe_load(BLOG.read_text()))
    s = figures.summary(d)
    assert [q["id"] for q in d["queries"]][:3] == ["Q7", "Q13", "Q19"] and s["n"] == 20
    assert figures.half_up(s["opt_total_s"], 2) == "4.20"
    assert figures.half_up(s["ch_total_s"], 2) == "2.95"
    assert (figures.half_up(s["gen_total_s"], 1), s["gen_answered"]) == ("26.2", 19)
    assert figures.half_up(s["gap_per_question_ms"], 0) == "63"
    assert s["small_gaps"] == 14
    assert [figures.half_up(d["storage_gb"][k], 0) for k in ("gen", "opt", "ch")] == ["622", "234", "193"]
    assert int(100 * s["opt_vs_gen_less"]) == 62


def test_without_a_config_the_questions_are_those_all_three_systems_answered(tmp_path):
    page = fake_page(tmp_path, {"Q2": {"opt": 10.0, "ch": 20.0, "gen": 30.0},
                                "Q10": {"opt": 1.0, "ch": 2.0, "gen": None},
                                "Q1": {"opt": 5.0, "ch": 6.0, "gen": 7.0}})
    d = figures.build(figures.read_model(page), {})
    assert [q["id"] for q in d["queries"]] == ["Q1", "Q2"]
    assert d["queries"][0]["label"] == "title of Q1"
    assert d["names"] == {"opt": "OS-OPT", "gen": "OS-GEN (or2.4xlarge)", "ch": "ClickHouse"}


def test_a_question_missing_from_the_page_is_refused(tmp_path):
    page = fake_page(tmp_path, {"Q1": {"opt": 5.0, "ch": 6.0, "gen": 7.0}})
    with pytest.raises(SystemExit, match="Q9"):
        figures.build(figures.read_model(page), {"questions": [{"id": "Q9"}]})


def test_with_no_option_it_draws_the_posts_figures(tmp_path):
    assert figures.POST_PAGE == str(PAGE) and figures.POST_CONFIG == str(BLOG)
    assert figures.main([str(tmp_path / "post")]) == 0
    assert sorted(p.name for p in (tmp_path / "post").iterdir()) == [
        "figure1-headline.png", "figure2-every-question.png", "figure3-gap-to-clickhouse.png", "figure4-storage.png",
        "figure5-observability-stack.png", "figure6-operating-work.png"]


def test_plain_figures_are_named_as_not_the_posts(tmp_path):
    assert figures.main([str(tmp_path / "plain"), "--plain"]) == 0
    assert sorted(p.name for p in (tmp_path / "plain").iterdir()) == [
        "figure1-headline-plain.png", "figure2-every-question-plain.png", "figure3-gap-to-clickhouse-plain.png",
        "figure4-storage-plain.png"]

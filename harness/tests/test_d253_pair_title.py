# SPDX-License-Identifier: Apache-2.0
"""D-253: a pair whose direct interval includes 1 while its interval normalised by ClickStack excludes 1 states both
readings in the tier's title; D-240's opposite case keeps its tail. The same tier and title are checked against
compare.ts in mission-control/src/compare.test.ts. Made-up values only."""
from obench.report import compare as C

RUNS = [{"label": "OS 3.7", "failures": []}, {"label": "OS 3.9, no dedicated managers", "failures": []},
        {"label": "OS 3.9, dedicated managers", "failures": []}]
TIER = {"tier": "S", "ch_name": "ClickStack", "runs": RUNS, "view_pairs": [[1, 0], [2, 0], [2, 1]], "pairs": [
    {"x": 1, "y": 0, "os": 1.0335, "os_lo": 1.0063, "os_hi": 1.0616, "normalised": 1.0362,
     "normalised_lo": 0.9960, "normalised_hi": 1.0781},
    {"x": 2, "y": 0, "os": 0.5, "os_lo": 0.48, "os_hi": 0.52, "normalised": 0.5, "normalised_lo": 0.49,
     "normalised_hi": 0.51},
    {"x": 2, "y": 1, "os": 1.018, "os_lo": 0.9921, "os_hi": 1.0444, "normalised": 1.059, "normalised_lo": 1.0271,
     "normalised_hi": 1.0934}]}
TITLE = ("On tier S, OS 3.9, no dedicated managers is 3% slower than OS 3.7 (direct; normalised by ClickStack the same "
         "within spread); OS 3.9, dedicated managers is 2.0\u00d7 faster than OS 3.7; OS 3.9, dedicated managers is the "
         "same within measurement spread as OS 3.9, no dedicated managers (95% CI 0.992-1.044; normalised by "
         "ClickStack 6% slower, 95% CI 1.027-1.093)")


def test_a_direct_interval_with_1_and_a_normalised_one_without_says_both():
    assert C.takeaway(TIER) == TITLE
    p = TIER["pairs"][2]
    assert C._pair_text(dict(p, normalised=0.8, normalised_lo=0.7, normalised_hi=0.9), "ClickStack")[1] == (
        " (95% CI 0.992-1.044; normalised by ClickStack 1.2\u00d7 faster, 95% CI 0.700-0.900)")
    # both intervals include 1, or the normalised one is missing: the direct reading alone, as before
    assert C._pair_text(dict(p, normalised_lo=0.99), "ClickStack")[1] == " (95% CI 0.992-1.044)"
    assert C._pair_text(dict(p, normalised_lo=None, normalised_hi=None), "ClickStack")[1] == " (95% CI 0.992-1.044)"

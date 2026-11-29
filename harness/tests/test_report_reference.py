# SPDX-License-Identifier: Apache-2.0
"""D-173: a merged report whose units recorded no failed execution renders exactly as before the failed-executions
tables were added. The references in tests/fixtures/report-ref/ were built by the code before that change, from the
synthetic campaign of test_report_concise: `clean` with every unit done, `invalid-without-records` with its one
invalid unit (no client request records). Build times and temporary paths are normalized; nothing else is.
D-184 rebuilt the index.html references: they differ from the earlier ones only in the explainer entry of G-07 (its
description now states the D-184 rule), the entries of the decisions it links (D-184, and from it D-173 and D-185)
and the new test TC-SER-06 (docs/test-purpose.md);
everything outside the explainer entries, concise.html and campaign-report.json are unchanged (test_d179 checks the
hash with those entries cut). D-188 rebuilt all six: index.html and concise.html gain the identity block after the
heading "Systems, hardware and data" (index.html also the explainer entries D-188, which the note links, and D-117, D-166
and D-113, which it links in turn), campaign-report.json
gains `systems.os_identity`; nothing else differs. D-189 rebuilt the two campaign-report.json references: they gain
`catalog`, each run's `plan` and each query's `per_stack_log_sd`; index.html and concise.html are unchanged. D-191
rebuilt the two index.html references: the note of the EC2 host table says the ARN has the account the env records
(it said the account is replaced by `<account>`); nothing else differs.
D-256..D-261 rebuilt all six: index.html's readings note says every column is over the round's scored queries and
the column reads "published (the headline)"; the scored-rounds row and the capture table say "not recorded" for a
service software they do not hold (D-260); concise.html's header names the schema CH stands for (D-261);
campaign-report.json gains `readings.headline.merged.*.n`. Nothing else differs.
D-286 rebuilt the two campaign-report.json references: `systems.schemas.schema_files` (the build tree's hashes)
becomes `build_tree_schema_files`, and `run_schema_files` holds what the runs recorded (none in this synthetic
campaign); index.html and concise.html are unchanged.
D-292 rebuilt the four HTML references: the Q25 and Q36 texts, title, source notes, answer rule and their new
"Text change" notes (index.html's query entries and concise.html's), the two queries no longer listed as unsupported
(concise.html's untimed rows say "Not timed in this campaign."), the test and mix query lists and the TC-SER-01 and
TC-ALR-01 descriptions that now name them, the D-47 note, and the D-292 and D-180 explainer entries those texts link;
campaign-report.json is unchanged (the synthetic campaign times neither query). D-292's escaped _ in Q25's LIKE
pattern (log\\_level) rebuilt the four again: the Q25 text, its answer-rule note, source note and text-change note,
and the D-292 entry; nothing else differs.
D-293 rebuilt all six references: the Q30 and Q32 ClickHouse texts (template and rendered), their answer rules, source
notes and new text-change notes (full and concise), the G-19 and D-88 texts that name them and the D-293 entry;
campaign-report.json gains `ch_text_forms` (empty: the synthetic runs store no texts). Nothing else differs.
D-295..D-297 rebuilt the two index.html references: the explainer entries of TC-STO-01 and TC-WIN-01 (their test-plan
rows now list what is read and how failed or skipped cells are recorded) and the new D-295 and D-297 entries they
link; concise.html and campaign-report.json are unchanged (the synthetic campaign's TC-STO-01 and TC-WIN-01 records
are of the earlier shape, which keep their earlier tables).
D-299 rebuilt the four index.html and campaign-report.json references: the schema file list gains the three files of
the daily logs layout (schemas/opensearch/daily/; "13 files", their rows and the `build_tree_schema_files` keys) and
the explainer entries of the decision they link; concise.html is unchanged. Nothing else differs.
D-346 rebuilt all six: the Q2, Q4, Q6, Q27 and Q28 ClickHouse texts (template and rendered, their order), their source
notes and new text-change notes (full and concise) and the D-346 entry; campaign-report.json gains `ch_text_decisions`.
Nothing else differs.
D-366 rebuilt the two campaign-report.json: they gain `summary` (each run's A/A drift and per-query comparison, the
example requests, for the one-page summary). Nothing else differs.
D-367 rebuilt the four index.html and campaign-report.json references: the two ch-exact single-index schema files
("17 files", their rows and the `build_tree_schema_files` keys) and the D-367 entry with the D-347 entry it links;
concise.html is unchanged. Nothing else differs.
The rewrite of the method documents rebuilt the four HTML references: the test purposes in the panels and the
explainer entries of the tests and gates (docs/test-plan.md sections 7 and 11, docs/test-purpose.md) and of the
decisions they link; campaign-report.json is unchanged.
OBENCH_WRITE_REPORT_REF=1 writes the references instead of comparing."""
import gzip
import os
import re
from pathlib import Path

import pytest

import test_report_viz
from test_report_concise import _build

REF = Path(__file__).resolve().parent / "fixtures" / "report-ref"
FILES = ("index.html", "concise.html", "campaign-report.json")
ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _norm(text: str, tmp) -> str:
    return ISO.sub("<t>", text.replace(str(tmp), "<tmp>"))


@pytest.mark.parametrize("case", ["clean", "invalid-without-records"])
def test_a_report_without_failed_executions_renders_as_before(tmp_path, monkeypatch, case):
    if case == "clean":
        orig = test_report_viz.unit
        monkeypatch.setattr(test_report_viz, "unit", lambda run, name, res, status="done", typ="serial":
                            orig(run, name, res, "done", typ))
    out = _build(tmp_path)
    for f in FILES:
        got = _norm((out / f).read_text(), tmp_path)
        p = REF / case / (f + ".gz")
        if os.environ.get("OBENCH_WRITE_REPORT_REF"):
            p.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(p, "wt", encoding="utf-8") as fh:
                fh.write(got)
            continue
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            want = fh.read()
        assert got == want, "%s/%s differs from the reference" % (case, f)

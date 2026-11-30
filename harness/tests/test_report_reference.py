# SPDX-License-Identifier: Apache-2.0
"""The merged report of a synthetic campaign (test_reports._build) renders exactly as the references in
tests/fixtures/report-ref/: `clean` with every unit done, `invalid-without-records` with one invalid unit that has no
client request records. Build times and temporary paths are normalized; nothing else is. A change that alters the
report output rebuilds the references (OBENCH_WRITE_REPORT_REF=1 writes them instead of comparing) and says in its
description what changed."""
import gzip
import os
import re
from pathlib import Path

import pytest

import test_reports
from test_reports import _build

REF = Path(__file__).resolve().parent / "fixtures" / "report-ref"
FILES = ("index.html", "concise.html", "campaign-report.json")
ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _norm(text: str, tmp) -> str:
    return ISO.sub("<t>", text.replace(str(tmp), "<tmp>"))


@pytest.mark.parametrize("case", ["clean", "invalid-without-records"])
def test_the_merged_report_renders_as_its_reference(tmp_path, monkeypatch, case):
    if case == "clean":
        orig = test_reports.make_unit
        monkeypatch.setattr(test_reports, "make_unit", lambda run, name, res, status="done", typ="serial":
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

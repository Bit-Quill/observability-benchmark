# SPDX-License-Identifier: Apache-2.0
"""D-147: both texts of a query return answers of the same shape, so the latency clock times the same response.

A static check of the catalog texts (no engine): each text is reduced to the shape of its answer, either whole rows
(PPL with no command that projects, ClickHouse `SELECT *` or the whole-row macro) plus the columns it adds, or the
named output columns of a projection. A query passes when both sides are whole rows that add the same columns, or
both are projections with the same column set. Comparing whole-document answers on the fields in `columns` makes
two different responses compare equal while the clock includes reading the whole response, which is what Q40 did
before D-147 (a whole sample document per pod on OS-OPT, a ten-field tuple on ClickHouse).

Also: a merged report scores a query of a round only when the round ran the catalog's current text of it."""
import re

import pytest

from obench import catalog

WHOLE = "*"


def _split_top(s: str, sep: str = ",") -> list:
    """Split at `sep` outside parentheses, brackets, braces and quotes."""
    out, depth, cur, q, esc = [], 0, [], None, False
    for ch in s:
        if q:
            cur.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == q:
                q = None
            continue
        if ch in "'\"`":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


def _name(s: str) -> str:
    """A column name as the checker matches it: outer backticks off, escaped backticks unescaped, no blanks (the
    engines name an unaliased expression without the blanks of its text)."""
    s = re.sub(r"\.`([^`]+)`$", r".\1", s.strip())   # map.`key` (D-163): the engine names the column map.key
    if len(s) > 1 and s[0] == s[-1] == "`":
        s = s[1:-1].replace("\\`", "`")
    return "".join(s.split())


def _as_name(item: str) -> str:
    """The output name of `expr as name` (PPL) or `expr AS name` (SQL); the expression itself without an alias."""
    m = re.search(r"\s+as\s+(`(?:[^`\\]|\\.)+`|[\w.@]+)\s*$", item, re.I)
    return _name(m.group(1)) if m else _name(item)


def _groups(regex: str) -> list:
    return re.findall(r"\(\?<(\w+)>", regex)


def ppl_shape(text: str):
    """(kind, columns): kind is 'whole' (whole documents; columns = the columns the pipeline adds) or 'projection'
    (columns = the output set). Fails on a command it does not know, so a new command cannot pass unchecked."""
    cols, added = None, set()            # cols None = whole documents
    stages = _split_top(" ".join(text.split()), "|")
    assert stages[0].lower().startswith("source"), stages[0]
    for st in stages[1:]:
        cmd, _, rest = st.partition(" ")
        cmd = cmd.lower()
        if cmd in ("where", "sort", "head", "dedup", "regex", "join"):
            continue                     # rows only (a join keeps both sides' fields under their aliases)
        if cmd == "fields":
            if rest.lstrip().startswith("-"):
                raise AssertionError("fields - is not modelled: " + st)
            cols, added = {_name(x) for x in _split_top(rest)}, set()
        elif cmd == "stats":
            parts = re.split(r"\s+by\s+", rest, maxsplit=1, flags=re.I)
            cols = {_as_name(x) for x in _split_top(parts[0])}
            if len(parts) > 1:
                cols |= {_as_name(x) for x in _split_top(parts[1])}
            added = set()
        elif cmd == "eventstats":
            parts = re.split(r"\s+by\s+", rest, maxsplit=1, flags=re.I)
            new = {_as_name(x) for x in _split_top(parts[0])}
            (added.update(new) if cols is None else cols.update(new))
        elif cmd == "eval":
            new = {_name(x.split("=", 1)[0]) for x in _split_top(rest)}
            (added.update(new) if cols is None else cols.update(new))
        elif cmd in ("rex", "parse"):
            new = set(_groups(rest))
            (added.update(new) if cols is None else cols.update(new))
        elif cmd == "patterns":
            (added.add("patterns_field") if cols is None else cols.add("patterns_field"))
        elif cmd == "spath":             # D-292: spath with a path adds one field, named by output= (else the path)
            m = re.search(r"\boutput=(\S+)", rest) or re.search(r"\bpath=(\S+)", rest)
            if not m:
                raise AssertionError("spath without a path adds no field: " + st)
            new = {_name(m.group(1))}
            (added.update(new) if cols is None else cols.update(new))
        else:
            raise AssertionError("PPL command %r is not modelled by ppl_shape: %s" % (cmd, st))
    return ("whole", added) if cols is None else ("projection", cols)


def _outer_select(sql: str) -> str:
    """The select list of the outermost SELECT (after any WITH clause, before its FROM)."""
    s = " ".join(sql.split())
    depth, i, start = 0, 0, None
    up = s.upper()
    while i < len(s):
        ch = s[i]
        if ch in "'`\"":
            j = i + 1
            while s[j] != ch:
                j += 2 if s[j] == "\\" else 1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and re.match(r"\bSELECT\b", up[i:]) and (i == 0 or not up[i - 1].isalnum()):
            if start is None:
                start = i + len("SELECT")
        elif depth == 0 and start is not None and re.match(r"\bFROM\b", up[i:]) and not up[i - 1].isalnum():
            return s[start:i]
        i += 1
    raise AssertionError("no outer SELECT ... FROM in: " + s[:200])


def sql_shape(raw: str, macros: dict):
    """(kind, columns) of a ClickHouse text, as ppl_shape. Whole rows: `SELECT *`, or every column of a whole-row
    macro (`${l_all}`, written as the macro or expanded, as the ClickStack texts are); columns = the other columns
    it selects."""
    sel = _outer_select(raw)
    if sel.strip() == "*":
        return "whole", set()
    for m in macros:
        sel = sel.replace("${%s}" % m, macros[m])
    names = {_as_name(it) for it in _split_top(sel)}
    assert not any("${" in n for n in names), "a macro in a select list that is not a column list: " + sel
    for m, body in macros.items():
        whole = {_as_name(it) for it in _split_top(body)}
        if m.endswith("_all") and whole <= names:
            return "whole", names - whole
    return "projection", names


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


def _shapes(cat, qid):
    q = cat.get(qid)
    out = {"os": ppl_shape(q.text("os", "ppl"))}
    for system in ("ch", "cs"):
        t = q.text(system, "chsql")
        if t:
            out[system] = sql_shape(t, q.macros)
    return out


def test_every_query_returns_the_same_answer_shape_on_every_system(cat):
    bad = {}
    for qid in cat.ids():
        if cat.get(qid).meta.get("unsupported"):
            continue                     # not timed on either engine
        sh = _shapes(cat, qid)
        if len({(k, frozenset(c)) for k, c in sh.values()}) != 1:
            bad[qid] = {s: (k, sorted(c)) for s, (k, c) in sh.items()}
    assert not bad, bad


def test_whole_row_queries_are_the_known_ones(cat):
    whole = sorted(q for q in cat.ids() if not cat.get(q).meta.get("unsupported")
                   and _shapes(cat, q)["os"][0] == "whole")
    assert whole == ["Q27", "Q3", "Q33", "Q39", "Q6"], whole


def test_q40_projects_its_columns_on_every_system(cat):
    q = cat.get("Q40")
    cols = list(q.equivalence["columns"])
    sh = _shapes(cat, "Q40")
    assert set(sh) == {"os", "ch", "cs"}
    assert all(k == "projection" and c == set(cols) for k, c in sh.values()), sh
    fields = q.text("os", "ppl").split("| fields", 1)[1]
    assert [_name(x) for x in _split_top(fields)] == cols           # the order of `columns`


def test_the_check_catches_the_old_q40_text():
    old = ("source = ${os_logs} | where `@timestamp` >= '${t0}' | eventstats count() as pod_total by "
           "resource.attributes.k8s.pod.name | where pod_total > 1000 | dedup resource.attributes.k8s.pod.name | "
           "sort - pod_total | head 10")
    assert ppl_shape(old) == ("whole", {"pod_total"})
    assert sql_shape("SELECT tupleElement(r, 1) AS `@timestamp`, pod_total FROM (SELECT 1)", {})[0] == "projection"
    with pytest.raises(AssertionError):
        ppl_shape("source = x | top 3 a")                          # an unmodelled command fails, never passes


# ---------------------------------------------------------------- a round that ran an earlier text (D-147)
def test_recorded_text_matches_the_template_with_its_literals():
    from obench.report import textcheck
    tpl = "source = ${os_logs} | where `@timestamp` >= '${t0}' | ${tail}"
    macros = {"tail": "head 10"}
    rec = "source = obench-logs-r1   | where `@timestamp` >= '2026-01-01 00:00:00' | head 10"
    assert textcheck.matches(tpl, macros, {"t0": "2026-01-01 00:00:00"}, rec)          # blanks, free index name
    assert not textcheck.matches(tpl, macros, {"t0": "2026-01-02 00:00:00"}, rec)      # another literal
    assert not textcheck.matches(tpl + " | fields body", macros, {"t0": "2026-01-01 00:00:00"}, rec)


@pytest.fixture(scope="module")
def val_run(tmp_path_factory):
    import os
    from obench import cli
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("d147")
    quick = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
    assert cli.main(["run", "--plan", quick, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-VAL-01,TC-SER-01", "--env", "fake", "--runs", str(root), "--run-id", "v"]) == 0
    return root / "v"


def _old_text_run(val_run, tmp_path, qid):
    """A copy of the run whose TC-VAL-01 entries of `qid` record the text without its last pipeline stage, as a round
    that ran before the text changed."""
    import json
    import shutil
    run = tmp_path / "run"
    shutil.copytree(val_run, run)
    shutil.rmtree(run / "report", ignore_errors=True)
    p = run / "r1-TC-VAL-01-both" / "a1" / "validation.json"
    doc = json.loads(p.read_text())
    n = 0
    for part in [doc] + list((doc.get("systems") or {}).values()):
        for e in part.get("entries") or []:
            if e["qid"] == qid:
                e["texts"]["os"] = e["texts"]["os"].rsplit("|", 1)[0].strip()
                n += 1
    assert n
    p.write_text(json.dumps(doc))
    return run


def test_report_leaves_out_a_query_whose_text_changed_since_the_round(val_run, tmp_path):
    import json
    from obench.report.build import build
    from obench.report.campaign import exclusion_rows, kept, run_summary
    first = json.loads((val_run / "r1-TC-VAL-01-both" / "a1" / "validation.json").read_text())
    assert first["summary"]["Q40"].get("scored")                     # the fake engines' answers pass the gate
    build(str(val_run))                                              # the current text: Q40 scored
    rep = json.loads((val_run / "report" / "report.json").read_text())
    assert "Q40" in rep["per_query"] and "Q40" not in (rep["excluded"].get("changed") or [])
    run = _old_text_run(val_run, tmp_path, "Q40")
    build(str(run))
    rep = json.loads((run / "report" / "report.json").read_text())
    assert rep["excluded"]["changed"] == ["Q40"] and "Q40" not in rep["excluded"]["answers"]
    summary = (run / "report" / "summary.md").read_text()
    assert "- Not scored, query text changed since the round ran (D-147): Q40\n" in summary
    s = run_summary(str(run))
    assert "Q40" not in kept(s) and s["excluded"]["changed"] == ["Q40"]
    assert "OS-OPT" in s["exclusion_reasons"]["Q40"]
    rows = {r["qid"]: r["per_run"] for r in exclusion_rows([s], sorted(kept(s)))}
    assert rows["Q40"][0].startswith("query text changed since the round ran (OS-OPT)")


def test_a_report_json_built_before_d147_does_not_keep_the_changed_query(val_run, tmp_path):
    """The campaign report reads a round's own report.json when it has one; one built by earlier code lists no changed
    queries, and the changed query is still left out, with its reason."""
    import json
    from obench.report.build import build
    from obench.report.campaign import kept, run_summary
    run = _old_text_run(val_run, tmp_path, "Q40")
    build(str(run))
    p = run / "report" / "report.json"
    rep = json.loads(p.read_text())
    rep["excluded"] = {"answers": [], "empty": []}                  # as the earlier code wrote it
    p.write_text(json.dumps(rep))
    s = run_summary(str(run))
    assert "Q40" not in kept(s) and s["excluded"]["changed"] == ["Q40"]

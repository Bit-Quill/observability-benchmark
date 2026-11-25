# SPDX-License-Identifier: Apache-2.0
"""D-293: the ClickHouse texts of Q30 and Q32 filter with Body ILIKE (no text index); the PPL texts and the answer rules
are unchanged; a report of runs before the change shows the texts those runs sent and keeps their records as their own
text (no D-147 change), never pooling the two forms; both report views say which text the runs sent; a comparison of
campaigns that sent different texts leaves the two queries out of its common set, with the row marked; the LIKE
fragment pool stays ASCII letters and digits."""
import copy
import json
import os
import re
from pathlib import Path

import yaml

from obench import catalog, render
from obench.loaders import pools as P
from obench.report import compare as C
from obench.report import concise, explain, textcheck

ROOT = Path(__file__).resolve().parents[2]
LIT = {"t0": "2026-01-07 00:00:00", "t1": "2026-01-08 00:00:00", "frag": "checkout"}
NAMES = {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}
# the texts before D-293 (main fbf84dd), as runs before the change sent them
OLD = {"Q30": ("SELECT ServiceName AS `resource.attributes.service.name`, count() AS n FROM otel_logs\n"
               "WHERE Timestamp >= '${t0}' AND Timestamp < '${t1}' AND lower(Body) LIKE lower('%${frag}%')\n"
               "GROUP BY `resource.attributes.service.name` ORDER BY `resource.attributes.service.name`\n"),
       "Q32": ("SELECT Timestamp AS ts, ServiceName AS `resource.attributes.service.name`, SeverityText AS `severity.text`, "
               "Body AS body\nFROM otel_logs\nWHERE lower(Body) LIKE lower('%${frag}%') AND Timestamp >= '${t0}' AND "
               "Timestamp < '${t1}'\nORDER BY Timestamp DESC LIMIT 100\n")}
PPL = {"Q30": "and like(body, '%${frag}%')", "Q32": "where ilike(body, '%${frag}%') and"}
ORDER = "(toStartOfFiveMinutes(Timestamp), Timestamp) DESC"


def _qs():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    return {q["id"]: q for q in d["queries"]}


def _r(text):
    return render.expand(text, dict(LIT, **NAMES), {}).strip()


def test_the_new_texts_and_only_the_predicate_changed():
    qs, cat = _qs(), catalog.load()
    for q in ("Q30", "Q32"):
        new = OLD[q].replace("lower(Body) LIKE lower('%${frag}%')", "Body ILIKE '%${frag}%'")
        if q == "Q32":
            new = new.replace("ORDER BY Timestamp DESC", "ORDER BY " + ORDER)
        assert qs[q]["clickhouse_sql"] == new, q                       # columns, aliases, windows, limit kept
        assert cat.get(q).text("cs", "chsql").strip() == new.strip(), q  # the ClickStack text, which is scored
        assert "lower(Body)" not in cat.get(q).text("ch", "chsql") and PPL[q] in qs[q]["ppl"], q
        assert textcheck.as_earlier(q, cat.get(q).text("cs", "chsql"), "ch", "D-293").strip() == OLD[q].strip()
        assert textcheck.as_earlier(q, qs[q]["clickhouse_sql"], "ch", "D-293") == OLD[q]
        eq = qs[q]["equivalence"]
        assert "Body ILIKE (D-293)" in eq["note"] and "ASCII" in eq["note"] and "U+212A" in eq["note"], q
        assert any(n.startswith("Changed (D-293): ") for n in qs[q]["source_notes"]), q
        rn = qs[q]["report_note"]
        assert "Body ILIKE '%frag%'" in rn and "(D-293)" in rn and "Runs before D-293 sent lower(Body) LIKE" in rn, q
        assert "top-K" not in rn and "topK" not in rn, q
    assert qs["Q30"]["equivalence"]["rule"] == "exact_ordered" and qs["Q30"]["equivalence"]["key"] == \
        "resource.attributes.service.name"
    assert qs["Q32"]["equivalence"]["rule"] == "sorted_prefix" and qs["Q32"]["equivalence"]["key"] == "ts"
    assert qs["Q32"]["equivalence"]["n"] == 100


def test_q32_orders_by_a_tuple_ending_in_timestamp_desc():
    """D-293: Q32's ClickHouse text orders by (toStartOfFiveMinutes(Timestamp), Timestamp) DESC, ClickStack's default
    search order on its sort key. The bucket is a non-decreasing function of Timestamp, so the tuple order is
    Timestamp DESC: the same newest 100 rows in the same order as the PPL `sort - ts`."""
    import datetime as dt
    cat = catalog.load()
    for system in ("ch", "cs"):
        t = cat.get("Q32").text(system, "chsql")
        m = re.search(r"ORDER BY \(([^()]*\([^()]*\)[^()]*)\) DESC LIMIT 100\s*$", t)
        assert m, (system, t)
        parts = [x.strip() for x in m.group(1).split(", ")]
        assert parts == ["toStartOfFiveMinutes(Timestamp)", "Timestamp"]
    # the bucket alone is not enough (rows of one bucket in any order); the tuple equals Timestamp DESC
    base = dt.datetime(2026, 1, 7, 23, 0, 0)
    ts = [base + dt.timedelta(seconds=s, microseconds=u) for s, u in
          ((0, 0), (299, 999), (300, 0), (301, 5), (59, 1), (600, 0), (599, 999999), (300, 0), (1, 1))]

    def bucket(x):
        return x.replace(minute=x.minute - x.minute % 5, second=0, microsecond=0)
    assert sorted(ts, key=lambda x: (bucket(x), x), reverse=True) == sorted(ts, reverse=True)
    assert "toStartOfFiveMinutes" in cat.get("Q28").text("cs", "chsql")   # D-346: Q28 takes the tuple too


def test_the_answer_check_helpers_take_the_tuple_order():
    from obench import answers
    cat = catalog.load()
    t = _r(cat.get("Q32").text("cs", "chsql"))
    assert render.exact_reference(t) == t                                  # no approximate function to replace
    c = answers.count_text(t)
    assert c.startswith("SELECT count() AS n FROM (") and c.endswith("ORDER BY " + ORDER + ")") and "LIMIT" not in c
    p = answers.predicate_text(t)
    assert p.endswith("ORDER BY " + ORDER) and "LIMIT 100" not in p
    # Q32 returns ts, not @timestamp or row_id: no fetch of matching rows is built for it
    assert answers.fetch_text(t, ["ts", "body"], [["2026-01-07 23:00:00.000", "x"]]) is None
    # a fetch on a text with the tuple order keeps it inside the subquery
    f = answers.fetch_text(t.replace("AS ts", "AS `@timestamp`"), ["@timestamp", "body"],
                           [["2026-01-07 23:00:00.000", "x"]])
    assert f and ("ORDER BY " + ORDER + ") WHERE toUnixTimestamp64Milli(`@timestamp`) IN (") in f
    # the D-147 check: the round's own text, rendered with the tuple order, is the current text
    e = {"qid": "Q32", "literals": LIT, "ch_system": "cs", "texts": {"ch": t}}
    assert textcheck.changed(cat, {"entries": [e]}) == {}
    e["texts"]["ch"] = t.replace(ORDER, "toStartOfFiveMinutes(Timestamp) DESC")        # the bucket-only form
    assert "Q32" in textcheck.changed(cat, {"entries": [e]})


def test_earlier_runs_keep_their_own_text_and_the_revision_is_scoped():
    cat = catalog.load()
    for q in ("Q30", "Q32"):
        now, old = _r(cat.get(q).text("cs", "chsql")), _r(OLD[q])

        def val(ch):
            return {"entries": [{"qid": q, "literals": LIT, "ch_system": "cs",
                                 "texts": {"os": _r(cat.get(q).text("os", "ppl")), "ch": ch}}]}
        assert textcheck.changed(cat, val(now)) == {} and textcheck.changed(cat, val(old)) == {}, q
        assert q in textcheck.changed(cat, val(old.replace("checkout", "payment")))
        assert textcheck.earlier(q, old, "ch") == "D-293" and textcheck.earlier(q, now, "ch") is None
        assert textcheck.ch_form(q, old) == "D-293" and textcheck.ch_form(q, now) == "current"
        assert textcheck.entry_forms(val(old)["entries"][0]) == {"ch:D-293"}
    # never another query, never the PPL side, never a D-250 pooling form
    q28 = "SELECT 1 FROM otel_logs WHERE lower(Body) LIKE lower('%x%')"
    assert textcheck.earlier("Q28", q28, "ch") is None and textcheck.ch_form("Q28", q28) is None
    assert textcheck.as_earlier("Q26", "Body ILIKE '%x%'", "ch", "D-293") == "Body ILIKE '%x%'"
    assert textcheck.earlier("Q30", _r(OLD["Q30"]), "os") is None and textcheck.form(_r(OLD["Q30"]), "ch") is None


def test_rounds_of_the_two_forms_are_not_pooled(tmp_path):
    cat = catalog.load()

    def run(name, ch_text):
        d = tmp_path / name / "r1-TC-VAL-01-both" / "a1"
        d.mkdir(parents=True)
        e = {"qid": "Q32", "literals": LIT, "ch_system": "cs",
             "texts": {"os": _r(cat.get("Q32").text("os", "ppl")), "ch": ch_text}}
        (d / "validation.json").write_text(json.dumps({"entries": [e]}))
        return str(tmp_path / name)
    a, b = run("a", _r(OLD["Q32"])), run("b", _r(cat.get("Q32").text("cs", "chsql")))
    assert textcheck.run_forms(a) == {"Q32": {"ch:D-293"}} and textcheck.run_forms(b) == {"Q32": {"ch:current"}}
    assert textcheck.mixed([textcheck.run_forms(a), textcheck.run_forms(a)]) == {}
    assert textcheck.mixed([textcheck.run_forms(a), textcheck.run_forms(b)]) == {
        "Q32": "the rounds ran different ClickHouse texts (lower(Body) LIKE before D-293, Body ILIKE): not pooled"}
    from obench.report import campaign
    assert campaign.ch_text_forms([a]) == {"Q32": ["D-293"]}
    assert campaign.ch_text_forms([a, b]) == {"Q32": ["D-293", "current"]}
    runs = [{"scored_ids": ["Q32", "Q1"]}, {"scored_ids": ["Q32", "Q1"]}]
    campaign._unpool_mixed(runs, [a, b])
    assert all(r["scored_ids"] == ["Q1"] and r["excluded"]["changed"] == ["Q32"] for r in runs)
    runs = [{"scored_ids": ["Q32"]}]
    campaign._unpool_mixed(runs, [a, a])
    assert runs == [{"scored_ids": ["Q32"]}]


def _wa(cat):
    out = {}
    for q in ("Q30", "Q32"):
        ch = cat.get(q).text("cs", "chsql")
        out[q] = {"template": {"ppl": cat.get(q).text("os", "ppl"), "clickhouse_sql": cat.get(q).text("ch", "chsql"),
                               "clickstack_sql": ch},
                  "rendered": {"ppl": _r(cat.get(q).text("os", "ppl")), "clickstack_sql": _r(ch), "round": 1},
                  "report_note": _qs()[q]["report_note"], "title": q, "facts": []}
    return {"queries": out}


def test_the_report_of_an_earlier_run_shows_the_clickhouse_text_it_sent():
    cat, qs = catalog.load(), _qs()
    wa = _wa(cat)
    rounds = [{"sets": [{"qid": q, "texts": {"source": "stored", "os": "x", "ch": _r(OLD[q])}} for q in ("Q30", "Q32")]}]
    ran_ch = explain.ran_ch_texts(rounds)
    assert ran_ch == {q: [_r(OLD[q])] for q in ("Q30", "Q32")}
    got = explain.as_run(wa, None, ran_ch)
    for q in ("Q30", "Q32"):
        r = got["queries"][q]
        assert "lower(Body) LIKE lower('%${frag}%')" in r["template"]["clickhouse_sql"] and "ILIKE" not in \
            r["template"]["clickstack_sql"] and r["rendered"]["clickstack_sql"] == _r(OLD[q]).strip(), q
        assert r["template"]["ppl"] == cat.get(q).text("os", "ppl")                         # the PPL is unchanged
        assert r["report_note"].startswith(explain.ch_sent(q, ("D-293",)) + " ") and r["report_note"].endswith(
            qs[q]["report_note"])
        assert explain.as_run_ch(cat.get(q).text("cs", "chsql"), "x", q, ran_ch[q]).strip() == OLD[q].strip()
    assert "ILIKE" in wa["queries"]["Q30"]["template"]["clickstack_sql"]                    # not mutated
    # a run of the new text: the texts stay, the note says which text it sent
    now = explain.as_run(wa, None, {q: [_r(cat.get(q).text("cs", "chsql"))] for q in ("Q30", "Q32")})
    assert now["queries"]["Q32"]["template"] == wa["queries"]["Q32"]["template"]
    assert now["queries"]["Q32"]["report_note"].startswith(
        "These runs sent Body ILIKE '%frag%' with ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (D-293).")
    both = explain.as_run(wa, None, {"Q30": [_r(OLD["Q30"]), _r(cat.get("Q30").text("cs", "chsql"))]})
    assert both["queries"]["Q30"]["report_note"].startswith(explain.ch_sent("Q30", ("D-293", "current")))
    assert explain.ch_sent("Q32", ("D-293",)) == ("These runs sent the earlier ClickHouse text, lower(Body) LIKE "
                                                  "lower('%frag%') with ORDER BY Timestamp DESC (before D-293).")
    assert explain.ch_sent("Q28", ("D-293",)) is None
    # a report whose runs stored no ClickHouse texts: nothing claimed
    assert explain.as_run(wa, None, None) is wa and explain.ran_ch_texts(
        [{"sets": [{"qid": "Q30", "texts": {"source": "rendered", "ch": _r(OLD["Q30"])}}]}]) == {}
    assert explain.as_run_ch(cat.get("Q30").text("cs", "chsql"), "x", "Q30") == cat.get("Q30").text("cs", "chsql")


def test_both_views_carry_the_note_of_the_text_the_runs_sent():
    cat = catalog.load()
    wa = explain.as_run(_wa(cat), None, {"Q32": [_r(OLD["Q32"])]})
    for q in ("Q30", "Q32"):
        wa["queries"][q].update(level=6, data="logs")
    rows = {r["id"]: r for r in concise.query_rows({"merged": {"queries": {}}}, wa, cat)}
    assert rows["Q32"]["text_note"].startswith("These runs sent the earlier ClickHouse text")
    assert rows["Q30"]["text_note"].startswith("The catalog's ClickHouse text filters with Body ILIKE")
    html = concise.query_entry(dict(rows["Q32"], rd={}), set())
    assert "<b>Text change:</b> These runs sent the earlier ClickHouse text" in html
    ex = explain.Explainer(str(ROOT), {}, ctx={"ran_ch_texts": {"Q32": [_r(OLD["Q32"])]}}, wa=_wa(cat))
    assert "These runs sent the earlier ClickHouse text" in ex.e_query("Q32")


def _real(n):
    with open(ROOT / "mission-control" / "src" / "fixtures" / "compare" / "real" / (n + ".json"), encoding="utf-8") as f:
        return json.load(f)


def test_a_comparison_of_campaigns_that_sent_different_texts_leaves_them_out_of_the_common_set():
    a, b = _real("flv1-os37-S"), _real("flv1-os39-nomgr-S")
    base = C.compare([a, b], ["A", "B"])["tiers"][0]
    assert {"Q30", "Q32"} <= set(base["common"]["ids"])                   # both scored by both campaigns
    assert not any("ch_text_differs" in q for q in base["queries"])
    # every campaign sent the same text (recorded, or inferred for reports built before D-293): unchanged
    same = [dict(copy.deepcopy(a), ch_text_forms={"Q30": ["D-293"], "Q32": ["D-293"]}), b]
    assert C.compare(same, ["A", "B"]) == C.compare([a, b], ["A", "B"])
    new = [dict(copy.deepcopy(a), ch_text_forms={"Q30": ["current"], "Q32": ["current"]}),
           dict(copy.deepcopy(b), ch_text_forms={"Q30": ["current"], "Q32": ["current"]})]
    t = C.compare(new, ["A", "B"])["tiers"][0]
    assert t["common"] == base["common"] and not any("ch_text_differs" in q for q in t["queries"])
    # one campaign sent Body ILIKE, the other the earlier text
    mix = [dict(copy.deepcopy(a), ch_text_forms={"Q30": ["current"], "Q32": ["current"]}), b]
    t = C.compare(mix, ["A", "B"])["tiers"][0]
    assert t["common"]["ids"] == [x for x in base["common"]["ids"] if x not in ("Q30", "Q32")]
    assert t["common"]["n"] == base["common"]["n"] - 2
    rows = {q["id"]: q for q in t["queries"]}
    for q in ("Q30", "Q32"):
        assert not rows[q]["common"] and rows[q]["ch_text_differs"].startswith("ClickHouse text differs (D-293): A sent "
                                                                                "the D-293 text (Body ILIKE)")
        assert rows[q]["per_run"] == {x["id"]: x for x in base["queries"]}[q]["per_run"]   # its numbers still shown
        assert any(w.startswith("%s left out of the common set: ClickHouse text differs (D-293)" % q) for w in t["warnings"])
    assert t["runs"][0]["common"]["n"] == base["common"]["n"] - 2           # every score over the smaller set
    assert C.ch_text_forms({}) == dict({"Q30": ["D-293"], "Q32": ["D-293"]},     # a report built before D-293
                                       **{q: ["D-346"] for q in ("Q2", "Q4", "Q6", "Q27", "Q28")})
    # a campaign that sent both texts is marked even against itself
    assert "Q30" in C.ch_text_differs([dict(a, ch_text_forms={"Q30": ["D-293", "current"]})], ["A"])


def test_the_page_carries_the_mark():
    a, b = _real("flv1-os37-S"), _real("flv1-os39-nomgr-S")
    model = C.compare([dict(a, ch_text_forms={"Q30": ["current"], "Q32": ["current"]}), b], ["A", "B"])
    html = C.render(model, "t")
    assert "ClickHouse text differs (D-293): A sent the D-293 text (Body ILIKE)" in html       # the model the view draws the badge from
    assert "r.textDiffers" in html                                           # the renderer that draws it


def test_the_fragment_pool_is_ascii_letters_and_digits(monkeypatch):
    """D-293's precondition: Body ILIKE and OpenSearch ilike select the same rows for fragments of ASCII letters and
    digits. Every like_fragments value the derivation can emit comes from tokens the ClickHouse query keeps with
    match(t, '^[a-z]{5,20}$'); stubbed with a server that applies that filter to tokens with non-ASCII letters,
    capitals, digits and the Kelvin sign, the pool holds only [a-z0-9]+ values (the derivation itself unchanged)."""
    seen = []
    hostile = ["café", "naïve", "\u212aelvin", "ÉCOLE", "Checkout", "abc123def", "timeout", "checkout", "currency",
               "shipping", "recommend", "straße", "payment"]

    class Stub:
        def __init__(self, env):
            pass

        def query(self, sql, database=None, timeout_s=None):
            seen.append(sql)
            if "count() FROM otel_logs" in sql and "SELECT count()" in sql:
                return {"rows": [[1000000]]}
            if "SELECT count() FROM otel_traces" in sql:
                return {"rows": [[1000000]]}
            if "splitByNonAlpha" in sql:
                rx = re.search(r"match\(t, '([^']+)'\)", sql).group(1)
                return {"rows": [[t, 5000] for t in sorted(hostile) if re.search(rx, t)]}
            if "countIf(" in sql:
                n = sql.count("countIf(")
                return {"rows": [[1] * n]}
            return {"rows": []}
    monkeypatch.setattr(P, "ChHttp", Stub)
    monkeypatch.setattr(P, "names", lambda env: {"cs_database": "db"})
    out = P.derive_pools({})
    assert out["like_fragments"] and all(re.fullmatch(r"[a-z0-9]+", f) for f in out["like_fragments"])
    assert set(out["like_fragments"]) == {"checkout", "currency", "payment", "recommend", "shipping", "timeout"}
    assert any("match(t, '^[a-z]{5,20}$')" in s for s in seen)
    # the fake environment's pool too, and the params.yaml spec is unchanged
    from obench.backends import fake
    cat = catalog.load()
    assert all(re.fullmatch(r"[a-z0-9]+", f["value"] if isinstance(f, dict) else f)
               for f in fake.make_pools(cat.params)["like_fragments"])
    assert cat.params["pools"]["frag"]["source"] == "pools.json#like_fragments" and cat.params["pools"]["frag"]["size"] == 8
    assert os.path.exists(ROOT / "queries" / "catalog" / "params.yaml")

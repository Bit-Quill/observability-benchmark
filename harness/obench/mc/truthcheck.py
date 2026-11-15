# SPDX-License-Identifier: Apache-2.0
"""Mission Control truth check (no LLM): every 2 minutes, compare what the dashboard serves with a direct read of the
engine's own files.

    python3 truthcheck.py --bindings B.yaml --url URL --secret-id ID --region R --out DIR [--deployment D]

For every campaign of the registry it fetches api/<campaign>/campaign (in a hub, D-109: api/<deployment>-<campaign>/
campaign, the campaign's key) through the gate (allowlisted controller
address + HTTP Basic, the password read in-process and never printed), reads the engine's state and status files
directly, and checks each job: the displayed phase equals the engine's, a running job's current unit equals the
engine's, and its units done equal the engine's. A difference that persists past one poll interval of the engine
(the dashboard may lag by up to one publisher cycle) is a mismatch. The result goes to DIR/<campaign>.json, which
the publisher publishes; a mismatch is also appended to DIR/alerts.jsonl.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from pathlib import Path

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if os.path.exists(os.path.join(HERE, "campaign_status.py")):  # pragma: no cover  installed next to publish.py
    from publish import campaign_key, read_registry, read_json  # type: ignore  # noqa: E402
else:
    from obench.mc.publish import campaign_key, read_registry, read_json  # noqa: E402


PUBLISHER_STALE_S = 300


def _key(text: str) -> str:
    """A mismatch's identity across checks: its text with numbers (counts, times, ages) removed."""
    return re.sub(r"\d+", "#", str(text))


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def secret(sid, region):
    import boto3
    return boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=sid)["SecretString"]


def fetch(url, user, pw):
    req = urllib.request.Request(url, headers={
        "Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()})
    with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
        return json.loads(r.read())


NOT_FOUND_GRACE_S = 180    # data/ is rebuilt by the first publish after a Mission Control deploy (about 60-75 s)
NEW_PART_GRACE_S = 180     # a group started this recently may not be published yet (engine poll + publisher cycle)


def _age_s(ts, now):
    try:
        return now - calendar.timegm(time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


def compare(shown: dict, status: dict, state: dict, fetch_text=None, now=None) -> list:
    """Differences between the dashboard's campaign document and the engine's own files."""
    now = time.time() if now is None else now
    out = []
    rs = shown.get("report_status") or {}
    cid = shown.get("dashboard_id") or shown.get("campaign")      # the URL segment: the key in a hub
    if rs.get("state") == "failed":
        out.append("report failed for %s: %s" % (rs.get("run"), rs.get("error")))
    if rs.get("state") == "ready" and fetch_text is not None:
        for tier, t in (rs.get("tiers") or {}).items():
            body = fetch_text("reports/%s/%s" % (cid, str(t.get("index", "")).replace("reports/", "", 1)))
            if not body:
                out.append("report %s %s marked ready but does not load through the gate" % (rs.get("run"), tier))
                continue
            if str(shown.get("campaign", "")).startswith("quick") and "QUICK MODE" not in body:
                # the per-tier index lists the groups; the stamp is in each group's full report
                grp = re.search(r'href="([a-z0-9-]{1,20})/index\.html"', body)
                sub = fetch_text("reports/%s/%s" % (cid, str(t["index"]).replace("reports/", "", 1)
                                                    .replace("index.html", grp.group(1) + "/index.html"))) if grp else ""
                if "QUICK MODE" not in (sub or ""):
                    out.append("report %s %s has no QUICK MODE stamp" % (rs.get("run"), tier))
    mr = shown.get("merged_report") or {}
    if mr.get("html") and fetch_text is not None and not fetch_text(str(mr["html"])):
        out.append("report %s: the merged report linked in the header does not load through the gate" % mr.get("dir"))
    if (mr.get("rounds") or []) and fetch_text is not None and not fetch_text(str(mr["rounds"][0])):
        out.append("report %s: its first round report does not load through the gate" % mr.get("dir"))
    for x in shown.get("explain_missing") or []:
        out.append("EXPLANATION MISSING for %s in %s: no %s" % (x.get("test"), x.get("plan"),
                                                               ", ".join(x.get("lacks") or [])))
    es = shown.get("explain_state")
    if isinstance(es, dict) and not es.get("ok"):
        # the explanations document itself: empty or not uploaded leaves every test panel without its text
        out.append("EXPLANATION MISSING: api/%s/explain is %s" % (cid, es.get("why") or "not published"))
    for jid in shown.get("no_unit_data") or []:
        out.append("NO UNIT DATA for %s: the dashboard has no unit for a job that is running or done" % jid)
    sj = {j["id"]: j for j in status.get("jobs") or []}
    for j in shown.get("jobs") or []:
        eng = (state.get("jobs") or {}).get(j["id"]) or {}
        es = sj.get(j["id"]) or {}
        eparts = es.get("parts") or eng.get("parts")
        eparts = list(eparts.values()) if isinstance(eparts, dict) else (eparts or [])
        if eparts:
            shown_parts = {p.get("conductor_run"): p for p in j.get("parts") or []}
            for p in eparts:
                sp = shown_parts.get(p.get("conductor_run"))
                if sp is None:
                    age = _age_s(p.get("started"), now)
                    if age is not None and age < NEW_PART_GRACE_S:
                        continue          # started since the last publish: not a mismatch yet (quick run starts)
                    out.append("%s: part %s not shown" % (j["id"], p.get("conductor_run")))
                    continue
                units = p.get("units") or []
                if isinstance(units, list) and units:
                    done = sum(1 for u in units if u.get("status") in ("done", "invalid", "failed", "skipped"))
                    if sp.get("units_done") != done or sp.get("units_total") != len(units):
                        out.append("%s %s: units shown %s/%s, engine %s/%s" % (
                            j["id"], sp.get("label"), sp.get("units_done"), sp.get("units_total"), done, len(units)))
        ephase = es.get("phase") or eng.get("phase")       # the engine's own status (held shows there) first
        started = _age_s(eng.get("run_started") or es.get("run_started"), now)
        if ephase and j.get("phase") != ephase and started is not None and started < NEW_PART_GRACE_S and \
                ephase in ("running", "pending"):
            continue                  # a run started since the last publish (quick start-campaign): not a mismatch yet
        changed = _age_s(eng.get("phase_since") or es.get("phase_since"), now)
        if ephase and j.get("phase") != ephase and changed is not None and changed < NEW_PART_GRACE_S:
            continue                  # the engine changed phase since the last publish (qf5: reporting -> tearing_down)
        if ephase and j.get("phase") != ephase:
            out.append("%s: phase shown %s, engine %s" % (j["id"], j.get("phase"), ephase))
            continue
        if eng.get("phase") in ("running", "trials") and not eparts:
            c = eng.get("conductor") or {}
            if (j.get("current") or None) != (c.get("current") or es.get("current") or None):
                out.append("%s: current unit shown %s, engine %s" % (j["id"], j.get("current"), c.get("current")))
            if j.get("units_done") is not None and c.get("units_done") is not None and \
                    j["units_done"] != c["units_done"]:
                out.append("%s: units done shown %s, engine %s" % (j["id"], j["units_done"], c["units_done"]))
    return out


def fetch_text_fn(url, user, pw):
    def get(path):
        req = urllib.request.Request(url + path, headers={
            "Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()})
        try:
            with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
                return r.read().decode("utf-8", "replace") if r.status == 200 else ""
        except Exception:  # noqa: BLE001  a report that does not load is a failed check
            return ""
    return get


def check(bindings, url, sid, region, out, user="obench", pw=None, deployment=None):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    pw = pw if pw is not None else secret(sid, region)
    res = {}
    for c in read_registry(bindings)["campaigns"]:
        home = Path(c.get("home"))
        state = read_json(c.get("state_path") or home / "state" / "campaign-state.json") or {}
        status = read_json(c.get("status_path") or home / "www" / "campaign-status.json") or {}
        poll = float(c.get("poll_s") or 60)
        rec = {"campaign": c["id"], "checked_at": iso()}
        seg = campaign_key(deployment, c["id"]) if deployment else c["id"]
        try:
            try:
                shown = fetch("%sapi/%s/campaign" % (url, seg), user, pw)
            except Exception:  # noqa: BLE001  one retry: a single edge error is not a dashboard outage
                time.sleep(5)
                shown = fetch("%sapi/%s/campaign" % (url, seg), user, pw)
        except Exception as e:  # noqa: BLE001  an unreachable dashboard is a failed check, not a pass
            problem = "dashboard not readable: %s %s" % (type(e).__name__, getattr(e, "code", "") or "")
            prev = read_json(out / ("%s.json" % c["id"])) or {}
            since = prev.get("not_found_since") or rec["checked_at"]
            nf_age = _age_s(since, time.time())
            if getattr(e, "code", None) == 404 and nf_age is not None and nf_age < NOT_FOUND_GRACE_S:
                # every Mission Control deploy clears data/ and restarts the publisher (publisher-install.sh), so
                # the API answers 404 until the first publish; only a 404 that lasts is a dashboard outage
                rec.update(ok=True, pending=[problem], not_found_since=since,
                           note="404 for %ds, within the %ds grace after a deploy; checked again"
                                % (round(nf_age), NOT_FOUND_GRACE_S))
            else:
                rec.update(ok=False, problems=[problem])
            shown = None
        if shown is not None:
            diffs = compare(shown, status, state, fetch_text_fn(url, user, pw))
            prev = read_json(out / ("%s.json" % c["id"])) or {}
            age = time.time() - calendar.timegm(time.strptime(shown.get("publisher", {}).get("generated", iso()),
                                                              "%Y-%m-%dT%H:%M:%SZ"))
            # the publisher's own heartbeat: no publish for more than PUBLISHER_STALE_S after the engine's last status
            # (or before now, when the engine status has no time) is a failure at once
            et = status.get("generated_at") or status.get("checked")
            try:
                ref = calendar.timegm(time.strptime(et, "%Y-%m-%dT%H:%M:%SZ")) if et else time.time()
            except (TypeError, ValueError):
                ref = time.time()
            lag = ref - (time.time() - age)
            stale = ["PUBLISHER STALE: no publish for %d s (limit %d s)" % (lag, PUBLISHER_STALE_S)] \
                if lag > PUBLISHER_STALE_S else []
            # a mismatch is reported when the same one (digits ignored: counts and times move) was seen on the check
            # before too; a first sighting is kept as pending and checked again (one cycle of publisher lag)
            seen = {_key(x) for x in (prev.get("pending") or []) + (prev.get("problems") or [])}
            confirmed = [x for x in diffs if _key(x) in seen]
            first = [x for x in diffs if _key(x) not in seen]
            if stale or confirmed:
                rec.update(ok=False, problems=stale + confirmed, pending=first or None, publisher_age_s=round(age))
            elif first:
                rec.update(ok=True, pending=first, publisher_age_s=round(age),
                           note="difference seen once; reported when the next check sees it too")
            else:
                rec.update(ok=True, problems=[], publisher_age_s=round(age))
        (out / ("%s.json.tmp" % c["id"])).write_text(json.dumps(rec))
        os.replace(out / ("%s.json.tmp" % c["id"]), out / ("%s.json" % c["id"]))
        if not rec["ok"]:
            with open(out / "alerts.jsonl", "a") as f:
                f.write(json.dumps({"t": iso(), "job": None, "kind": "truth_mismatch", "level": "alert",
                                    "campaign": c["id"], "text": "; ".join(rec.get("problems") or [])}) + "\n")
        res[c["id"]] = rec
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bindings", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--secret-id", required=True)
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--out", required=True)
    ap.add_argument("--deployment", help="hub mode (D-109): the campaigns are served under <deployment>-<campaign>")
    a = ap.parse_args(argv)
    r = check(a.bindings, a.url, a.secret_id, a.region, a.out, deployment=a.deployment)
    print(json.dumps({k: {"ok": v["ok"], "problems": v.get("problems")} for k, v in r.items()}))
    return 0 if all(v["ok"] for v in r.values()) else 3


if __name__ == "__main__":
    sys.exit(main())

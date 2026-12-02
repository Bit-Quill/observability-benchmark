# SPDX-License-Identifier: Apache-2.0
"""D-406: the combined summary page of one or more campaigns, computed from the raw unit records.

    obench report --combined CAMPAIGN [CAMPAIGN ...] --out DIR [--live] [--publish NAME]
                  [--bindings B.yaml | --homes C=HOME ...] [--raw DIR] [--no-fetch] [--bucket B] [--live-file F]
                  [--title T] [--multi | --three-way]

Run on the controller. For each campaign (found in the controller's campaign registry, `campaigns.json` in the home
of --bindings, or given with --homes) it reads the instance state (`state/campaign-state.json`: each merged-report
group, the jobs it was built from and each job's counted run), each group's merged report
(`www/reports/<dir>/campaign-report.json`), and the raw unit records of each counted run from the stack's data
bucket (`runs/<stack>/conductor/<run>/`: `manifest.json` `current`, `result.json`, `requests.parquet`), downloaded
read-only into --raw (default <out>/raw) unless --no-fetch. Everything on the page is computed from the raw records
(collect.py); the values the merged reports also hold are cross-checked (model.py) and any difference stops the
build. --live re-reads each stack read-only (live.py) and shows it beside the runs' own readings.

Writes into --out: summary.html (one self-contained page, the SHA-256 of every input file in it), summary.json
(campaigns, runs, title, built, check, inputs), page-numbers.json (every number on the page: data-k, value, text),
model.json, and check.json. Before anything is written, obench.report.combinedcheck (a second implementation that
shares no code with this package) recomputes every number on the page from the raw records; on any difference
nothing is written and the command exits 2. With --publish NAME the page is installed as
<home>/www/summaries/NAME/ (summary.report.install), where the Mission Control publisher lists it on every covered
campaign's row (D-366); nothing new is served.

With --three-way (D-418, three.py) it builds the three-system page instead: ClickHouse, OS-OPT and OS-GEN, each
merged-report group G (job 1: OS-OPT + ClickHouse) paired with the group G-GEN of the same stack (job 2: OS-GEN +
ClickHouse on the same data), checked by obench.report.combined3check. Without it the page is the two-system page.
--multi (D-454) is the same option for any number of systems: each group G with every later group of its stack
(G-GEN, G-GEN8, ...), one OpenSearch system per job; a stack of two jobs gives the three-system page as before.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import sys

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
CAMP = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
TIERS = ("XS", "S", "M", "L", "XL")


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def registry_homes(bindings: str) -> dict:
    """{campaign id: home} from the controller's registry (campaigns.json in the bindings' home)."""
    import yaml
    with open(bindings) as f:
        home = (yaml.safe_load(f) or {}).get("home")
    try:
        with open(os.path.join(home, "campaigns.json")) as f:
            reg = json.load(f)
    except (OSError, ValueError):
        reg = []
    camps = reg.get("campaigns") if isinstance(reg, dict) else reg
    return {c["id"]: c["home"] for c in camps or [] if c.get("id") and c.get("home")}


def _find(x, key):
    if isinstance(x, dict):
        if isinstance(x.get(key), str):
            return x[key]
        for v in x.values():
            r = _find(v, key)
            if r:
                return r
    elif isinstance(x, list):
        for v in x:
            r = _find(v, key)
            if r:
                return r
    return None


def data_bucket(home: str):
    """The campaign's data bucket: `data_bucket` in its bindings (the instance's bindings.yaml beside its home)."""
    import yaml
    for p in (os.path.join(os.path.dirname(home), "bindings.yaml"), os.path.join(home, "bindings.yaml")):
        try:
            with open(p) as f:
                b = _find(yaml.safe_load(f) or {}, "data_bucket")
            if b:
                return b
        except OSError:
            continue
    return None


def resolve(campaigns: list, homes: dict, bucket=None) -> tuple:
    """(jobs, reports): one job per merged-report group built from one round, in page order (workload, tier, label).
    jobs: [{wl, tier, label, stack, run, campaign, s3, unscored, report, bucket}]; reports: {path: {doc, sha256,
    file}}."""
    jobs, reports = [], {}
    for c in campaigns:
        if not CAMP.match(c):
            raise ValueError("campaign id %r is not valid" % c)
        home = homes.get(c)
        if not home:
            raise ValueError("campaign %s is not registered on this controller" % c)
        with open(os.path.join(home, "state", "campaign-state.json")) as f:
            stt = json.load(f)
        bk = bucket or data_bucket(home)
        for group, g in sorted((stt.get("campaign_reports") or {}).items()):
            if g.get("state") != "ready" or not g.get("dir"):
                continue
            built = g.get("built_from") or {}
            if len(built) != 1:
                continue                              # a combined page shows one run per merged report
            (jid, b), = built.items()
            rp = os.path.join(home, "www", "reports", g["dir"], "campaign-report.json")
            with open(rp, encoding="utf-8") as f:
                doc = json.load(f)
            reports[rp] = {"doc": doc, "sha256": sha256_file(rp), "file": rp}
            r0 = (doc.get("runs") or [{}])[0]
            stack = ((stt.get("jobs") or {}).get(jid) or {}).get("run") or (r0.get("stack") or "")
            tier = "+".join(sorted((doc.get("systems") or {}).get("datasets") or {})) or "?"
            wl = str((doc.get("workload") or {}).get("id") or "w1").upper()
            jobs.append({"wl": wl, "tier": tier, "label": group, "stack": stack, "run": b["run"], "campaign": c,
                         "s3": "s3://%s/runs/%s/conductor/%s/" % (bk, stack, b["run"]), "bucket": bk,
                         "unscored": sorted((doc.get("catalog") or {}).get("unscored") or {}), "report": rp})
            if r0.get("run_id") != b["run"]:
                raise ValueError("merged report %s is of run %s, not %s" % (g["dir"], r0.get("run_id"), b["run"]))
    tr = lambda t: TIERS.index(t) if t in TIERS else len(TIERS)
    jobs.sort(key=lambda j: (j["wl"], tr(j["tier"]), j["tier"], j["label"]))
    if not jobs:
        raise ValueError("no merged report built from one run in %s" % ", ".join(campaigns))
    return jobs, reports


def build(campaigns, homes, raw_dir, fetch=True, live=False, live_file=None, title=None, log=print, s3=None,
          bucket=None):
    """(page, manifest, numbers, model, check result) for the campaigns; nothing is written."""
    from . import collect, model as model_mod
    from .build import CHECK_MARK, render
    from .. import combinedcheck
    jobs, reports = resolve(campaigns, homes, bucket)
    raw = collect.Raw(raw_dir)
    if fetch:
        for j in jobs:
            if not j["bucket"]:
                raise ValueError("no data bucket in the bindings of %s" % j["campaign"])
            raw.fill(j["bucket"], j["stack"], j["run"], s3=s3, log=log)
    D = collect.collect(raw, [{k: j[k] for k in ("wl", "tier", "label", "stack", "run", "campaign", "s3", "unscored")}
                              for j in jobs], log=log)
    for d, j in zip(D["jobs"], jobs):
        d["report"] = j["report"]
    M, problems = model_mod.build(D, reports)
    if problems:
        raise ValueError("the raw records and the merged reports differ: %s" % "; ".join(problems[:20]))
    L = None
    if live_file:
        with open(live_file) as f:
            L = json.load(f)
    elif live:
        from . import live as live_mod
        L = live_mod.read_all(M["jobs"], homes, log=log)
    buckets = sorted({j["bucket"] for j in jobs})
    now = _dt.datetime.now(_dt.timezone.utc)
    built = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    page, kv, info = render(M, L, runs_uri=" and ".join("s3://%s/runs/" % b for b in buckets),
                            built=now.strftime("%Y-%m-%d %H:%M:%S UTC"))
    from .fmt import Numbers
    from .storage import live_when
    nb = Numbers()
    when = nb.n("live|read_at", live_when(L), live_when(L)) if L else ""
    kv = kv + nb.kv                      # the note's re-read time is checked with the other numbers
    res = combinedcheck.check(kv, raw_dir, [{k: j[k] for k in ("wl", "label", "stack", "run", "report", "campaign")}
                                            for j in jobs], live=L, files=M["raw_files"])
    man = {"version": 1, "kind": "combined", "built": built, "title": title or info["title"],
           "campaigns": list(dict.fromkeys(campaigns)),
           "runs": [{"campaign": j["campaign"], "workload": j["wl"], "tier": j["tier"], "label": j["label"],
                     "run": j["run"], "stack": j["stack"]} for j in jobs],
           "inputs": [{"file": v["file"], "sha256": v["sha256"]} for v in reports.values()],
           "raw_files": len(M["raw_files"]), "raw_bytes": sum(v["bytes"] for v in M["raw_files"].values()),
           "live": bool(L), "settings": info["settings"],
           "check": {"values": res["checked"], "differences": len(res["diffs"]), "at": built,
                     "by": "obench.report.combinedcheck"}}
    if title:
        page = page.replace("<title>%s</title>" % _esc(info["title"]), "<title>%s</title>" % _esc(title), 1)
    note = ("<p><b>Independent check.</b> obench.report.combinedcheck, a second implementation that shares no code "
            "with the page's generator, recomputed every number on this page from the raw records listed below%s. "
            "It ran when the page was built, %s: %d values checked, %d differences.</p>") % (
        (" and the stacks' re-read of %s UTC (see <a href=\"#storage\">Checked again on the clusters</a>)" % when)
        if L else "", built.replace("T", " ").replace("Z", " UTC"), res["checked"], len(res["diffs"]))
    page = page.replace(CHECK_MARK, note)
    return page, man, kv, M, res


def _esc(s):
    import html
    return html.escape(s)


def write(campaigns, homes, out_dir, log=print, **kw) -> int:
    """Build, check, write. 0 when written; 2 when the check found a difference (nothing is written)."""
    page, man, kv, M, res = build(campaigns, homes, kw.pop("raw_dir", None) or os.path.join(out_dir, "raw"),
                                  log=log, **kw)
    if res["diffs"]:
        for d in res["diffs"][:50]:
            log("combined check: DIFF %s" % (d,))
        log("combined check: %d values checked, %d differ; nothing written" % (res["checked"], len(res["diffs"])))
        return 2
    os.makedirs(out_dir, exist_ok=True)
    for name, body in (("summary.html", page), ("summary.json", json.dumps(man, indent=1, sort_keys=True) + "\n"),
                       ("page-numbers.json", json.dumps(kv, indent=0) + "\n"),
                       ("model.json", json.dumps(M, separators=(",", ":"), sort_keys=True)),
                       ("check.json", json.dumps(res, indent=1, default=str) + "\n")):
        tmp = os.path.join(out_dir, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(out_dir, name))
    log("%s (%d numbers, check %d values, 0 differences)" % (os.path.join(out_dir, "summary.html"), len(kv),
                                                            res["checked"]))
    return 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --combined", description=__doc__.split("\n\n")[0])
    ap.add_argument("--combined", nargs="+", required=True, metavar="CAMPAIGN", help="campaign ids on this controller")
    ap.add_argument("--out", required=True)
    ap.add_argument("--bindings", help="the controller's bindings file: its home holds the campaign registry")
    ap.add_argument("--homes", nargs="*", default=[], metavar="C=HOME", help="campaign homes, instead of the registry")
    ap.add_argument("--raw", help="local copy of the runs prefix (default <out>/raw)")
    ap.add_argument("--no-fetch", action="store_true", help="read --raw only; download nothing")
    ap.add_argument("--bucket", help="the data bucket (default: data_bucket in each campaign's bindings)")
    ap.add_argument("--live", action="store_true", help="re-read every stack read-only and show it beside the runs")
    ap.add_argument("--live-file", help="use these re-read results (written by --live-only) instead of reading now")
    ap.add_argument("--live-only", metavar="F", help="only re-read the stacks and write the result to F")
    ap.add_argument("--title")
    ap.add_argument("--multi", "--three-way", dest="three_way", action="store_true",
                    help="D-454: every system of each stack (ClickHouse and one OpenSearch system per job: each group G "
                         "with its groups G-GEN, G-GEN8, ...); --three-way is the same option (D-418)")
    ap.add_argument("--publish", metavar="NAME", help="install it as <home>/www/summaries/NAME/ for Mission Control")
    ap.add_argument("--home", help="the controller's campaign home (with --publish; default the home of --bindings)")
    a = ap.parse_args(argv)
    homes = {}
    if a.bindings:
        homes.update(registry_homes(a.bindings))
    for h in a.homes:
        c, _, d = h.partition("=")
        homes[c] = d
    if a.publish and not NAME.match(a.publish):
        ap.error("--publish NAME: 1 to 40 of a-z 0-9 '-'")
    root = a.home
    if a.publish and not root:
        if not a.bindings:
            ap.error("--publish needs --home or --bindings")
        import yaml
        with open(a.bindings) as f:
            root = (yaml.safe_load(f) or {}).get("home")
    if a.three_way and (a.live or a.live_file or a.live_only):
        ap.error("--multi (--three-way): --live, --live-file and --live-only are not supported")
    if a.live_only:
        from . import live as live_mod
        jobs, _ = resolve(a.combined, homes, a.bucket)
        from . import collect
        raw = collect.Raw(a.raw or os.path.join(a.out, "raw"))
        if not a.no_fetch:
            for j in jobs:
                raw.fill(j["bucket"], j["stack"], j["run"])
        sto = [dict(j, sto_ident=collect.storage_identity(raw, j)) for j in jobs]
        L = live_mod.read_all(sto, homes)
        with open(a.live_only, "w") as f:
            json.dump(L, f, indent=1, sort_keys=True, default=str)
        print(a.live_only)
        return 0
    if a.three_way:
        from .three import write3
        rc = write3(a.combined, homes, a.out, raw_dir=a.raw, fetch=not a.no_fetch, title=a.title, bucket=a.bucket)
    else:
        rc = write(a.combined, homes, a.out, raw_dir=a.raw, fetch=not a.no_fetch, live=a.live,
                   live_file=a.live_file, title=a.title, bucket=a.bucket)
    if rc == 0 and a.publish:
        from ..summary import install
        print(install(a.out, root, a.publish))
    return rc


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0
"""Published reports: merged campaign reports, their round reports, the full report folders of quick runs with their
per-tier index and retention, and the report step's state."""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

from obench.campaign import status as cstatus
from obench.campaign import vocab

from .common import iso, read_json, run_number
from .redact import HASH_CTX, redact_report, refused


class ReportsMixin:
    @staticmethod
    def reports_of(js, sjob):
        """Per-tier counts of the merged reports the engine built for a partitioned job (the pages themselves are
        published by publish_full_reports)."""
        rep = (sjob or {}).get("reports") or js.get("reports") or {}
        return {tier: {"counts": r.get("counts"), "wall_s": r.get("wall_s"), "runs": len(r.get("runs") or [])}
                for tier, r in (rep.items() if isinstance(rep, dict) else []) if isinstance(r, dict)}

    MERGED_DIR = re.compile(r"^[A-Za-z0-9._-]{1,60}$")

    campaign_ids: tuple = ()      # every registered campaign id, set by MultiPublisher each cycle

    def merged_dirs(self, camp, st) -> list:
        """Built merged report directories (www/reports/<dir>/index.html + campaign-report.json, in the controller's
        www) that belong to this campaign: the directory is named after it (<campaign> or <campaign>-...), or a run
        it merges is on one of this campaign's stacks. A directory named after a registered campaign (the longest
        matching id) belongs to that campaign only, even when another campaign shares one of its stacks. Newest
        first."""
        cid = str(camp.get("campaign") or "")
        ids = set(self.campaign_ids) | {cid}
        root = Path(self.root_home) / "www" / "reports"
        mine = set((st.get("stacks") or {}).keys())
        out = []
        for d in sorted(root.glob("*/index.html")) if root.is_dir() else []:
            name = d.parent.name
            if not self.MERGED_DIR.match(name):
                continue
            owner = max((i for i in ids if i and (name == i or name.startswith(i + "-"))), key=len, default=None)
            if owner is not None and owner != cid:
                continue
            rep = read_json(d.parent / "campaign-report.json") or {}
            stacks = set()
            for r in rep.get("runs") or []:
                stacks.add(str(r.get("stack") or ""))
                m = re.search(r"/runs/([^/]+)/conductor/", str(r.get("path") or ""))
                if m:
                    stacks.add(m.group(1))
            if name == cid or name.startswith(cid + "-") or (stacks & mine):
                out.append({"dir": name, "built": iso(d.stat().st_mtime), "path": d.parent,
                            "runs": len(rep.get("runs") or []), "notes": sorted((rep.get("notes") or {}).keys())})
        return sorted(out, key=lambda x: (self.report_rank(cid, x["dir"]), x["built"]), reverse=True)

    # the campaign's own report names, best first: the final report with the latest overlay (D-84 secondary runs,
    # then the H-30 re-derived verdicts), the final report, then the partial reports the same way
    REPORT_ORDER = ("-d84", "-h30", "", "-partial-d84", "-partial-h30", "-partial")

    @classmethod
    def report_rank(cls, cid: str, name: str) -> int:
        """Higher is shown first; reports not named after the campaign rank lowest (then newest first)."""
        for k, suf in enumerate(cls.REPORT_ORDER):
            if name == cid + suf:
                return len(cls.REPORT_ORDER) - k
        return 0

    def publish_merged_reports(self, camp, st):
        """Publish each built merged report of the campaign (merged_dirs) as reports/<campaign>/merged-<dir>.html and
        .json, redacted like the run reports; the campaign header links the newest as "Merged report"."""
        errs, listing = [], []
        for x in self.merged_dirs(camp, st):
            ent = {"dir": x["dir"], "built": x["built"], "runs": x["runs"], "notes": x["notes"], "source": "built"}
            for ext, src, ctype in (("html", "index.html", "text/html; charset=utf-8"),
                                    ("json", "campaign-report.json", "application/json")):
                f = "merged-%s.%s" % (x["dir"], ext)
                try:
                    txt = self.redact_report((x["path"] / src).read_text())
                    if ext == "html":   # the round reports beside it are published under the merged report's name
                        txt = self.ROUND_HREF.sub(lambda m: 'href="merged-%s--%s' % (x["dir"], m.group(1)), txt)
                except OSError as e:
                    errs.append("merged report %s: %s" % (f, type(e).__name__))
                    continue
                if refused(txt):                 # 64-hex values: decided by redact_report
                    errs.append("merged report %s refused by the denylist" % f)
                    continue
                h = hashlib.sha256(txt.encode()).hexdigest()
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                if self._hash.get("report:" + f) != h:
                    self.write_atomic("reports/" + f[:-len(ext) - 1], txt, ext)
                    if self.bucket:
                        self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                                  Body=txt.encode(), ContentType=ctype, CacheControl="no-store",
                                                  ServerSideEncryption="AES256")
                    self._hash["report:" + f] = h
                ent[ext] = "reports/%s/%s" % (camp.get("campaign"), f)
            if ent.get("html"):
                ent["rounds"] = self.publish_round_reports(camp, x)
                listing.append(ent)
        camp["merged_reports"] = listing or None
        camp["merged_report"] = listing[0] if listing else None
        return errs

    ROUND_FILE = re.compile(r"^round-[A-Za-z0-9._-]{1,50}\.html$")

    ROUND_HREF = re.compile(r'href="(round-[A-Za-z0-9._-]{1,50}\.html)')

    def publish_round_reports(self, camp, x) -> list:
        """The round reports a merged report links (round-<run>.html beside its index.html), published as
        reports/<campaign>/merged-<dir>--round-<run>.html, redacted like every report."""
        out = []
        for p in sorted(x["path"].glob("round-*.html")):
            if not self.ROUND_FILE.match(p.name):
                continue
            f = "merged-%s--%s" % (x["dir"], p.name)
            if len(f) > 80:
                continue
            try:
                txt = self.redact_report(p.read_text())
            except OSError:
                continue
            if refused(txt):
                continue
            h = hashlib.sha256(txt.encode()).hexdigest()
            if self._hash.get("report:" + f) != h:
                (self.out / "reports").mkdir(parents=True, exist_ok=True)
                self.write_atomic("reports/" + f[:-5], txt, "html")
                if self.bucket:
                    self.home_s3().put_object(Bucket=self.bucket, Key="%sreports/%s" % (self.prefix, f),
                                              Body=txt.encode(), ContentType="text/html; charset=utf-8",
                                              CacheControl="no-store", ServerSideEncryption="AES256")
                self._hash["report:" + f] = h
            out.append("reports/%s/%s" % (camp.get("campaign"), f))
        return out

    # ---------------------------------------------------------------- full run reports (report/ folder per group)
    REPORT_KEEP = 5

    REPORT_FILES = re.compile(r"^[A-Za-z0-9._-]{1,80}\.(html|json|md)$")

    HASH_CTX = HASH_CTX
    redact_report = staticmethod(redact_report)

    def account_of_bucket(self, bucket):
        for k, a in (self.bind.get("accounts") or {}).items():
            if bucket in (a.get("data_bucket"), a.get("bucket")):
                return k
        return None

    def report_runs(self, js, sjob):
        """Finished runs of a partitioned job, newest first: {run, started, ended, parts:[{id, tier, stack,
        report_s3, exit, state}]}. The current run counts once its parts have archived reports."""
        runs = []
        cur = [p for p in ((sjob or {}).get("parts") or list((js.get("parts") or {}).values())) if isinstance(p, dict)]
        prev = (sjob or {}).get("previous_runs") or js.get("previous_runs") or []
        nums = [run_number(r.get("run")) for r in prev if run_number(r.get("run"))]
        if cur and js.get("run_started"):
            runs.append({"started": js["run_started"], "ended": js.get("ended") if js.get("phase") == "done" else None,
                         "parts": cur, "current": True, "n": run_number(((sjob or {}).get("report") or {}).get("run"))
                         or ((max(nums) + 1) if nums else None)})
        for r in prev:
            ps = r.get("parts") or {}
            runs.append({"started": r.get("started"), "ended": r.get("ended"), "n": run_number(r.get("run")),
                         "parts": list(ps.values()) if isinstance(ps, dict) else ps})
        out = []
        for r in runs:
            if not r.get("started"):
                continue
            r["run"] = vocab.run_id(r["started"])
            r["parts"] = [{k: p.get(k) for k in ("id", "tier", "stack", "report_s3", "exit", "state", "ended")}
                          for p in r["parts"] if p.get("report_s3") and p.get("state") in ("ended", "done")]
            if r["parts"]:
                out.append(r)
        out.sort(key=lambda r: r["started"], reverse=True)
        return out[:self.REPORT_KEEP]

    def put_report_file(self, key, body, ctype):
        (self.out / key).parent.mkdir(parents=True, exist_ok=True)
        (self.out / key).write_bytes(body)
        if self.bucket:
            self.home_s3().put_object(Bucket=self.bucket, Key=self.prefix + key, Body=body, ContentType=ctype,
                                      CacheControl="no-store", ServerSideEncryption="AES256")

    def republish_local(self, base) -> bool:
        """A group report this publisher already published (its redacted copy under out/) is published again from
        that copy when its source can no longer be read, for example a stack bucket in an account whose role was
        removed. A restart then keeps every report it showed before instead of reporting it as failed."""
        d = self.out / base
        if not (d / "index.html").is_file():
            return False
        files = [f for f in sorted(d.iterdir())
                 if f.is_file() and self.REPORT_FILES.match(f.name) and f.stat().st_size <= 5_000_000]
        bodies = []
        for f in files:
            txt = f.read_text(errors="replace")
            if refused(txt):
                return False
            bodies.append((f.name, txt.encode()))
        for name, body in bodies:
            ct = {"html": "text/html; charset=utf-8", "json": "application/json",
                  "md": "text/markdown; charset=utf-8"}[name.rsplit(".", 1)[1]]
            self.put_report_file(base + name, body, ct)
        return bool(bodies)

    def group_index(self, run, tier, groups):
        rows = "".join("<li><a href=\"%s/index.html\">%s</a> on stack %s (%s)</li>" % (
            g["id"], g["id"], g["stack"], g.get("exit") or g.get("state") or "-") for g in groups)
        return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>%s %s</title><style>body{font:13px "
                "system-ui,sans-serif;margin:16px}</style></head><body><h3>%s, tier %s</h3><p>The merged report for "
                "this tier is not available; the full report of each test group:</p><ul>%s</ul></body></html>" % (
                    run, tier, run, tier, rows)).encode()

    def publish_full_reports(self, camp, st, status):
        """Copy the full report/ folder of every finished group of the newest runs (redacted), write a per-tier
        index (the engine's merged report when it exists, else a list of the groups), drop runs past the newest 5,
        and list what exists in camp["report_runs"]."""
        errs, listing = [], []
        sjobs = {j["id"]: j for j in (status or {}).get("jobs") or []}
        for jid, js in (st.get("jobs") or {}).items():
            runs = self.report_runs(js, sjobs.get(jid))
            for r in runs:
                tiers = {}
                for p in r["parts"]:
                    gid = re.sub(r"[^a-z0-9-]", "", str(p.get("id") or "").lower())[:20] or "g"
                    tier = str(p.get("tier") or "-")
                    base = "reports/%s/%s/%s/" % (r["run"], tier, gid)
                    done_key = "rep:" + base
                    if not self._hash.get(done_key):
                        try:
                            b, _, k = p["report_s3"][5:].partition("/")
                            pre = k.rsplit("/", 1)[0] + "/"
                            s3 = self.session(self.account_of_bucket(b) or "a").client("s3")
                            n = 0
                            for o in s3.list_objects_v2(Bucket=b, Prefix=pre).get("Contents", []):
                                name = o["Key"][len(pre):]
                                if not self.REPORT_FILES.match(name) or o["Size"] > 5_000_000:
                                    continue
                                txt = self.redact_report(s3.get_object(Bucket=b, Key=o["Key"])["Body"].read()
                                                         .decode("utf-8", "replace"))
                                if refused(txt):
                                    errs.append("report %s%s refused by the denylist" % (base, name))
                                    continue
                                ct = {"html": "text/html; charset=utf-8", "json": "application/json",
                                      "md": "text/markdown; charset=utf-8"}[name.rsplit(".", 1)[1]]
                                self.put_report_file(base + name, txt.encode(), ct)
                                n += 1
                            if n or self.republish_local(base):
                                self._hash[done_key] = "1"
                        except Exception as e:  # noqa: BLE001  one report's read error never stops the others
                            if self.republish_local(base):
                                self._hash[done_key] = "1"
                            else:
                                errs.append("report %s: %s: %s" % (base, type(e).__name__, str(e)[:120]))
                    if self._hash.get(done_key):
                        tiers.setdefault(tier, {"groups": []})["groups"].append(
                            {"id": gid, "stack": p.get("stack"), "exit": p.get("exit"), "path": base + "index.html"})
                for tier, t in tiers.items():
                    key = "reports/%s/%s/index.html" % (r["run"], tier)
                    # the engine's merged full report of this run (runs/run-<n>/quick-<tier>/), or of the current
                    # run once the engine has finished it (quick-<tier>/)
                    mdir = self.status_path.parent / "runs" / ("run-%s" % r.get("n")) / ("quick-%s" % tier)
                    if not (mdir / "index.html").exists() and r.get("current") and r.get("ended"):
                        mdir = self.status_path.parent / ("quick-%s" % tier)
                    use_merged = r.get("n") is not None and (mdir / "index.html").exists()
                    if use_merged:
                        for f in sorted(mdir.iterdir()):
                            if f.name != "index.html" and self.REPORT_FILES.match(f.name) and f.stat().st_size < 5e6:
                                k2 = "reports/%s/%s/%s" % (r["run"], tier, f.name)
                                b2 = self.redact_report(f.read_text()).encode()
                                if self._hash.get("idx:" + k2) != hashlib.sha256(b2).hexdigest():
                                    self.put_report_file(k2, b2, "application/json" if f.suffix == ".json"
                                                         else "text/markdown; charset=utf-8")
                                    self._hash["idx:" + k2] = hashlib.sha256(b2).hexdigest()
                    body = (self.redact_report((mdir / "index.html").read_text()).encode() if use_merged
                            else self.group_index(r["run"], tier, t["groups"]))
                    if use_merged and refused(body.decode()):
                        errs.append("merged report %s refused by the denylist" % key)
                        body, use_merged = self.group_index(r["run"], tier, t["groups"]), False
                    h = hashlib.sha256(body).hexdigest()
                    if self._hash.get("idx:" + key) != h:
                        self.put_report_file(key, body, "text/html; charset=utf-8")
                        self._hash["idx:" + key] = h
                    t.update(index=key, merged=bool(use_merged))
                if tiers:
                    listing.append({"job": jid, "run": r["run"], "n": r.get("n"), "started": r["started"],
                                    "ended": r.get("ended"),
                                    "current": bool(r.get("current")), "tiers": tiers})
        listing.sort(key=lambda x: x["started"], reverse=True)
        keep = {x["run"] for x in listing}
        # retention: drop published runs that are no longer among the newest
        if self.bucket:
            try:
                self.drop_report_runs(self.home_s3(), keep)
            except Exception as e:  # noqa: BLE001
                errs.append("report retention: %s" % type(e).__name__)
        camp["report_runs"] = listing
        camp["report_status"] = self.report_status(st, status, listing)
        rs = camp["report_status"]
        if rs and rs.get("state") == "failed":
            camp.setdefault("alerts", []).append({"t": iso(), "job": rs["job"], "kind": "report_failed", "level": "alert",
                                                  "text": "report failed for %s: %s" % (rs["run"], rs.get("error"))})
        return errs

    def drop_report_runs(self, s3, keep):
        """Delete the published run folders reports/run-*/ that are not in `keep` (every object, in batches of
        1,000 keys, the delete_objects limit) and forget their cache entries (keys of exactly that folder)."""
        pre = self.prefix + "reports/"
        pg = s3.get_paginator("list_objects_v2")
        for page in pg.paginate(Bucket=self.bucket, Prefix=pre, Delimiter="/"):
            for cp in page.get("CommonPrefixes", []):
                name = cp["Prefix"][len(pre):].rstrip("/")
                if not name.startswith("run-") or name in keep:
                    continue
                keys = [o["Key"] for p2 in pg.paginate(Bucket=self.bucket, Prefix=cp["Prefix"])
                        for o in p2.get("Contents", [])]
                for i in range(0, len(keys), 1000):
                    s3.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                                  "Quiet": True})
                folder = "reports/%s/" % name
                for k in [k for k in self._hash if k.split(":", 1)[-1].startswith(folder)]:
                    self._hash.pop(k)

    REPORT_BUDGET_S = vocab.REPORT_BUDGET_S   # last group's end to a published report, when the engine names none

    def report_status(self, st, status, listing):
        """The report step of the newest run of a partitioned job: waiting for groups (N/M), building (engine step,
        or derived: groups ended, files not yet archived), publishing (archived, not yet published here), ready
        (every finished group's report and each tier index published), failed (engine error, or past the budget)."""
        sjobs = {j["id"]: j for j in (status or {}).get("jobs") or []}
        now = time.time()
        for jid, js in (st.get("jobs") or {}).items():
            sj = sjobs.get(jid) or {}
            parts = sj.get("parts") or js.get("parts")
            parts = list(parts.values()) if isinstance(parts, dict) else parts
            if not parts or not js.get("run_started"):
                continue
            run = vocab.run_id(js["run_started"])
            ended = [p for p in parts if p.get("state") in ("ended", "done") or p.get("ended")]
            out = {"job": jid, "run": run, "groups_done": len(ended), "groups": len(parts), "tiers": {}}
            eng = sj.get("report") or js.get("report") or {}
            if len(ended) < len(parts):
                if not ended:
                    return dict(out, state="tests running")
                return dict(out, state="waiting for groups",
                            text="waiting for groups (%d/%d finished)" % (len(ended), len(parts)))
            last = max(cstatus._ts(p.get("ended")) or 0 for p in ended)
            out["since"] = iso(last) if last else None
            pub = next((x for x in listing if x["run"] == run), None)
            want = {p.get("tier") for p in parts}
            published = {t: v for t, v in ((pub or {}).get("tiers") or {}).items()}
            if eng.get("state") in ("failed", "error") or eng.get("error"):
                return dict(out, state="failed", error=eng.get("error") or eng.get("state"), step=eng.get("step"))
            if pub and set(published) >= want and all(
                    len(v["groups"]) == sum(1 for p in parts if p.get("tier") == t) for t, v in published.items()):
                out["tiers"] = {t: {"index": v["index"], "merged": v.get("merged")} for t, v in published.items()}
                return dict(out, state="ready", ready_at=iso(), text="ready")
            archived = all(p.get("report_s3") for p in parts)
            el = now - last if last else 0
            budget = float(eng.get("budget_s") or self.REPORT_BUDGET_S)    # the engine's own report budget
            if el > budget:
                return dict(out, state="failed", elapsed_s=round(el),
                            error="no published report %d s after the last group ended (budget %d s)" % (
                                el, budget))
            if eng.get("state") in ("building", "merging", "rendering", "uploading"):
                return dict(out, state="building", step=eng.get("step") or eng.get("state"), elapsed_s=round(el),
                            source="engine")
            if not archived or eng.get("state") == "pending":
                return dict(out, state="building", elapsed_s=round(el), step=None,
                            source="derived: groups ended, reports not yet archived")
            return dict(out, state="publishing", elapsed_s=round(el), source="publisher",
                        text="publishing to the dashboard")
        return None

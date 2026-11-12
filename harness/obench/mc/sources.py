# SPDX-License-Identifier: Apache-2.0
"""The publisher's read-only sources: S3 (host sampler chunks, archived conductor folders, dataset manifests, unit
attempt folders) and CloudWatch (the OpenSearch domain's service metrics)."""
from __future__ import annotations

import datetime as dt
import glob
import json
import re
import time
from pathlib import Path

from obench.campaign import status as cstatus

from .common import HOSTS_EVERY_S, KEEP_S, RESULTS_EVERY_S, failure_text, read_json
from .unitview import log_tail, serial_summary, unit_headline, unit_parts


class SourcesMixin:
    # ---------------------------------------------------------------- AWS (read-only calls only)
    def session(self, acct_key):
        if acct_key not in self._sessions:
            import boto3
            prof = (self.bind.get("accounts", {}).get(acct_key) or {}).get("profile")
            self._sessions[acct_key] = boto3.Session(profile_name=prof, region_name=self.region)
        return self._sessions[acct_key]

    def home_s3(self):
        acct = (self.bind.get("controller") or {}).get("account") or next(iter(self.bind.get("accounts") or {"a": 0}))
        return self.session(acct).client("s3")

    # ---------------------------------------------------------------- ETA (obench.campaign.status.eta)
    def load_totals(self, run, acct, env, spec):
        """OpenSearch documents and ClickHouse rows of one round's load, from the tier's dataset manifest in S3."""
        if run in self._totals:
            return self._totals[run]
        ds = spec.get("dataset") or {}
        pfx = (ds.get("tiers") or {}).get(ds.get("tier"))
        tot = None
        if pfx:
            s3 = self.session(acct).client("s3")
            m = json.loads(s3.get_object(Bucket=env.get("data_bucket") or env["bucket"],
                                         Key=pfx.rstrip("/") + "/manifest.json")["Body"].read())
            r = m.get("rows") or {}
            # OpenSearch loads logs twice (the logs and qlogs layouts) and spans; ClickHouse logs and spans
            tot = {"os": 2 * int(r.get("logs", 0)) + int(r.get("spans", 0)),
                   "ch": int(r.get("logs", 0)) + int(r.get("spans", 0))}
        self._totals[run] = tot
        return tot

    def ch_rate(self):
        """ClickHouse rows/s at the frozen setting, from the sweep record: this campaign's own, else the controller
        home's (a campaign whose spec carries settings frozen by another campaign's sweep, D-83)."""
        homes = [self.home] + ([Path(self.root_home)] if Path(self.root_home) != self.home else [])
        for p in [x for h in homes for x in sorted(glob.glob(str(h / "stacks" / "*" / "sweep" / "sweep-ch.json")))]:
            d = read_json(p) or {}
            best = (d.get("setting") or {}).get("step") or d.get("best")
            for x in d.get("steps") or []:
                if x.get("step") == best and x.get("rows_per_s"):
                    return float(x["rows_per_s"])
        return 0.0

    def mirror_durations(self) -> dict:
        """(test, system) -> [seconds] of finished tier-M units in the controller's results mirror (other campaigns'
        archived rounds), read at most hourly, read-only."""
        if time.time() - getattr(self, "_mirror_at", 0) < self.TYPICAL_EVERY_S:
            return self._mirror_dur
        out = {}
        for lock in glob.glob(str(Path(self.root_home) / "results-mirror" / "*" / "runs" / "*" / "conductor" / "*" /
                                  "versions.lock.json")):
            run = Path(lock).parent
            if str(((read_json(lock) or {}).get("plan") or {}).get("tier")) != "M":
                continue
            for m in run.glob("r*-*/manifest.json"):
                d = read_json(m) or {}
                atts = d.get("attempts") or []
                a = next((x for x in atts if x.get("attempt") == d.get("current")), atts[-1] if atts else {})
                if a.get("status") != "done" or not a.get("started") or not a.get("ended"):
                    continue
                sec = cstatus._ts(a["ended"]) - cstatus._ts(a["started"])
                if sec > 0:
                    out.setdefault((a.get("test") or "-".join(m.parent.name.split("-")[1:-1]),
                                    a.get("system") or m.parent.name.rsplit("-", 1)[-1]), []).append(sec)
        self._mirror_dur, self._mirror_at = out, time.time()
        return out

    # ---------------------------------------------------------------- host sampler series (S3 only)
    def host_names(self, run, acct, env):
        c = self.hosts.get(run)
        if c and time.time() - c[0] < HOSTS_EVERY_S:
            return c[1]
        s3 = self.session(acct).client("s3")
        pre = "runs/%s/hostmon/" % run
        r = s3.list_objects_v2(Bucket=env["bucket"], Prefix=pre, Delimiter="/")
        names = sorted(x["Prefix"][len(pre):].rstrip("/") for x in r.get("CommonPrefixes", []))
        self.hosts[run] = (time.time(), names)
        return names

    def poll_host(self, run, acct, env, name):
        s3 = self.session(acct).client("s3")
        pre = "runs/%s/hostmon/%s/%s-" % (run, name, name)
        k = (run, name)
        start = self.last_key.get(k) or "%s%d" % (pre, int(time.time() - 600))
        keys, tok = [], None
        while True:
            kw = {"Bucket": env["bucket"], "Prefix": pre, "StartAfter": start, "MaxKeys": 1000}
            if tok:
                kw = {"Bucket": env["bucket"], "Prefix": pre, "ContinuationToken": tok, "MaxKeys": 1000}
            r = s3.list_objects_v2(**kw)
            keys += [x["Key"] for x in r.get("Contents", [])]
            tok = r.get("NextContinuationToken")
            if not tok:
                break
        if not keys:
            return
        newest = sorted(keys)[-1]
        self.last_key[k] = newest
        body = s3.get_object(Bucket=env["bucket"], Key=newest)["Body"].read().decode()
        rows = [json.loads(x) for x in body.splitlines() if x.strip()]
        if not rows:
            return
        self.add_point(k, rows)

    def add_point(self, k, rows):
        def mean(f):
            v = [f(r) for r in rows]
            v = [x for x in v if x is not None]
            return round(sum(v) / len(v), 3) if v else None

        def sumkeys(r, pat):
            return sum(v for kk, v in r.items() if re.match(pat, kk) and isinstance(v, (int, float)))

        pt = {"t": int(rows[-1].get("t", time.time())),
              "cpu_pct": mean(lambda r: r.get("cpu_pct")),
              "iowait_pct": mean(lambda r: r.get("iowait_pct")),
              "mem_used_pct": mean(lambda r: (100.0 * (1 - r["mem_MemAvailable_kb"] / r["mem_MemTotal_kb"]))
                                   if r.get("mem_MemTotal_kb") else None),
              "disk_r_bps": mean(lambda r: sumkeys(r, r"disk_.*_r_bps$")),
              "disk_w_bps": mean(lambda r: sumkeys(r, r"disk_.*_w_bps$")),
              "net_rx_bps": mean(lambda r: sumkeys(r, r"net_.*_rx_bps$")),
              "net_tx_bps": mean(lambda r: sumkeys(r, r"net_.*_tx_bps$"))}
        s = self.series.setdefault(k, [])
        if s and s[-1]["t"] >= pt["t"]:
            return
        s.append(pt)
        cut = time.time() - KEEP_S
        while s and s[0]["t"] < cut:
            s.pop(0)

    # ---------------------------------------------------------------- OpenSearch domain service metrics
    METRICS = (("CPUUtilization", "Maximum"), ("JVMMemoryPressure", "Maximum"), ("SearchableDocuments", "Maximum"),
               ("IndexingRate", "Average"), ("FreeStorageSpace", "Minimum"), ("ThreadpoolWriteQueue", "Maximum"),
               ("ThreadpoolWriteRejected", "Maximum"))

    def poll_domain(self, run, acct, env):
        dom = (env.get("os") or {}).get("domain")
        acct_id = (self.bind.get("accounts", {}).get(acct) or {}).get("account_id")
        if not dom or not acct_id:
            return
        cw = self.session(acct).client("cloudwatch")
        have = self.domain.setdefault(run, {})
        end = time.time()
        last = max([v[-1][0] for v in have.values() if v] or [end - KEEP_S])
        start = max(end - KEEP_S, last - 300)
        q = [{"Id": "m%d" % i, "MetricStat": {"Metric": {"Namespace": "AWS/ES", "MetricName": m, "Dimensions": [
            {"Name": "DomainName", "Value": dom}, {"Name": "ClientId", "Value": str(acct_id)}]},
            "Period": 60, "Stat": stat}} for i, (m, stat) in enumerate(self.METRICS)]
        r = cw.get_metric_data(MetricDataQueries=q, StartTime=dt.datetime.fromtimestamp(start, dt.timezone.utc),
                               EndTime=dt.datetime.fromtimestamp(end, dt.timezone.utc), ScanBy="TimestampAscending")
        for res in r.get("MetricDataResults", []):
            m = self.METRICS[int(res["Id"][1:])][0]
            cur = {p[0]: p[1] for p in have.get(m, [])}
            for t, v in zip(res.get("Timestamps", []), res.get("Values", [])):
                cur[int(t.timestamp())] = round(v, 3)
            have[m] = sorted([t, v] for t, v in cur.items() if t >= end - KEEP_S)

    # ---------------------------------------------------------------- archived results (S3 only)
    def poll_results(self, run, acct, env, st):
        c = self.results.setdefault(run, {"at": 0, "units": {}, "etags": {}, "states": {}, "crun": {}, "runs": {}})
        if time.time() - c["at"] < RESULTS_EVERY_S:
            return
        c["at"] = time.time()
        s3 = self.session(acct).client("s3")
        bucket = env.get("data_bucket") or env["bucket"]
        pairs, runs = [], {}
        for jid, js in (st.get("jobs") or {}).items():
            for cr, label, extra in self.job_cruns(jid, js, self.bind):
                if (extra.get("stack_run") or js.get("run")) != run:
                    continue
                pairs.append((jid, cr))
                runs[cr] = dict(extra, job=jid, label=label)
        c["crun"] = {}
        for jid, cr in pairs:
            c["crun"].setdefault(jid, []).append(cr)
        c["runs"] = runs
        for jid, cr in pairs:
            pre = "runs/%s/conductor/%s/" % (run, cr)
            pg = s3.get_paginator("list_objects_v2")
            for page in pg.paginate(Bucket=bucket, Prefix=pre):
                for o in page.get("Contents", []):
                    key = o["Key"]
                    if key == pre + "events.jsonl":
                        if c["etags"].get(key) != o["ETag"]:
                            c["etags"][key] = o["ETag"]
                            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8", "replace")
                            evs = []
                            for ln in body.splitlines():
                                try:
                                    evs.append(json.loads(ln))
                                except ValueError:
                                    pass
                            c.setdefault("events", {})[cr] = evs
                        continue
                    if key == pre + "state.json":
                        if c["etags"].get(key) != o["ETag"]:
                            c["etags"][key] = o["ETag"]
                            try:
                                c["states"][cr] = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                            except ValueError:
                                pass
                        continue
                    parts = unit_parts(key)
                    if not parts or c["etags"].get(key) == o["ETag"]:
                        mm = re.search(r"/(r\d+-[A-Z][A-Z0-9-]*-(?:os|ch|both))/manifest\.json$", key)
                        if mm and c["etags"].get(key) != o["ETag"]:
                            # the unit's attempt list: earlier attempts a rerun replaced, with the reason
                            c["etags"][key] = o["ETag"]
                            try:
                                man = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                                c.setdefault("replaced", {})[(cr, mm.group(1))] = [
                                    {"attempt": "a%s" % a.get("attempt"), "status": a.get("status"),
                                     "reason": str((a.get("superseded") or {}).get("reason") or "")[:300],
                                     "at": (a.get("superseded") or {}).get("at")}
                                    for a in man.get("attempts") or [] if isinstance(a, dict) and a.get("superseded")]
                            except (ValueError, AttributeError):
                                pass
                        continue
                    c["etags"][key] = o["ETag"]
                    try:
                        res = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                    except ValueError:
                        continue
                    rnd, test, side, attempt = parts
                    u = {"job": jid, "crun": cr, "round": rnd, "test": test, "side": side, "attempt": attempt,
                         "status": res.get("status"), "at": o["LastModified"].strftime("%Y-%m-%dT%H:%M:%SZ")}
                    if failure_text(res.get("error")):
                        u["error"] = str(res["error"])[:300]
                    idn = res.get("identity") if isinstance(res, dict) else None
                    if isinstance(idn, dict) and not all(idn.values()):
                        u["detail"] = "row identity failed on %s" % ", ".join(sorted(k for k, v in idn.items() if not v))
                    q = serial_summary(res)
                    if q:
                        u["queries"] = q
                    hl = unit_headline(test, res)
                    if hl:
                        u["headline"] = hl[:400]
                    rq = res.get("queries") if isinstance(res, dict) else None
                    if isinstance(rq, dict):
                        u["query_ids"] = sorted(rq)          # every query the unit's result has, timed or not
                    if test == "TC-VAL-01":
                        u["validation"] = {k: res.get(k) for k in ("counts", "excluded", "queries")}
                    if test == "TC-ING-01":
                        u["ingest"] = {k: res.get(k) for k in ("rows", "rows_per_s", "seconds", "identity",
                                                               "loader_setting", "status")}
                        u["ingest"]["targets"] = {t: {x: v.get(x) for x in ("rows", "rows_per_s", "seconds",
                                                                           "errors", "rejected", "conc")}
                                                  for t, v in (res.get("targets") or {}).items()}
                    c["units"][key] = u

    def _fold(self, s3, bucket, prefix, every):
        """state.json and events.jsonl of an archived conductor folder, cached (re-read after `every` seconds)."""
        k = (bucket, prefix)
        c = self._fails.setdefault("folders", {}).get(k)
        if c and time.time() - c["at"] < every:
            return c
        c = {"at": time.time(), "state": None, "events": []}
        try:
            c["state"] = json.loads(s3.get_object(Bucket=bucket, Key=prefix + "state.json")["Body"].read())
        except Exception:  # noqa: BLE001  a folder without a state file (not archived yet) has no record
            pass
        try:
            body = s3.get_object(Bucket=bucket, Key=prefix + "events.jsonl")["Body"].read().decode("utf-8", "replace")
            for ln in body.splitlines():
                try:
                    c["events"].append(json.loads(ln))
                except ValueError:
                    pass
        except Exception:  # noqa: BLE001
            pass
        self._fails["folders"][k] = c
        return c

    def _unit_detail(self, s3, bucket, adir, every):
        """result.json, gates.json, manifest.json and the logs of one unit attempt folder (top level only)."""
        k = (bucket, adir)
        c = self._fails.setdefault("units", {}).get(k)
        if c and time.time() - c["at"] < every:
            return c
        objs = {}
        try:
            for o in s3.list_objects_v2(Bucket=bucket, Prefix=adir, Delimiter="/").get("Contents", []):
                objs[o["Key"][len(adir):]] = o
        except Exception:  # noqa: BLE001
            objs = {}
        if c and c.get("etags") == {n: o.get("ETag") for n, o in objs.items()}:
            c["at"] = time.time()
            return c
        c = {"at": time.time(), "etags": {n: o.get("ETag") for n, o in objs.items()}, "files": sorted(objs)}

        def get(name, as_json=True, cap=262144):
            o = objs.get(name)
            if not o or (o.get("Size") or 0) > cap:
                return None
            try:
                b = s3.get_object(Bucket=bucket, Key=adir + name)["Body"].read()
                return json.loads(b) if as_json else b.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return None
        c["result"], c["gates"], c["manifest"] = get("result.json"), get("gates.json"), get("manifest.json")
        logs = []
        for n in sorted(objs):
            if n.endswith(".log"):
                t = get(n, as_json=False)
                if t:
                    logs += ["[%s] %s" % (n, x) for x in log_tail(t)]
        c["log"] = logs
        self._fails["units"][k] = c
        return c

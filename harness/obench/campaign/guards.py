# SPDX-License-Identifier: Apache-2.0
"""Campaign engine guards (Engine methods): the account's AZ ids and the pre-run checks of a stack."""
from __future__ import annotations

from .helpers import iso, parse_iso


class GuardsMixin:
    # ------------------------------------------------------------------ guards
    def az_ids(self, acct_key: str) -> dict:
        if acct_key not in self._az_cache:
            d = self.aws(acct_key).must("ec2", "describe-availability-zones")
            self._az_cache[acct_key] = {z["ZoneName"]: z["ZoneId"] for z in d.get("AvailabilityZones", [])}
        return self._az_cache[acct_key]

    def guards(self, acct_key: str, env: dict, window_end: float | None) -> dict:
        exp = self.spec.doc.get("pins") or {}
        aws = self.aws(acct_key)
        problems, warn = [], []
        # failed describe calls raise (AwsUnknown) instead of reading as "no instances": a guard never decides on an
        # unknown answer; the engine records the error and polls again
        d = aws.must("ec2", "describe-instances", "--instance-ids", *env["resources"]["instances"])
        insts = [i for r in d.get("Reservations", []) for i in r["Instances"]]
        azmap = self.az_ids(acct_key)
        want_types = {h["instance_id"]: h.get("instance_type") for h in env["ch"]["hosts"] + env["clients"]}
        spec_types = {"ch": env["ch"]["instance_type"], "client": env["client_spec"]["instance_type"]}
        for i in insts:
            az = azmap.get(i["Placement"]["AvailabilityZone"])
            if exp.get("az_id") and az != exp["az_id"]:
                problems.append("%s in %s, not %s" % (i["InstanceId"], az, exp["az_id"]))
            if i["InstanceId"] in want_types and want_types[i["InstanceId"]] and \
                    i["InstanceType"] != want_types[i["InstanceId"]]:
                problems.append("%s is %s" % (i["InstanceId"], i["InstanceType"]))
            if i["State"]["Name"] not in ("running",):
                problems.append("%s is %s" % (i["InstanceId"], i["State"]["Name"]))
        if len(insts) != len(env["resources"]["instances"]):
            problems.append("instances: %d of %d found" % (len(insts), len(env["resources"]["instances"])))
        if exp.get("ch_tag") and env["ch"].get("tag") != exp["ch_tag"]:
            problems.append("CH tag %s, not %s" % (env["ch"].get("tag"), exp["ch_tag"]))
        for k, t in spec_types.items():
            if exp.get("types", {}).get(k) and t != exp["types"][k]:
                problems.append("%s type %s, not %s" % (k, t, exp["types"][k]))
        dd = aws.must("opensearch", "describe-domain", "--domain-name", env["os"]["domain"])
        ds = dd.get("DomainStatus") or {}
        sso = ds.get("ServiceSoftwareOptions") or {}
        cc = ds.get("ClusterConfig") or {}
        if exp.get("os_service_software") and sso.get("CurrentVersion") and \
                sso["CurrentVersion"] != exp["os_service_software"]:
            problems.append("G-01: ServiceSoftwareVersion %s, not %s" % (sso["CurrentVersion"],
                                                                         exp["os_service_software"]))
        if exp.get("types", {}).get("os") and cc.get("InstanceType") and cc["InstanceType"] != exp["types"]["os"]:
            problems.append("domain type %s" % cc.get("InstanceType"))
        sub_az = None
        try:
            subs = (ds.get("VPCOptions") or {}).get("AvailabilityZones") or []
            sub_az = [azmap.get(z) for z in subs]
            if exp.get("az_id") and sub_az and any(z != exp["az_id"] for z in sub_az):
                problems.append("domain AZ %s" % sub_az)
        except Exception:  # noqa: BLE001
            pass
        update_in_window = False
        if sso.get("UpdateAvailable"):
            warn.append("service update available: %s" % sso.get("NewVersion"))
            aud = sso.get("AutomatedUpdateDate")
            try:
                t = parse_iso(str(aud)) if aud else 0
            except ValueError:
                t = 0
            if t > 86400 and (window_end is None or t <= window_end):
                update_in_window = True
                problems.append("service update %s scheduled %s inside the job window" % (sso.get("NewVersion"),
                                                                                          aud))
        return {"at": iso(), "ok": not problems, "problems": problems, "warnings": warn,
                "service_software": {k: sso.get(k) for k in ("CurrentVersion", "NewVersion", "UpdateAvailable",
                                                             "AutomatedUpdateDate", "OptionalDeployment",
                                                             "UpdateStatus", "Cancellable")},
                "domain_processing": ds.get("Processing"), "domain_az_ids": sub_az,
                "update_in_window": update_in_window, "instances": len(insts)}

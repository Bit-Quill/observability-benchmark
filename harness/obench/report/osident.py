# SPDX-License-Identifier: Apache-2.0
"""D-188: the identity of the systems a round measured, printed in full in every report.

For the OpenSearch side: the endpoint URL, the domain ARN with where it came from, the version `GET /` answered, the
declared or deployed topology (data nodes, dedicated cluster-manager nodes) and the AZ ID with how it was chosen; for
ClickHouse: the version and git hash every node answered (G-01).

The domain ARN, in this order:

1. `os.domain_arn` of the run's env: the operator gave it (bindings `os.domain_arn`, from the `--os-external` file);
2. for a domain of the stack: the ARN `describe-domain` returned, recorded by G-01 (`os_identity.arn`) or the live
   capture (`os-indices.json`), with its account (a run recorded before D-191 has `<account>` there, filled from
   the run's env.json where the report build can read it, obench.redact.fills);
3. for an external domain: derived from the `cluster_name` the domain answered (`<account>:<domain name>`, recorded
   by G-01 as `os_identity.cluster_name`, else read from the run's cluster health records) and the run's region,
   `arn:aws:es:<region>:<account>:domain/<name>`, labelled "derived from the domain's cluster name";
4. else "not known". An ARN is never made up.

D-191: every ARN and account id is printed as recorded (D-188's exception for this ARN is now the rule); `protect` and
`restore` are kept for callers and change nothing an account scrub would.
"""
from __future__ import annotations

import glob
import json
import os
import re
from html import escape

OPEN, CLOSE = "<!--obench:os-identity-->", "<!--/obench:os-identity-->"
ES_ARN = re.compile(r"arn:aws(?:-cn|-us-gov)?:es:[a-z]{2}(?:-[a-z]+)+-\d:(?:\d{12}|<account>):domain/"
                    r"[a-z][a-z0-9-]{2,27}")
_CLUSTER = re.compile(r"(\d{12}):([a-z][a-z0-9-]{2,27})")
_ENDPOINT = re.compile(r"https://(?:search|vpc)-([a-z][a-z0-9-]{2,27})-[a-z0-9]{26}\.")
NOT_KNOWN = "not known"
SRC_GIVEN = "given by the operator"
SRC_DESCRIBE = "describe-domain (the benchmark's own account)"
SRC_DERIVED = "derived from the domain's cluster name"
NOTE = ('<p class="note">The systems this round measured, as the run recorded them: the OpenSearch endpoint and '
        'domain ARN in full (D-188), the versions both systems answered (G-01), the topology and the AZ ID of the '
        'stack. No credentials are recorded or shown.</p>')


# D-242: how the stack's AZ was chosen is a note written into the deploy configuration (the campaign spec's
# pins.az_choice, copied to env.json os.az_choice); the run records no probe reading behind it
AZ_NOTE = "how it was chosen, as the deploy configuration notes it (not a measurement this run recorded): "


def _rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def partition(region: str) -> str:
    r = str(region or "")
    return "aws-cn" if r.startswith("cn-") else "aws-us-gov" if r.startswith("us-gov-") else "aws"


def derive_arn(region, cluster_name) -> str | None:
    """arn:<partition>:es:<region>:<account>:domain/<name> from a cluster name `<account>:<name>`, else None."""
    m = _CLUSTER.fullmatch(str(cluster_name or ""))
    if not (m and re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", str(region or ""))):
        return None
    return "arn:%s:es:%s:%s:domain/%s" % (partition(region), region, m.group(1), m.group(2))


def domain_of_endpoint(endpoint) -> str | None:
    m = _ENDPOINT.match(str(endpoint or ""))
    return m.group(1) if m else None


def _g01(run_path) -> dict:
    """The newest G-01 record of the run's OpenSearch COMPAT unit, else the baseline's."""
    for pat in ("*-COMPAT-os/a*/compat/g01.json", "compat/g01.json"):
        for p in sorted(glob.glob(os.path.join(run_path, pat)), reverse=True):
            r = _rj(p)
            if isinstance(r, dict):
                return r
    return {}


def _walk_cluster_names(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "cluster_name" and isinstance(v, str):
                out.append(v)
            else:
                _walk_cluster_names(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_cluster_names(v, out)


def cluster_names(run_path) -> list:
    """Every `<account>:<name>` cluster name the run recorded from the domain: G-01's `os_identity`, then the cluster
    health answers of its OpenSearch units (small JSON records only), in that order, without repeats."""
    out = []
    ident = (_g01(run_path).get("os_identity") or {})
    if ident.get("cluster_name"):
        out.append(str(ident["cluster_name"]))
    for pat in ("*-os/a*/health-*.json", "*-os/a*/compat/template-retest.json", "*-both/a*/health-*.json"):
        for p in sorted(glob.glob(os.path.join(run_path, pat))):
            if os.path.getsize(p) < 2_000_000:
                _walk_cluster_names(_rj(p), out)
    seen, res = set(), []
    for c in out:
        if _CLUSTER.fullmatch(c) and c not in seen:
            seen.add(c)
            res.append(c)
    return res


def identity(run_path, env: dict, vers: dict | None = None) -> dict:
    """The identity record of one round run (see the module text)."""
    o, c = (env or {}).get("os") or {}, (env or {}).get("ch") or {}
    vers = vers or {}
    region = (env or {}).get("region")
    ext = bool(o.get("external"))
    endpoint = o.get("endpoint")
    g = _g01(run_path)
    gi = g.get("os_identity") or {}
    name = domain_of_endpoint(endpoint) or o.get("domain")
    arn, src = None, None
    if o.get("domain_arn") and ES_ARN.fullmatch(str(o["domain_arn"])):
        arn, src = str(o["domain_arn"]), SRC_GIVEN
    elif not ext:
        cand = gi.get("arn")                    # G-01's describe-domain, else the live capture's
        if not cand:
            for p in sorted(glob.glob(os.path.join(run_path, "*-TC-ING-01-os/a*/os-indices.json")), reverse=True):
                cand = ((_rj(p) or {}).get("domain") or {}).get("arn")
                if cand:
                    break
        if cand and ES_ARN.fullmatch(str(cand)):
            arn, src = str(cand), SRC_DESCRIBE
    else:
        for cn in cluster_names(run_path):
            if name and cn.split(":", 1)[1] != name:
                continue
            arn = derive_arn(region, cn)
            if arn:
                src = SRC_DERIVED
                name = name or cn.split(":", 1)[1]
                break
    ms = o.get("masters") or {}
    data = "%s x %s" % (o.get("count"), o.get("instance_type")) if o.get("instance_type") else "n/a"
    masters = ("%s x %s dedicated cluster-manager nodes" % (ms.get("count"), ms.get("instance_type")) if ms else
               "none: the data nodes are cluster-manager eligible" if o.get("instance_type") else "n/a")
    out = {"system": o.get("label") or "OS-OPT", "external": ext, "endpoint": endpoint, "region": region,
            "domain_name": name, "arn": arn, "arn_source": src,
            "os_version": vers.get("os_version_number"), "os_build": vers.get("os_build_hash"),
            "os_engine_version": vers.get("os_engine_version"),
            # D-271: the build GET / answered (G-01 records the date and Lucene version from D-271 on)
            "os_build_date": vers.get("os_build_date"), "os_lucene_version": vers.get("os_lucene_version"),
            "data_nodes": data, "masters": masters,
            "topology_source": "declared by the domain owner, not verified" if ext else "deployed by the stack",
            "az_id": (env or {}).get("az_id"), "az_choice": o.get("az_choice") or (env or {}).get("az_choice"),
            "ch_versions": vers.get("ch_versions") or ([str(c["version"])] if c.get("version") else []),
            "ch_git_hashes": vers.get("ch_git_hashes") or []}
    out["domain_config"], out["domain_config_source"] = domain_config(run_path, o, gi)        # D-275
    hc = health_nodes(run_path)          # D-219: the node counts the run's own cluster health reads gave
    if hc:
        out["health"] = hc
    nr = nodes_read(gi.get("nodes"))
    if nr:                    # D-205: only a run that read the domain's nodes (an external domain, from D-205 on)
        out["nodes_read"] = nr
    return out


SRC_CFG_G01 = "describe-domain at G-01 (compat/g01.json os_identity.config)"
SRC_CFG_DEPLOY = "describe-domain when the stack's domain was ready (env.json os.domain_config)"
SRC_CFG_LOAD = ("describe-domain after the load (os-indices.json domain; a run before D-275 records no engine mode "
                "or use case)")
SRC_CFG_DECLARED = "declared by the owner, not verified"


def domain_config(run_path, o: dict, gi: dict) -> tuple:
    """D-275: (text, source) of the domain configuration: G-01's describe-domain, else the deploy's, else the
    capture after the load; an external domain's is its owner's declaration; (None, None) when nothing is recorded."""
    from ..qualify.osinfo import config_text
    if o.get("external"):
        dec = o.get("declared") or {}
        return ("; ".join("%s %s" % (str(k).replace("_", " "), v) for k, v in dec.items()) or "nothing declared",
                SRC_CFG_DECLARED)
    if isinstance(gi.get("config"), dict) and gi["config"]:
        c, dep = dict(gi["config"]), o.get("domain_config") if isinstance(o.get("domain_config"), dict) else {}
        # D-281: G-01's describe-domain answer can lack the engine mode and use case (an SDK that does not know the
        # fields drops them); the deploy's reading of the same domain names them, and the row says where each is from
        fill = [k for k in ("engine_mode", "use_case") if not c.get(k) and dep.get(k)]
        if fill:
            c.update({k: dep[k] for k in fill})
            return config_text(c), "%s; %s from %s: G-01's answer lacks %s" % (
                SRC_CFG_G01, " and ".join(k.replace("_", " ") for k in fill), SRC_CFG_DEPLOY,
                "them" if len(fill) > 1 else "it")
        return config_text(c), SRC_CFG_G01
    if isinstance(o.get("domain_config"), dict) and o["domain_config"]:
        return config_text(o["domain_config"]), SRC_CFG_DEPLOY
    for p in sorted(glob.glob(os.path.join(str(run_path or ""), "*-TC-ING-01-os/a*/os-indices.json")), reverse=True):
        d = (_rj(p) or {}).get("domain") or {}
        if d.get("arn") or d.get("engine_version"):
            return config_text(d), SRC_CFG_LOAD
    return None, None


def health_text(h: dict) -> str:
    """D-219, D-227: "6 nodes, 3 data, 3 not data, in all 20 health reads of 10 units (G-04), all agree"; the reads
    give node and data-node counts only, not what a non-data node is."""
    n, d = h.get("nodes") or [], h.get("data_nodes") or []
    if len(n) == 1 and len(d) == 1:
        return "%s, in all %d health reads of %d units (G-04), all agree" % (
            ("%d nodes, all data" % n[0]) if n[0] == d[0] else "%d nodes, %d data, %d not data" % (n[0], d[0], n[0] - d[0]),
            h.get("reads") or 0, h.get("units") or 0)
    return "nodes %s, data nodes %s over %d health reads (G-04): they changed during the run" % (
        "/".join(str(x) for x in n), "/".join(str(x) for x in d), h.get("reads") or 0)


def health_nodes(run_path) -> dict | None:
    """D-219, D-227: what the run's own OpenSearch cluster health reads say about the nodes (G-04
    health-before/after.json of every OpenSearch unit, health-before/after-os.json of the units of both systems, the
    answer checks among them): {reads, units, nodes, data_nodes} (the distinct values seen), or None without one."""
    seen, units = [], set()
    rp = str(run_path or "")
    paths = sorted(glob.glob(os.path.join(rp, "r*-*-os", "a*", "health-*.json")) +
                   glob.glob(os.path.join(rp, "r*-*-both", "a*", "health-*-os.json")))
    for p in paths:
        d = _rj(p)
        h = d.get("health") if isinstance(d, dict) else None
        if isinstance(h, dict) and isinstance(h.get("number_of_nodes"), int) and isinstance(h.get("number_of_data_nodes"), int):
            seen.append((h["number_of_nodes"], h["number_of_data_nodes"]))
            units.add(os.path.relpath(p, rp).split(os.sep)[0])
    if not seen:
        return None
    return {"reads": len(seen), "units": len(units), "nodes": sorted({a for a, _ in seen}),
            "data_nodes": sorted({b for _, b in seen})}


def nodes_read(rec) -> dict | None:
    """D-205: what G-01 read of an external domain's nodes, summarised: {read_at, count, roles (role -> nodes),
    heap_max (distinct values), version (distinct), text}, or None when the run read none."""
    if not isinstance(rec, dict) or not rec.get("read_at"):
        return None
    ns = [n for n in rec.get("nodes") or [] if isinstance(n, dict)]
    if not ns:
        return {"read_at": rec["read_at"], "count": None, "roles": {}, "heap_max": [], "version": [],
                "text": "the domain did not answer _cat/nodes (HTTP %s%s)" % (
                    rec.get("status"), ", %s" % rec["error"] if rec.get("error") else "")}
    roles = {}
    for n in ns:
        for r in n.get("roles") or []:
            roles[r] = roles.get(r, 0) + 1
    heap = sorted({str(n.get("heap_max")) for n in ns if n.get("heap_max")})
    ver = sorted({str(n.get("version")) for n in ns if n.get("version")})
    kinds = {}
    for n in ns:
        k = "+".join(sorted(n.get("roles") or [])) or "no role"
        kinds[k] = kinds.get(k, 0) + 1
    text = "%d nodes: %s; heap max %s; version %s" % (len(ns), ", ".join("%d %s" % (v, k) for k, v in sorted(
        kinds.items())), "/".join(heap) or "n/a", "/".join(ver) or "n/a")
    return {"read_at": rec["read_at"], "count": len(ns), "roles": dict(sorted(roles.items())), "heap_max": heap,
            "version": ver, "text": text}


def build_text(i: dict) -> str:
    """D-271: "build date 2026-11-19T00:50:06Z, build hash unknown, Lucene 10.5.1"; a value G-01 did not record (a run
    before D-271 has no build date or Lucene version) reads "not recorded"."""
    nr = "not recorded"
    return "build date %s, build hash %s, Lucene %s" % (i.get("os_build_date") or nr, i.get("os_build") or nr,
                                                         i.get("os_lucene_version") or nr)


def rows(ident: dict) -> list:
    i = ident or {}
    arn = ("<code>%s</code>" % escape(i["arn"]) if i.get("arn") else NOT_KNOWN)
    return [["OpenSearch system", escape(str(i.get("system")))],
            ["OpenSearch endpoint", "<code>%s</code>" % escape(i["endpoint"]) if i.get("endpoint") else NOT_KNOWN],
            ["OpenSearch domain ARN", arn],
            ["domain ARN source", escape(str(i.get("arn_source") or NOT_KNOWN))],
            ["OpenSearch version", "%s (GET / version.number)%s" % (
                escape(str(i.get("os_version") or "n/a")),
                ", build %s" % escape(str(i["os_build"])[:12]) if i.get("os_build") else "")],
            ["OpenSearch build (GET /)", escape(build_text(i))],
            ["OpenSearch domain configuration", "%s (%s)" % (escape(str(i.get("domain_config") or "not recorded")),
                                                              escape(str(i.get("domain_config_source") or
                                                                         "a run before D-275")))],
            ["OpenSearch topology", "%s data nodes; %s (%s)" % (escape(str(i.get("data_nodes"))),
                                                               escape(str(i.get("masters"))),
                                                               escape(str(i.get("topology_source"))))],
            *([["OpenSearch nodes, read from the domain at %s" % escape(str(i["nodes_read"].get("read_at"))),
                escape(str(i["nodes_read"].get("text"))) + " (GET _cat/nodes; the instance type is as the owner "
                "declared it)"]] if i.get("nodes_read") else []),
            *([["OpenSearch nodes in the run's cluster health", escape(health_text(i["health"]))]]
              if i.get("health") else []),
            ["region / AZ ID of the stack", "%s / %s; %s" % (
                escape(str(i.get("region") or "n/a")), escape(str(i.get("az_id") or "n/a")),
                # D-242: the choice is the deploy configuration's note (env.json os.az_choice), no measurement of the run
                escape(AZ_NOTE + str(i["az_choice"]) if i.get("az_choice") else "how it was chosen is not recorded in this run"))],
            ["ClickHouse version", "%s%s" % (escape(", ".join(i.get("ch_versions") or ["n/a"])), (
                " (git %s)" % escape(", ".join(h[:12] for h in i["ch_git_hashes"]))) if i.get("ch_git_hashes") else "")]]


def _kv(rs) -> str:
    return '<table class="kv">%s</table>' % "".join("<tr><th>%s</th><td>%s</td></tr>" % (a, b) for a, b in rs)


def html(idents: dict, title: str = "<h3>Identity</h3>") -> str:
    """The identity block of one or more round runs ({run id: identity}), between OPEN and CLOSE."""
    if not idents:
        return ""
    many = len(idents) > 1
    body = "".join(("<h4>%s</h4>" % escape(str(rid)) if many else "") + _kv(rows(i)) for rid, i in idents.items())
    return title + NOTE + OPEN + body + CLOSE


# ------------------------------------------------------------------ the account scrub keeps the domain ARN

_SLOT = re.compile("\x00osid:(\\d+)\x00")


def protect(txt: str):
    """(text, kept): every domain ARN inside the one identity block replaced by a slot, so that an account scrub
    (obench.redact.scrub_str) leaves it alone; (txt, []) when the text has no block or more than one."""
    if "\x00" in txt or txt.count(OPEN) != 1 or txt.count(CLOSE) != 1:
        return txt, []
    i, j = txt.index(OPEN), txt.index(CLOSE)
    if j < i:
        return txt, []
    kept = []

    def slot(m):
        kept.append(m.group(0))
        return "\x00osid:%d\x00" % (len(kept) - 1)
    return txt[:i] + ES_ARN.sub(slot, txt[i:j]) + txt[j:], kept


def restore(txt: str, kept) -> str:
    return _SLOT.sub(lambda m: kept[int(m.group(1))], txt) if kept else txt


def doc_arns(doc) -> list:
    """The domain ARNs under systems.os_identity of a campaign document."""
    ids = (((doc or {}).get("systems") or {}).get("os_identity") or {}) if isinstance(doc, dict) else {}
    return [i["arn"] for i in ids.values() if isinstance(i, dict) and i.get("arn") and ES_ARN.fullmatch(i["arn"])]

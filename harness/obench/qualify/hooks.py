# SPDX-License-Identifier: Apache-2.0
"""Per-unit hook gates on real engines (called by the conductor before and after every unit).

  G-04 cluster health   OS: green, every primary started, the expected data node count, nothing relocating or
                        unassigned; CH: every node answers, and at phase start `system.merges` and unfinished
                        mutations are empty. Before a unit the check waits up to `settle_s` for a running merge or a
                        yellow cluster to settle. After a phase (`after`, `probe-after`) CH merges and mutations are
                        recorded as `background` but are not problems (a finished insert or a system log table
                        merges in the background); a node that does not answer still fails (D-68).
  G-05 host parity (CH) the audit of every CH host equals the first audit of this run on the parity fields
  G-08 no restart       process start times (OS JVM start per node name, CH server start per host), in seconds
                        rounded down to 10 s so the reading is stable between two calls
  G-14 OS-OPT settings  D-270, D-271: the benchmark sets no cluster setting. Before every OS-OPT unit the gate reads
                        `GET _cluster/settings?include_defaults&flat_settings` and records, of the keys in
                        G14_TRACKED only, the effective value and its source (`default`, `persistent` or
                        `transient`); an entry no key of the answer matches is recorded as absent. Pass when recorded;
                        fail when a value, a source or a key's presence changed since the first unit of the same round
                        (the domain's own settings, which the run must not see change). D-378: also fail when a
                        setting the job expects (env `os_expect_cluster_settings`, {key: value}) has another
                        effective value (the conductor also checks before the first unit and halts the run); the
                        benchmark still sets nothing, the domain's owner does. D-403: every run expects
                        DEFAULT_EXPECTED (`search.concurrent.max_slice_count` = CPU, the data nodes' processor
                        count); a plan's `os_expect_cluster_settings` and then the job's override a value, and a null
                        drops the expectation for that key. D-421: a change in G14_SERVICE_SET (the service's
                        own, which no benchmark index or query uses) is recorded as `accepted` and does not fail
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

# the four settings G-14 recorded before D-271 (a run's record then holds only these; the reports say "not recorded"
# for any other tracked key of such a run)
G14_SETTINGS = ("analytics.shard_bucket_oversampling_factor", "plugins.ppl.join.subsearch_maxout",
                "plugins.query.size_limit", "search.concurrent.max_slice_count")
# D-271: what G-14 records of the domain's own cluster settings: every key starting with an entry that ends with a dot,
# and the entries without one as exact names. Nothing else of the answer is kept (it also holds certificate names and
# the owner's endpoints).
G14_TRACKED = ("search.concurrent.", "search.concurrent_segment_search.", "analytics.", "dsl.query_executor.",
               "plugins.query.", "plugins.ppl.", "plugins.calcite.", "plugins.sql.", "indices.queries.cache.",
               "indices.requests.cache.", "plugins.intelligence.enabled", "cluster.ignore_dot_indexes")
# D-271: a tracked key whose name or value may carry a secret, an ARN, an account id or an address keeps its source
# but not its value (for example plugins.query.datasources.encryption.masterkey, the async query engine's config)
G14_WITHHELD = "withheld (the value may name a credential, an account or an address)"
_SECRET_WORDS = {"masterkey", "password", "passwd", "secret", "secrets", "credential", "credentials", "token", "key",
                 "arn", "role", "endpoint", "endpoints", "uri", "url", "host", "hosts", "config", "auth"}
_SECRET_VALUE = re.compile(r"(arn:aws|\b\d{12}\b|https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b|amazonaws\.com)", re.I)
SOURCES = {"transient": "transient", "persistent": "persistent", "defaults": "default"}
# D-421: a tracked change the managed service makes on its own, which G-14 records as accepted instead of failing the
# unit: {key: (reading at the round's first unit, reading now)}. `cluster.ignore_dot_indexes` true only exempts
# dot-prefixed (system) indices, data streams excepted, from the cluster shard-limit check when such an index is
# created or opened (OpenSearch's ShardLimitValidator); it changes nothing a benchmark index or query uses. The service
# sets it to true (persistent) on its domains, on a new domain some hours after it is created.
G14_SERVICE_SET = {"cluster.ignore_dot_indexes": ({"value": "false", "source": "default"},
                                                  {"value": "true", "source": "persistent"})}


def tracked_entry(key: str) -> str | None:
    """The G14_TRACKED entry a key belongs to, else None."""
    for e in G14_TRACKED:
        if (key.startswith(e) if e.endswith(".") else key == e):
            return e
    return None


def tracked_settings(answer) -> dict:
    """D-271: {"tracked": {key: {"value", "source"}}, "absent": [entries]} of a `_cluster/settings?include_defaults&
    flat_settings` answer: the effective value of every tracked key (transient over persistent over default) and the
    G14_TRACKED entries no key matches. Nothing outside G14_TRACKED is kept."""
    j = answer if isinstance(answer, dict) else {}
    out = {}
    for sec in ("defaults", "persistent", "transient"):          # the later section wins
        for k, v in sorted((j.get(sec) or {}).items() if isinstance(j.get(sec), dict) else ()):
            if tracked_entry(k):
                if _SECRET_WORDS & set(re.split(r"[._]", k.lower())) or _SECRET_VALUE.search(json.dumps(v)):
                    v = G14_WITHHELD
                out[k] = {"value": v, "source": SOURCES[sec]}
    seen = {tracked_entry(k) for k in out}
    return {"tracked": dict(sorted(out.items())), "absent": [e for e in G14_TRACKED if e not in seen]}


# D-403: what every run expects of the domain unless its plan or job says otherwise: concurrent segment search may
# use as many slices as a data node has processors (D-386's CPU)
DEFAULT_EXPECTED = {"search.concurrent.max_slice_count": "CPU"}
EXPECT_KEY = "os_expect_cluster_settings"
EXPECT_SOURCE_KEY = "os_expect_cluster_settings_source"


def expect_overrides(value, where: str) -> dict:
    """D-378, D-403: one layer of overrides ({tracked key: value | None}), checked: a key G-14 records and a string,
    number, boolean or null (null: no expectation for that key). Values as strings (the flat settings answer gives
    strings). Raises ValueError, naming `where`."""
    value = {} if value is None else value
    if not isinstance(value, dict):
        raise ValueError("%s: os_expect_cluster_settings must be a mapping, got %r" % (where, value))
    out = {}
    for k, v in value.items():
        if not tracked_entry(str(k)):
            raise ValueError("%s: os_expect_cluster_settings: %s is not a setting G-14 records (G14_TRACKED)"
                             % (where, k))
        if v is not None and not isinstance(v, (str, int, float, bool)):
            raise ValueError("%s: os_expect_cluster_settings: %s must be a string, number, boolean or null, got %r"
                             % (where, k, v))
        out[str(k)] = None if v is None else (str(v).lower() if isinstance(v, bool) else str(v))
    return out


def merge_expected(plan_value, job_value) -> tuple:
    """D-403: the plan's overrides, then the job's on top (the job wins on a key both name). -> (overrides with null
    kept, {key: "plan" | "job"}): the layers over DEFAULT_EXPECTED that the conductor writes to the run env."""
    plan, job = expect_overrides(plan_value, "plan"), expect_overrides(job_value, "job")
    src = dict({k: "plan" for k in plan}, **{k: "job" for k in job})
    return dict(plan, **job), src


def expected_settings(env: dict) -> dict:
    """D-378, D-403: the {tracked key: value} the domain must hold: DEFAULT_EXPECTED, then the overrides of the run env
    (`os_expect_cluster_settings`: the plan's and the job's, merge_expected), where a null drops the key. Values as
    strings. Raises ValueError on a key G-14 does not track or a value of another type."""
    out = dict(DEFAULT_EXPECTED)
    out.update(expect_overrides((env or {}).get(EXPECT_KEY), "run env"))
    return {k: v for k, v in out.items() if v is not None}


def expected_sources(env: dict) -> dict:
    """D-403: where each expected value comes from: `default`, `plan` or `job`."""
    src = dict((env or {}).get(EXPECT_SOURCE_KEY) or {})
    return {k: src.get(k, "job" if k in ((env or {}).get(EXPECT_KEY) or {}) else "default")
            for k in expected_settings(env)}


# D-386: an expected value may be the data nodes' processor count, whole or divided: CPU, CPU/2, ...
CPU_RX = re.compile(r"^CPU(?:/([1-9][0-9]*))?$")


def data_node_processors(http) -> int | None:
    """D-386: the fewest processors a data node of the domain has (`GET _nodes/os`: allocated_processors, else
    available_processors), or None when the answer has no data node with a count."""
    code, j = http.json("GET", "/_nodes/os", timeout_s=120)
    if code != 200 or not isinstance(j, dict):
        return None
    counts = []
    nodes = list((j.get("nodes") or {}).values())
    has_roles = any("roles" in n for n in nodes)          # an answer without roles: every node counts
    for n in nodes:
        roles = n.get("roles") or []
        if has_roles and not any(str(r).startswith("data") for r in roles):
            continue                                       # a manager or a coordinating-only node (roles [])
        os_ = n.get("os") or {}
        c = os_.get("allocated_processors") or os_.get("available_processors")
        if isinstance(c, int) and c > 0:
            counts.append(c)
    return min(counts) if counts else None


def resolve_expected(expected: dict, http) -> tuple:
    """D-386: the expected values with every CPU or CPU/<n> replaced by the data nodes' processor count (divided, at
    least 1), read once. -> ({key: value}, {key: how it was resolved}, [problems])."""
    if not any(CPU_RX.match(v) for v in expected.values()):
        return dict(expected), {}, []
    procs = data_node_processors(http)
    out, how, problems = {}, {}, []
    for k, v in expected.items():
        m = CPU_RX.match(v)
        if not m:
            out[k] = v
        elif procs is None:
            problems.append("%s: the job expects %s, but the data nodes' processor count is not readable (GET "
                            "_nodes/os, D-386)" % (k, v))
        else:
            div = int(m.group(1) or 1)
            out[k] = str(max(1, procs // div))
            how[k] = "%s with %d processors per data node" % (v, procs)
    return out, how, problems


def _who(k: str, sources: dict | None) -> str:
    """D-403: who expects the value of `k`: the job (D-378), its plan or the default."""
    src = (sources or {}).get(k, "job")
    return {"default": "the run expects %s (the default, D-403)", "plan": "the plan expects %s (D-403)"}.get(
        src, "the job expects %s (D-378)")


def expectation_problems(got: dict, expected: dict, sources: dict | None = None) -> list:
    """D-378: one text per expected setting whose effective value differs (or that the domain does not report);
    `sources` (D-403, expected_sources) names who expects it."""
    out = []
    for k, want in sorted(expected.items()):
        have = got.get(k)
        if have is None:
            out.append("%s is not reported by the domain; %s" % (k, _who(k, sources) % want))
        elif str(have["value"]) != want:
            out.append("%s is %s (%s); %s: set it on the domain before the run" % (
                k, have["value"], have["source"], _who(k, sources) % want))
    return out


def _run_dir(out_dir: str) -> Path:
    # out_dir is <runs>/<run>/<unit>/a<k>
    return Path(out_dir).resolve().parent.parent


def os_health(env: dict) -> dict:
    from ..backends.ppl import os_http
    code, h = os_http(env).json("GET", "/_cluster/health?timeout=5s")
    want = int(env["os"].get("count", 3))
    problems = []
    if code != 200:
        problems.append(f"health http {code}")
    else:
        if h.get("status") != "green":
            problems.append(f"status {h.get('status')}")
        if int(h.get("number_of_data_nodes", 0)) != want:
            problems.append(f"data nodes {h.get('number_of_data_nodes')} != {want}")
        for k in ("relocating_shards", "initializing_shards", "unassigned_shards"):
            if int(h.get(k, 0)):
                problems.append(f"{k} {h.get(k)}")
    return {"problems": problems, "health": h}


def is_after(phase: str) -> bool:
    return phase == "after" or phase.endswith("-after")


def ch_health(env: dict, after: bool = False) -> dict:
    from ..backends.chhttp import ChHttp
    c = ChHttp(env)
    problems, nodes, background = [], {}, []
    for host in c.hosts:
        try:
            r = c.query("SELECT (SELECT count() FROM system.merges), (SELECT count() FROM system.mutations "
                        "WHERE NOT is_done), uptime()", host=host)
            m, mu, up = r["rows"][0]
            nodes[host] = {"merges": int(m), "mutations": int(mu), "uptime_s": int(up)}
            if int(m) or int(mu):
                (background if after else problems).append(f"{host}: {m} merges, {mu} mutations running")
        except Exception as e:  # noqa: BLE001
            nodes[host] = {"error": str(e)[:300]}
            problems.append(f"{host}: no answer")
    return {"problems": problems, "nodes": nodes, "background": background}


def g04(env: dict, system: str, phase: str, settle_s: float = 600.0) -> dict:
    after = is_after(phase)
    fn = os_health if system == "os" else (lambda e: ch_health(e, after=after))
    t0 = time.time()
    r = fn(env)
    # before a unit, wait for background work (merges, shard recovery) to finish; never mask an unreachable node
    while phase == "before" and r["problems"] and time.time() - t0 < settle_s and \
            not any("no answer" in p or "http" in p for p in r["problems"]):
        time.sleep(5)
        r = fn(env)
    r.update(gate="G-04", system=system, phase=phase, waited_s=round(time.time() - t0, 1),
             status="pass" if not r["problems"] else "fail", detail="; ".join(r["problems"]))
    return r


def start_times(env: dict, system: str) -> dict:
    out = {}
    if system == "os":
        from ..backends.ppl import os_http
        code, j = os_http(env).json("GET", "/_nodes/stats/jvm")
        for nid, n in (j.get("nodes") or {}).items():
            jv = n.get("jvm") or {}
            if "data" not in (n.get("roles") or ["data"]):
                continue
            start = (int(jv.get("timestamp", 0)) - int(jv.get("uptime_in_millis", 0))) // 1000
            out[n.get("name", nid)] = start
    else:
        from ..backends.chhttp import ChHttp
        c = ChHttp(env)
        for host in c.hosts:
            r = c.query("SELECT toUnixTimestamp(now()) - uptime()", host=host)
            out[host] = int(r["rows"][0][0])
    return out


def g08(env: dict, system: str, phase: str) -> dict:
    st = start_times(env, system)
    return {"gate": "G-08", "system": system, "phase": phase, "status": "pass" if st else "fail",
            "start_times": st, "detail": "" if st else "no start times read"}


def g05(env: dict, out_dir: str) -> dict:
    from . import hosts
    with_audits = {}
    for h in env["ch"]["hosts"]:
        with_audits[h["name"]] = hosts.probe(env, h["private_dns"], "audit")
    base_p = _run_dir(out_dir) / "env" / "qualified-audit.json"
    cur = {n: {f: a.get(f) for f in hosts.PARITY_FIELDS} for n, a in with_audits.items()}
    if not base_p.exists():
        base_p.parent.mkdir(parents=True, exist_ok=True)
        base_p.write_text(json.dumps(cur, indent=1, sort_keys=True))
        return {"gate": "G-05", "status": "pass", "detail": "first audit of the run stored as the qualified audit",
                "audit": cur}
    base = json.loads(base_p.read_text())
    diffs = [{"host": n, "field": f, "qualified": (base.get(n) or {}).get(f), "now": v}
             for n, a in cur.items() for f, v in a.items() if (base.get(n) or {}).get(f) != v]
    return {"gate": "G-05", "status": "fail" if diffs else "pass", "diffs": diffs, "audit": cur,
            "detail": "; ".join(f"{d['host']} {d['field']}" for d in diffs)}


ACCEPTED_NOTE = ("D-421: the managed service set this on its own during the round; it only exempts dot-prefixed "
                 "(system) indices from the cluster shard-limit check when such an index is created or opened, so "
                 "G-14 records it and does not fail the unit")


def g14(env: dict, out_dir: str) -> dict:
    from ..backends.ppl import os_http
    code, j = os_http(env).json("GET", "/_cluster/settings?flat_settings=true&include_defaults=true")
    rec = tracked_settings(j) if code == 200 else {"tracked": {}, "absent": list(G14_TRACKED)}
    got = rec["tracked"]
    base_p = _run_dir(out_dir) / "compat" / f"g14-tracked-r{env.get('round', 0)}.json"
    problems, accepted = [], []
    if code != 200 or not got:
        problems.append(f"cluster settings not readable (http {code})")
    expected, how, cpu_problems = resolve_expected(expected_settings(env), os_http(env))     # D-386
    problems.extend(cpu_problems)
    if got:
        problems.extend(expectation_problems(got, expected, expected_sources(env)))
    if base_p.exists():
        base = json.loads(base_p.read_text())
        bt = base.get("tracked") or {}
        for k in sorted(set(bt) | set(got)):
            a, b = bt.get(k), got.get(k)
            if a != b:
                text = "%s changed %s -> %s during round %s" % (
                    k, "absent" if a is None else "%s (%s)" % (a["value"], a["source"]),
                    "absent" if b is None else "%s (%s)" % (b["value"], b["source"]), env.get("round"))
                (accepted if G14_SERVICE_SET.get(k) == (a, b) else problems).append(text)
    elif got:
        base_p.parent.mkdir(parents=True, exist_ok=True)
        base_p.write_text(json.dumps(rec, indent=1, sort_keys=True))
    # the four keys G-14 recorded before D-271, in their old form, for readers of older records
    old = {k: {"value": got[k]["value"], "from": {"default": "defaults"}.get(got[k]["source"], got[k]["source"])}
           for k in G14_SETTINGS if k in got}
    return {"gate": "G-14", "pass": not problems, "status": "fail" if problems else "pass", "recorded": old,
            "tracked": got, "absent": rec["absent"], "tracked_entries": list(G14_TRACKED), "expected": expected,
            "expected_source": expected_sources(env), **({"expected_from": how} if how else {}),
            **({"accepted": accepted, "accepted_note": ACCEPTED_NOTE} if accepted else {}),
            "detail": "; ".join(problems) or "recorded %d tracked settings (%d entries absent)%s" % (
                len(got), len(rec["absent"]), "; accepted (D-421, set by the service): " + "; ".join(accepted)
                if accepted else ""),
            "note": "record gate (D-270, D-271): the benchmark sets no cluster setting; the domain's own values and "
                    "their sources are recorded and must not change within a round, and a setting the run expects "
                    "must hold its value (D-378; the default, the plan's or the job's, D-403)"}


def run_hook(env: dict, gate: str, system: str, params: dict, out_dir: str) -> dict:
    phase = (params or {}).get("phase", "before")
    if gate == "G-04":
        return g04(env, system, phase, float((params or {}).get("settle_s", env.get("health_settle_s", 600))))
    if gate == "G-08":
        return g08(env, system, phase)
    if gate == "G-05":
        return g05(env, out_dir)
    if gate == "G-14":
        return g14(env, out_dir)
    raise KeyError(gate)


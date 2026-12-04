// SPDX-License-Identifier: Apache-2.0
// D-189, D-197: the Compare view. Checkboxes over the campaigns the hub lists; for each chosen campaign its campaign
// document (api/<id>/campaign) names its published merged report, whose campaign-report.json
// (reports/<id>/merged-<dir>.json) is read; compare.ts computes the comparison the CLI (`obench report --compare`)
// writes and compare-view.js, the CLI page's own renderer, draws it. Read-only: it fetches only what the dashboard
// already serves, same origin. The selection is kept in the URL hash; Download saves the same page as one
// self-contained HTML file.
// D-407: "Build combined summary" sends the build-combined command for the ticked campaigns (after a confirmation)
// to the controller's combined-summary builder (the `builder` key the campaign rows carry while it runs); its state
// comes from the builder's document (builds.json) and the link from the campaign list once the publisher lists the
// summary. Without a running builder it shows the CLI line.
import { useEffect, useMemo, useRef, useState } from "react";
import { buildState, campaignLabel, combinedCommand, orderCampaigns, summariesOf, summaryHref } from "../campaigns";
import Modal from "@cloudscape-design/components/modal";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { Doc, useDoc, utc, van } from "../data";
import { useControls } from "./Controls";
import { compare, compareFromHash, hashWithCompare, pageHtml, tierOf, uniqueNames, workloadsOf } from "../compare";
import { attachCompare, renderCompare } from "../compare-view.js";
import { safeHtml } from "../safe-html";
import viewJs from "../compare-view.js?raw";
import "../compare.css";
import css from "../compare.css?raw";

type Got = { id: string; doc: Doc | null; error: string | null; dir?: string };

async function getJson(url: string): Promise<Doc> {
  const r = await fetch(url, { cache: "no-store", credentials: "same-origin" });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

async function reportOf(id: string): Promise<Got> {
  try {
    const camp = await getJson(`api/${id}/campaign`);
    const m: Doc | null = camp.merged_report || null;
    if (!m?.json) return { id, doc: null, error: "no merged report published" };
    if (m.superseded_by) return { id, doc: null, error: `merged report ${m.dir} is superseded by ${m.superseded_by}` };   // D-202
    if (!/^reports\/[a-z0-9][a-z0-9-]{0,39}\/[A-Za-z0-9._-]{1,80}\.json$/.test(m.json)) return { id, doc: null, error: "unexpected report path" };
    return { id, doc: await getJson(m.json), error: null, dir: m.dir };
  } catch (e: any) {
    return { id, doc: null, error: String(e?.message || e) };
  }
}

export function CombinedBuild({ index, sel, ctl }: { index: Doc | null; sel: string[]; ctl: ReturnType<typeof useControls> }) {
  const rows: Doc[] = index?.campaigns || [];
  const [name, setName] = useState("");
  const [ask, setAsk] = useState(false);
  const [sent, setSent] = useState<{ key: string; name: string; at: number } | null>(null);
  const cmd = combinedCommand(rows, sel, name);
  const builds = useDoc(sent ? `${sent.key}/builds` : null);
  const last = ctl.sent.find((s) => s.action === "build-combined");
  const st = last?.error ? { state: "refused by the API", reason: last.error } : buildState(builds.data, last?.nonce);
  const made = sent && st.state === "ready" ? summariesOf(rows).find((s) => s.name === sent.name && Date.parse(s.built || "") >= sent.at - 120_000) : null;
  if (!ctl.ready || !ctl.enabled) return null;
  const cls = ["ready", "applied", "building"].includes(st.state) ? "" : st.state === "queued" ? "warn" : "bad";
  return (
    <div className="cmpbar">
      <span className="k">combined summary of the ticked campaigns</span>
      <input aria-label="summary name" placeholder="name (a-z 0-9 -)" value={name} onChange={(e) => setName(e.target.value.trim())} />
      <button disabled={!!cmd.error} title={cmd.error || ""} onClick={() => setAsk(true)}>Build combined summary</button>
      {cmd.error && sel.length > 0 && <span className="warn">{cmd.error}</span>}
      {cmd.error && /not running/.test(cmd.error) && <code className="mono">{cmd.cli}</code>}
      {st.state && <span className={cls} title={st.reason || ""}>build-combined {sent?.name}: <b>{st.state}</b>{st.reason && st.state !== "ready" ? ` (${st.reason})` : ""}</span>}
      {st.state === "ready" && !made && <span className="k">waiting for the publisher to list it</span>}
      {made && summaryHref(made) && <a href={summaryHref(made)!} target="_blank" rel="noopener noreferrer" title={`built ${utc(made.built)}`}>{made.name}</a>}
      <Modal visible={ask} onDismiss={() => setAsk(false)} header={`Build combined summary: ${name}`}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setAsk(false)}>Cancel</Button>
          <Button variant="primary" disabled={!!cmd.error} onClick={() => {
            if (cmd.key) {
              ctl.send({ action: "build-combined", target: cmd.key, params: cmd.params!, label: "build-combined" }, cmd.key);
              setSent({ key: cmd.key, name, at: Date.now() });
            }
            setAsk(false);
          }}>Send command</Button></SpaceBetween></Box>}>
        <SpaceBetween size="s">
          <div>Build the combined summary of {(cmd.params?.campaigns || []).join(", ")} from their raw unit records on the controller and publish it as {name}. It replaces a summary of the same name.</div>
          <div className="k">Sent to the controller's combined-summary builder ({cmd.key}), which validates the command, runs one build at a time in the background and records the result. Finished campaigns can be combined: no campaign engine is involved. The link appears here when the publisher lists the summary.</div>
        </SpaceBetween>
      </Modal>
    </div>
  );
}

export function CompareView({ index, ctl }: { index: Doc | null; ctl?: ReturnType<typeof useControls> }) {
  const rows: Doc[] = index?.campaigns || [];
  const { current, past } = orderCampaigns(rows);
  const [sel, setSel] = useState<string[]>(compareFromHash(window.location.hash));
  const [got, setGot] = useState<Record<string, Got>>({});
  useEffect(() => {
    const f = () => setSel(compareFromHash(window.location.hash));
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  useEffect(() => {
    let live = true;
    for (const id of sel) if (!got[id]) reportOf(id).then((g) => live && setGot((o) => ({ ...o, [id]: g })));
    return () => { live = false; };
  }, [sel]);
  const toggle = (id: string) => {
    const next = sel.includes(id) ? sel.filter((x) => x !== id) : [...sel, id];
    window.location.hash = hashWithCompare(window.location.hash, next);
  };
  const ready = sel.map((id) => got[id]).filter((g): g is Got => !!g?.doc);
  // D-309: a W2 headline is never set beside a W1 one; the view says so instead of comparing
  const mixed = workloadsOf(ready.map((g) => g.doc!)).length > 1;
  const model = useMemo(() => (ready.length && !mixed ? compare(ready.map((g) => g.doc!), uniqueNames(ready.map((g) => {
    const row = rows.find((r) => r.id === g.id);
    return String((g.doc!.runs || [])[0]?.record?.name || row?.campaign || g.id);
  }), ready.map((g) => tierOf(g.doc!)))) : null), [ready.map((g) => g.id).join(","), rows.length, mixed]);
  const html = useMemo(() => (model ? safeHtml(renderCompare(model)) : ""), [model]);
  const root = useRef<HTMLElement | null>(null);
  // the view's behaviour (linked hover, table switch, sorting, detail panel): listeners from the bundled module, no
  // inline script or handler attribute
  useEffect(() => (model && root.current ? attachCompare(root.current, model) : undefined), [html]);
  const download = () => {
    if (!model) return;
    const url = URL.createObjectURL(new Blob([pageHtml(model, css, viewJs, html)], { type: "text/html;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `compare-${model.campaigns.join("-").replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 120)}.html`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
  };
  const box = (r: Doc) => (
    <label key={r.id} title={r.id}>
      <input type="checkbox" checked={sel.includes(r.id)} onChange={() => toggle(r.id)} /> {campaignLabel(r, van)}
    </label>
  );
  return (
    <div className="cmpview">
      <div className="cmpbar">
        <span className="k">compare campaigns (the order chosen; the first is the reference)</span>
        {current.map(box)}
        {past.map(box)}
      </div>
      <div className="cmpbar">
        {sel.map((id) => <span key={id} className={got[id]?.error ? "bad" : "k"}>{id}: {got[id] ? (got[id].error || `merged report ${got[id].dir || ""}`) : "loading"}</span>)}
        <span className="grow" />
        <button disabled={!model} onClick={download} title="the comparison as one self-contained HTML page">Download</button>
      </div>
      {ctl && <CombinedBuild index={index} sel={sel} ctl={ctl} />}
      {!sel.length && <div className="k">Tick two or more campaigns; their published merged reports are compared per dataset tier.</div>}
      {/* the HTML compare-view.js renders: every value escaped, no script and no inline style (the dashboard's CSP),
          then cleaned by DOMPurify (safe-html.ts) */}
      {mixed && <p className="note">These campaigns ran different workloads (W1 and W2); their headlines are never
        compared on one page. Select campaigns of one workload.</p>}
      {model && <main className="cmpd" ref={root} dangerouslySetInnerHTML={{ __html: html }} />}
    </div>
  );
}

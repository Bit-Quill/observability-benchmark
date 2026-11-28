// SPDX-License-Identifier: Apache-2.0
// Run controls. Every action asks for confirmation (teardown also needs the job id typed again), is sent as one
// command to api/commands with a per-session CSRF token, and shows its state from the engine's audit log:
// queued (written, not yet read by the engine), applied or rejected (with the reason).
import { useEffect, useState } from "react";
import Modal from "@cloudscape-design/components/modal";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import { Doc, utc, van } from "../data";

export type Cmd = { action: string; target: string; params: Doc; label: string };
type Sent = { nonce: string; action: string; target: string; at: number; error?: string };

const DESC: Record<string, string> = {
  "start-campaign": "Start a new run of the campaign (archives the finished run first).",
  hold: "Hold the job: it does not start or continue its run until released.",
  release: "Release a held job.",
  stop: "Stop the job's running conductor at the next unit boundary (writes STOP; nothing is torn down).",
  restart: "Restart the job's run as a new attempt (the current attempt is aborted and archived).",
  "run-test": "Run selected tests again on a quick job's stack (about 1 minute per test).",
  lease: "Lease the stack to this campaign.",
  unlease: "End the lease of the stack.",
  teardown: "Tear down the job's stack. Irreversible.",
};

// name: the campaign's own id (the engine's start-campaign target); in a hub the dashboard key differs from it.
export function actionsFor(j: Doc, name: string): Cmd[] {
  const a: Cmd[] = [];
  if (j.kind === "quick") {
    if (["done", "pending"].includes(j.phase) || j.held) a.push({ action: "start-campaign", target: name, params: {}, label: "Start run" });
    a.push({ action: "run-test", target: j.id, params: {}, label: "Run test" });
    if (j.phase === "running") a.push({ action: "stop", target: j.id, params: {}, label: "Stop" });
  } else if (["round", "tuned_round", "repro", "tune"].includes(j.kind)) {
    if (j.phase === "running") a.push({ action: "stop", target: j.id, params: {}, label: "Stop" });
    if (["running", "halted"].includes(j.phase)) a.push({ action: "restart", target: j.id, params: {}, label: "Restart" });
  }
  a.push(j.held || j.phase === "held" ? { action: "release", target: j.id, params: {}, label: "Release" }
    : { action: "hold", target: j.id, params: { reason: "held from Mission Control" }, label: "Hold" });
  if (j.kind !== "quick" && !["done"].includes(j.phase)) a.push({ action: "teardown", target: j.id, params: {}, label: "Teardown" });
  return a;
}

export function useControls(cid: string | null) {
  const [session, setSession] = useState<{ token: string; controls: boolean; tunnel: boolean; at: number } | null>(null);
  const [sent, setSent] = useState<Sent[]>([]);
  const refresh = () =>
    fetch("api/session", { cache: "no-store", credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => d && setSession({ token: d.token, controls: !!d.controls, tunnel: d.mode === "tunnel", at: Date.now() }))
      .catch(() => setSession(null));
  useEffect(() => { refresh(); const t = setInterval(refresh, 5 * 60_000); return () => clearInterval(t); }, []);
  const send = async (c: Cmd, campaign?: string) => {
    const camp = campaign || cid;
    if (!camp) return;
    try {
      const r = await fetch("api/commands", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Obench-CSRF": session?.token || "" },
        body: JSON.stringify({ campaign: camp, action: c.action, target: c.target, params: c.params }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.status === 403 && /CSRF/.test(d.error || "")) refresh();
      setSent((s) => [{ nonce: d.nonce || "", action: c.action, target: c.target, at: Date.now(), error: r.ok ? undefined : `${r.status} ${d.error || ""}` }, ...s].slice(0, 20));
    } catch (e) {
      setSent((s) => [{ nonce: "", action: c.action, target: c.target, at: Date.now(), error: String(e) }, ...s]);
    }
  };
  return { enabled: !!session?.controls, tunnel: !!session?.tunnel, ready: !!session, send, sent };
}

// cid: the campaign's key in the dashboard (commands are queued under it); name: its own id; off: why the campaign
// has no controls (ended, or its engine does not read this dashboard's commands), from the campaign list.
export function ControlButtons({ j, cid, name, off, ctl, plan }: { j: Doc; cid: string; name: string; off: string | null; ctl: ReturnType<typeof useControls>; plan?: Doc | null }) {
  const [pending, setPending] = useState<Cmd | null>(null);
  const [typed, setTyped] = useState("");
  const [tier, setTier] = useState<string>("XS");
  const [test, setTest] = useState<string>("");
  const [query, setQuery] = useState("");
  if (!ctl.ready) return <span className="k">controls: session not available</span>;
  if (!ctl.enabled) return <span className="k" title="this deployment has ControlsEnabled=false">controls off</span>;
  if (off) return <span className="k" title={off}>controls off</span>;
  const tests: string[] = (plan?.tests || []) as string[];
  const go = () => {
    if (!pending) return;
    const p = { ...pending.params };
    if (pending.action === "teardown") p.confirm = typed;
    if (pending.action === "run-test") Object.assign(p, { tier, only: [test], ...(query ? { query } : {}), reuse_load: true });
    ctl.send({ ...pending, params: p });
    setPending(null);
    setTyped("");
  };
  const okToSend = !pending ? false : pending.action === "teardown" ? typed === pending.target
    : pending.action === "run-test" ? !!test : true;
  return (
    <span className="ctl">
      {actionsFor(j, name).map((c) => <button key={c.action} className={c.action === "teardown" ? "danger" : ""} onClick={() => setPending(c)}>{c.label}</button>)}
      <Modal visible={!!pending} onDismiss={() => setPending(null)} header={pending ? `${pending.label}: ${pending.target}` : ""}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setPending(null)}>Cancel</Button>
          <Button variant="primary" disabled={!okToSend} onClick={go}>Send command</Button></SpaceBetween></Box>}>
        <SpaceBetween size="s">
          <div>{pending ? DESC[pending.action] : ""}</div>
          <div className="k">Campaign {name}{name !== cid ? ` (${cid})` : ""}. The engine validates the command and records the result in the audit log.</div>
          {pending?.action === "teardown" && <Input value={typed} onChange={(e) => setTyped(e.detail.value)} placeholder={`type ${pending.target} to confirm`} />}
          {pending?.action === "run-test" && <>
            <Select selectedOption={{ value: tier, label: tier }} onChange={(e) => setTier(e.detail.selectedOption.value!)}
              options={((plan?.tiers as string[]) || ["XS", "S"]).map((t) => ({ value: t, label: "tier " + t }))} />
            <Select selectedOption={test ? { value: test, label: test } : null} placeholder="test" onChange={(e) => setTest(e.detail.selectedOption.value!)}
              options={tests.map((t) => ({ value: t, label: t }))} filteringType="auto" />
            <Input value={query} onChange={(e) => setQuery(e.detail.value)} placeholder="queries (optional, e.g. Q7,Q12)" />
          </>}
        </SpaceBetween>
      </Modal>
    </span>
  );
}

export function CommandStates({ ctl, audit }: { ctl: ReturnType<typeof useControls>; audit: Doc | null }) {
  const by: Record<string, Doc> = {};
  for (const e of (audit?.entries || []) as Doc[]) if (e.nonce) by[e.nonce] = e;
  // D-407: build-combined goes to the controller's builder; its state is shown in the Compare view, not here
  const sent = ctl.sent.filter((s) => s.action !== "build-combined");
  if (!sent.length) return null;
  return (
    <div className="cmds">
      {sent.slice(0, 4).map((s, i) => {
        const a = by[s.nonce];
        const st = s.error ? "refused by the API" : a ? a.result : "queued";
        return <span key={i} className={st === "applied" ? "" : st === "queued" ? "warn" : "bad"} title={a?.reason || s.error || ""}>
          {s.action} {s.target}: <b>{st}</b>{a?.reason ? ` (${a.reason})` : s.error ? ` (${s.error})` : ""}</span>;
      })}
    </div>
  );
}

export function AuditView({ audit }: { audit: Doc | null }) {
  const e: Doc[] = audit?.entries || [];
  return (
    <div className="audit">
      <table className="qt md"><thead><tr><th>applied (Vancouver)</th><th>result</th><th>action</th><th>target</th><th>params</th><th>source</th><th>reason</th></tr></thead>
        <tbody>{e.map((x, i) => <tr key={i}><td title={utc(x.applied_at)}>{van(x.applied_at)}</td>
          <td className={x.result === "applied" ? "" : "bad"}>{x.result}</td><td>{x.action || "-"}</td><td>{x.target || "-"}</td>
          <td className="mono">{x.params ? JSON.stringify(x.params) : ""}</td><td>{x.source}</td><td>{x.reason}</td></tr>)}</tbody></table>
      {!e.length && <div className="k">No commands yet.</div>}
    </div>
  );
}

// Lease and unlease: sent to the campaign that leases (or would lease) the stack, after a confirmation.
// campaign: the key commands go to; label: the campaign's own id, shown in the confirmation.
export function LeaseButton({ stack, campaign, label, leased, ctl }: { stack: string; campaign: string; label?: string; leased: boolean; ctl: ReturnType<typeof useControls> }) {
  if (!ctl.enabled) return null;
  const action = leased ? "unlease" : "lease";
  return (
    <button className="lbtn" onClick={() => {
      if (window.confirm(`${leased ? "End the lease of" : "Lease"} stack ${stack} ${leased ? "held by" : "to"} ${label || campaign}?\n${DESC[action]}`))
        ctl.send({ action, target: stack, params: {}, label: action }, campaign);
    }}>{leased ? "Unlease" : "Lease"}</button>
  );
}

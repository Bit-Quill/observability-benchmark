// SPDX-License-Identifier: Apache-2.0
// Run controls. A job offers the commands it accepts now (jobs[].actions in campaign.json, derived by the publisher
// from the engine's own rules). Every action asks for confirmation, is sent as one command to api/commands with a
// per-session CSRF token, and shows its state from the engine's audit log: queued (written, not yet read by the
// engine), applied, rejected or failed (with the reason).
import { useEffect, useState } from "react";
import Modal from "@cloudscape-design/components/modal";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import { Doc, legacyActions, utc, van } from "../data";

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
};
const LABEL: Record<string, string> = { "start-campaign": "Start run", "run-test": "Run test", stop: "Stop", restart: "Restart", hold: "Hold", release: "Release" };

// The commands the job accepts now, as the publisher derives them from the engine's rules (obench.campaign.vocab);
// the client-side rules for a campaign.json of an older publisher without them.
export function actionsFor(j: Doc, cid: string): Cmd[] {
  return ((j.actions ?? legacyActions(j)) as string[]).filter((a) => LABEL[a]).map((a) => ({
    action: a, target: a === "start-campaign" ? cid : j.id,
    params: a === "hold" ? { reason: "held from Mission Control" } : {}, label: LABEL[a],
  }));
}

export function useControls(cid: string | null) {
  const [session, setSession] = useState<{ token: string; controls: boolean; at: number } | null>(null);
  const [sent, setSent] = useState<Sent[]>([]);
  const refresh = () =>
    fetch("api/session", { cache: "no-store", credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => d && setSession({ token: d.token, controls: !!d.controls, at: Date.now() }))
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
  return { enabled: !!session?.controls, ready: !!session, send, sent };
}

export function ControlButtons({ j, cid, ctl, plan }: { j: Doc; cid: string; ctl: ReturnType<typeof useControls>; plan?: Doc | null }) {
  const [pending, setPending] = useState<Cmd | null>(null);
  const [tier, setTier] = useState<string>("XS");
  const [test, setTest] = useState<string>("");
  const [query, setQuery] = useState("");
  if (!ctl.ready) return <span className="k">controls: session not available</span>;
  if (!ctl.enabled) return <span className="k" title="this deployment has ControlsEnabled=false">controls off</span>;
  const tests: string[] = (plan?.tests || []) as string[];
  const go = () => {
    if (!pending) return;
    const p = { ...pending.params };
    if (pending.action === "run-test") Object.assign(p, { tier, only: [test], ...(query ? { query } : {}), reuse_load: true });
    ctl.send({ ...pending, params: p });
    setPending(null);
  };
  const okToSend = !pending ? false : pending.action === "run-test" ? !!test : true;
  return (
    <span className="ctl">
      {actionsFor(j, cid).map((c) => <button key={c.action} onClick={() => setPending(c)}>{c.label}</button>)}
      <Modal visible={!!pending} onDismiss={() => setPending(null)} header={pending ? `${pending.label}: ${pending.target}` : ""}
        footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => setPending(null)}>Cancel</Button>
          <Button variant="primary" disabled={!okToSend} onClick={go}>Send command</Button></SpaceBetween></Box>}>
        <SpaceBetween size="s">
          <div>{pending ? DESC[pending.action] : ""}</div>
          <div className="k">Campaign {cid}. The engine validates the command and records the result in the audit log.</div>
          {pending?.action === "run-test" && <>
            <Select selectedOption={{ value: tier, label: tier }} onChange={(e) => setTier(e.detail.selectedOption.value!)}
              options={((plan?.tiers as string[]) || ["XS", "S"]).map((t) => ({ value: t, label: "tier " + t }))} />
            <Select selectedOption={test ? { value: test, label: test } : null} placeholder="test" onChange={(e) => setTest(e.detail.selectedOption.value!)}
              options={tests.map((t) => ({ value: t, label: t }))} filteringType="auto" />
            <Input value={query} onChange={(e) => setQuery(e.detail.value)} placeholder="queries (optional, e.g. S1,QA7)" />
          </>}
        </SpaceBetween>
      </Modal>
    </span>
  );
}

export function CommandStates({ ctl, audit }: { ctl: ReturnType<typeof useControls>; audit: Doc | null }) {
  const by: Record<string, Doc> = {};
  for (const e of (audit?.entries || []) as Doc[]) if (e.nonce) by[e.nonce] = e;
  if (!ctl.sent.length) return null;
  return (
    <div className="cmds">
      {ctl.sent.slice(0, 4).map((s, i) => {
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
export function LeaseButton({ stack, campaign, leased, ctl }: { stack: string; campaign: string; leased: boolean; ctl: ReturnType<typeof useControls> }) {
  if (!ctl.enabled) return null;
  const action = leased ? "unlease" : "lease";
  return (
    <button className="lbtn" onClick={() => {
      if (window.confirm(`${leased ? "End the lease of" : "Lease"} stack ${stack} ${leased ? "held by" : "to"} ${campaign}?\n${DESC[action]}`))
        ctl.send({ action, target: stack, params: {}, label: action }, campaign);
    }}>{leased ? "Unlease" : "Lease"}</button>
  );
}

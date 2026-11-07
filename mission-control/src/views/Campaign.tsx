// SPDX-License-Identifier: Apache-2.0
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import ProgressBar from "@cloudscape-design/components/progress-bar";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { Doc, num, toDate, useDoc } from "../data";
import { Freshness, Phase, T } from "./common";

function Timeline({ jobs, created }: { jobs: Doc[]; created?: string }) {
  const now = Date.now() / 1000;
  const starts = jobs.flatMap((j) => (j.history || []).map((h: Doc) => toDate(h.t)!.getTime() / 1000));
  const t0 = Math.min(...[toDate(created)?.getTime() ?? now * 1000].map((x) => x / 1000), ...starts, now - 3600);
  const etas = jobs.map((j) => toDate(j.eta_utc)?.getTime()).filter(Boolean).map((x) => (x as number) / 1000);
  const t1 = Math.max(now + 1800, ...etas);
  const pct = (t: number) => `${(100 * (t - t0)) / (t1 - t0)}%`;
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => t0 + f * (t1 - t0));
  const fmt = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Vancouver", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false });
  return (
    <div className="tl">
      {jobs.map((j) => {
        const h: Doc[] = j.history || [];
        const segs: { a: number; b: number; p: string }[] = [];
        for (let i = 0; i < h.length; i++) {
          const a = toDate(h[i].t)!.getTime() / 1000;
          const b = i + 1 < h.length ? toDate(h[i + 1].t)!.getTime() / 1000 : (j.phase === "done" ? a + 60 : now);
          segs.push({ a, b, p: h[i].to });
        }
        const eta = toDate(j.eta_utc)?.getTime();
        return (
          <div className="tl-row" key={j.id}>
            <div className="tl-label" title={`${j.id} on ${j.stack} (${j.account || "-"})`}>
              <Link href={`#/job/${encodeURIComponent(j.id)}`}>{j.id}</Link> {j.stack} {j.account ? `(${j.account})` : ""}
            </div>
            <div className="tl-track">
              {segs.map((s, i) => (
                <div key={i} className={`tl-seg ph-${s.p}`} title={`${s.p}`}
                  style={{ left: pct(s.a), width: `${Math.max(0.2, (100 * (s.b - s.a)) / (t1 - t0))}%` }} />
              ))}
              {eta && j.phase !== "done" && <div className="tl-eta" title={`ETA ${j.eta_vancouver || ""}`} style={{ left: pct(eta / 1000) }} />}
              <div className="tl-now" style={{ left: pct(now) }} />
            </div>
          </div>
        );
      })}
      <div className="tl-axis">{ticks.map((t, i) => <span key={i}>{fmt.format(new Date(t * 1000))}</span>)}</div>
      <div className="legend">
        <span className="l-done">done</span><span className="l-run">running / archiving</span>
        <span className="l-prep">deploying / checking / preparing / ready</span>
        <span className="l-wait">queued / waiting / recovering</span><span className="l-down">tearing down</span>
        <span className="l-bad">halted / failed</span>
      </div>
    </div>
  );
}

export function CampaignView() {
  const { data: d, error } = useDocCampaign();
  const jobs: Doc[] = d?.jobs || [];
  const alerts: Doc[] = (d?.alerts || []).slice(-5).reverse();
  const active = jobs.filter((j) => !["done", "pending"].includes(j.phase)).length;
  return (
    <ContentLayout header={<Header variant="h1" description="Read-only view of the campaign engine. Nothing here can change a run.">
      Campaign {d?.campaign || ""}</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={d} error={error} />
        <Container>
          <ColumnLayout columns={4} variant="text-grid">
            <div><Box variant="awsui-key-label">Jobs</Box><Box variant="h2">{jobs.filter((j) => j.phase === "done").length} done / {jobs.length}</Box><Box variant="small">{active} active</Box></div>
            <div><Box variant="awsui-key-label">Spend so far (list price)</Box><Box variant="h2">${num(d?.spend_usd, 2)}</Box><Box variant="small">instances and domain nodes, plus the controller</Box></div>
            <div><Box variant="awsui-key-label">Loader setting</Box><Box>{Object.entries(d?.frozen || {}).map(([k, f]: [string, any]) => (
              <div key={k}>{k}: {["os", "ch"].filter((s) => f?.[s]).map((s) => `${s} ${f[s].conc} in flight${f[s].prebuilt ? " (pre-built)" : ""}`).join(", ")}</div>)) }
              {!Object.keys(d?.frozen || {}).length && "not frozen yet"}</Box></div>
            <div><Box variant="awsui-key-label">Open alerts</Box><Box variant="h2">{(d?.alerts || []).length}</Box><Box variant="small">last 20 kept</Box></div>
          </ColumnLayout>
        </Container>
        {alerts.length > 0 && (
          <Alert type="warning" header="Recent alerts">
            {alerts.map((a, i) => <div key={i}><T v={a.t} /> {a.job || "-"}: {a.text}</div>)}
          </Alert>
        )}
        <Container header={<Header variant="h2" description="Phases from each job's history; blue line = now, grey tick = ETA">Timeline</Header>}>
          <Timeline jobs={jobs} created={d?.created} />
        </Container>
        <Table
          header={<Header variant="h2">Jobs</Header>}
          items={jobs as Doc[]}
          trackBy="id"
          variant="container"
          columnDefinitions={[
            { id: "id", header: "Job", cell: (j: Doc) => <Link href={`#/job/${encodeURIComponent(j.id)}`}>{j.id}</Link> },
            { id: "kind", header: "Kind", cell: (j: Doc) => `${j.kind}${j.scored === false ? " (not scored)" : ""}` },
            { id: "stack", header: "Stack / account", cell: (j: Doc) => `${j.stack || "-"} / ${j.account || "-"}` },
            { id: "phase", header: "Phase", cell: (j: Doc) => <><Phase p={j.phase} />{j.note ? <Box variant="small" display="block">{String(j.note).slice(0, 160)}</Box> : null}</> },
            { id: "cur", header: "Current unit", cell: (j: Doc) => j.current || "-" },
            { id: "units", header: "Units", cell: (j: Doc) => j.units ? <ProgressBar value={(100 * (j.units_done || 0)) / j.units} additionalInfo={`${j.units_done || 0} of ${j.units}${(j.failed_units || []).length ? `, ${j.failed_units.length} failed` : ""}`} /> : "-" },
            { id: "eta", header: "ETA (Vancouver time)", cell: (j: Doc) => j.eta_utc ? <T v={j.eta_utc} /> : "-" },
            { id: "guards", header: "Guards", cell: (j: Doc) => j.guard_problems?.length ? <Box color="text-status-error">{j.guard_problems.join("; ")}</Box> : j.guards_ok ? "ok" : "-" },
          ]}
        />
        <Table
          header={<Header variant="h2" description="Deployed hours times list price">Stacks</Header>}
          items={(d?.stacks || []) as Doc[]}
          trackBy="run"
          variant="container"
          columnDefinitions={[
            { id: "run", header: "Stack", cell: (s: Doc) => s.run },
            { id: "acct", header: "Account", cell: (s: Doc) => s.account || "-" },
            { id: "up", header: "Up (h)", cell: (s: Doc) => num(s.up_h, 1) },
            { id: "rate", header: "$/h", cell: (s: Doc) => num(s.usd_per_h, 2) },
            { id: "usd", header: "Spend", cell: (s: Doc) => `$${num(s.spend_usd, 2)}` },
            { id: "sw", header: "OpenSearch service software", cell: (s: Doc) => s.service_software || "-" },
            { id: "down", header: "State", cell: (s: Doc) => s.down ? <>down <T v={s.down} /></> : "up" },
          ]}
        />
      </SpaceBetween>
    </ContentLayout>
  );
}

function useDocCampaign() {
  return useDoc("campaign");
}

// SPDX-License-Identifier: Apache-2.0
import { useEffect, useState } from "react";
import AppLayout from "@cloudscape-design/components/app-layout";
import SideNavigation from "@cloudscape-design/components/side-navigation";
import HelpPanel from "@cloudscape-design/components/help-panel";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import { CampaignView } from "./views/Campaign";
import { JobView } from "./views/Job";
import { LoadingView } from "./views/Loading";
import { ResourcesView } from "./views/Resources";
import { ResultsView } from "./views/Results";
import { EventsView } from "./views/Events";
import { ReproView } from "./views/Repro";

const VIEWS: Record<string, { title: string; help: string }> = {
  campaign: { title: "Campaign", help: "Every job of the campaign with its stack, account, phase and ETA. The timeline shows each job's phases from its history; the blue line is now and the grey tick is the ETA. Spend is deployed hours times on-demand list price for instances and domain nodes (storage and transfer not included). The data comes from the engine's own status file, copied by a publisher that never contacts the engine or the systems under test." },
  job: { title: "Job", help: "One job: its phase history, current unit, units done per round, per-poll guard results (AZ ID, instance types, ClickHouse tag, OpenSearch service software and pending service updates), the loader setting it runs with and the hashes that make it reproducible." },
  loading: { title: "Loading", help: "Bulk-load progress per stack. OpenSearch documents and indexing rate come from the domain's own CloudWatch metrics; client CPU, client network and ClickHouse disk writes come from the 1 s host sampler that every host uploads to S3 in 10 s chunks. Rows per second per target are final once the load unit is archived." },
  resources: { title: "Resources", help: "CPU, memory, disk and network per ClickHouse node and load client (host sampler, one point per minute, the mean of the newest 10 s chunk), and domain-level OpenSearch metrics (CPU maximum, JVM memory pressure, free storage). Managed OpenSearch nodes cannot run a host sampler, so they are shown per domain." },
  results: { title: "Results preview", help: "Per test and query: p50/p95/p99 per engine and the OpenSearch/ClickHouse ratio, from result files archived so far. Labelled interim until the round's gates pass. Also the loader sweep curves and, when the tuning job writes it, the tuning selection record." },
  events: { title: "Events and alerts", help: "The engine's event log, newest first. Alerts are events the engine raised as needing attention (halts, failed teardown verification, guard problems)." },
  repro: { title: "Reproducibility", help: "Each job's record as archived with its results: spec hash, code commit and tree hash, dataset manifest hash, OpenSearch service software, ClickHouse tag, AZ ID and loader setting." },
};

function route(): { view: string; arg?: string } {
  const h = window.location.hash.replace(/^#\/?/, "");
  const [view, arg] = h.split("/");
  return { view: VIEWS[view] ? view : "campaign", arg: arg ? decodeURIComponent(arg) : undefined };
}

export default function App() {
  const [r, setR] = useState(route());
  const [tools, setTools] = useState(false);
  useEffect(() => {
    const f = () => setR(route());
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  const v = VIEWS[r.view];
  let content;
  switch (r.view) {
    case "job": content = <JobView id={r.arg} />; break;
    case "loading": content = <LoadingView />; break;
    case "resources": content = <ResourcesView />; break;
    case "results": content = <ResultsView />; break;
    case "events": content = <EventsView />; break;
    case "repro": content = <ReproView />; break;
    default: content = <CampaignView />;
  }
  return (
    <>
      <TopNavigation identity={{ href: "#/campaign", title: "obench Mission Control" }}
        utilities={[{ type: "button", text: "Read-only. Times in Vancouver time (UTC on hover)" }]} />
      <AppLayout
        navigation={<SideNavigation activeHref={`#/${r.view}`} header={{ href: "#/campaign", text: "Mission Control" }}
          items={Object.entries(VIEWS).map(([k, x]) => ({ type: "link" as const, text: x.title, href: `#/${k}` }))} />}
        tools={<HelpPanel header={<h2>{v.title}</h2>}><p>{v.help}</p></HelpPanel>}
        toolsOpen={tools}
        onToolsChange={(e) => setTools(e.detail.open)}
        content={content}
        contentType="default"
      />
    </>
  );
}

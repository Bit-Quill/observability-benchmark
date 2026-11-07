// SPDX-License-Identifier: Apache-2.0
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import ProgressBar from "@cloudscape-design/components/progress-bar";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { Doc, useDoc } from "../data";
import { Freshness, Phase, T } from "./common";

function KV({ k, v }: { k: string; v: any }) {
  return <div><Box variant="awsui-key-label">{k}</Box><div className="mono">{v === undefined || v === null || v === "" ? "-" : v}</div></div>;
}

export function JobView({ id }: { id?: string }) {
  const { data: d, error } = useDoc("campaign");
  const jobs: Doc[] = d?.jobs || [];
  const j = jobs.find((x) => x.id === id) || jobs[0];
  const g = j?.guards || {};
  const sw = g.service_software || {};
  return (
    <ContentLayout header={<Header variant="h1" actions={
      <Select selectedOption={j ? { value: j.id, label: j.id } : null}
        options={jobs.map((x) => ({ value: x.id, label: x.id, description: x.phase }))}
        onChange={(e) => { window.location.hash = `#/job/${encodeURIComponent(e.detail.selectedOption.value!)}`; }} />}>
      Job {j?.id || ""}</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={d} error={error} />
        {j && (
          <>
            <Container header={<Header variant="h2">Status</Header>}>
              <ColumnLayout columns={4} variant="text-grid">
                <KV k="Phase" v={<Phase p={j.phase} />} />
                <KV k="Since" v={<T v={j.since} />} />
                <KV k="Kind" v={`${j.kind}${j.scored === false ? " (not scored)" : ""}`} />
                <KV k="Stack / account" v={`${j.stack || "-"} / ${j.account || "-"}`} />
                <KV k="Current unit" v={j.current} />
                <KV k="Conductor state" v={j.conductor_state} />
                <KV k="Steps" v={j.steps ? `${j.steps_done} of ${j.steps}` : null} />
                <KV k="ETA" v={j.eta_utc ? <T v={j.eta_utc} /> : null} />
                <KV k="Retries / resumes" v={`${j.retries || 0} / ${j.resumes || 0}`} />
                <KV k="Failed units" v={(j.failed_units || []).join(", ") || "none"} />
                <KV k="Last error" v={j.last_error} />
                <KV k="Note" v={j.note} />
              </ColumnLayout>
            </Container>
            {j.rounds && (
              <Container header={<Header variant="h2">Units done per round</Header>}>
                <SpaceBetween size="s">
                  {Object.entries(j.rounds).map(([r, v]: [string, any]) => (
                    <ProgressBar key={r} label={`Round ${r}`} value={v[1] ? (100 * v[0]) / v[1] : 0} additionalInfo={`${v[0]} of ${v[1]} units`} />
                  ))}
                </SpaceBetween>
              </Container>
            )}
            <Container header={<Header variant="h2" description="Checked by the engine on every poll">Guards</Header>}>
              <ColumnLayout columns={4} variant="text-grid">
                <KV k="Result" v={g.ok === undefined ? null : g.ok ? "ok" : "problems"} />
                <KV k="Checked" v={g.at ? <T v={g.at} /> : null} />
                <KV k="AZ ID" v={j.az_id || (g.domain_az_ids || []).join(", ")} />
                <KV k="Instance types" v={j.types ? `OpenSearch ${j.types.os}, ClickHouse ${j.types.ch}, client ${j.types.client}` : null} />
                <KV k="ClickHouse tag" v={j.ch_tag} />
                <KV k="OpenSearch service software" v={sw.CurrentVersion || j.service_software} />
                <KV k="Service update available" v={sw.UpdateAvailable === undefined ? null : String(sw.UpdateAvailable)} />
                <KV k="Update inside the job window" v={g.update_in_window === undefined ? null : String(g.update_in_window)} />
                <KV k="Problems" v={(g.problems || []).join("; ") || "none"} />
                <KV k="Warnings" v={(g.warnings || []).join("; ") || "none"} />
              </ColumnLayout>
            </Container>
            <Container header={<Header variant="h2">Reproducibility</Header>}>
              <ColumnLayout columns={2} variant="text-grid">
                <KV k="Code commit" v={j.code_commit} />
                <KV k="Code tree hash" v={j.code_hash} />
                <KV k="Dataset manifest SHA-256" v={j.manifest_sha256} />
                <KV k="Topology" v={j.topology} />
                <KV k="Loader setting" v={j.loader_setting ? ["os", "ch"].filter((s) => j.loader_setting[s]).map((s) => `${s}: ${j.loader_setting[s].conc} in flight, ${j.loader_setting[s].bulk_mb} MB${j.loader_setting[s].prebuilt ? ", pre-built bodies" : ""}`).join("; ") : null} />
                <KV k="Conductor run" v={j.conductor_run} />
              </ColumnLayout>
            </Container>
            <Table header={<Header variant="h2">Phase history</Header>} variant="container"
              items={[...(j.history || [])].reverse()}
              columnDefinitions={[
                { id: "t", header: "Time (Vancouver)", cell: (h: Doc) => <T v={h.t} /> },
                { id: "f", header: "From", cell: (h: Doc) => h.from },
                { id: "to", header: "To", cell: (h: Doc) => <Phase p={h.to} /> },
                { id: "n", header: "Note", cell: (h: Doc) => h.note || "" },
              ]} />
            <ExpandableSection headerText="Raw job record (as published)">
              <pre className="mono">{JSON.stringify(j, null, 1)}</pre>
            </ExpandableSection>
          </>
        )}
      </SpaceBetween>
    </ContentLayout>
  );
}

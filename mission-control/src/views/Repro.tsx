// SPDX-License-Identifier: Apache-2.0
import Box from "@cloudscape-design/components/box";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { Doc, useDoc } from "../data";
import { Freshness } from "./common";

const short = (v: any) => (typeof v === "string" && v.length > 16 ? <span title={v} className="mono">{v.slice(0, 12)}...</span> : v ?? "-");

export function ReproView() {
  const camp = useDoc("campaign");
  const { data: d, error } = useDoc("repro");
  const recs: Doc[] = d?.records || [];
  return (
    <ContentLayout header={<Header variant="h1" description="Archived with each job's results; hover a hash for its full value">Reproducibility</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={camp.data} error={error || camp.error} />
        <Table variant="container" items={recs} empty={<Box>No job record yet</Box>} columnDefinitions={[
          { id: "j", header: "Job", cell: (r: Doc) => `${r.job} (${r.kind}${r.scored === false ? ", not scored" : ""})` },
          { id: "s", header: "Stack", cell: (r: Doc) => r.stack },
          { id: "c", header: "Code commit", cell: (r: Doc) => r.code_commit || "-" },
          { id: "t", header: "Code tree hash", cell: (r: Doc) => short(r.code_tree_hash) },
          { id: "sp", header: "Spec hash", cell: (r: Doc) => short(r.spec_hash) },
          { id: "m", header: "Dataset manifest", cell: (r: Doc) => short(r.dataset?.manifest_sha256) },
          { id: "o", header: "OpenSearch service software", cell: (r: Doc) => r.service_software?.CurrentVersion || "-" },
          { id: "ch", header: "ClickHouse tag", cell: (r: Doc) => r.ch_tag || "-" },
          { id: "az", header: "AZ ID", cell: (r: Doc) => r.az_id || "-" },
          { id: "l", header: "Loader", cell: (r: Doc) => r.loader_setting ? ["os", "ch"].filter((s) => r.loader_setting[s]).map((s) => `${s} ${r.loader_setting[s].conc}`).join(", ") : "-" },
        ]} />
        {recs.map((r) => (
          <ExpandableSection key={`${r.job}-${r.stack}`} headerText={`${r.job} record`}>
            <pre className="mono">{JSON.stringify(r, null, 1)}</pre>
          </ExpandableSection>
        ))}
      </SpaceBetween>
    </ContentLayout>
  );
}

// SPDX-License-Identifier: Apache-2.0
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { bytes, Doc, num, useDoc } from "../data";
import { Chart, Freshness, Pt } from "./common";

const ser = (m: Record<string, Pt[]> | undefined) => Object.entries(m || {}).map(([title, data]) => ({ title, data }));

export function LoadingView() {
  const camp = useDoc("campaign");
  const { data: d, error } = useDoc("loading");
  const stacks: [string, Doc][] = Object.entries(d?.stacks || {}).filter(([, s]: [string, any]) => !s.down) as any;
  return (
    <ContentLayout header={<Header variant="h1" description="Per stack that is up. OpenSearch from its CloudWatch metrics; clients and ClickHouse from the host sampler.">Loading</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={camp.data} error={error || camp.error} />
        {!stacks.length && <Box>No stack is up.</Box>}
        {stacks.map(([run, s]) => {
          const docs: Pt[] = s.os_docs || [];
          const last = docs.length ? docs[docs.length - 1][1] : null;
          return (
            <Container key={run} header={<Header variant="h2" description={`jobs: ${s.jobs.map((j: string) => `${j} (${s.phases[j]})`).join(", ")}; current: ${s.current.filter((c: any) => c[1]).map((c: any) => `${c[0]} ${c[1]}`).join(", ") || "-"}`}>{run}</Header>}>
              <SpaceBetween size="m">
                <ColumnLayout columns={3} variant="text-grid">
                  <div><Box variant="awsui-key-label">OpenSearch searchable documents</Box><Box variant="h3">{num(last)}</Box><Box variant="small">domain total, refreshed every 10 s by the service</Box></div>
                  <div><Box variant="awsui-key-label">Write queue (max, last minute)</Box><Box variant="h3">{num((s.os_write_queue || []).slice(-1)[0]?.[1])}</Box></div>
                  <div><Box variant="awsui-key-label">Write rejections (max, last minute)</Box><Box variant="h3">{num((s.os_write_rejected || []).slice(-1)[0]?.[1])}</Box><Box variant="small">non-zero means 429 responses</Box></div>
                </ColumnLayout>
                <ColumnLayout columns={2}>
                  <div><Box variant="h4">OpenSearch documents</Box><Chart series={[{ title: "searchable documents", data: docs }]} /></div>
                  <div><Box variant="h4">OpenSearch indexing rate (per node average)</Box><Chart series={[{ title: "docs/s", data: s.os_indexing_rate || [] }]} unit="docs/s" /></div>
                  <div><Box variant="h4">Load client CPU</Box><Chart series={ser(s.client_cpu)} unit="%" /></div>
                  <div><Box variant="h4">Load client network out</Box><Chart series={ser(s.client_net_tx)} fmt={bytes} /></div>
                  <div><Box variant="h4">ClickHouse disk writes</Box><Chart series={ser(s.ch_disk_w)} fmt={bytes} /></div>
                </ColumnLayout>
                <Table variant="embedded" header={<Header variant="h3" description="Final per unit once it is archived">Archived load units</Header>}
                  items={(s.ingest_units || []).flatMap((u: Doc) => Object.entries(u.ingest?.targets || {}).map(([t, v]: [string, any]) => ({ ...v, t, u })))}
                  empty={<Box>No load unit archived yet on this stack</Box>}
                  columnDefinitions={[
                    { id: "u", header: "Unit", cell: (x: Doc) => `${x.u.round}-${x.u.test}-${x.u.side} ${x.u.attempt}` },
                    { id: "t", header: "Target", cell: (x: Doc) => x.t },
                    { id: "rows", header: "Rows", cell: (x: Doc) => num(x.rows) },
                    { id: "rps", header: "Rows/s", cell: (x: Doc) => num(x.rows_per_s) },
                    { id: "c", header: "In flight", cell: (x: Doc) => x.conc ?? "-" },
                    { id: "e", header: "Errors / rejected", cell: (x: Doc) => `${x.errors ?? 0} / ${x.rejected ?? 0}` },
                    { id: "s", header: "Status", cell: (x: Doc) => x.u.status },
                  ]} />
              </SpaceBetween>
            </Container>
          );
        })}
      </SpaceBetween>
    </ContentLayout>
  );
}

// SPDX-License-Identifier: Apache-2.0
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { useState } from "react";
import { bytes, Doc, useDoc } from "../data";
import { Chart, Freshness, Pt } from "./common";

const METRICS: { id: string; label: string; unit?: string; fmt?: (v: number) => string }[] = [
  { id: "cpu_pct", label: "CPU", unit: "%" },
  { id: "mem_used_pct", label: "Memory used", unit: "%" },
  { id: "disk_w_bps", label: "Disk write", fmt: bytes },
  { id: "disk_r_bps", label: "Disk read", fmt: bytes },
  { id: "net_rx_bps", label: "Network in", fmt: bytes },
  { id: "net_tx_bps", label: "Network out", fmt: bytes },
];

export function ResourcesView() {
  const camp = useDoc("campaign");
  const { data: d, error } = useDoc("resources");
  const [m, setM] = useState("cpu_pct");
  const mm = METRICS.find((x) => x.id === m)!;
  const stacks: [string, Doc][] = Object.entries(d?.stacks || {}).filter(([, s]: [string, any]) => !s.down) as any;
  return (
    <ContentLayout header={<Header variant="h1" description="Last 6 hours, one point per minute per host"
      actions={<SegmentedControl selectedId={m} onChange={(e) => setM(e.detail.selectedId)} options={METRICS.map((x) => ({ id: x.id, text: x.label }))} />}>Resources</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={camp.data} error={error || camp.error} />
        {!stacks.length && <Box>No stack is up.</Box>}
        {stacks.map(([run, s]) => {
          const hosts: [string, Doc[]][] = Object.entries(s.hosts || {}) as any;
          const pick = (pre: string) => hosts.filter(([h]) => h.startsWith(pre)).map(([h, v]) => ({ title: h, data: v.map((p) => [p.t, p[m]] as Pt) }));
          const dom = s.domain || {};
          return (
            <Container key={run} header={<Header variant="h2" description={`OpenSearch ${s.types.os_count} x ${s.types.os}, ClickHouse ${s.types.ch_count} x ${s.types.ch}, clients ${s.types.client}`}>{run}</Header>}>
              <ColumnLayout columns={2}>
                <div><Box variant="h4">ClickHouse nodes: {mm.label}</Box><Chart series={pick("ch")} unit={mm.unit} fmt={mm.fmt} /></div>
                <div><Box variant="h4">Load clients: {mm.label}</Box><Chart series={pick("cli")} unit={mm.unit} fmt={mm.fmt} /></div>
                <div><Box variant="h4">OpenSearch domain CPU (max over nodes)</Box><Chart series={[{ title: "CPU max", data: dom.CPUUtilization || [] }]} unit="%" /></div>
                <div><Box variant="h4">OpenSearch JVM memory pressure (max)</Box><Chart series={[{ title: "JVM pressure", data: dom.JVMMemoryPressure || [] }]} unit="%" /></div>
                <div><Box variant="h4">OpenSearch free storage (min node, MB)</Box><Chart series={[{ title: "free MB", data: dom.FreeStorageSpace || [] }]} unit="MB" /></div>
              </ColumnLayout>
            </Container>
          );
        })}
      </SpaceBetween>
    </ContentLayout>
  );
}

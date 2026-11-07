// SPDX-License-Identifier: Apache-2.0
import Box from "@cloudscape-design/components/box";
import ContentLayout from "@cloudscape-design/components/content-layout";
import Header from "@cloudscape-design/components/header";
import SegmentedControl from "@cloudscape-design/components/segmented-control";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { useState } from "react";
import { Doc, useDoc } from "../data";
import { Freshness, T } from "./common";

export function EventsView() {
  const camp = useDoc("campaign");
  const { data: d, error } = useDoc("events");
  const [f, setF] = useState("all");
  const ev: Doc[] = [...(d?.events || [])].reverse().filter((e) => f === "all" || e.level === "alert");
  return (
    <ContentLayout header={<Header variant="h1" counter={`(${ev.length})`}
      actions={<SegmentedControl selectedId={f} onChange={(e) => setF(e.detail.selectedId)} options={[{ id: "all", text: "All" }, { id: "alert", text: "Alerts only" }]} />}>
      Events and alerts</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={camp.data} error={error || camp.error} />
        <Table items={ev} variant="container" empty={<Box>No events</Box>} columnDefinitions={[
          { id: "t", header: "Time (Vancouver)", cell: (e: Doc) => <T v={e.t} /> },
          { id: "l", header: "Level", cell: (e: Doc) => e.level === "alert" ? <StatusIndicator type="warning">alert</StatusIndicator> : e.level },
          { id: "j", header: "Job", cell: (e: Doc) => e.job || "-" },
          { id: "k", header: "Kind", cell: (e: Doc) => e.kind },
          { id: "x", header: "Text", cell: (e: Doc) => e.text },
        ]} />
      </SpaceBetween>
    </ContentLayout>
  );
}

// SPDX-License-Identifier: Apache-2.0
import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import LineChart from "@cloudscape-design/components/line-chart";
import Popover from "@cloudscape-design/components/popover";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { ago, Doc, phaseStatus, toDate, utc, van, vanHM } from "../data";

export function T({ v }: { v: string | number | null | undefined }) {
  return <span title={utc(v)}>{van(v)}</span>;
}

export function Phase({ p }: { p: string }) {
  return <StatusIndicator type={phaseStatus(p)}>{p}</StatusIndicator>;
}

export function Expected({ k, text }: { k: string; text: string }) {
  return (
    <Popover header="Expected" content={text} triggerType="text" size="large">
      <Box variant="small" color="text-status-info">{k}: expected</Box>
    </Popover>
  );
}

// Data age from the publisher's timestamp and the engine's own check time. Stale past 10 minutes.
export function Freshness({ doc, error }: { doc: Doc | null; error: string | null }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 5000);
    return () => clearInterval(t);
  }, []);
  if (error && !doc) return <Alert type="error" header="Data not available">{error}</Alert>;
  if (!doc) return <StatusIndicator type="loading">Loading</StatusIndicator>;
  const gen = toDate(doc.publisher?.generated);
  const eng = toDate(doc.engine_checked);
  const age = gen ? now - gen.getTime() : Infinity;
  const eage = eng ? now - eng.getTime() : Infinity;
  const stale = age > 600_000 || eage > 600_000;
  return (
    <>
      <Box variant="small">
        Updated {gen ? ago(age) : "never"} (publisher), engine status {eng ? ago(eage) : "never"}
        {error ? `; last fetch failed: ${error}` : ""}
      </Box>
      {stale && (
        <Alert type="warning" header="Stale data">
          The {age > 600_000 ? "publisher" : "engine"} has not written new data for more than 10 minutes. The engine
          and the runs do not depend on this dashboard, so this says nothing about the runs themselves.
        </Alert>
      )}
    </>
  );
}

export type Pt = [number, number | null];

export function Chart({ series, unit, height = 180, fmt }: {
  series: { title: string; data: Pt[] }[];
  unit?: string;
  height?: number;
  fmt?: (v: number) => string;
}) {
  const s = series
    .map((x) => ({
      title: x.title,
      type: "line" as const,
      data: x.data.filter((p) => p[1] !== null && p[1] !== undefined).map((p) => ({ x: new Date(p[0] * 1000), y: p[1] as number })),
      valueFormatter: (v: number) => (fmt ? fmt(v) : `${v.toLocaleString("en-US", { maximumFractionDigits: 1 })}${unit ? " " + unit : ""}`),
    }))
    .filter((x) => x.data.length);
  if (!s.length) return <Box color="text-status-inactive">No samples yet</Box>;
  return (
    <LineChart
      series={s}
      height={height}
      xScaleType="time"
      xTickFormatter={(d) => vanHM(d as Date)}
      yTickFormatter={(v) => (fmt ? fmt(v) : v.toLocaleString("en-US", { maximumFractionDigits: 1 }))}
      i18nStrings={{ xTickFormatter: (d) => vanHM(d as Date) }}
      xTitle="Vancouver time"
      yTitle={unit}
      hideFilter
      empty={<Box>No samples</Box>}
      ariaLabel="time series"
    />
  );
}

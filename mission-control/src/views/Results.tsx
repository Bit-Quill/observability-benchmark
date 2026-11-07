// SPDX-License-Identifier: Apache-2.0
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import LineChart from "@cloudscape-design/components/line-chart";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { Doc, EXPECTED, num, useDoc } from "../data";
import { Expected, Freshness, Phase } from "./common";

type Row = { q: string; os?: Doc; ch?: Doc };

function testTables(units: Doc[]) {
  const by: Record<string, Record<string, Row>> = {};
  for (const u of units) {
    if (!u.queries || (u.side !== "os" && u.side !== "ch")) continue;
    const key = `${u.round} ${u.test}`;
    const t = (by[key] = by[key] || {});
    for (const [q, v] of Object.entries(u.queries)) {
      const r = (t[q] = t[q] || { q });
      (r as any)[u.side] = v; // the newest attempt wins (units are sorted by attempt)
    }
  }
  return by;
}

function ms(v: any) {
  return v === null || v === undefined ? "-" : num(v, v < 10 ? 2 : 1);
}

function Sweep({ name, s }: { name: string; s: Doc }) {
  const steps: Doc[] = s.steps || [];
  const ok = steps.filter((x) => x.rule_ok);
  const bad = steps.filter((x) => !x.rule_ok);
  return (
    <Container header={<Header variant="h3" description={`rule: ${s.rule?.objective || ""}, zero errors, client CPU < ${s.rule?.client_cpu_lt_pct ?? "-"}%; picked ${s.setting?.step || s.best || "-"}`}>{name}</Header>}>
      <LineChart
        height={200}
        xScaleType="linear"
        xTitle="requests in flight"
        yTitle="rows/s"
        hideFilter
        series={[
          { title: "passes the rule", type: "line", data: ok.map((x) => ({ x: x.conc, y: x.rows_per_s })) },
          { title: "fails the rule", type: "line", data: bad.map((x) => ({ x: x.conc, y: x.rows_per_s })) },
        ]}
        yTickFormatter={(v) => num(v)}
        ariaLabel={`${name} sweep`}
        empty={<Box>No steps</Box>}
      />
      <Table variant="embedded" items={steps} columnDefinitions={[
        { id: "s", header: "Step", cell: (x: Doc) => x.step },
        { id: "c", header: "In flight", cell: (x: Doc) => x.conc },
        { id: "r", header: "Rows/s", cell: (x: Doc) => num(x.rows_per_s) },
        { id: "l", header: "Request p50 / p99 (s)", cell: (x: Doc) => x.latency_p50_s ? `${num(x.latency_p50_s, 2)} / ${num(x.latency_p99_s, 2)}` : "-" },
        { id: "cpu", header: "Client CPU (max of clients)", cell: (x: Doc) => x.client_cpu_max_avg_pct === undefined || x.client_cpu_max_avg_pct === null ? "-" : `${num(x.client_cpu_max_avg_pct, 1)}%` },
        { id: "e", header: "Errors / 429", cell: (x: Doc) => `${x.errors ?? "-"} / ${x.throttled_429 ?? "-"}` },
        { id: "ok", header: "Rule", cell: (x: Doc) => x.rule_ok ? "passes" : <Box color="text-status-error">fails</Box> },
      ]} />
    </Container>
  );
}

export function ResultsView() {
  const camp = useDoc("campaign");
  const { data: d, error } = useDoc("results");
  const stacks: [string, Doc][] = Object.entries(d?.stacks || {}) as any;
  return (
    <ContentLayout header={<Header variant="h1" description="From result files archived so far. Times in ms, warm runs.">Results preview</Header>}>
      <SpaceBetween size="l">
        <Freshness doc={camp.data} error={error || camp.error} />
        <ExpandableSection headerText="Expected differences (not failures)" variant="container">
          <ul>{Object.entries(EXPECTED).map(([k, v]) => <li key={k}>{v}</li>)}</ul>
        </ExpandableSection>
        {stacks.map(([run, s]) => {
          const tables = testTables(s.units || []);
          const val = (s.units || []).filter((u: Doc) => u.validation).slice(-1)[0];
          return (
            <Container key={run} header={<Header variant="h2" actions={s.interim ? <Badge color="severity-medium">interim, not final</Badge> : <Badge color="green">final</Badge>}
              description={`jobs: ${Object.entries(s.jobs || {}).map(([j, p]) => `${j} (${p})`).join(", ")}; ${s.units?.length || 0} units archived`}>{run}</Header>}>
              <SpaceBetween size="m">
                {s.interim && <Alert type="info">{EXPECTED.interim}</Alert>}
                {val && (
                  <ColumnLayout columns={4} variant="text-grid">
                    {Object.entries(val.validation.counts || {}).map(([k, v]) => <div key={k}><Box variant="awsui-key-label">Answer check: {k}</Box><Box variant="h3">{String(v)}</Box></div>)}
                    <div><Box variant="awsui-key-label">Excluded from scoring</Box><Box>{(val.validation.excluded || []).join(", ") || "none"}</Box>
                      {(val.validation.excluded || []).some((q: string) => q === "QA11" || q === "QB11") && <Expected k="QA11 / QB11" text={`${EXPECTED.QA11} ${EXPECTED.QB11}`} />}</div>
                  </ColumnLayout>
                )}
                {Object.entries(tables).map(([test, rows]) => (
                  <ExpandableSection key={test} headerText={`${test}: ${Object.keys(rows).length} queries`} defaultExpanded={Object.keys(tables).length <= 2}>
                    <Table variant="embedded" items={Object.values(rows).sort((a, b) => a.q.localeCompare(b.q, "en", { numeric: true }))}
                      columnDefinitions={[
                        { id: "q", header: "Query", cell: (r: Row) => r.q },
                        { id: "o", header: "OpenSearch p50 / p95 / p99", cell: (r: Row) => r.os ? `${ms(r.os.p50)} / ${ms(r.os.p95)} / ${ms(r.os.p99)}` : "-" },
                        { id: "c", header: "ClickHouse p50 / p95 / p99", cell: (r: Row) => r.ch ? `${ms(r.ch.p50)} / ${ms(r.ch.p95)} / ${ms(r.ch.p99)}` : "-" },
                        { id: "r", header: "p50 ratio OS/CH", cell: (r: Row) => r.os?.p50 && r.ch?.p50 ? `${num(r.os.p50 / r.ch.p50, 2)}x` : "-" },
                        { id: "e", header: "Errors (OS / CH)", cell: (r: Row) => `${r.os?.errors ?? "-"} / ${r.ch?.errors ?? "-"}` },
                      ]} />
                  </ExpandableSection>
                ))}
                <ExpandableSection headerText="Conductor steps">
                  <Table variant="embedded" items={s.steps || []} columnDefinitions={[
                    { id: "k", header: "Step", cell: (x: Doc) => x.key },
                    { id: "s", header: "Status", cell: (x: Doc) => <Phase p={x.status === "done" ? "done" : x.status === "failed" ? "halted" : x.status} /> },
                  ]} />
                </ExpandableSection>
              </SpaceBetween>
            </Container>
          );
        })}
        <Header variant="h2" description="Load concurrency sweeps: rows/s per step, and the setting each froze">Loader sweeps</Header>
        {Object.entries(d?.sweeps || {}).map(([n, s]) => <Sweep key={n} name={n} s={s as Doc} />)}
        {!Object.keys(d?.sweeps || {}).length && <Box>No sweep record yet.</Box>}
        <Header variant="h2" description="Written by the tuning job: candidates, the measured objective and the rule's pick">Tuning</Header>
        {(d?.tuning || []).map((t: Doc) => (
          <ExpandableSection key={t.file} headerText={t.file} variant="container">
            <pre className="mono">{JSON.stringify(t.record, null, 1)}</pre>
          </ExpandableSection>
        ))}
        {!(d?.tuning || []).length && <Box>No tuning selection record yet.</Box>}
      </SpaceBetween>
    </ContentLayout>
  );
}

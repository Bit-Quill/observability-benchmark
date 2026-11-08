// SPDX-License-Identifier: Apache-2.0
// Expected quick-mode readings (published by the engine with every quick job), so they do not read as failures.
import { Doc } from "../data";

export function QuickNotes({ j }: { j: Doc | undefined }) {
  const ns: string[] = j?.quick_notes || [];
  if (!ns.length) return null;
  return <div className="quick-notes">{ns.map((n, i) => <div key={i} className="k"><b>Quick mode:</b> {n}</div>)}</div>;
}

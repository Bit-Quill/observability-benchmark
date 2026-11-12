// SPDX-License-Identifier: Apache-2.0
// Expected quick-mode readings (published by the engine with every quick job), so they do not read as failures.
// Folded to one line so the header, timeline and matrix stay above the fold at 1440x900.
import { Doc } from "../data";

export function QuickNotes({ j }: { j: Doc | undefined }) {
  const ns: string[] = j?.quick_notes || [];
  if (!ns.length) return null;
  return (
    <details className="quick-notes">
      <summary className="k"><b>Quick mode:</b> {ns.length === 1 ? "1 expected reading" : `${ns.length} expected readings`} (not scored, not failures)</summary>
      {ns.map((n, i) => <div key={i} className="k">{n}</div>)}
    </details>
  );
}

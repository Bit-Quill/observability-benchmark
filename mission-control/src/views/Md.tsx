// SPDX-License-Identifier: Apache-2.0
// A small renderer for the markdown subset the workloads-appendix generator writes (fenced code, pipe tables,
// <details> blocks, headings, list items, paragraphs, inline code, bold and italics). It builds React elements and
// never injects HTML.
import { ReactNode } from "react";
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import ExpandableSection from "@cloudscape-design/components/expandable-section";

const ENT: Record<string, string> = { "&lt;": "<", "&gt;": ">", "&amp;": "&", "&quot;": '"', "&#39;": "'" };
const plain = (s: string) => s.replace(/<\/?[a-z][^>]*>/gi, "").replace(/&(lt|gt|amp|quot|#39);/g, (m) => ENT[m] || m);

function inline(s: string, key = 0): ReactNode[] {
  const out: ReactNode[] = [];
  const re = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*\s][^*]*\*|\[[^\]]+\]\([^)]+\))/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let i = 0;
  while ((m = re.exec(s))) {
    if (m.index > last) out.push(plain(s.slice(last, m.index)));
    const t = m[0];
    const k = `${key}-${i++}`;
    if (t.startsWith("`")) out.push(<code key={k} className="ic">{t.slice(1, -1)}</code>);
    else if (t.startsWith("**")) out.push(<b key={k}>{plain(t.slice(2, -2))}</b>);
    else if (t.startsWith("[")) out.push(plain(t.slice(1, t.indexOf("]"))));
    else out.push(<i key={k}>{plain(t.slice(1, -1))}</i>);
    last = m.index + t.length;
  }
  if (last < s.length) out.push(plain(s.slice(last)));
  return out;
}

function cells(line: string): string[] {
  const t = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const out: string[] = [];
  let cur = "", code = false;
  for (let i = 0; i < t.length; i++) {
    const ch = t[i];
    if (ch === "`") code = !code;
    if (ch === "\\" && t[i + 1] === "|") { cur += "|"; i++; continue; }
    if (ch === "|" && !code) { out.push(cur.trim()); cur = ""; continue; }
    cur += ch;
  }
  out.push(cur.trim());
  return out;
}

export function Fence({ text, label }: { text: string; label?: string }) {
  return (
    <div className="fence">
      <div className="fence-h"><span className="k">{label || ""}</span>
        <CopyToClipboard variant="inline" textToCopy={text} copySuccessText="copied" copyErrorText="copy failed" textToDisplay="copy" /></div>
      <div className="mono">{text}</div>
    </div>
  );
}

function blocks(lines: string[], depth = 0): ReactNode[] {
  const out: ReactNode[] = [];
  let i = 0, n = 0;
  while (i < lines.length) {
    const l = lines[i];
    const k = `${depth}-${n++}`;
    if (l.startsWith("```")) {
      const lang = l.slice(3).trim();
      const body: string[] = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) body.push(lines[i++]);
      i++;
      out.push(<Fence key={k} text={body.join("\n")} label={lang} />);
      continue;
    }
    if (l.trim() === "<details>") {
      let d = 1, j = i + 1;
      const inner: string[] = [];
      let summary = "";
      for (; j < lines.length; j++) {
        const t = lines[j].trim();
        if (t === "<details>") d++;
        if (t === "</details>") { d--; if (!d) break; }
        if (d === 1 && !summary && t.startsWith("<summary>")) { summary = t.replace(/<\/?summary>/g, ""); continue; }
        inner.push(lines[j]);
      }
      out.push(<ExpandableSection key={k} variant="footer" headerText={plain(summary)}>{blocks(inner, depth + 1)}</ExpandableSection>);
      i = j + 1;
      continue;
    }
    if (l.startsWith("|")) {
      const rows: string[][] = [];
      while (i < lines.length && lines[i].startsWith("|")) {
        if (!/^\|[\s|:-]+\|?\s*$/.test(lines[i])) rows.push(cells(lines[i]));
        i++;
      }
      const [h, ...b] = rows;
      out.push(
        <table key={k} className="qt md"><thead><tr>{h.map((c, x) => <th key={x}>{inline(c, x)}</th>)}</tr></thead>
          <tbody>{b.map((r, y) => <tr key={y}>{r.map((c, x) => <td key={x}>{inline(c, x)}</td>)}</tr>)}</tbody></table>,
      );
      continue;
    }
    if (/^#{1,6} /.test(l)) { out.push(<div key={k} className="sec">{inline(l.replace(/^#+ /, ""))}</div>); i++; continue; }
    if (/^\s*- /.test(l)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*- /.test(lines[i])) items.push(lines[i++].replace(/^\s*- /, ""));
      out.push(<ul key={k} className="md-ul">{items.map((t, x) => <li key={x}>{inline(t, x)}</li>)}</ul>);
      continue;
    }
    if (!l.trim()) { i++; continue; }
    const para: string[] = [];
    while (i < lines.length && lines[i].trim() && !/^(```|\||#{1,6} |\s*- |<details>)/.test(lines[i].trim() === "<details>" ? "<details>" : lines[i])) para.push(lines[i++]);
    if (!para.length) { para.push(lines[i++]); }
    out.push(<p key={k} className="md-p">{inline(para.join(" "))}</p>);
  }
  return out;
}

export function Md({ text }: { text?: string | null }) {
  if (!text) return null;
  return <div className="md">{blocks(text.split("\n"))}</div>;
}

// SPDX-License-Identifier: Apache-2.0
// D-197: the types of compare-view.js (plain JavaScript, so `obench report --compare` can inline it as it is).
export function renderCompare(model: Record<string, any>): string;
export function attachCompare(root: HTMLElement, model: Record<string, any>): () => void;
export function queryPanel(model: Record<string, any>, tier: number, qid: string): string;
export function esc(s: unknown): string;
export function fmtMs(v: unknown): string;
export function tailOf(f: Record<string, any>, s: string): { k: string; v: number | null; n: unknown };

// SPDX-License-Identifier: Apache-2.0
// The comparison view's HTML (compare-view.js) goes through DOMPurify before React puts it in the page, a second
// guard behind compare-view.js's own esc(): any script, event handler or javascript: URL a report value smuggled in
// is dropped. The HTML and SVG profiles keep the view's markup, its class and data-* attributes included.
import createDOMPurify, { type WindowLike } from "dompurify";

// win: the page's window; the tests pass a jsdom one
export function safeHtml(html: string, win: WindowLike = window): string {
  return createDOMPurify(win).sanitize(html, { USE_PROFILES: { html: true, svg: true } });
}

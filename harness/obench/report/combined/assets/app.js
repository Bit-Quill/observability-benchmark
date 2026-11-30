/* SPDX-License-Identifier: Apache-2.0 */
/* Combined summary: charts and interactions. Every mark is drawn from the embedded model (id="model"), which
   build_page.py writes from the raw unit records. Two views: relative (OpenSearch time / ClickHouse time, shown
   as %) and absolute (milliseconds). The verdict of a query never depends on the view. */
(function () {
  "use strict";
  const M = JSON.parse(document.getElementById("model").textContent);
  const JOBS = M.jobs;
  const SETS = JSON.parse(document.getElementById("sets").textContent);
  JOBS.forEach(j => { const s = SETS.runs[j.wl + "|" + j.label]; j.slices = s.slices; j.dflt = s.dflt; j.tag = s.tag; });
  const runName = j => j.wl + " " + j.label + (j.dflt ? "" : " (" + j.tag + ")");
  const W = {}; SETS.wls.forEach(w => { W[w] = JOBS.filter(j => j.wl === w); });
  const FIRSTWL = SETS.wls[0];
  const MAIN = JOBS.findIndex(j => j.wl + "|" + j.label === SETS.main);
  const RM = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const DUR = RM ? 0 : 420;
  let MODE = /abs/.test(location.hash) ? "abs" : "rel";
  const renders = [];

  /* ---------- formatting (build_page.py formats the static text with the same rules) ---------- */
  const MINUS = "\u2212";
  const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
  const sgn = v => (v > 0 ? "+" : v < 0 ? MINUS : "");
  function fms(v) { const a = Math.abs(v); return a < 100 ? a.toFixed(1) : nf0.format(Math.round(a)); }
  function fmsU(v) { return fms(v) + " ms"; }
  function fmsS(v) { return (Math.abs(v) < 0.05 ? "" : sgn(v)) + fms(v) + " ms"; }
  function fpct(r) {
    const p = (r - 1) * 100, a = Math.abs(p), s = a < 10 ? a.toFixed(1) : nf0.format(Math.round(a));
    return (s === "0.0" ? "" : sgn(p)) + s + "%";
  }
  const fx = r => (r >= 1 ? r : 1 / r).toFixed(2) + "\u00d7";
  const who = r => (r >= 1 ? "ClickHouse" : "OpenSearch");
  const VLBL = { ch: "ClickHouse faster", os: "OpenSearch faster", nd: "no measurable difference" };
  const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const qnum = q => (q[0] === "Q" ? +q.slice(1) : +q.slice(1).replace("R", "") + (q.endsWith("R") ? 0.5 : 0));

  /* ---------- tooltip: the mark nearest the pointer, the tooltip anchored to that mark ---------- */
  const tip = document.getElementById("tip");
  const REG = new WeakMap();
  const REACH = 22;
  let pinned = null, hot = null, raf = 0;
  function tipHtml(el) { return el.__tipf ? el.__tipf() : (el.getAttribute("data-tip") || ""); }
  function place(el) {
    const r = el.getBoundingClientRect(), tw = tip.offsetWidth, th = tip.offsetHeight;
    const vw = document.documentElement.clientWidth, vh = window.innerHeight;
    const x = Math.max(8, Math.min(vw - tw - 8, r.left + r.width / 2 - tw / 2));
    let y = r.top - th - 10;
    if (y < 8) y = Math.min(vh - th - 8, r.bottom + 10);
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  function showAt(el) {
    if (hot && hot !== el) hot.classList.remove("tiphot");
    hot = el; el.classList.add("tiphot");
    tip.innerHTML = tipHtml(el); tip.hidden = false; place(el);
  }
  function hide(force) {
    if (pinned && !force) return;
    pinned = null; tip.hidden = true;
    if (hot) { hot.classList.remove("tiphot"); hot = null; }
  }
  function nearest(svg, cx, cy, reach) {
    const set = REG.get(svg);
    if (!set) return null;
    let best = null, bs = Infinity;
    for (const el of set) {
      if (!el.isConnected) { set.delete(el); continue; }
      const r = el.getBoundingClientRect();
      if (!r.width && !r.height) continue;
      const ex = Math.max(r.left - cx, 0, cx - r.right), ey = Math.max(r.top - cy, 0, cy - r.bottom);
      const e2 = ex * ex + ey * ey;
      if (e2 > reach * reach) continue;
      const mx = r.left + r.width / 2 - cx, my = r.top + r.height / 2 - cy;
      const sc = e2 + 0.15 * (mx * mx + my * my);
      if (sc < bs) { bs = sc; best = el; }
    }
    return best;
  }
  function hookSvg(svg) {
    svg.addEventListener("pointermove", ev => {
      if (ev.pointerType === "touch" || pinned) return;
      const cx = ev.clientX, cy = ev.clientY;
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        const el = nearest(svg, cx, cy, REACH);
        if (el) { if (el !== hot || tip.hidden) showAt(el); } else hide();
      });
    });
    svg.addEventListener("pointerleave", () => { cancelAnimationFrame(raf); hide(); });
    svg.addEventListener("pointerdown", ev => {
      if (ev.pointerType === "mouse") return;
      const el = nearest(svg, ev.clientX, ev.clientY, REACH + 12);
      if (el) { pinned = null; showAt(el); pinned = el; ev.stopPropagation(); }
    });
  }
  function bindTip(sel, html) {
    sel.each(function (d) {
      const el = this;
      el.__tipf = () => html(d);
      el.setAttribute("tabindex", "0"); el.setAttribute("role", "img");
      el.setAttribute("aria-label", html(d).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
      const svg = el.ownerSVGElement;
      if (!svg) return;
      let set = REG.get(svg);
      if (!set) { set = new Set(); REG.set(svg, set); hookSvg(svg); }
      set.add(el);
    });
    // focus (keyboard) shows the tip; blur hides it only when it is this mark's and not pinned to it, so a tap on
    // another chart, which moves the focus, keeps the tooltip that tap pinned
    sel.on("focus", function () { if (!pinned) showAt(this); }).on("blur", function () { if (hot === this && pinned !== this) hide(true); });
  }
  // a tap (touch or pen) on a cell shows and pins its tooltip; a second tap on the pinned cell opens the query
  // panel, as a click does with a mouse
  let swallow = false;
  function bindCells(root) {
    root.addEventListener("pointerdown", ev => {
      swallow = false;
      if (ev.pointerType === "mouse") return;
      const c = ev.target.closest("[data-tip]");
      if (!c || !root.contains(c) || pinned === c) return;
      pinned = null; showAt(c); pinned = c; swallow = true; ev.stopPropagation();
    });
    root.addEventListener("pointerover", ev => {
      const c = ev.target.closest("[data-tip]");
      if (c && root.contains(c) && ev.pointerType !== "touch") showAt(c);
    });
    root.addEventListener("pointerout", ev => {
      const c = ev.target.closest("[data-tip]");
      if (c && !c.contains(ev.relatedTarget)) hide();
    });
  }
  document.addEventListener("pointerdown", ev => { if (pinned && !tip.contains(ev.target)) hide(true); });
  window.addEventListener("scroll", () => { if (hot && !tip.hidden) place(hot); }, { passive: true });

  /* ---------- scales ---------- */
  const RT = [0.125, 0.25, 0.33333, 0.5, 0.66667, 0.8, 1, 1.25, 1.5, 2, 3, 4, 6, 8, 10, 12, 16, 32];
  const MT = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000];
  const DT = [-10000, -1000, -100, -10, -1, 0, 1, 10, 100, 1000, 10000];
  const msTick = v => (v >= 1000 ? (v / 1000) + " s" : v + " ms");
  const rTick = r => { if (Math.abs(r - 1) < 1e-9) return "equal"; const p = Math.round((r - 1) * 100); return (p > 0 ? "+" : MINUS) + nf0.format(Math.abs(p)) + "%"; };
  const dTick = v => (v === 0 ? "0" : sgn(v) + (Math.abs(v) >= 1000 ? Math.abs(v) / 1000 + " s" : Math.abs(v) + " ms"));
  function ratioDomain(vals, pad) {
    let lo = Math.min(1, d3.min(vals)), hi = Math.max(1, d3.max(vals));
    pad = pad || 1.12; return [lo / pad, hi * pad];
  }
  function msDomain(vals, pad) { pad = pad || 1.35; return [d3.min(vals) / pad, d3.max(vals) * pad]; }
  function diffDomain(vals) {
    const lo = Math.min(-1, d3.min(vals)), hi = Math.max(1, d3.max(vals));
    return [lo < 0 ? lo * 1.4 : lo, hi * 1.4];
  }
  function axisX(g, x, ticks, fmt, h) {
    const T = ticks.filter(t => t >= x.domain()[0] && t <= x.domain()[1]);
    const a = g.selectAll("g.tk").data(T, d => d).join(e => { const k = e.append("g").attr("class", "tk"); k.append("line"); k.append("text"); return k; });
    a.attr("transform", d => "translate(" + x(d) + ",0)");
    a.select("line").attr("y1", 0).attr("y2", h).attr("class", d => (d === 1 || d === 0) && fmt !== msTick ? "ref" : "grid");
    a.select("text").attr("y", h + 14).attr("text-anchor", "middle").text(fmt);
    return T;
  }
  function dropTicks(T, x, minGap) {
    const ref = T.filter(t => t === 1 || t === 0).map(x);
    let last = -1e9;
    return T.filter(t => {
      const p = x(t);
      if (t === 1 || t === 0) { last = p; return true; }
      if (Math.abs(p - last) < minGap || ref.some(r => Math.abs(p - r) < minGap)) return false;
      last = p; return true;
    });
  }
  const W_ = el => Math.max(300, el.clientWidth);

  /* ---------- mode switch ---------- */
  function setMode(m, push) {
    MODE = m;
    document.body.classList.toggle("mode-abs", m === "abs");
    document.body.classList.toggle("mode-rel", m === "rel");
    document.querySelectorAll("[data-mode]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.mode === m)));
    if (push) history.replaceState(null, "", m === "abs" ? "#abs" : "#rel");
    renders.forEach(f => f(true));
    if (openQ) drawDrawer(openQ.wl, openQ.q);
  }
  document.querySelectorAll("[data-mode]").forEach(b => b.addEventListener("click", () => setMode(b.dataset.mode, true)));

  /* ======================= 1. every run at a glance ======================= */
  function runStrip(el, wl) {
    const jobs = W[wl];
    function draw() {
      const w = W_(el), narrow = w < 460, lw = narrow ? 96 : Math.min(158, w * 0.32), rw = narrow ? 68 : 92, row = 52;
      const h = jobs.length * row, m = { t: 20, b: 30 };
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h + m.t + m.b);
      svg.selectAll("*").remove();
      const g = svg.append("g").attr("transform", "translate(0," + m.t + ")");
      const x0 = lw + 10, x1 = w - rw - 14;
      let x;
      if (MODE === "rel") {
        x = d3.scaleLog().domain(ratioDomain(JOBS.flatMap(j => [j.overall.lo, j.overall.hi, j.first.ratio]), 1.06)).range([x0, x1]);
        axisX(g.append("g").attr("class", "ax"), x, dropTicks(RT.filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 44), rTick, h);
      } else {
        x = d3.scaleLog().domain(msDomain(JOBS.flatMap(j => [j.gm.os, j.gm.ch]), 1.7)).range([x0, x1]);
        axisX(g.append("g").attr("class", "ax"), x, dropTicks(MT.filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 44), msTick, h);
      }
      g.append("text").attr("class", "colh").attr("x", w - rw + 8).attr("y", -8).text(MODE === "rel" ? "OS vs CH" : "OS \u2212 CH");
      jobs.forEach((d, i) => {
        const r = g.append("g").attr("transform", "translate(0," + (i * row + row / 2) + ")");
        const lt = r.append("text").attr("class", "lab").attr("x", 0).attr("y", -3).text(wl + " " + d.label);
        if (!d.dflt) lt.append("tspan").attr("class", "sub tag").text("  " + d.tag);
        r.append("text").attr("class", "sub").attr("x", 0).attr("y", 12).text(fmtRows(d.rows) + " rows" + (narrow ? "" : ", " + d.overall.n + " queries"));
        if (!d.dflt) r.insert("rect", ":first-child").attr("class", "altbg").attr("x", -6).attr("y", -row / 2 + 2).attr("width", w + 6).attr("height", row - 4);
        if (MODE === "rel") {
          const yh = -7, yf = 9;
          r.append("line").attr("class", "ci").attr("x1", x(d.overall.lo)).attr("x2", x(d.overall.hi)).attr("y1", yh).attr("y2", yh);
          const pt = r.append("path").attr("class", "mk f-ch").attr("d", circleP(x(d.overall.ratio), yh, 5)).datum(d);
          const fr = r.append("path").attr("class", "first").attr("d", diamond(x(d.first.ratio), yf, 5)).datum(d);
          r.append("text").attr("class", "val").attr("x", w - rw + 8).attr("y", yh + 4).text(fpct(d.overall.ratio));
          r.append("text").attr("class", "val sm").attr("x", w - rw + 8).attr("y", yf + 4).text(fpct(d.first.ratio));
          bindTip(pt, d => "<b>" + wl + " " + d.label + "</b>, from each query's median<br>OpenSearch takes <b>" + fpct(d.overall.ratio) + "</b> longer than ClickHouse (" + fx(d.overall.ratio) + "), the geometric mean over " + d.overall.n + " queries<br>95% interval " + fpct(d.overall.lo) + " to " + fpct(d.overall.hi));
          bindTip(fr, d => "<b>" + wl + " " + d.label + "</b>, from each query's first execution (TC-SER-02)<br>OpenSearch takes <b>" + fpct(d.first.ratio) + "</b> longer than ClickHouse, over " + d.first.n + " queries");
        } else {
          const gap = gmGap(d);
          r.append("line").attr("class", "conn").attr("x1", x(d.gm.ch)).attr("x2", x(d.gm.os)).attr("y1", 0).attr("y2", 0);
          const c = r.append("path").attr("class", "mk f-ch").attr("d", squareP(x(d.gm.ch), 0, 5)).datum(d);
          const o = r.append("path").attr("class", "mk f-os").attr("d", circleP(x(d.gm.os), 0, 5.5)).datum(d);
          r.append("text").attr("class", "vlab").attr("x", x(d.gm.ch) - 9).attr("y", 4).attr("text-anchor", "end").text(ms1(d.gm.ch));
          r.append("text").attr("class", "vlab").attr("x", x(d.gm.os) + 10).attr("y", 4).text(ms1(d.gm.os));
          r.append("text").attr("class", "val").attr("x", w - rw + 8).attr("y", 4).text(sgn(gap) + ms1(gap) + " ms");
          bindTip(c, d => "<b>" + wl + " " + d.label + "</b>, ClickHouse<br>typical query time: <b>" + ms1(d.gm.ch) + " ms" + "</b> (geometric mean of the " + d.overall.n + " query medians)");
          bindTip(o, d => "<b>" + wl + " " + d.label + "</b>, OpenSearch<br>typical query time: <b>" + ms1(d.gm.os) + " ms" + "</b> (geometric mean of the " + d.overall.n + " query medians)<br>" + ms1(d.gm.os) + " ms" + " \u2212 " + ms1(d.gm.ch) + " ms" + " = <b>" + sgn(gap) + ms1(gap) + " ms" + "</b>");
        }
      });
    }
    renders.push(draw); draw();
  }
  const ms1 = v => Math.abs(v).toFixed(1);
  const gmGap = j => +(+j.gm.os.toFixed(1) - +j.gm.ch.toFixed(1)).toFixed(1);
  const circleP = (x, y, r) => "M" + (x - r) + "," + y + "a" + r + "," + r + " 0 1,0 " + 2 * r + ",0a" + r + "," + r + " 0 1,0 " + -2 * r + ",0";
  const squareP = (x, y, r) => "M" + (x - r) + "," + (y - r) + "h" + 2 * r + "v" + 2 * r + "h" + -2 * r + "z";
  const diamond = (x, y, r) => "M" + x + "," + (y - r) + "l" + r + "," + r + "l" + -r + "," + r + "l" + -r + "," + -r + "z";
  const crossP = (x, y, r) => "M" + (x - r) + "," + (y - r) + "L" + (x + r) + "," + (y + r) + "M" + (x - r) + "," + (y + r) + "L" + (x + r) + "," + (y - r);
  function fmtRows(n) { const w = v => String(+v); return n >= 1e9 ? w((n / 1e9).toFixed(1)) + " billion" : n >= 1e6 ? w((n / 1e6).toFixed(n >= 1e8 ? 0 : 1)) + " million" : nf0.format(n); }

  /* ======================= 2. every query, every run (matrix) ======================= */
  function cellColor(c) {
    if (!c) return null;
    if (MODE === "rel") {
      const k = Math.min(1, Math.abs(Math.log(c.ratio)) / Math.log(6));
      return { k, side: c.ratio >= 1 ? "ch" : "os" };
    }
    const a = Math.abs(c.diff), k = Math.min(1, Math.log10(1 + a) / Math.log10(5001));
    return { k, side: c.diff >= 0 ? "ch" : "os" };
  }
  function matrix(el, wl) {
    const jobs = W[wl], cat = M.catalog[wl];
    const ids = Array.from(new Set(jobs.flatMap(j => Object.keys(j.queries)))).sort((a, b) => qnum(a) - qnum(b));
    const sortSel = el.parentNode.querySelector("select.sort");
    function lvl(q) { const j = jobs.find(j => j.queries[q]); return (j.queries[q].cats || [])[0] || "zz"; }
    function draw() {
      const order = (sortSel && sortSel.value) || "catalog";
      let rows = ids.slice();
      const mainRun = jobs[jobs.length - 1];
      const unsc = q => !!jobs.find(j => j.queries[q] && j.queries[q].unscored_reason);
      const key = q => { const c = (mainRun.queries[q] || {}).cmp; return c ? (MODE === "rel" ? Math.log(c.ratio) : c.diff) : -1e12; };
      if (order === "gap") rows.sort((a, b) => key(b) - key(a));
      if (order === "os") rows.sort((a, b) => key(a) - key(b));
      const groups = [];
      if (order === "catalog") {
        const gk = q => unsc(q) ? "~unscored" : lvl(q);
        rows.forEach(q => { const k = gk(q); let g = groups.find(x => x.k === k); if (!g) { g = { k, qs: [] }; groups.push(g); } g.qs.push(q); });
        groups.sort((a, b) => (a.k === "~unscored") - (b.k === "~unscored") || a.k.localeCompare(b.k, "en", { numeric: true }));
      } else {
        groups.push({ k: "scored", qs: rows.filter(q => !unsc(q)) }); groups.push({ k: "~unscored", qs: rows.filter(unsc) });
      }
      const head = "<thead><tr><th scope=col class=qh>Query</th>" + jobs.map(j => "<th scope=col>" + j.label + "<span>" + fmtRows(j.rows) + "</span><span>noise \u00b1" + fpct(1 + j.thr).replace("+", "") + "</span>" + (j.dflt ? "" : "<span class=altt>" + esc(j.tag) + "</span>") + "</th>").join("") + "<th scope=col class=cons>Verdicts</th></tr></thead>";
      let body = "";
      groups.forEach(g => {
        if (!g.qs.length) return;
        const lab = g.k === "~unscored" ? (wl === "W1" ? "Not scored: Q0, a reference for the cost of a request (100 timestamps, no sort)" : "Not scored: each WnnR is the earlier text of Wnn, with a time window that matched every row") : g.k === "scored" ? "Scored queries, sorted by the " + mainRun.label + " run" : (cat.labels[g.k] || g.k);
        body += "<tr class=grp><th colspan=" + (jobs.length + 2) + " scope=colgroup>" + esc(lab) + "</th></tr>";
        g.qs.forEach(q => {
          const any = jobs.find(j => j.queries[q]).queries[q];
          body += "<tr data-q='" + q + "' tabindex=0><th scope=row class=qh><b>" + q + "</b><span>" + esc(any.title || "") + "</span></th>";
          jobs.forEach(j => {
            const x = j.queries[q];
            if (!x) { body += "<td class=na>n/a</td>"; return; }
            const c = x.cmp, scored = j.scored.includes(q);
            if (!c) { body += "<td class='na ex' data-tip='" + esc("<b>" + q + " " + j.label + "</b><br>" + (x.excluded || "no timed execution on one system")) + "'>" + (x.excluded === "failed executions" ? "fail" : "n/a") + "</td>"; return; }
            const col = cellColor(c), v = c.verdict;
            const txt = MODE === "rel" ? fpct(c.ratio) : fmsS(c.diff).replace(" ms", "");
            const cls = ["v-" + v, scored ? "" : "unsc"].join(" ");
            const why = !scored ? (x.excluded ? "not scored in this run: " + x.excluded : "not scored: " + (x.unscored_reason || "")) : "";
            const tipTxt = "<b>" + q + " " + j.label + "</b><br>median OpenSearch " + fmsU(x.os.p50) + ", ClickHouse " + fmsU(x.ch.p50) + "<br>" + fpct(c.ratio) + ", " + fmsS(c.diff) + "<br>" + VLBL[v] + " (noise limit \u00b1" + fpct(1 + j.thr).replace("+", "") + ")" + (why ? "<br>" + esc(why) : "");
            body += "<td class='" + cls + "' style='--k:" + (v === "nd" ? 0 : col.k.toFixed(3)) + "' data-side='" + col.side + "' data-tip='" + esc(tipTxt) + "'><span class=cv>" + (v === "nd" ? "\u2248 " : "") + txt + "</span>" + (scored ? "" : "<i>" + (x.excluded === "answer check" ? "ans" : x.excluded === "failed executions" ? "fail" : "ref") + "</i>") + "</td>";
          });
          const C = (M.consistency[wl].queries[q] || { v: [] });
          body += "<td class=cons><span class=strip>" + C.v.map(v => "<i class='s-" + (v || "none") + "'></i>").join("") + "</span></td></tr>";
        });
      });
      el.innerHTML = "<table class=mx>" + head + "<tbody>" + body + "</tbody></table>";
      el.querySelectorAll("tr[data-q]").forEach(tr => {
        const go = () => openDrawer(wl, tr.dataset.q);
        tr.addEventListener("click", () => { if (swallow) { swallow = false; return; } hide(true); go(); });
        tr.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
      });
    }
    bindCells(el);
    if (sortSel) sortSel.addEventListener("change", draw);
    renders.push(draw); draw();
  }

  /* ======================= 3. relative against absolute ======================= */
  function quadrant(el) {
    const sel = el.parentNode.querySelector("select.run");
    JOBS.forEach((j, i) => { const o = document.createElement("option"); o.value = i; o.textContent = runName(j); sel.appendChild(o); });
    sel.value = String(Math.max(0, MAIN));
    function draw() {
      const j = JOBS[+sel.value], w = W_(el), h = Math.min(420, Math.max(300, w * 0.55)), m = { l: 56, r: 14, t: 14, b: 40 };
      const pts = j.scored.map(q => ({ q, x: j.queries[q], c: j.queries[q].cmp }));
      const x = d3.scaleSymlog().constant(1).domain(diffDomain(pts.map(p => p.c.diff))).range([m.l, w - m.r]);
      const y = d3.scaleLog().domain(ratioDomain(pts.map(p => p.c.ratio), 1.15)).range([h - m.b, m.t]);
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h);
      svg.selectAll("*").remove();
      const thr = j.thr;
      svg.append("rect").attr("class", "band").attr("x", m.l).attr("width", w - m.l - m.r).attr("y", y(1 + thr)).attr("height", Math.max(0, y(Math.max(1 - thr, y.domain()[0])) - y(1 + thr)));
      const TX = dropTicks(DT.filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 40);
      TX.forEach(t => { svg.append("line").attr("class", t === 0 ? "ref" : "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", m.t).attr("y2", h - m.b); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", h - m.b + 14).attr("text-anchor", "middle").text(dTick(t)); });
      const TY = dropTicks(RT.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 16);
      TY.forEach(t => { svg.append("line").attr("class", t === 1 ? "ref" : "grid").attr("x1", m.l).attr("x2", w - m.r).attr("y1", y(t)).attr("y2", y(t)); svg.append("text").attr("class", "tkl").attr("x", m.l - 6).attr("y", y(t) + 4).attr("text-anchor", "end").text(rTick(t)); });
      svg.append("text").attr("class", "axl").attr("x", w - m.r).attr("y", h - 6).attr("text-anchor", "end").text("OpenSearch median \u2212 ClickHouse median, per query");
      svg.append("text").attr("class", "axl").attr("x", m.l).attr("y", m.t - 2).text("OpenSearch time vs ClickHouse (log scale)");
      const g = svg.append("g").selectAll("path").data(pts).join("path")
        .attr("class", p => "mk f-" + p.c.verdict).attr("d", p => p.c.verdict === "os" ? circleP(x(p.c.diff), y(p.c.ratio), 4.5) : p.c.verdict === "ch" ? squareP(x(p.c.diff), y(p.c.ratio), 4) : diamond(x(p.c.diff), y(p.c.ratio), 5));
      bindTip(g, p => "<b>" + p.q + "</b> " + esc(p.x.title) + "<br>" + j.wl + " " + j.label + ": OpenSearch " + fmsU(p.x.os.p50) + ", ClickHouse " + fmsU(p.x.ch.p50) + "<br>" + fpct(p.c.ratio) + " (" + fx(p.c.ratio) + "), " + fmsS(p.c.diff) + "<br>" + VLBL[p.c.verdict]);
      g.on("dblclick", (ev, p) => openDrawer(j.wl, p.q));
      const named = Array.from(el.parentNode.querySelectorAll("p a.ql")).map(a => a.dataset.open.split(":")[1]);
      const lab = pts.slice().sort((a, b) => Math.abs(b.c.diff) - Math.abs(a.c.diff)).slice(0, 3)
        .concat(pts.slice().sort((a, b) => Math.abs(Math.log(b.c.ratio)) - Math.abs(Math.log(a.c.ratio))).slice(0, 2))
        .concat(pts.filter(p => p.c.verdict === "os"))
        .concat(pts.filter(p => !j.dflt && named.includes(p.q)));
      const L = Array.from(new Set(lab)).map(p => ({ y: y(p.c.ratio) + 4, x: x(p.c.diff) + 7, t: p.q }));
      L.sort((a, b) => a.x - b.x);
      const placed = [];
      L.forEach(l => { while (placed.some(o => Math.abs(o.y - l.y) < 11 && Math.abs(o.x - l.x) < 30)) l.y += 11; placed.push(l); svg.append("text").attr("class", "ptl").attr("x", l.x).attr("y", l.y).text(l.t); });
      el.parentNode.querySelector(".qnote").innerHTML = quadNote(j);
    }
    sel.addEventListener("change", draw);
    renders.push(draw); draw();
  }
  function quadNote(j) {
    const Q = j.scored.map(q => j.queries[q].cmp);
    const small = Q.filter(c => Math.abs(c.diff) < 10).length, big = Q.filter(c => Math.abs(c.diff) >= 100).length;
    const g = gmGap(j);
    return j.wl + " " + j.label + ": a typical query takes " + ms1(g) + " ms " + (g >= 0 ? "longer" : "less") + " on OpenSearch than on ClickHouse (" + ms1(j.gm.os) + " ms \u2212 " + ms1(j.gm.ch) + " ms). Of the " + Q.length + " scored queries, " + small + (small === 1 ? " differs" : " differ") + " by under 10 ms and " + big + " by 100 ms or more. The shaded band is this run's noise limit, \u00b1" + fpct(1 + j.thr).replace("+", "") + ".";
  }

  /* ======================= 4. noise inside a run (A/A) ======================= */
  function aaNoise(el) {
    const jobs = JOBS.filter(j => j.aa && (j.aa.os != null || j.aa.ch != null));
    function draw() {
      const w = W_(el), lw = 132, row = 22, rows = [];
      jobs.forEach(j => ["os", "ch"].forEach(s => { const per = (j.aa_per || {})[s]; if (per) rows.push({ j, s, per: Object.entries(per).map(([q, v]) => ({ q, ...v })) }); }));
      const h = rows.length * row + 30, svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h);
      svg.selectAll("*").remove();
      let x;
      if (MODE === "rel") {
        const mx = d3.max(rows.flatMap(r => r.per.map(p => p.drift)).concat(jobs.map(j => j.thr)));
        x = d3.scaleLinear().domain([0, mx * 1.08]).range([lw, w - 16]);
        x.ticks(6).forEach(t => { svg.append("line").attr("class", "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", 0).attr("y2", rows.length * row); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", rows.length * row + 14).attr("text-anchor", "middle").text((t * 100).toFixed(0) + "%"); });
      } else {
        const v = rows.flatMap(r => r.per.map(p => p.d_ms)).filter(v => v != null && v > 0);
        x = d3.scaleLog().domain([Math.max(0.01, d3.min(v) / 1.3), d3.max(v) * 1.3]).range([lw, w - 16]).clamp(true);
        dropTicks([0.01, 0.1, 1, 10, 100, 1000].filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 40).forEach(t => { svg.append("line").attr("class", "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", 0).attr("y2", rows.length * row); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", rows.length * row + 14).attr("text-anchor", "middle").text(t + " ms"); });
      }
      rows.forEach((r, i) => {
        const y = i * row + row / 2, gg = svg.append("g");
        gg.append("text").attr("class", "lab sm").attr("x", 0).attr("y", y + 4).text(r.j.wl + " " + r.j.label + (r.s === "os" ? " OpenSearch" : " ClickHouse"));
        const vals = r.per.filter(p => (MODE === "rel" ? p.drift : p.d_ms) != null && (MODE === "rel" || p.d_ms > 0));
        const mk = gg.selectAll("path").data(vals).join("path").attr("class", "mk f-" + r.s + " light")
          .attr("d", p => (r.s === "os" ? circleP : squareP)(x(MODE === "rel" ? p.drift : p.d_ms), y, 3));
        bindTip(mk, p => "<b>" + p.q + "</b>, " + r.j.wl + " " + r.j.label + (r.s === "os" ? " OpenSearch" : " ClickHouse") + ", two back-to-back passes (TC-AA-01)<br>medians " + fmsU(p.m1) + " and " + fmsU(p.m2) + ": drift " + (p.drift * 100).toFixed(1) + "%, " + fmsU(p.d_ms));
        if (MODE === "abs") {
          const dv = vals.map(p => p.d_ms).sort(d3.ascending), q90 = d3.quantile(dv, 0.9);
          if (q90) gg.append("line").attr("class", "p90").attr("x1", x(q90)).attr("x2", x(q90)).attr("y1", y - 8).attr("y2", y + 8);
        }
        if (MODE === "rel") {
          const p90 = r.j.aa[r.s];
          if (p90 != null) gg.append("line").attr("class", "p90").attr("x1", x(p90)).attr("x2", x(p90)).attr("y1", y - 8).attr("y2", y + 8);
          if (r.s === "ch") gg.append("line").attr("class", "thr").attr("x1", x(r.j.thr)).attr("x2", x(r.j.thr)).attr("y1", y - row - 6).attr("y2", y + 8);
        }
      });
    }
    renders.push(draw); draw();
  }

  /* ======================= 5. repeat runs on identical stacks ======================= */
  function replication(el) {
    function draw() {
      const w = W_(el), two = w >= 720, pw = two ? (w - 24) / 2 : w, ph = Math.min(360, pw * 0.85);
      d3.select(el).selectAll("div.rp").data(M.pairs).join("div").attr("class", "rp").style("width", pw + "px").each(function (P, pi) {
        const pwl = SETS.pairs_wl[pi], div = d3.select(this), A = JOBS.find(j => j.wl === pwl && j.label === P.a), B = JOBS.find(j => j.wl === pwl && j.label === P.b);
        const cfg = J => (SETS.pairs_same[pi] || J.slices == null) ? "" : " (slice count " + J.slices + ")";
        const m = { l: 54, r: 10, t: 22, b: 40 };
        const svg = div.selectAll("svg").data([0]).join("svg").attr("width", pw).attr("height", ph);
        svg.selectAll("*").remove();
        let x, y, ticks, fmt, va, vb, ea, eb;
        if (MODE === "rel") {
          const v = P.rows.flatMap(r => [A.queries[r.q].cmp.lo, A.queries[r.q].cmp.hi, B.queries[r.q].cmp.lo, B.queries[r.q].cmp.hi]);
          const dom = ratioDomain(v, 1.1);
          x = d3.scaleLog().domain(dom).range([m.l, pw - m.r]); y = d3.scaleLog().domain(dom).range([ph - m.b, m.t]);
          ticks = RT; fmt = rTick; va = r => r.ra; vb = r => r.rb;
          ea = r => [A.queries[r.q].cmp.lo, A.queries[r.q].cmp.hi]; eb = r => [B.queries[r.q].cmp.lo, B.queries[r.q].cmp.hi];
        } else {
          const v = P.rows.flatMap(r => [A.queries[r.q].cmp.diff_lo, A.queries[r.q].cmp.diff_hi, B.queries[r.q].cmp.diff_lo, B.queries[r.q].cmp.diff_hi]);
          const dom = diffDomain(v);
          x = d3.scaleSymlog().constant(1).domain(dom).range([m.l, pw - m.r]); y = d3.scaleSymlog().constant(1).domain(dom).range([ph - m.b, m.t]);
          ticks = DT; fmt = dTick; va = r => r.da; vb = r => r.db;
          ea = r => [A.queries[r.q].cmp.diff_lo, A.queries[r.q].cmp.diff_hi]; eb = r => [B.queries[r.q].cmp.diff_lo, B.queries[r.q].cmp.diff_hi];
        }
        const T = dropTicks(ticks.filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 38);
        T.forEach(t => {
          svg.append("line").attr("class", (MODE === "rel" ? t === 1 : t === 0) ? "ref" : "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", m.t).attr("y2", ph - m.b);
          svg.append("line").attr("class", (MODE === "rel" ? t === 1 : t === 0) ? "ref" : "grid").attr("y1", y(t)).attr("y2", y(t)).attr("x1", m.l).attr("x2", pw - m.r);
          svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", ph - m.b + 14).attr("text-anchor", "middle").text(fmt(t));
          svg.append("text").attr("class", "tkl").attr("x", m.l - 5).attr("y", y(t) + 4).attr("text-anchor", "end").text(fmt(t));
        });
        svg.append("line").attr("class", "ident").attr("x1", x(x.domain()[0])).attr("y1", y(x.domain()[0])).attr("x2", x(x.domain()[1])).attr("y2", y(x.domain()[1]));
        svg.append("text").attr("class", "axl").attr("x", pw - m.r).attr("y", ph - 6).attr("text-anchor", "end").text(P.a + cfg(A));
        svg.append("text").attr("class", "axl").attr("x", m.l).attr("y", 12).text(P.b + cfg(B));
        const g = svg.append("g").selectAll("g").data(P.rows).join("g");
        g.append("line").attr("class", "eb").attr("x1", r => x(ea(r)[0])).attr("x2", r => x(ea(r)[1])).attr("y1", r => y(vb(r))).attr("y2", r => y(vb(r)));
        g.append("line").attr("class", "eb").attr("y1", r => y(eb(r)[0])).attr("y2", r => y(eb(r)[1])).attr("x1", r => x(va(r))).attr("x2", r => x(va(r)));
        const mk = g.append("path").attr("class", r => "mk f-" + (r.va === r.vb ? r.va : "mixed") + (r.va === r.vb ? "" : " hollow"))
          .attr("d", r => circleP(x(va(r)), y(vb(r)), 4));
        bindTip(mk, r => "<b>" + r.q + "</b><br>" + P.a + ": " + fpct(r.ra) + ", " + fmsS(r.da) + " (" + VLBL[r.va] + ")<br>" + P.b + ": " + fpct(r.rb) + ", " + fmsS(r.db) + " (" + VLBL[r.vb] + ")<br>change of the ratio between the stacks: " + (100 * (Math.exp(r.lr) - 1)).toFixed(1) + "%" + (r.b_in_a ? "<br>" + P.b + " inside " + P.a + "'s 95% interval" : "<br>" + P.b + " outside " + P.a + "'s 95% interval"));
        const L = P.rows.filter(r => r.va !== r.vb).concat(P.rows.slice().sort((a, b) => b.lr - a.lr).slice(0, 2)).map(r => ({ x: x(va(r)) + 6, y: y(vb(r)) - 5, t: r.q }));
        const placed = [];
        Array.from(new Map(L.map(l => [l.t, l])).values()).forEach(l => { while (placed.some(o => Math.abs(o.y - l.y) < 11 && Math.abs(o.x - l.x) < 30)) l.y -= 11; placed.push(l); svg.append("text").attr("class", "ptl").attr("x", l.x).attr("y", l.y).text(l.t); });
      });
    }
    renders.push(draw); draw();
  }

  /* ======================= 6. tails and first runs ======================= */
  function percentiles(el) {
    const K = ["p50", "p90", "p95", "p99", "first"], KL = { p50: "p50", p90: "p90", p95: "p95", p99: "p99", first: "first run" };
    function draw() {
      const w = W_(el);
      if (MODE === "rel") {
        const h = 320, m = { l: 120, r: 74, t: 14, b: 30 };
        const val = (j, k) => k === "p50" ? j.overall.ratio : k === "first" ? j.first.ratio : j.pct[k];
        const y = d3.scaleLog().domain(ratioDomain(JOBS.flatMap(j => K.map(k => val(j, k))), 1.05)).range([h - m.b, m.t]);
        const x = d3.scalePoint().domain(K).range([m.l, w - m.r]).padding(0.3);
        const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h); svg.selectAll("*").remove();
        d3.select(el).selectAll("div.pm").remove();
        const ends = [], starts = [];
        dropTicks(RT.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 18).forEach(t => { svg.append("line").attr("class", t === 1 ? "ref" : "grid").attr("x1", m.l).attr("x2", w - m.r).attr("y1", y(t)).attr("y2", y(t)); svg.append("text").attr("class", "tkl").attr("x", m.l - 6).attr("y", y(t) + 4).attr("text-anchor", "end").text(rTick(t)); });
        K.forEach(k => svg.append("text").attr("class", "tkl").attr("x", x(k)).attr("y", h - 8).attr("text-anchor", "middle").text(KL[k]));
        JOBS.forEach(j => {
          const cls = "ln " + (j.wl === FIRSTWL ? "w1" : "w2") + " t-" + j.tier;
          starts.push({ y: y(val(j, "p50")) + 4, t: j.wl + " " + j.label });
          const line = d3.line().x(k => x(k)).y(k => y(val(j, k)));
          svg.append("path").attr("class", cls).attr("d", line(K.slice(0, 4)));
          svg.append("path").attr("class", cls + " dash").attr("d", line(K.slice(3)));
          const mk = svg.append("g").selectAll("path").data(K).join("path").attr("class", "mk " + (j.wl !== FIRSTWL ? "w2m" : "w1m")).attr("d", k => (k === "first" ? diamond : j.wl === FIRSTWL ? squareP : circleP)(x(k), y(val(j, k)), 3.5));
          bindTip(mk, k => "<b>" + j.wl + " " + j.label + "</b>, " + KL[k] + ": geometric mean of the per-query ratios " + fpct(val(j, k)) + " (" + fx(val(j, k)) + ")");
          ends.push({ y: y(val(j, "first")) + 4, t: j.wl + " " + j.label });
        });
        spread(ends, 12).forEach(e => svg.append("text").attr("class", "ptl").attr("x", x("first") + 8).attr("y", e.y).text(e.t));
        spread(starts, 12).forEach(e => svg.append("text").attr("class", "ptl").attr("x", x("p50") - 8).attr("y", e.y).attr("text-anchor", "end").text(e.t));
      } else {
        const cols = w >= 900 ? 4 : w >= 560 ? 2 : 1, pw = (w - (cols - 1) * 12) / cols, ph = 170;
        const all = JOBS.flatMap(j => ["os", "ch"].flatMap(s => ["p50", "p90", "p95", "p99"].map(p => j.gm_pct[p][s]).concat([j.first[s]])));
        const y0 = d3.scaleLog().domain(msDomain(all, 1.15));
        d3.select(el).selectAll("svg").remove();
        const box = d3.select(el).selectAll("div.pm").data(JOBS).join("div").attr("class", "pm").style("width", pw + "px");
        box.each(function (j) {
          const m = { l: 44, r: 8, t: 18, b: 26 }, svg = d3.select(this).selectAll("svg").data([0]).join("svg").attr("width", pw).attr("height", ph); svg.selectAll("*").remove();
          const y = y0.copy().range([ph - m.b, m.t]), x = d3.scalePoint().domain(K).range([m.l, pw - m.r]).padding(0.3);
          dropTicks(MT.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 16).forEach(t => { svg.append("line").attr("class", "grid").attr("x1", m.l).attr("x2", pw - m.r).attr("y1", y(t)).attr("y2", y(t)); svg.append("text").attr("class", "tkl").attr("x", m.l - 4).attr("y", y(t) + 4).attr("text-anchor", "end").text(msTick(t)); });
          K.forEach(k => svg.append("text").attr("class", "tkl").attr("x", x(k)).attr("y", ph - 8).attr("text-anchor", "middle").text(k === "first" ? "1st" : k));
          svg.append("text").attr("class", "lab sm").attr("x", m.l).attr("y", 12).text(j.wl + " " + j.label);
          ["os", "ch"].forEach(s => {
            const val = k => k === "first" ? j.first[s] : j.gm_pct[k][s];
            svg.append("path").attr("class", "ln s-" + s).attr("d", d3.line().x(k => x(k)).y(k => y(val(k)))(K.slice(0, 4)));
            const mk = svg.append("g").selectAll("path").data(K).join("path").attr("class", "mk f-" + s).attr("d", k => (k === "first" ? diamond : s === "os" ? circleP : squareP)(x(k), y(val(k)), 3.2));
            bindTip(mk, k => "<b>" + j.wl + " " + j.label + "</b>, " + (s === "os" ? "OpenSearch" : "ClickHouse") + ", " + (k === "first" ? "first run" : k) + ": geometric mean over the queries " + fmsU(val(k)));
          });
        });
      }
    }
    renders.push(draw); draw();
  }

  /* ======================= 7. data size ======================= */
  function scaling(el, wl) {
    const all = W[wl], jobs = all.filter(j => j.dflt), alt = all.filter(j => !j.dflt);
    function draw() {
      const w = W_(el), h = 340, m = { l: 58, r: 90, t: 14, b: 34 };
      const tiers = Array.from(new Set(jobs.map(j => j.tier)));
      const rows = tiers.map(t => jobs.find(j => j.tier === t).rows);
      const x = d3.scaleLog().domain([rows[0] / 1.6, rows[rows.length - 1] * 1.6]).range([m.l, w - m.r]);
      const val = (j, q) => MODE === "rel" ? j.queries[q].cmp.ratio : j.queries[q].cmp.diff;
      const qs = Array.from(new Set(jobs.flatMap(j => j.scored)));
      const series = qs.map(q => ({ q, pts: jobs.filter(j => j.scored.includes(q)).map(j => ({ j, v: val(j, q), x: j.rows })) })).filter(s => s.pts.length > 1);
      const ring = alt.flatMap(j => j.scored.map(q => ({ j, q, v: val(j, q), x: j.rows })));
      const allv = series.flatMap(s => s.pts.map(p => p.v)).concat(ring.map(p => p.v));
      const y = MODE === "rel" ? d3.scaleLog().domain(ratioDomain(allv, 1.08)).range([h - m.b, m.t]) : d3.scaleSymlog().constant(1).domain(diffDomain(allv)).range([h - m.b, m.t]);
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h); svg.selectAll("*").remove();
      (MODE === "rel" ? dropTicks(RT.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 18) : dropTicks(DT.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 18))
        .forEach(t => { svg.append("line").attr("class", (MODE === "rel" ? t === 1 : t === 0) ? "ref" : "grid").attr("x1", m.l).attr("x2", w - m.r).attr("y1", y(t)).attr("y2", y(t)); svg.append("text").attr("class", "tkl").attr("x", m.l - 6).attr("y", y(t) + 4).attr("text-anchor", "end").text(MODE === "rel" ? rTick(t) : dTick(t)); });
      tiers.forEach((t, i) => svg.append("text").attr("class", "tkl").attr("x", x(rows[i])).attr("y", h - 10).attr("text-anchor", i === 0 ? "start" : i === tiers.length - 1 ? "end" : "middle").text(t + ": " + fmtRows(rows[i]) + " rows"));
      const line = d3.line().x(p => x(p.x)).y(p => y(p.v));
      const rk = ring.map(p => Object.assign({ rx: x(p.x) + 9 }, p));
      const rm = svg.append("g").selectAll("path").data(rk).join("path").attr("class", p => "mk hollow ring f-" + p.j.queries[p.q].cmp.verdict).attr("d", p => circleP(p.rx, y(p.v), 2.6));
      bindTip(rm, p => "<b>" + p.q + "</b> " + esc(p.j.queries[p.q].title) + "<br>" + runName(p.j) + ": " + fpct(p.j.queries[p.q].cmp.ratio) + ", " + fmsS(p.j.queries[p.q].cmp.diff) + "<br>OpenSearch " + fmsU(p.j.queries[p.q].os.p50) + ", ClickHouse " + fmsU(p.j.queries[p.q].ch.p50));
      const gs = svg.append("g").selectAll("g").data(series).join("g").attr("class", "sq");
      gs.append("path").attr("class", "ln q").attr("d", s => line(s.pts));
      const mk = gs.selectAll("path.mk").data(s => s.pts.map(p => Object.assign({ q: s.q }, p))).join("path").attr("class", p => "mk f-" + p.j.queries[p.q].cmp.verdict + " light").attr("d", p => circleP(x(p.x), y(p.v), 2.6));
      bindTip(mk, p => "<b>" + p.q + "</b> " + esc(p.j.queries[p.q].title) + "<br>" + wl + " " + p.j.label + ": " + fpct(p.j.queries[p.q].cmp.ratio) + ", " + fmsS(p.j.queries[p.q].cmp.diff) + "<br>OpenSearch " + fmsU(p.j.queries[p.q].os.p50) + ", ClickHouse " + fmsU(p.j.queries[p.q].ch.p50));
      gs.on("pointerenter", function () { d3.select(this).classed("hi", true).raise(); }).on("pointerleave", function () { d3.select(this).classed("hi", false); });
      const ov = jobs.map(j => ({ x: j.rows, v: MODE === "rel" ? j.overall.ratio : j.gm.os - j.gm.ch }));
      svg.append("path").attr("class", "ln overall").attr("d", line(ov));
      svg.append("text").attr("class", "ptl strong").attr("x", x(ov[ov.length - 1].x) + 18).attr("y", y(ov[ov.length - 1].v) + 4).text(MODE === "rel" ? "overall" : "typical query");
      const ends = [];
      const lasts = series.map(s => ({ q: s.q, last: s.pts[s.pts.length - 1] }));
      const key = l => MODE === "rel" ? Math.log(l.last.v) : l.last.v;
      const top = lasts.slice().sort((a, b) => key(b) - key(a)).slice(0, 3), bot = lasts.filter(l => key(l) < 0);
      Array.from(new Set(top.concat(bot))).forEach(l => ends.push({ y: y(l.last.v) + 4, t: l.q, x: x(l.last.x) + 16 }));
      spread(ends, 11).forEach(e => svg.append("text").attr("class", "ptl").attr("x", e.x).attr("y", e.y).text(e.t));
    }
    renders.push(draw); draw();
  }

  /* ======================= 8. time range (TC-WIN-01) ======================= */
  function windows(el) {
    const jobs = JOBS.filter(j => j.win && j.win.os && Object.keys(j.win.os.queries || {}).length);
    const sel = el.parentNode.querySelector("select.run");
    jobs.forEach((j, i) => { const o = document.createElement("option"); o.value = i; o.textContent = runName(j); sel.appendChild(o); });
    sel.value = String(Math.max(0, jobs.findIndex(j => j.wl + "|" + j.label === SETS.main)));
    function draw() {
      const j = jobs[+sel.value], w = W_(el), cols = w >= 1000 ? 4 : w >= 640 ? 2 : 1, pw = (w - (cols - 1) * 12) / cols, ph = 180;
      const wins = j.win.os.windows, qs = Object.keys(j.win.os.queries).sort((a, b) => qnum(a) - qnum(b));
      const all = qs.flatMap(q => ["os", "ch"].flatMap(s => wins.map(k => ((j.win[s].queries[q] || {})[k] || {}).p50).filter(v => v)));
      const allR = qs.flatMap(q => wins.map(k => { const a = ((j.win.os.queries[q] || {})[k] || {}).p50, b = ((j.win.ch.queries[q] || {})[k] || {}).p50; return a && b ? a / b : null; }).filter(v => v));
      const y0 = MODE === "abs" ? d3.scaleLog().domain(msDomain(all, 1.2)) : d3.scaleLog().domain(ratioDomain(allR, 1.1));
      d3.select(el).selectAll("div.pm").data(qs, q => q).join("div").attr("class", "pm").style("width", pw + "px").each(function (q) {
        const m = { l: 46, r: 8, t: 10, b: 24 };
        d3.select(this).selectAll("p.pt").data([0]).join("p").attr("class", "pt");
        const svg = d3.select(this).selectAll("svg").data([0]).join("svg").attr("width", pw).attr("height", ph); svg.selectAll("*").remove();
        const x = d3.scalePoint().domain(wins).range([m.l, pw - m.r]).padding(0.25), y = y0.copy().range([ph - m.b, m.t]);
        const T = MODE === "abs" ? MT : RT;
        dropTicks(T.filter(t => t >= y.domain()[0] && t <= y.domain()[1]).reverse(), d => y(d), 16).forEach(t => { svg.append("line").attr("class", MODE === "rel" && t === 1 ? "ref" : "grid").attr("x1", m.l).attr("x2", pw - m.r).attr("y1", y(t)).attr("y2", y(t)); svg.append("text").attr("class", "tkl").attr("x", m.l - 4).attr("y", y(t) + 4).attr("text-anchor", "end").text(MODE === "abs" ? msTick(t) : rTick(t)); });
        wins.forEach(k => svg.append("text").attr("class", "tkl").attr("x", x(k)).attr("y", ph - 8).attr("text-anchor", "middle").text(k));
        const title = (j.queries[q] || {}).title || "";
        d3.select(this).select("p.pt").html("<b>" + q + "</b> " + esc(title));
        const cell = (s, k) => (j.win[s].queries[q] || {})[k] || {};
        if (MODE === "abs") {
          ["os", "ch"].forEach(s => {
            const pts = wins.map(k => ({ k, c: cell(s, k) })).filter(p => p.c.p50 && p.c.complete);
            svg.append("path").attr("class", "ln s-" + s).attr("d", d3.line().x(p => x(p.k)).y(p => y(p.c.p50))(pts));
            const mk = svg.append("g").selectAll("path").data(pts).join("path").attr("class", "mk f-" + s).attr("d", p => (s === "os" ? circleP : squareP)(x(p.k), y(p.c.p50), 3));
            bindTip(mk, p => "<b>" + q + "</b> " + p.k + ", " + (s === "os" ? "OpenSearch" : "ClickHouse") + " (" + j.label + "): median " + fmsU(p.c.p50) + " over " + p.c.n + " executions");
          });
        } else {
          const pts = wins.map(k => ({ k, a: cell("os", k), b: cell("ch", k) })).filter(p => p.a.p50 && p.b.p50 && p.a.complete && p.b.complete);
          svg.append("path").attr("class", "ln nt").attr("d", d3.line().x(p => x(p.k)).y(p => y(p.a.p50 / p.b.p50))(pts));
          const mk = svg.append("g").selectAll("path").data(pts).join("path").attr("class", p => "mk f-" + (p.a.p50 >= p.b.p50 ? "ch" : "os")).attr("d", p => circleP(x(p.k), y(p.a.p50 / p.b.p50), 3));
          bindTip(mk, p => "<b>" + q + "</b> " + p.k + " (" + j.label + "): OpenSearch " + fmsU(p.a.p50) + ", ClickHouse " + fmsU(p.b.p50) + ": " + fpct(p.a.p50 / p.b.p50));
        }
        const skip = wins.filter(k => cell("os", k).skipped || cell("ch", k).skipped);
        skip.forEach(k => svg.append("text").attr("class", "tkl skip").attr("x", x(k)).attr("y", m.t + 12).attr("text-anchor", "middle").text("skipped"));
      });
    }
    sel.addEventListener("change", draw);
    renders.push(draw); draw();
  }
  function spread(items, gap) {
    items.sort((a, b) => a.y - b.y);
    for (let i = 1; i < items.length; i++) if (items[i].y - items[i - 1].y < gap) items[i].y = items[i - 1].y + gap;
    return items;
  }
  function clip(t, maxw) { const n = t.node(); let s = n.textContent; while (n.getComputedTextLength() > maxw && s.length > 4) { s = s.slice(0, -2); n.textContent = s + "\u2026"; } }

  /* ======================= 9. ClickHouse with its condition cache off (TC-SER-04) ======================= */
  function nocache(el) {
    const jobs = JOBS.filter(j => j.nocache && j.nocache.n);
    function draw() {
      const w = W_(el), lw = 70, row = 26, h = jobs.length * row + 30;
      const pts = jobs.flatMap(j => j.scored.filter(q => j.queries[q].chnc && j.queries[q].chnc.p50).map(q => ({ j, q, r: j.queries[q].chnc.p50 / j.queries[q].ch.p50, d: j.queries[q].chnc.p50 - j.queries[q].ch.p50 })));
      const x = MODE === "rel" ? d3.scaleLog().domain(ratioDomain(pts.map(p => p.r), 1.05)).range([lw, w - 120]) : d3.scaleSymlog().constant(1).domain(diffDomain(pts.map(p => p.d))).range([lw, w - 120]);
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h); svg.selectAll("*").remove();
      const T = MODE === "rel" ? [0.5, 0.67, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 2] : DT;
      dropTicks(T.filter(t => t >= x.domain()[0] && t <= x.domain()[1]), x, 40).forEach(t => { svg.append("line").attr("class", (MODE === "rel" ? t === 1 : t === 0) ? "ref" : "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", 0).attr("y2", jobs.length * row); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", jobs.length * row + 14).attr("text-anchor", "middle").text(MODE === "rel" ? rTick(t) : dTick(t)); });
      jobs.forEach((j, i) => {
        const y = i * row + row / 2;
        svg.append("text").attr("class", "lab sm").attr("x", 0).attr("y", y + 4).text(j.wl + " " + j.label);
        const mk = svg.append("g").selectAll("path").data(pts.filter(p => p.j === j)).join("path").attr("class", "mk f-ch light").attr("d", p => squareP(x(MODE === "rel" ? p.r : p.d), y, 2.8));
        bindTip(mk, p => "<b>" + p.q + "</b>, " + j.wl + " " + j.label + ": ClickHouse median " + fmsU(p.j.queries[p.q].ch.p50) + " with the query condition cache, " + fmsU(p.j.queries[p.q].chnc.p50) + " without it (TC-SER-04): " + fpct(p.r));
        const mine = pts.filter(p => p.j === j);
        svg.append("text").attr("class", "val sm").attr("x", w - 112).attr("y", y + 4).text(MODE === "rel" ? "overall " + fpct(j.nocache.ch_cost) : "median " + fmsS(d3.median(mine, p => p.d)));
      });
    }
    renders.push(draw); draw();
  }

  /* ======================= 10. load and storage ======================= */
  function stoSplit(el) {
    function draw() {
      const w = W_(el), lw = 70, rw = Math.min(250, w * 0.36), row = 26, h = JOBS.length * row + 34;
      const r = (j, t) => t ? j.sto.os.targets[t] / j.sto.ch.targets[t] : j.sto.os.total / j.sto.ch.total;
      const all = JOBS.flatMap(j => Object.keys(j.sto.os.targets).map(t => r(j, t)).concat([r(j)]));
      const x = d3.scaleLinear().domain([Math.min(1, d3.min(all)) - 0.05, d3.max(all) + 0.05]).range([lw, w - rw - 10]);
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h); svg.selectAll("*").remove();
      x.ticks(6).forEach(t => { svg.append("line").attr("class", t === 1 ? "ref" : "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", 0).attr("y2", JOBS.length * row); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", JOBS.length * row + 14).attr("text-anchor", "middle").text(t === 1 ? "same size" : t.toFixed(1) + "\u00d7"); });
      JOBS.forEach((j, i) => {
        const y = i * row + row / 2, ts = Object.keys(j.sto.os.targets);
        svg.append("text").attr("class", "lab sm").attr("x", 0).attr("y", y + 4).text(j.wl + " " + j.label);
        const marks = ts.length > 1 ? ts.map(t => ({ t, v: r(j, t) })).concat([{ t: "both", v: r(j) }]) : [{ t: "w2", v: r(j, ts[0]) }];
        marks.forEach(m => {
          let mk;
          if (m.t === "both") mk = svg.append("line").attr("class", "p90").attr("x1", x(m.v)).attr("x2", x(m.v)).attr("y1", y - 7).attr("y2", y + 7);
          else if (m.t === "logs") mk = svg.append("path").attr("class", "mk m-lgs").attr("d", circleP(x(m.v), y, 4.5));
          else if (m.t === "spans") mk = svg.append("path").attr("class", "mk m-spn").attr("d", diamond(x(m.v), y - 5, 5));
          else mk = svg.append("path").attr("class", "mk m-w2t").attr("d", squareP(x(m.v), y, 4.2));
          const nm = { logs: "logs", spans: "spans", both: "both tables", w2: "container logs" }[m.t];
          const o = m.t === "both" ? j.sto.os.total : j.sto.os.targets[m.t === "w2" ? ts[0] : m.t], c = m.t === "both" ? j.sto.ch.total : j.sto.ch.targets[m.t === "w2" ? ts[0] : m.t];
          bindTip(mk, () => "<b>" + j.wl + " " + j.label + "</b>, " + nm + "<br>OpenSearch " + (o / 1e9).toFixed(2) + " GB, ClickHouse " + (c / 1e9).toFixed(2) + " GB: <b>" + m.v.toFixed(2) + "\u00d7</b>");
        });
        svg.append("text").attr("class", "val sm").attr("x", w - rw).attr("y", y + 4).text(ts.length > 1 ? "logs " + r(j, "logs").toFixed(2) + "\u00d7, spans " + r(j, "spans").toFixed(2) + "\u00d7, both " + r(j).toFixed(2) + "\u00d7" : r(j).toFixed(2) + "\u00d7");
      });
    }
    renders.push(draw); draw();
  }

  function bars(el, kind) {
    function draw() {
      const w = W_(el), lw = 70, row = 30, h = JOBS.length * row + 30;
      const v = JOBS.flatMap(j => kind === "sto" ? [j.sto.os.total, j.sto.ch.total, j.parquet_bytes] : [j.ing.os.rows_per_s, j.ing.ch.rows_per_s]);
      const x = d3.scaleLog().domain([d3.min(v) / 1.5, d3.max(v) * 1.5]).range([lw, w - (kind === "sto" ? 56 : 10)]);
      const svg = d3.select(el).selectAll("svg").data([0]).join("svg").attr("width", w).attr("height", h); svg.selectAll("*").remove();
      const T = kind === "sto" ? [1e8, 1e9, 1e10, 1e11, 1e12] : [1e4, 1e5, 1e6, 1e7];
      T.filter(t => t >= x.domain()[0] && t <= x.domain()[1]).forEach(t => { svg.append("line").attr("class", "grid").attr("x1", x(t)).attr("x2", x(t)).attr("y1", 0).attr("y2", JOBS.length * row); svg.append("text").attr("class", "tkl").attr("x", x(t)).attr("y", JOBS.length * row + 14).attr("text-anchor", "middle").text(kind === "sto" ? (t >= 1e12 ? "1 TB" : t / 1e9 + " GB") : nf0.format(t) + "/s"); });
      JOBS.forEach((j, i) => {
        const y = i * row + 6;
        svg.append("text").attr("class", "lab sm").attr("x", 0).attr("y", y + 12).text(j.wl + " " + j.label);
        const items = kind === "sto" ? [["os", j.sto.os.total], ["ch", j.sto.ch.total], ["pq", j.parquet_bytes]] : [["os", j.ing.os.rows_per_s], ["ch", j.ing.ch.rows_per_s]];
        const bh = kind === "sto" ? 6 : 8;
        if (kind === "sto") svg.append("text").attr("class", "val sm").attr("x", w - 50).attr("y", y + 14).text((j.sto.os.total / j.sto.ch.total).toFixed(2) + "\u00d7");
        items.forEach(([s, val], k) => {
          const b = svg.append("rect").attr("class", "bar b-" + s).attr("x", lw).attr("y", y + k * (bh + 1)).attr("height", bh).attr("width", Math.max(1, x(val) - lw));
          bindTip(b, () => "<b>" + j.wl + " " + j.label + "</b>, " + ({ os: "OpenSearch", ch: "ClickHouse", pq: "Parquet source files" }[s]) + ": " + (kind === "sto" ? (val / 1e9).toFixed(2) + " GB" : nf0.format(Math.round(val)) + " rows/s"));
        });
      });
    }
    renders.push(draw); draw();
  }

  /* ======================= query panel (drawer) ======================= */
  const dlg = document.getElementById("drawer");
  let openQ = null;
  function openDrawer(wl, q) {
    openQ = { wl, q };
    if (!dlg.open) { dlg.showModal(); dlg.appendChild(tip); }
    drawDrawer(wl, q);
    dlg.scrollTop = 0;
  }
  dlg.addEventListener("close", () => { openQ = null; hide(true); document.body.appendChild(tip); });
  dlg.addEventListener("scroll", () => { if (hot && !tip.hidden) place(hot); }, { passive: true });
  dlg.querySelector(".close").addEventListener("click", () => dlg.close());
  dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });
  function beeswarm(xs, r) {
    const idx = xs.map((x, i) => i).sort((a, b) => xs[a] - xs[b]), out = new Array(xs.length), placed = [];
    idx.forEach(i => {
      let y = 0, k = 0;
      for (; ;) {
        const cand = k === 0 ? 0 : (k % 2 ? 1 : -1) * Math.ceil(k / 2) * r * 1.9;
        if (!placed.some(p => Math.abs(p.x - xs[i]) < 2 * r && Math.abs(p.y - cand) < 2 * r * 0.95)) { y = cand; break; }
        k++; if (k > 40) break;
      }
      placed.push({ x: xs[i], y }); out[i] = y;
    });
    return out;
  }
  function halfEye(svg, x, q, y0, hmax, cls) {
    const pts = [];
    for (let i = 0; i < q.length - 1; i++) { const a = x(q[i]), b = x(q[i + 1]); const wpx = Math.max(0.6, Math.abs(b - a)); pts.push({ a, b, d: 1 / wpx }); }
    const mx = d3.max(pts, p => p.d);
    let dpath = "M" + x(q[0]) + "," + y0;
    pts.forEach(p => { const hh = hmax * p.d / mx; dpath += "L" + p.a + "," + (y0 - hh) + "L" + p.b + "," + (y0 - hh); });
    dpath += "L" + x(q[q.length - 1]) + "," + y0 + "Z";
    svg.append("path").attr("class", "eye " + cls).attr("d", dpath);
  }
  function drawDrawer(wl, q) {
    const jobs = W[wl].filter(j => j.queries[q]);
    const any = jobs[0].queries[q], ex = (jobs.find(j => j.examples[q] && j.examples[q].texts && j.examples[q].texts.os) || {}).examples;
    const C = M.consistency[wl].queries[q] || { v: [] };
    const body = dlg.querySelector(".body");
    let html = "<h2>" + q + " <span>" + esc(any.title || "") + "</span></h2><p class=meta>" + esc((any.cats || []).map(c => M.catalog[wl].labels[c] || c).join("; ")) + "</p>";
    if (any.unscored_reason) html += "<p class=note>Not scored: " + esc(any.unscored_reason) + "</p>";
    html += "<p class=lead>" + (MODE === "rel" ? "For each run: <b>Executions</b>, every timed execution on both systems (log scale); <b>Estimate</b>, OpenSearch time relative to ClickHouse with its 95% bootstrap interval, the spread of the bootstrap it comes from, and the run's noise limit (shaded)." : "For each run: <b>Executions</b>, every timed execution on both systems (log scale); <b>Estimate</b>, OpenSearch's median minus ClickHouse's median, in ms, with its 95% bootstrap interval and the noise limit in ms (shaded); <b>By decile</b>, the difference at each tenth of the executions, 10th to 90th percentile, with 95% intervals.") + "</p><p class=cap>The vertical line is each system's median. Diamond above a row: the first execution (TC-SER-02). Red cross: a failed execution, placed at the time it failed. Grey diamond below a row: the over-limit probe with a 300 s limit (TC-SER-06). ClickHouse, cache off: TC-SER-04.</p>";
    html += "<div class=runs></div>";
    if (ex && ex[q] && ex[q].texts && ex[q].texts.os) {
      html += "<details><summary>Query texts sent (round 1, literal set 0 of the answer check)</summary><h4>OpenSearch (PPL)</h4><pre>" + esc(ex[q].texts.os) + "</pre><h4>ClickHouse (SQL)</h4><pre>" + esc(ex[q].texts.ch) + "</pre></details>";
    }
    body.innerHTML = html;
    const wrap = body.querySelector(".runs");
    const allMs = jobs.flatMap(j => { const x = j.queries[q]; return [].concat(x.os.hot, x.ch.hot, (x.chnc || {}).hot || [], x.os.fail.map(f => f.ms).filter(v => v > 0), x.ch.fail.map(f => f.ms).filter(v => v > 0), [(x.os.first || {}).ms, (x.ch.first || {}).ms].filter(v => v), ((x.os.over || {}).ms || []), ((x.ch.over || {}).ms || [])); });
    const xm0 = d3.scaleLog().domain(msDomain(allMs, 1.15));
    const width = body.clientWidth || 900, narrow = width < 700;
    jobs.forEach(j => {
      const x = j.queries[q], c = x.cmp;
      const div = document.createElement("div"); div.className = "qrun"; wrap.appendChild(div);
      const v = c ? c.verdict : null, scored = j.scored.includes(q);
      const head = "<h3>" + wl + " " + j.label + " <small>" + fmtRows(j.rows) + " rows</small></h3><p class=sum>" +
        "OpenSearch median <b>" + (x.os.n ? fmsU(x.os.p50) : "none") + "</b> (" + x.os.n + " timed" + (x.os.fail.length ? ", " + x.os.fail.length + " failed" : "") + ")" +
        ", ClickHouse <b>" + (x.ch.n ? fmsU(x.ch.p50) : "none") + "</b> (" + x.ch.n + " timed" + (x.ch.fail.length ? ", " + x.ch.fail.length + " failed" : "") + ")" +
        (c ? ". <span class='vb v-" + v + "'>" + VLBL[v] + "</span> " + (MODE === "rel" ? fpct(c.ratio) + " [" + fpct(c.lo) + ", " + fpct(c.hi) + "], noise limit \u00b1" + fpct(1 + c.thr).replace("+", "") : fmsS(c.diff) + " [" + fmsS(c.diff_lo) + ", " + fmsS(c.diff_hi) + "], noise limit \u00b1" + fmsU(c.thr * x.ch.p50)) : "") +
        (!scored ? " <span class=ns>" + (x.excluded ? "not scored in this run (" + esc(x.excluded) + ")" : "not scored") + "</span>" : "") + "</p>";
      div.innerHTML = head + "<div class=panes></div>";
      const panes = div.querySelector(".panes");
      const pw = narrow ? width : (MODE === "rel" ? width * 0.62 : width * 0.5);
      const ew = narrow ? width : (MODE === "rel" ? width * 0.36 : width * 0.24);
      const sw = narrow ? width : width * 0.24;
      // executions
      const rowsDef = [["os", "OpenSearch", x.os.hot, x.os.fail], ["ch", "ClickHouse", x.ch.hot, x.ch.fail]];
      if (x.chnc) rowsDef.push(["chnc", "ClickHouse, cache off", x.chnc.hot, x.chnc.fail || []]);
      const rh = 38, ph = rowsDef.length * rh + 30, m = { l: 128, r: 24 };
      const s1 = d3.select(panes).append("div").attr("class", "pane").call(d => d.append("p").attr("class", "pt").text("Executions")).append("svg").attr("width", pw).attr("height", ph);
      const xm = xm0.copy().range([m.l, pw - m.r]);
      dropTicks(MT.filter(t => t >= xm.domain()[0] && t <= xm.domain()[1]), xm, 40).forEach(t => { s1.append("line").attr("class", "grid").attr("x1", xm(t)).attr("x2", xm(t)).attr("y1", 0).attr("y2", rowsDef.length * rh); s1.append("text").attr("class", "tkl").attr("x", xm(t)).attr("y", rowsDef.length * rh + 14).attr("text-anchor", "middle").text(msTick(t)); });
      if (j.cal && j.cal[x.os ? "os" : "ch"]) { /* floors are shown in the checks section */ }
      rowsDef.forEach(([s, lab, hot, fail], i) => {
        const y = i * rh + rh / 2;
        s1.append("text").attr("class", "lab sm").attr("x", 0).attr("y", y + 4).text(lab);
        const xs = hot.map(v => xm(v)), off = beeswarm(xs, 2.6);
        const shape = s === "os" ? circleP : squareP, cls = s === "os" ? "f-os" : s === "ch" ? "f-ch" : "f-ch hollow";
        const mk = s1.append("g").selectAll("path").data(hot.map((v, k) => ({ v, k }))).join("path").attr("class", "mk light " + cls).attr("d", d => shape(xs[d.k], y + Math.max(-14, Math.min(14, off[d.k])), 2.6));
        bindTip(mk, d => lab + ", timed execution: " + fmsU(d.v));
        if (hot.length) { const md = d3.median(hot); s1.append("line").attr("class", "med").attr("x1", xm(md)).attr("x2", xm(md)).attr("y1", y - 16).attr("y2", y + 16); }
        const fx_ = s1.append("g").selectAll("path").data(fail.filter(f => f.ms > 0)).join("path").attr("class", "fail").attr("d", f => crossP(xm(f.ms), y, 4));
        bindTip(fx_, f => lab + ", failed execution after " + fmsU(f.ms) + ": " + esc(f.status) + (f.http ? " HTTP " + f.http : "") + (f.err ? "<br>" + esc(f.err.slice(0, 220)) : ""));
        const fr = (s === "os" ? x.os.first : s === "ch" ? x.ch.first : null);
        if (fr && fr.ms) { const dm = s1.append("path").attr("class", "first " + (fr.status === "ok" ? "" : "bad")).attr("d", diamond(xm(fr.ms), y - 15, 4)).datum(fr); bindTip(dm, f => lab + ", first run (TC-SER-02): " + fmsU(f.ms) + (f.status === "ok" ? "" : " (" + f.status + ")")); }
        const ov = s === "os" ? x.os.over : s === "ch" ? x.ch.over : null;
        if (ov && ov.ms) { const om = s1.append("g").selectAll("path").data(ov.ms).join("path").attr("class", "over").attr("d", v => diamond(xm(v), y + 15, 3.5)); bindTip(om, v => lab + ", over-limit probe with a 300 s limit (TC-SER-06): " + fmsU(v)); }
      });
      if (!c) return;
      // effect
      const eh = 100, s2 = d3.select(panes).append("div").attr("class", "pane").call(d => d.append("p").attr("class", "pt").text("Estimate")).append("svg").attr("width", ew).attr("height", eh), em = { l: 22, r: 24 };
      if (MODE === "rel") {
        const ex2 = d3.scaleLog().domain(ratioDomain([c.lo, c.hi, c.ratio_q[0], c.ratio_q[40], 1 - c.thr, 1 + c.thr], 1.06)).range([em.l, ew - em.r]);
        s2.append("rect").attr("class", "band").attr("x", ex2(1 - c.thr)).attr("width", ex2(1 + c.thr) - ex2(1 - c.thr)).attr("y", 10).attr("height", eh - 40);
        dropTicks(RT.concat([0.9, 1.1]).sort((a, b) => a - b).filter(t => t >= ex2.domain()[0] && t <= ex2.domain()[1]), ex2, 42).forEach(t => { s2.append("line").attr("class", t === 1 ? "ref" : "grid").attr("x1", ex2(t)).attr("x2", ex2(t)).attr("y1", 10).attr("y2", eh - 30); s2.append("text").attr("class", "tkl").attr("x", ex2(t)).attr("y", eh - 16).attr("text-anchor", "middle").text(rTick(t)); });
        halfEye(s2, ex2, c.ratio_q, eh - 44, 34, "f-" + v);
        s2.append("line").attr("class", "ci2").attr("x1", ex2(c.lo)).attr("x2", ex2(c.hi)).attr("y1", eh - 40).attr("y2", eh - 40);
        const pt = s2.append("path").attr("class", "mk f-" + v).attr("d", circleP(ex2(c.ratio), eh - 40, 4.5)).datum(c);
        bindTip(pt, c => "OpenSearch time vs ClickHouse: <b>" + fpct(c.ratio) + "</b> (" + fx(c.ratio) + ")<br>95% interval " + fpct(c.lo) + " to " + fpct(c.hi) + "<br>noise limit " + fpct(1 + c.thr) + " either way<br>" + VLBL[c.verdict]);
      } else {
        const lim = c.thr * x.ch.p50;
        const ex2 = d3.scaleSymlog().constant(1).domain(diffDomain([c.diff_lo, c.diff_hi, c.diff_q[0], c.diff_q[40], -lim, lim])).range([em.l, ew - em.r]);
        s2.append("rect").attr("class", "band").attr("x", ex2(-lim)).attr("width", ex2(lim) - ex2(-lim)).attr("y", 10).attr("height", eh - 40);
        dropTicks(DT.filter(t => t >= ex2.domain()[0] && t <= ex2.domain()[1]), ex2, 40).forEach(t => { s2.append("line").attr("class", t === 0 ? "ref" : "grid").attr("x1", ex2(t)).attr("x2", ex2(t)).attr("y1", 10).attr("y2", eh - 30); s2.append("text").attr("class", "tkl").attr("x", ex2(t)).attr("y", eh - 16).attr("text-anchor", "middle").text(dTick(t)); });
        halfEye(s2, ex2, c.diff_q, eh - 44, 34, "f-" + v);
        s2.append("line").attr("class", "ci2").attr("x1", ex2(c.diff_lo)).attr("x2", ex2(c.diff_hi)).attr("y1", eh - 40).attr("y2", eh - 40);
        const pt = s2.append("path").attr("class", "mk f-" + v).attr("d", circleP(ex2(c.diff), eh - 40, 4.5)).datum(c);
        bindTip(pt, c => "OpenSearch median \u2212 ClickHouse median: <b>" + fmsS(c.diff) + "</b><br>95% interval " + fmsS(c.diff_lo) + " to " + fmsS(c.diff_hi) + "<br>noise limit in ms: " + fmsU(lim) + " either way (" + (c.thr * 100).toFixed(1) + "% of the ClickHouse median)<br>" + VLBL[c.verdict]);
        // decile shift function
        const sh = 120, s3 = d3.select(panes).append("div").attr("class", "pane").call(d => d.append("p").attr("class", "pt").text("By decile")).append("svg").attr("width", sw).attr("height", sh), sm = { l: 52, r: 8, t: 10, b: 22 };
        const dx = d3.scalePoint().domain(d3.range(9)).range([sm.l, sw - sm.r]).padding(0.4);
        const dy = d3.scaleSymlog().constant(1).domain(diffDomain(c.dec_diff_lo.concat(c.dec_diff_hi))).range([sh - sm.b, sm.t]);
        dropTicks(DT.filter(t => t >= dy.domain()[0] && t <= dy.domain()[1]).reverse(), d => dy(d), 14).forEach(t => { s3.append("line").attr("class", t === 0 ? "ref" : "grid").attr("x1", sm.l).attr("x2", sw - sm.r).attr("y1", dy(t)).attr("y2", dy(t)); s3.append("text").attr("class", "tkl").attr("x", sm.l - 4).attr("y", dy(t) + 4).attr("text-anchor", "end").text(dTick(t)); });
        [0, 4, 8].forEach(i => s3.append("text").attr("class", "tkl").attr("x", dx(i)).attr("y", sh - 6).attr("text-anchor", "middle").text((i + 1) * 10 + "th"));
        const D = d3.range(9).map(i => ({ i, d: c.dec_diff[i], lo: c.dec_diff_lo[i], hi: c.dec_diff_hi[i] }));
        s3.append("g").selectAll("line").data(D).join("line").attr("class", "eb").attr("x1", d => dx(d.i)).attr("x2", d => dx(d.i)).attr("y1", d => dy(d.lo)).attr("y2", d => dy(d.hi));
        const dm = s3.append("g").selectAll("path").data(D).join("path").attr("class", d => "mk " + (d.lo > 0 ? "f-ch" : d.hi < 0 ? "f-os" : "f-nd")).attr("d", d => circleP(dx(d.i), dy(d.d), 3));
        bindTip(dm, d => (d.i + 1) * 10 + "th percentile: OpenSearch " + fmsU(x.os.dec[d.i]) + ", ClickHouse " + fmsU(x.ch.dec[d.i]) + ", difference " + fmsS(d.d) + "<br>95% interval " + fmsS(d.lo) + " to " + fmsS(d.hi));
      }
    });
  }

  /* ======================= 11. all numbers ======================= */
  function allTable(el) {
    const sel = document.getElementById("all-run");
    JOBS.forEach((j, i) => { const o = document.createElement("option"); o.value = i; o.textContent = runName(j); sel.appendChild(o); });
    let sortK = null, dir = 1;
    const COLS = [
      ["Query", r => qnum(r.q), r => "<a href='#' class=ql data-q='" + r.q + "'>" + r.q + "</a>"],
      ["Scored", r => r.sc ? 1 : 0, r => r.sc ? "yes" : (r.x.excluded || "no")],
      ["OS timed", r => r.x.os.n, r => r.x.os.n + (r.x.os.fail.length ? " (+" + r.x.os.fail.length + " failed)" : "")],
      ["OS p50", r => r.x.os.p50, r => r.x.os.n ? fms(r.x.os.p50) : ""], ["OS p90", r => r.x.os.p90, r => r.x.os.n ? fms(r.x.os.p90) : ""],
      ["OS p95", r => r.x.os.p95, r => r.x.os.n ? fms(r.x.os.p95) : ""], ["OS p99", r => r.x.os.p99, r => r.x.os.n ? fms(r.x.os.p99) : ""],
      ["CH timed", r => r.x.ch.n, r => r.x.ch.n + (r.x.ch.fail.length ? " (+" + r.x.ch.fail.length + " failed)" : "")],
      ["CH p50", r => r.x.ch.p50, r => r.x.ch.n ? fms(r.x.ch.p50) : ""], ["CH p90", r => r.x.ch.p90, r => r.x.ch.n ? fms(r.x.ch.p90) : ""],
      ["CH p95", r => r.x.ch.p95, r => r.x.ch.n ? fms(r.x.ch.p95) : ""], ["CH p99", r => r.x.ch.p99, r => r.x.ch.n ? fms(r.x.ch.p99) : ""],
      ["OS vs CH", r => r.c ? r.c.ratio : -1, r => r.c ? fpct(r.c.ratio) : ""],
      ["95% interval", r => r.c ? r.c.lo : -1, r => r.c ? fpct(r.c.lo) + " to " + fpct(r.c.hi) : ""],
      ["OS \u2212 CH", r => r.c ? r.c.diff : -1e12, r => r.c ? fmsS(r.c.diff) : ""],
      ["95% interval ", r => r.c ? r.c.diff_lo : -1e12, r => r.c ? fmsS(r.c.diff_lo) + " to " + fmsS(r.c.diff_hi) : ""],
      ["Noise limit", r => r.c ? r.c.thr : -1, r => r.c ? "\u00b1" + fpct(1 + r.c.thr).replace("+", "") : ""],
      ["Verdict", r => r.c ? r.c.verdict : "", r => r.c ? "<span class='vb v-" + r.c.verdict + "'>" + VLBL[r.c.verdict] + "</span>" : ""],
      ["First run OS", r => (r.x.os.first || {}).ms || -1, r => r.x.os.first ? (r.x.os.first.status === "ok" ? fms(r.x.os.first.ms) : r.x.os.first.status) : ""],
      ["First run CH", r => (r.x.ch.first || {}).ms || -1, r => r.x.ch.first ? (r.x.ch.first.status === "ok" ? fms(r.x.ch.first.ms) : r.x.ch.first.status) : ""],
      ["CH cache off p50", r => (r.x.chnc || {}).p50 || -1, r => r.x.chnc && r.x.chnc.p50 ? fms(r.x.chnc.p50) : ""]];
    function draw() {
      const j = JOBS[+sel.value];
      let rows = Object.keys(j.queries).map(q => ({ q, x: j.queries[q], c: j.queries[q].cmp, sc: j.scored.includes(q) }));
      rows.sort((a, b) => qnum(a.q) - qnum(b.q));
      if (sortK != null) rows.sort((a, b) => { const A = COLS[sortK][1](a), B = COLS[sortK][1](b); return (A > B ? 1 : A < B ? -1 : 0) * dir; });
      el.innerHTML = "<table class='t all'><thead><tr>" + COLS.map((c, i) => "<th scope=col class=" + (i > 1 && i !== 17 ? "num" : "") + "><button type=button class=sortb data-i=" + i + ">" + c[0] + (sortK === i ? (dir > 0 ? " \u2191" : " \u2193") : "") + "</button></th>").join("") + "</tr></thead><tbody>" +
        rows.map(r => "<tr>" + COLS.map((c, i) => "<td class=" + (i > 1 && i !== 17 ? "num" : "") + ">" + c[2](r) + "</td>").join("") + "</tr>").join("") + "</tbody></table><p class=cap>Times in ms. " + j.wl + " " + j.label + ": " + j.scored.length + " scored queries. Select a column name to sort; the table scrolls sideways.</p>";
      el.querySelectorAll("button.sortb").forEach(b => b.addEventListener("click", () => { const i = +b.dataset.i; if (sortK === i) dir = -dir; else { sortK = i; dir = 1; } draw(); }));
      el.querySelectorAll("a.ql[data-q]").forEach(a => a.addEventListener("click", ev => { ev.preventDefault(); openDrawer(j.wl, a.dataset.q); }));
    }
    sel.addEventListener("change", draw); draw();
  }

  /* ======================= boot ======================= */
  const R = id => document.getElementById(id);
  SETS.wls.forEach(w => { runStrip(R("c-run-" + w), w); matrix(R("c-mx-" + w), w); });
  quadrant(R("c-quad"));
  aaNoise(R("c-aa"));
  if (R("c-rep")) replication(R("c-rep"));
  percentiles(R("c-pct"));
  SETS.wls.forEach(w => scaling(R("c-sc-" + w), w));
  if (R("c-win")) windows(R("c-win"));
  if (R("c-nc")) nocache(R("c-nc"));
  stoSplit(R("c-stot"));
  bars(R("c-sto"), "sto"); bars(R("c-ing"), "ing");
  allTable(R("c-all"));
  setMode(MODE, false);
  let rt = null;
  window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { renders.forEach(f => f(false)); if (openQ) drawDrawer(openQ.wl, openQ.q); }, 150); });
  document.querySelectorAll("[data-open]").forEach(a => a.addEventListener("click", e => { e.preventDefault(); const [wl, q] = a.dataset.open.split(":"); openDrawer(wl, q); }));
  document.body.classList.add("ready");
})();

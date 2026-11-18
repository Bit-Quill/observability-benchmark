# SPDX-License-Identifier: Apache-2.0
"""Page chrome shared by the merged campaign report and the round reports: a sticky top bar (report name, search
over the explanation entries, system legend), a right-side detail panel that shows one explanation entry beside
the page, the table of contents with the current section highlighted, sortable and filterable tables.

Without script every id is a plain link to its entry in the page's Explanations appendix, which is also the print
form; the script only adds the panel, the search and the table controls. The script is inline, fetches nothing,
stores nothing (no cookies, no storage), and runs in an opaque-origin sandbox: the reports are served with
`sandbox allow-scripts` and `script-src 'unsafe-inline'`.

Panel behaviour: a click on a link to an entry (`#ex-...`, or a round report's own `#q-...` / `#t-...` panels)
opens the entry in the panel and adds a history entry, so the browser's back button returns to the previous entry
and finally closes the panel; a deep link (`report.html#ex-TC-CON-04`) opens that entry on load. Esc closes the
panel and returns the focus to the link that opened it. Entries with several parts (`<div class="xt"
data-tab="...">`) show one part at a time behind tabs.
"""
from __future__ import annotations

from html import escape

CSS = """
:root{--link:#3b4fae;--pw:clamp(420px,40vw,680px);--tbh:44px}
@media (prefers-color-scheme: dark){:root{--link:#a9b8ff}}
a.xref{color:var(--link);text-decoration:none;border-radius:2px}a.xref:not(.det){white-space:nowrap}a.xref:hover,a.xref:focus-visible{text-decoration:underline;
outline:none;background:var(--code)}a.xs text{fill:var(--link)}a.xs:hover text,a.xs:focus text{text-decoration:underline}
.tb{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:14px;height:var(--tbh);padding:0 16px 0 32px;
background:var(--bg);border-bottom:1px solid var(--border);font-size:13px}.tb .tbh{font-weight:600;color:var(--fg);
text-decoration:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:34vw}
.tb .lg{color:var(--muted);white-space:nowrap}.tb .lg .sw{vertical-align:-1px}.tb .lg .sq{border-radius:0}
.tb a.tbl{color:var(--link);white-space:nowrap}.tbs{position:relative;flex:1 1 320px;max-width:460px}
.vt{margin-left:auto;display:inline-flex;flex:none;border:1px solid var(--border);border-radius:6px;overflow:hidden}
.vt a{padding:3px 12px;color:var(--fg);text-decoration:none;white-space:nowrap}.vt a+a{border-left:1px solid var(--border)}
.vt a[href]:hover,.vt a[href]:focus-visible{background:var(--code);outline:none}.vt a[aria-current]{background:var(--fg);color:var(--bg)}
.tbs input{width:100%;font:inherit;padding:4px 8px;color:var(--fg);background:var(--panel);border:1px solid var(--border);
border-radius:4px}.tbs ul{position:absolute;left:0;right:0;top:100%;margin:2px 0 0;padding:2px 0;list-style:none;
max-height:60vh;overflow:auto;background:var(--panel);border:1px solid var(--border);border-radius:4px;
box-shadow:0 6px 24px rgba(0,0,0,.25);z-index:40}.tbs li{padding:4px 8px;cursor:pointer;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}.tbs li[aria-selected=true],.tbs li:hover{background:var(--code)}
.chip{display:inline-block;font-size:11px;line-height:16px;padding:0 6px;margin-right:6px;border-radius:8px;
border:1px solid var(--border);color:var(--muted);vertical-align:1px;font-weight:400}
nav.toc{top:var(--tbh);max-height:calc(100vh - var(--tbh))}nav.toc .tg{margin:10px 0 2px;color:var(--muted);font-size:11px;
text-transform:uppercase;letter-spacing:.04em}nav.toc a.sub{padding-left:12px;font-size:12px}
nav.toc a.cur{color:var(--link);font-weight:600}
main table tr:first-child th{position:sticky;top:var(--tbh);background:var(--bg);z-index:2}
h2,h3,h4,.xe{scroll-margin-top:calc(var(--tbh) + 8px)}
.flash{outline:3px solid var(--link);outline-offset:4px;transition:outline-color 1.5s}
.xpanel{position:fixed;top:0;right:0;bottom:0;width:var(--pw);z-index:60;display:flex;flex-direction:column;
background:var(--panel);border-left:1px solid var(--border);box-shadow:-6px 0 24px rgba(0,0,0,.18)}
.xpanel[hidden]{display:none}.xph{padding:10px 14px 6px;border-bottom:1px solid var(--border)}
.xph .xpt{font-size:16px;font-weight:700;margin:4px 0 6px;line-height:1.3}.xph .xpt:focus{outline:none}
.xpn{display:flex;flex-wrap:wrap;gap:6px}.xpn button,.xcp,.qf button{font:inherit;font-size:12px;color:var(--fg);
background:var(--code);border:1px solid var(--border);border-radius:4px;padding:2px 8px;cursor:pointer}
.xpn button:disabled{opacity:.45;cursor:default}.xpn [data-a=close]{margin-left:auto}
.xptabs{display:flex;gap:2px;padding:0 10px;border-bottom:1px solid var(--border)}.xptabs[hidden]{display:none}
.xptabs button{font:inherit;font-size:13px;color:var(--muted);background:none;border:0;border-bottom:2px solid transparent;
padding:6px 10px;cursor:pointer}.xptabs button[aria-selected=true]{color:var(--fg);border-bottom-color:var(--link);font-weight:600}
.xpb{flex:1;overflow:auto;padding:10px 16px 40px}.xpb td{overflow-wrap:anywhere}.xpb .xe,.xpb .qp{margin:0;padding:0;border:0;background:none;display:block;
position:static;width:auto}.xpb .xth{display:none}.xpb table tr:first-child th{top:0;background:var(--panel)}
.js .qpanels>.qp:target{display:none}.xcp{margin:0;padding:1px 8px;line-height:1.4;white-space:nowrap}.xcpr{display:flex;justify-content:flex-end;margin:4px 0 2px}
.qlab.qlabc{display:flex;justify-content:space-between;align-items:flex-end;gap:8px;margin-bottom:3px}
@media (min-width:1280px){body.xp-open{margin-right:var(--pw)}}
@media (max-width:899px){.xpanel{width:100vw;border-left:0}.tb .lg,.tb .tbh{display:none}nav.toc{display:none}
main{padding:8px 14px 48px}.tb{padding:0 10px}}
table.srt th{cursor:pointer}table.srt th[aria-sort=ascending]::after{content:" \\25B2";font-size:9px}
table.srt th[aria-sort=descending]::after{content:" \\25BC";font-size:9px}.qf{margin:4px 0;display:flex;gap:4px;
flex-wrap:wrap;align-items:center;font-size:12px;color:var(--muted)}.qf button[aria-pressed=true]{background:var(--link);
color:var(--bg);border-color:var(--link)}
@media (prefers-reduced-motion: reduce){.flash{transition:none}}
@media print{.tb,.xpanel,.xcp,.qf,.vt{display:none!important}body.xp-open{margin-right:0}main table tr:first-child th{position:static}
a.xref{color:inherit;text-decoration:none}}
"""

# One small script, no dependencies. ES2017, run once at the end of the body.
JS = r"""
(function(){"use strict";
var d=document,P=d.getElementById("xpanel");if(!P)return;
d.documentElement.classList.add("js");
var T=P.querySelector(".xpt"),C=P.querySelector(".xpc"),B=P.querySelector(".xpb"),TB=P.querySelector(".xptabs");
var st=[],k=-1,trig=null,pref={},hist=true;
function ent(id){var e=id&&d.getElementById(id);return e&&(e.classList.contains("xe")||e.classList.contains("qp"))?e:null}
function btn(a){return P.querySelector('[data-a="'+a+'"]')}
function each(l,f){Array.prototype.forEach.call(l,f)}
function show(id){
 var e=ent(id);if(!e)return false;
 var c=e.cloneNode(true);c.removeAttribute("id");each(c.querySelectorAll("[id]"),function(x){x.removeAttribute("id")});
 each(c.querySelectorAll("[popover]"),function(x){x.removeAttribute("popover")});
 var h=c.querySelector("h3");T.innerHTML=h?h.innerHTML:id;if(h)h.parentNode.removeChild(h);
 var cl=c.querySelector(".close");if(cl)cl.parentNode.removeChild(cl);
 var kind=e.getAttribute("data-kind")||(e.classList.contains("qp")?"This run":"");C.textContent=kind;C.hidden=!kind;
 B.innerHTML="";TB.innerHTML="";B.appendChild(c);
 var tabs=Array.prototype.filter.call(c.children,function(x){return x.classList.contains("xt")});
 if(tabs.length>1){
  var sel=function(t,f){tabs.forEach(function(x){var on=x===t;x.hidden=!on;x._b.setAttribute("aria-selected",on?"true":"false");x._b.tabIndex=on?0:-1});if(f)t._b.focus()};
  tabs.forEach(function(t){var b=d.createElement("button");b.type="button";b.setAttribute("role","tab");b.textContent=t.getAttribute("data-tab");
   t.setAttribute("role","tabpanel");t._b=b;b.addEventListener("click",function(){sel(t);pref[kind]=t.getAttribute("data-tab");B.scrollTop=0});TB.appendChild(b)});
  TB.onkeydown=function(ev){var i=tabs.findIndex(function(t){return !t.hidden});
   if(ev.key==="ArrowRight"||ev.key==="ArrowLeft"){ev.preventDefault();var j=(i+(ev.key==="ArrowRight"?1:tabs.length-1))%tabs.length;sel(tabs[j],1);pref[kind]=tabs[j].getAttribute("data-tab")}};
  sel(tabs.filter(function(t){return t.getAttribute("data-tab")===pref[kind]})[0]||tabs[0]);TB.hidden=false
 }else TB.hidden=true;
 each(c.querySelectorAll("pre"),function(p){var b=d.createElement("button");b.type="button";b.className="xcp";b.textContent="Copy";
  b.setAttribute("aria-label","Copy this text");b.addEventListener("click",function(){copy(p.textContent,b)});
  var lab=p.previousElementSibling;if(lab&&lab.classList.contains("qlab")){lab.classList.add("qlabc");lab.appendChild(b)}
  else{var r=d.createElement("div");r.className="xcpr";r.appendChild(b);p.parentNode.insertBefore(r,p)}});
 var hm=e.getAttribute("data-home");btn("home").hidden=!(hm&&d.getElementById(hm));
 P.setAttribute("data-cur",id);P.hidden=false;d.body.classList.add("xp-open");B.scrollTop=0;upd();return true}
function upd(){btn("back").disabled=k<1;btn("fwd").disabled=k>=st.length-1}
function open(id,a){var out=a&&!P.contains(a);if(!show(id))return;if(out){trig=a;setTimeout(function(){var r=a.getBoundingClientRect();if(r.top<0||r.bottom>innerHeight)a.scrollIntoView({block:"center"})},0)}st=st.slice(0,k+1);st.push(id);k=st.length-1;
 if(hist){try{history.pushState({ex:id,k:k},"","#"+id)}catch(err){hist=false}}upd();T.focus()}
function hide(){P.hidden=true;d.body.classList.remove("xp-open");P.removeAttribute("data-cur")}
function close(){hide();if(hist){try{history.pushState({k:-1},"",location.href.split("#")[0])}catch(err){hist=false}}k=-1;st=[];
 if(trig&&d.contains(trig))trig.focus()}
function go(n){if(hist){history.go(n);return}var j=k+n;if(j>=0&&j<st.length){k=j;show(st[k]);upd()}}
window.addEventListener("popstate",function(ev){var s=ev.state;
 if(s&&s.ex&&ent(s.ex)){k=s.k;if(st[k]!==s.ex){st=st.slice(0,k);st[k]=s.ex}show(s.ex)}else{hide();k=-1}upd()});
function copy(t,b){var o=b.textContent,ok=function(){b.textContent="Copied";setTimeout(function(){b.textContent=o},1200)};
 var fb=function(){var x=d.createElement("textarea");x.value=t;x.setAttribute("readonly","");x.style.cssText="position:fixed;left:-9999px;top:0";
  d.body.appendChild(x);x.select();var r=false;try{r=d.execCommand("copy")}catch(err){}d.body.removeChild(x);
  if(r)ok();else{var i=d.createElement("input");i.value=t;i.readOnly=true;i.className="xcpi";i.style.cssText="width:100%;font:inherit;font-size:12px";
   b.parentNode.insertBefore(i,b.nextSibling);i.select();b.textContent="Select and copy"}};
 var pp=d.permissionsPolicy||d.featurePolicy,can=navigator.clipboard&&window.isSecureContext&&!(pp&&pp.allowsFeature&&!pp.allowsFeature("clipboard-write"));
 if(!can){fb();return}try{navigator.clipboard.writeText(t).then(ok,fb)}catch(err){fb()}}
P.addEventListener("click",function(ev){var b=ev.target.closest("button[data-a]");if(!b)return;var a=b.getAttribute("data-a"),id=P.getAttribute("data-cur");
 if(a==="close")close();else if(a==="back")go(-1);else if(a==="fwd")go(1);
 else if(a==="link")copy(location.href.split("#")[0]+"#"+id,b);
 else if(a==="home"){var e=ent(id),h=e&&d.getElementById(e.getAttribute("data-home"));if(h){if(innerWidth<900)hide();reveal(h)}}});
function reveal(h){var x=h.closest("details");while(x){x.open=true;x=x.parentElement&&x.parentElement.closest("details")}
 h.scrollIntoView({block:"start"});h.classList.add("flash");setTimeout(function(){h.classList.remove("flash")},1600)}
d.addEventListener("click",function(ev){if(ev.defaultPrevented||ev.button!==0||ev.metaKey||ev.ctrlKey||ev.shiftKey||ev.altKey)return;
 var a=ev.target.closest&&ev.target.closest("a");if(!a)return;var h=a.getAttribute("href");if(!h||h.charAt(0)!=="#")return;
 var id=decodeURIComponent(h.slice(1));if(ent(id)){ev.preventDefault();open(id,a)}else if(P.contains(a)&&innerWidth<900)hide()});
d.addEventListener("keydown",function(ev){if(ev.key==="Escape"&&!P.hidden&&!(ev.target.closest&&ev.target.closest(".tbs"))){ev.preventDefault();close()}});
function home(id){var e=ent(id),hm=e&&e.getAttribute("data-home"),he=hm&&d.getElementById(hm);
 var go=function(){if(he)he.scrollIntoView({block:"start"});else scrollTo(0,0)};setTimeout(go,0);setTimeout(go,250);
 if(d.readyState!=="complete")addEventListener("load",function(){setTimeout(go,30)})}
addEventListener("hashchange",function(){var id=decodeURIComponent(location.hash.slice(1));if(ent(id)&&P.getAttribute("data-cur")!==id){st=st.slice(0,k+1);st.push(id);k=st.length-1;show(id);upd();home(id)}});
// deep link on load
var h0=decodeURIComponent(location.hash.slice(1));
if(ent(h0)){st=[h0];k=0;try{history.replaceState({ex:h0,k:0},"",location.href)}catch(err){hist=false}show(h0);upd();home(h0)}
// search over the entries
var S=d.querySelector(".tbs"),I=S&&S.querySelector("input"),L=S&&S.querySelector("ul");
if(S){S.hidden=false;var idx=Array.prototype.map.call(d.querySelectorAll(".xe,section.qp[id]"),function(e){var h=e.querySelector("h3");
  var t=h?h.textContent.replace(/^\s+|\s+$/g,""):e.id,qp=e.classList.contains("qp");
  return{id:e.id,k:(e.getAttribute("data-key")||(qp?e.id.slice(2):"")).toLowerCase(),t:t,l:t.toLowerCase(),kind:e.getAttribute("data-kind")||(qp?"This run":"")}});
 var res=[],ai=-1;
 var draw=function(){L.innerHTML="";res.forEach(function(r,i){var li=d.createElement("li");li.setAttribute("role","option");li.id="xso"+i;
   li.setAttribute("aria-selected",i===ai?"true":"false");var c=d.createElement("span");c.className="chip";c.textContent=r.kind;li.appendChild(c);
   li.appendChild(d.createTextNode(r.t));li.addEventListener("mousedown",function(ev){ev.preventDefault();pick(i)});L.appendChild(li)});
  L.hidden=!res.length;I.setAttribute("aria-expanded",res.length?"true":"false");if(ai>=0)I.setAttribute("aria-activedescendant","xso"+ai);else I.removeAttribute("aria-activedescendant")};
 var pick=function(i){var r=res[i];if(!r)return;res=[];ai=-1;draw();I.value="";open(r.id,I)};
 I.addEventListener("input",function(){var q=I.value.replace(/^\s+|\s+$/g,"").toLowerCase();ai=-1;
  if(!q){res=[];draw();return}
  res=idx.map(function(r){var s=r.k===q?0:r.k.indexOf(q)===0?1:r.k.indexOf(q)>=0?2:r.l.indexOf(q)>=0?3:9;return{r:r,s:s}})
   .filter(function(x){return x.s<9}).sort(function(a,b){return a.s-b.s||a.r.k.length-b.r.k.length}).slice(0,15).map(function(x){return x.r});
  if(res.length)ai=0;draw()});
 I.addEventListener("keydown",function(ev){if(ev.key==="ArrowDown"||ev.key==="ArrowUp"){ev.preventDefault();if(!res.length)return;
   ai=(ai+(ev.key==="ArrowDown"?1:res.length-1))%res.length;draw()}else if(ev.key==="Enter"){ev.preventDefault();pick(ai<0?0:ai)}
  else if(ev.key==="Escape"){I.value="";res=[];draw()}});
 I.addEventListener("blur",function(){setTimeout(function(){res=[];draw()},150)})}
// table of contents: the current section
var toc=d.querySelectorAll("nav.toc a[href^='#']"),hs=[];
each(toc,function(a){var t=d.getElementById(a.getAttribute("href").slice(1));if(t)hs.push([t,a])});
var tick=false,mark=function(){tick=false;var cur=null;for(var i=0;i<hs.length;i++){if(hs[i][0].getBoundingClientRect().top<120)cur=hs[i][1]}
 each(toc,function(a){a.classList.toggle("cur",a===cur)})};
addEventListener("scroll",function(){if(!tick){tick=true;requestAnimationFrame(mark)}},{passive:true});mark();
// sortable, filterable tables
each(d.querySelectorAll("div.sortable>table"),function(t){t.classList.add("srt");var rows=Array.prototype.slice.call(t.rows,1),hd=t.rows[0];
 var val=function(r,i){var x=(r.cells[i]||{}).textContent||"";var n=parseFloat(x.replace(/[,$]/g,""));return isNaN(n)?x.toLowerCase():n};
 each(hd.cells,function(th,i){th.tabIndex=0;var s=function(){var dir=th.getAttribute("aria-sort")==="ascending"?-1:1;
   each(hd.cells,function(x){x.removeAttribute("aria-sort")});th.setAttribute("aria-sort",dir>0?"ascending":"descending");
   rows.slice().sort(function(a,b){var p=val(a,i),q=val(b,i);return (typeof p===typeof q?(p<q?-1:p>q?1:0):(typeof p==="number"?-1:1))*dir})
    .forEach(function(r){r.parentNode.appendChild(r)})};
  th.addEventListener("click",s);th.addEventListener("keydown",function(ev){if(ev.key==="Enter"||ev.key===" "){ev.preventDefault();s()}})});
 var su={};rows.forEach(function(r){var m=/^([A-Z])/.exec(((r.cells[0]||{}).textContent||"").trim());r._s=m?m[1]:"";su[r._s]=1});
 var keys=Object.keys(su).filter(Boolean).sort();if(keys.length<2)return;
 var f=d.createElement("div");f.className="qf";f.appendChild(d.createTextNode("Suite:"));
 ["all"].concat(keys).forEach(function(s){var b=d.createElement("button");b.type="button";b.textContent=s;b.setAttribute("aria-pressed",s==="all"?"true":"false");
  b.addEventListener("click",function(){each(f.querySelectorAll("button"),function(x){x.setAttribute("aria-pressed",x===b?"true":"false")});
   rows.forEach(function(r){r.hidden=!(s==="all"||r._s===s)})});f.appendChild(b)});t.parentNode.insertBefore(f,t)});
})();
"""


def top_bar(name: str, howto: bool = True, views: tuple | None = None) -> str:
    """The sticky top bar: report name, the search box (shown by the script), the system legend. views:
    (current, {"concise": href, "full": href}) adds the switch between the concise view and the full report (D-122)."""
    sw = ""
    if views:
        cur, hrefs = views
        sw = '<span class="vt" role="group" aria-label="Report view">%s</span>' % "".join(
            ('<a aria-current="page">%s</a>' % lab) if k == cur else ('<a href="%s">%s</a>' % (escape(hrefs[k]), lab))
            for k, lab in (("concise", "Concise"), ("full", "Full report")))
    return ('<div class="tb" role="banner"><a class="tbh" href="#top">%s</a><div class="tbs" role="search" hidden>'
            '<input type="search" placeholder="Search tests, queries, gates, decisions" aria-label="Search the '
            'explanations by id or title" autocomplete="off" role="combobox" aria-expanded="false" '
            'aria-controls="xsr" aria-autocomplete="list"><ul id="xsr" role="listbox" hidden></ul></div>'
            '<span class="lg"><span class="sw os"></span>OS-OPT <span class="sw ch sq"></span>CH</span>'
            '%s%s</div>' % (escape(name), '<a class="tbl" href="#howto">How to read</a>' if howto else "", sw))


PANEL = ('<aside id="xpanel" class="xpanel" hidden aria-labelledby="xpt"><div class="xph"><span class="chip xpc"></span>'
         '<div class="xpt" id="xpt" role="heading" aria-level="2" tabindex="-1"></div><div class="xpn">'
         '<button type="button" data-a="back" aria-label="Previous entry">&#x2190; Back</button>'
         '<button type="button" data-a="fwd" aria-label="Next entry">Forward &#x2192;</button>'
         '<button type="button" data-a="home">Show in report</button>'
         '<button type="button" data-a="link">Copy link</button>'
         '<button type="button" data-a="close" aria-label="Close (Esc)">Close &#x2715;</button></div></div>'
         '<div class="xptabs" role="tablist" aria-label="Parts of this entry" hidden></div><div class="xpb"></div></aside>')


def script() -> str:
    return "<script>%s</script>" % JS.strip()


def toc(groups) -> str:
    """groups: [(label, [(anchor, title, sub)])] -> the table of contents, one heading per group."""
    out = []
    for label, items in groups:
        if not items:
            continue
        out.append('<div class="tg">%s</div>' % escape(label))
        out.extend('<a href="#%s"%s>%s</a>' % (escape(a), ' class="sub"' if sub else "", escape(t))
                   for a, t, sub in items)
    return "".join(out)

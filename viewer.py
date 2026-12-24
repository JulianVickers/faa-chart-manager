#!/usr/bin/env python3
"""
viewer.py — local kneeboard viewer for the FAA chart library.

Rung 2 toward a tablet kneeboard: a cockpit packet viewer, not a
document viewer.  Dark, high-contrast, glanceable.  Left rail is the
packet index (airports -> plates, charts) with big tap targets; the
main pane is the current page, large; a persistent currency strip
shows edition effective -> superseded dates so currency is never more
than a glance away.

  python3 viewer.py --target /volume1/work/aviation/charts KVLD KATL \
      --chart Atlanta --enroute ENR_L19
  # then open http://127.0.0.1:8766

Keyboard-first (laptop beside the sim, one hand on the yoke):
  j / k or arrows   next / previous page
  1..9              jump to section (current order)
  Shift+J / Shift+K move current section down / up ([ ] too)
  drag section head rearrange sections into flight order
  0                 reset section order to command order
  x                 tuck current item out of the flight flow
                    (airport plates group by category — Diagram /
                    Departures / Arrivals / Approaches / Other — with
                    per-category tuck/untuck and collapse; the tucked
                    drawer recreates the same groups for sifting)
  Shift+X           untuck all items in the current section
  r                 rotate current page 90 degrees (many SID/STAR/
                    diagram plates are landscape); remembered per page
  Shift+R           reset current page rotation to 0
  + / -             zoom (browser PDF viewer zoom; rotation is kept)
  f                 fullscreen
  ?                 help

Touch targets are sized for the future tablet version.  No external
dependencies in the page itself — it works offline on a LAN/NAS.
Binds localhost by default; pass --host 0.0.0.0 to serve the LAN
(there is no auth — only do that on a network you trust).

Currency rules are kneeboard.py's, reused by import: expired
editions refuse to serve; --allow-expired serves watermarked for
ground study only.
"""

import argparse
import datetime as dt
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kneeboard as kb

# FAA d-TPP chart_code -> pilot-facing category.  MIN (minimums) is
# excluded upstream as whole-volume books; unknown codes (LAH, HOT,
# radar, ...) land in Other rather than vanishing.
CATEGORIES = {
    "APD": "Airport Diagram",
    "DP": "Departures (SID/DP)",
    "STR": "Arrivals (STAR)",
    "STAR": "Arrivals (STAR)",
    "IAP": "Approaches",
}


def build_packet(args):
    """Resolve editions + sections, enforcing the currency gate.

    Returns (packet_dict, expired_list).  Exits 2 on expired editions
    unless --allow-expired, exactly like kneeboard.py.
    """
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    manifest = kb.load_manifest(args.target)

    wanted = []
    if args.airports:
        wanted.append("dtpp")
    if args.chart:
        wanted.append("visual")
    if args.enroute:
        wanted.append("enroute")
    if args.supplement:
        wanted.append("afd")

    editions, expired = {}, []
    for product in wanted:
        iso, entry = kb.current_edition(manifest, product, today)
        editions[product] = (iso, entry)
        if today >= dt.date.fromisoformat(entry["superseded"]):
            expired.append("%s edition %s superseded %s"
                           % (product, entry["effective"],
                              entry["superseded"]))
    if expired and not args.allow_expired:
        print("REFUSING to serve packet — expired chart edition(s):",
              file=sys.stderr)
        for e in expired:
            print("  * " + e, file=sys.stderr)
        print("Run chartsync.py to update the library, or pass "
              "--allow-expired for watermarked ground study.",
              file=sys.stderr)
        sys.exit(2)

    sections = []   # [{title, items:[{label, kind, src}]}]
    if args.airports:
        iso, _ = editions["dtpp"]
        for ident in args.airports:
            edition_dir, plates = kb.plates_for_airport(args.target, iso, ident)
            if not plates:
                sys.exit("No plates found for %r in d-TPP edition %s"
                         % (ident, iso))
            sections.append({
                "title": ident.upper(),
                "items": [{"label": chart_name or pdf, "kind": "pdf",
                           "cat": CATEGORIES.get(code, "Other"),
                           "src": os.path.join(edition_dir, pdf)}
                          for pdf, chart_name, code in plates],
            })
    if args.chart:
        iso, _ = editions["visual"]
        sections.append({
            "title": "Sectional / TAC",
            "items": [{"label": c, "kind": "pdf",
                       "src": kb.find_visual(args.target, iso, c)}
                      for c in args.chart],
        })
    if args.enroute:
        iso, _ = editions["enroute"]
        sections.append({
            "title": "Enroute",
            "items": [{"label": c, "kind": "enroute", "chart": c,
                       "edition": iso} for c in args.enroute],
        })
    if args.supplement:
        iso, _ = editions["afd"]
        edition_dir = os.path.join(args.target, "afd", iso)
        for prefix in args.supplement:
            pages = sorted(n for n in os.listdir(edition_dir)
                           if n.upper().startswith(prefix.upper() + "_")
                           and n.lower().endswith(".pdf"))
            if not pages:
                sys.exit("No Chart Supplement pages with prefix %r in %s"
                         % (prefix, iso))
            sections.append({
                "title": "Supplement %s" % prefix.upper(),
                "items": [{"label": p, "kind": "pdf",
                           "src": os.path.join(edition_dir, p)}
                          for p in pages],
            })

    packet = {
        "generated": today.isoformat(),
        "expired": expired,
        "editions": {p: {"effective": editions[p][1]["effective"],
                         "superseded": editions[p][1]["superseded"]}
                     for p in wanted},
        "disclaimer": kb.DISCLAIMER,
        "sections": [{"title": s["title"],
                      "items": [{"label": i["label"],
                                 "cat": i.get("cat")} for i in s["items"]]}
                     for s in sections],
    }
    return packet, sections


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kneeboard</title>
<style>
  * { box-sizing: border-box; margin: 0; }
  body { background:#0b0e13; color:#e8edf4; font:16px/1.4 system-ui,sans-serif;
         height:100vh; display:flex; flex-direction:column; overflow:hidden; }
  #strip { display:flex; gap:1.2em; align-items:center; padding:.45em .9em;
           background:#131926; border-bottom:2px solid #2a9d8f; flex-wrap:wrap; }
  #strip.expired { border-bottom-color:#e63946; background:#2a1215; }
  #strip b { color:#ffd166; letter-spacing:.04em; }
  #strip .ed { color:#aeb9c9; font-size:.92em; }
  #strip .ed b { color:#e8edf4; }
  #strip button { margin-left:auto; }
  button { background:#1d2739; color:#e8edf4; border:1px solid #3a4a66;
           border-radius:8px; padding:.5em 1em; font-size:1em; cursor:pointer;
           min-height:48px; }
  button:active, button:focus-visible { outline:2px solid #ffd166; }
  #main { flex:1; display:flex; min-height:0; }
  #rail { width:300px; min-width:220px; overflow-y:auto; background:#0f141f;
          border-right:1px solid #26314a; padding:.6em; }
  #rail h2 { font-size:.95em; text-transform:uppercase; letter-spacing:.12em;
             color:#ffd166; margin:.9em .3em .4em; }
  #rail h2:first-child { margin-top:.2em; }
  #rail .sec { border-radius:8px; }
  #rail .sec.dragging { opacity:.45; outline:2px dashed #ffd166; }
  #rail h2 .grip { cursor:grab; touch-action:none; user-select:none;
                   -webkit-user-select:none; display:inline-block;
                   padding:.35em .45em; margin:-.35em 0; color:#aeb9c9; }
  #rail h2 .grip:active { cursor:grabbing; }
  #resetorder { width:100%; margin-top:1em; min-height:44px; }
  #rail .item { display:block; width:100%; text-align:left; margin:.25em 0;
                padding:.7em .8em; min-height:52px; font-size:1.02em; }
  #rail .item.active { background:#2a9d8f; color:#06231f; font-weight:700;
                       border-color:#2a9d8f; }
  #rail .row { display:flex; gap:.3em; align-items:stretch; }
  #rail .row .item { flex:1; min-width:0; }
  #rail .tuckbtn { width:52px; min-height:52px; margin:.25em 0; padding:0;
                   font-size:1.15em; color:#aeb9c9; flex:none; }
  #rail .drawer { width:100%; margin:.35em 0 .25em; min-height:48px;
                  text-align:left; color:#aeb9c9; border-style:dashed;
                  font-size:.95em; }
  #rail .tucked .item { opacity:.55; font-size:.95em; }
  #rail .tuckedcat .catname { opacity:.75; display:flex;
                   align-items:center; }
  #rail .cathead { display:flex; gap:.3em; align-items:stretch;
                   margin:.7em 0 .15em; }
  #rail .cathead .catname { flex:1; min-width:0; text-align:left;
                   min-height:48px; padding:.55em .7em; color:#ffd166;
                   text-transform:uppercase; letter-spacing:.08em;
                   font-size:.92em; font-weight:700; }
  #rail .cathead .cattuck { width:52px; min-height:48px; padding:0;
                   font-size:1.1em; color:#aeb9c9; flex:none; }
  #rail .untuckall { width:100%; margin:.25em 0; min-height:44px;
                     color:#ffd166; font-size:.95em; }
  #stage { flex:1; position:relative; background:#05070a; overflow:hidden; }
  /* Rotation wrapper: JS sizes it to the pane (dimensions swapped at
     90/270) and centers it, then rotate+scale fits it to the pane
     with no clipping.  The watermark stays outside, always upright. */
  #rotwrap { position:absolute; left:50%; top:50%; }
  #rotwrap iframe { width:100%; height:100%; border:0; display:block; }
  #wm { position:absolute; inset:0; display:none; place-items:center;
        pointer-events:none; }
  #wm span { font-size:15vw; font-weight:900; color:rgba(230,57,70,.28);
             transform:rotate(-24deg); letter-spacing:.1em; }
  body.expired #wm { display:grid; }
  #bar { display:flex; gap:.6em; align-items:center; padding:.5em .9em;
         background:#131926; border-top:1px solid #26314a; }
  #bar .nav { flex:1; font-size:1.25em; min-height:60px; }
  #pos { color:#aeb9c9; min-width:9em; text-align:center; }
  #rotate { min-height:60px; min-width:7.5em; font-size:1.1em; }
  .overlay { position:fixed; inset:0; background:rgba(4,6,10,.88);
             display:none; place-items:center; z-index:9; }
  .overlay.open { display:grid; }
  .card { background:#131926; border:1px solid #3a4a66; border-radius:12px;
          padding:1.4em 1.6em; max-width:min(92vw,560px); }
  .card h2 { color:#ffd166; margin-bottom:.6em; }
  .card td { padding:.25em 1em .25em 0; }
  @media (max-width:760px) { #rail { width:38vw; } }
</style></head><body>
<div id="strip"></div>
<div id="main">
  <nav id="rail" aria-label="Packet index"></nav>
  <div id="stage"><div id="rotwrap"><iframe id="view"
    title="Chart page"></iframe></div>
    <div id="wm"><span>EXPIRED</span></div></div>
</div>
<div id="bar">
  <button class="nav" id="prev">&#9664; Prev</button>
  <div id="pos"></div>
  <button id="rotate" title="Rotate page 90&deg; (r); Shift+R resets">&#10227; Rotate</button>
  <button class="nav" id="next">Next &#9654;</button>
</div>
<div class="overlay" id="help"><div class="card"><h2>Keys</h2><table>
<tr><td><b>j / k</b> or arrows</td><td>next / previous page</td></tr>
<tr><td><b>1..9</b></td><td>jump to section (current order)</td></tr>
<tr><td><b>Shift+J / Shift+K</b></td><td><b>move current section down /
up</b> ([ and ] too) — the reliable path for a section taller than
the screen, where dragging is awkward</td></tr>
<tr><td><b>drag &#9776;</b></td><td>drag a section header to rearrange
sections into flight order</td></tr>
<tr><td><b>0</b></td><td>reset section order to command order</td></tr>
<tr><td><b>category &#2935;</b></td><td>airport plates group by category
(Diagram / Departures / Arrivals / Approaches / Other); the button on a
category header tucks or untucks the whole category at once, and the
header itself collapses/expands the list (collapse only hides rail
rows — j/k still flows through them; tuck is what skips). A category
down to one visible document flattens: no header, the document sits
directly in the section; untuck another and the group returns. Tuck
the whole category and its header disappears too — the documents wait
in the section's tucked drawer below; untuck from there (or Shift+X)
and the category reappears. Inside the drawer the same category
groups are recreated (with the same one-document flattening), each
with a &#8617; button to untuck the whole category at once, so
finding one file among a hub airport's tucked plates is sifting by
type, not scrolling</td></tr>
<tr><td><b>x</b></td><td>tuck current item out of the flight flow
(skipped by j/k and Prev/Next; still in the section's tucked drawer)</td></tr>
<tr><td><b>Shift+X</b></td><td>untuck all items in the current section</td></tr>
<tr><td><b>r</b> / <b>&#10227; Rotate</b></td><td>rotate current page
90&deg; (0&rarr;90&rarr;180&rarr;270) for landscape plates; remembered
per page, so flipping away and back keeps orientation. Never
auto-rotates — the pilot decides</td></tr>
<tr><td><b>Shift+R</b></td><td>reset current page rotation to 0&deg;</td></tr>
<tr><td><b>+ / -</b></td><td>zoom (reloads the PDF view; rotation is
kept — the two compose)</td></tr>
<tr><td><b>f</b></td><td>fullscreen</td></tr>
<tr><td><b>?</b></td><td>this help</td></tr></table>
<p style="margin-top:.8em"><button onclick="toggle('help')">Close</button></p>
</div></div>
<div class="overlay" id="disc"><div class="card"><h2>Preflight disclaimer</h2>
<div id="discbody"></div>
<p style="margin-top:.8em"><button onclick="toggle('disc')">Close</button></p>
</div></div>
<script>
let packet=null, flat=[], cur=0, zoom=100, order=[], storeKey=null;
// Tucked items: server page indices folded out of the flight flow.
// They stay loaded and viewable (per-section drawer), but j/k and
// Prev/Next skip them. Nothing is removed — tucking is reversible.
let tucked=new Set(), expanded=new Set(), collapsedCats=new Set();
// Per-page rotation in degrees, keyed by server page index.  Manual
// only — landscape plates are never auto-rotated; the pilot decides,
// and the choice is remembered for that page in this packet.
let rotations={};
const CAT_ORDER=['Airport Diagram','Departures (SID/DP)','Arrivals (STAR)',
                 'Approaches','Other'];
// Smart flattening: a category with exactly one visible document
// drops its header level and the document sits at section root (in
// taxonomy position).  Zero visible hides the category entirely —
// no empty header; its documents wait in the section's tucked
// drawer, and untucking from there (or Shift+X) brings the category
// back.  2+ visible gets the full group.  The tucked drawer applies
// the same rule to its tucked counts, recreating the category
// groups there for sifting.  Purely derived from the tucked set —
// no extra stored state, so tucking down to one flattens, tucking
// all hides, untucking regroups.
function catDisplay(visCount){
  return visCount===0?'hidden':visCount===1?'flat':'group';
}
function itemLabel(it){ return typeof it==='string'?it:it.label; }
function itemCat(it){ return typeof it==='string'?null:(it.cat||null); }
const $=id=>document.getElementById(id);
function toggle(id){ $(id).classList.toggle('open'); }
// Sections keep their server identity (original index); `order` is the
// display permutation the pilot chose. The server is never told to
// infer flight sequence from argument order — rearranging is manual.
function signature(){
  return 'kneeboard-order:' + packet.sections.map(
    s=>s.title+'('+s.items.map(itemLabel).join(',')+')').join('|');
}
function saveOrder(){
  try{ localStorage.setItem(storeKey, JSON.stringify(
    {order, tucked:[...tucked], collapsedCats:[...collapsedCats],
     rotations}));
  }catch(e){}
}
function loadOrder(){
  order = packet.sections.map((_,i)=>i);
  tucked = new Set();
  rotations = {};
  const total = packet.sections.reduce((n,s)=>n+s.items.length,0);
  try{
    const saved = JSON.parse(localStorage.getItem(storeKey)||'null');
    // Back-compat: earlier builds stored the bare order array.
    const savedOrder = Array.isArray(saved) ? saved
                     : (saved && saved.order);
    if(Array.isArray(savedOrder) && savedOrder.length===order.length &&
       [...savedOrder].sort((a,b)=>a-b).every((v,i)=>v===i))
      order=savedOrder;
    if(saved && Array.isArray(saved.tucked))
      tucked = new Set(saved.tucked.filter(
        v=>Number.isInteger(v) && v>=0 && v<total));
    if(saved && Array.isArray(saved.collapsedCats))
      collapsedCats = new Set(saved.collapsedCats.filter(
        c=>typeof c==='string'));
    if(saved && saved.rotations && typeof saved.rotations==='object')
      for(const [k,v] of Object.entries(saved.rotations)){
        const idx=+k;
        if(Number.isInteger(idx) && idx>=0 && idx<total &&
           [90,180,270].includes(v)) rotations[idx]=v;
      }
  }catch(e){}
}
function orderedFlat(){
  // Pages in display order, each carrying its server page index.
  const out=[];
  order.forEach(si=>packet.sections[si].items.forEach((it,ii)=>{
    let server=0;
    for(let s=0;s<si;s++) server+=packet.sections[s].items.length;
    out.push({sec:si, title:packet.sections[si].title,
              label:itemLabel(it), cat:itemCat(it), server:server+ii});
  }));
  return out;
}
function renderRail(){
  flat = orderedFlat();
  const rail=$('rail'); rail.innerHTML='';
  order.forEach((si,pos)=>{
    const sec=packet.sections[si];
    const wrap=document.createElement('div');
    wrap.className='sec'; wrap.dataset.sec=si;
    const h=document.createElement('h2');
    const grip=document.createElement('span');
    grip.className='grip'; grip.textContent='\u2630 ';
    grip.title='Drag to rearrange section';
    grip.setAttribute('aria-label','Drag to rearrange '+sec.title);
    h.appendChild(grip);
    const mine=flat.map((f,idx)=>({f,idx})).filter(x=>x.f.sec===si);
    const nTucked=mine.filter(x=>tucked.has(x.f.server)).length;
    h.appendChild(document.createTextNode((pos+1)+' \u00b7 '+sec.title+
      ' ('+(mine.length-nTucked)+
      (nTucked?'/'+mine.length:'')+')'));
    wrap.appendChild(h);
    const visible=mine.filter(x=>!tucked.has(x.f.server));
    const cats=[...new Set(mine.map(x=>x.f.cat))].sort((a,b)=>
      CAT_ORDER.indexOf(a)-CAT_ORDER.indexOf(b));
    const grouped = cats.length>1 || (cats.length===1 && cats[0]);
    const renderItem=({f,idx})=>{
      const row=document.createElement('div'); row.className='row';
      const b=document.createElement('button');
      b.className='item'; b.textContent=f.label; b.id='item-'+idx;
      b.onclick=()=>show(idx); row.appendChild(b);
      const t=document.createElement('button');
      t.className='tuckbtn'; t.textContent='\u2935';
      t.title='Tuck out of the flight flow (x)';
      t.setAttribute('aria-label','Tuck '+f.label);
      t.onclick=()=>tuckItem(idx); row.appendChild(t);
      wrap.appendChild(row);
    };
    if(!grouped) visible.forEach(renderItem);
    else cats.forEach(cat=>{
      const inCat=mine.filter(x=>x.f.cat===cat);
      const visCat=inCat.filter(x=>!tucked.has(x.f.server));
      const disp=catDisplay(visCat.length);
      if(disp==='hidden') return;  // all tucked: drawer holds them
      if(disp==='flat'){
        // One visible doc: no header, no collapse, no category
        // tuck button — the item's own tuck button suffices.
        renderItem(visCat[0]); return;
      }
      const key=si+'|'+cat;
      const head=document.createElement('div'); head.className='cathead';
      const name=document.createElement('button');
      name.className='catname';
      name.textContent=(collapsedCats.has(key)?'\u25b8 ':'\u25be ')+cat+
        ' ('+visCat.length+(visCat.length<inCat.length?
          '/'+inCat.length:'')+')';
      name.setAttribute('aria-expanded', !collapsedCats.has(key));
      name.title='Collapse/expand list (j/k still flows through)';
      name.onclick=()=>{ collapsedCats.has(key)?
          collapsedCats.delete(key):collapsedCats.add(key);
        rerenderKeep(); };
      head.appendChild(name);
      // Header only renders with 2+ visible, so this button always
      // tucks; untucking a hidden category happens in the drawer.
      const tb=document.createElement('button');
      tb.className='cattuck';
      tb.textContent='\u2935';
      tb.title='Tuck whole category';
      tb.setAttribute('aria-label','Tuck '+cat+' in '+sec.title);
      tb.onclick=()=>tuckCategory(si,cat,false);
      head.appendChild(tb); wrap.appendChild(head);
      if(!collapsedCats.has(key)) visCat.forEach(renderItem);
    });
    if(nTucked){
      const d=document.createElement('button');
      d.className='drawer';
      d.textContent=(expanded.has(si)?'\u25be':'\u25b8')+
        ' tucked ('+nTucked+')';
      d.setAttribute('aria-expanded', expanded.has(si));
      d.onclick=()=>{ expanded.has(si)?expanded.delete(si)
                                      :expanded.add(si);
                      rerenderKeep(); };
      wrap.appendChild(d);
      if(expanded.has(si)){
        const renderTuckedItem=({f,idx})=>{
          const row=document.createElement('div');
          row.className='row tucked';
          const b=document.createElement('button');
          b.className='item'; b.textContent=f.label; b.id='item-'+idx;
          b.onclick=()=>show(idx); row.appendChild(b);
          const t=document.createElement('button');
          t.className='tuckbtn'; t.textContent='\u21a9';
          t.title='Untuck back into the flight flow';
          t.setAttribute('aria-label','Untuck '+f.label);
          t.onclick=()=>untuckItem(idx); row.appendChild(t);
          wrap.appendChild(row);
        };
        const tuckedMine=mine.filter(x=>tucked.has(x.f.server));
        if(!grouped) tuckedMine.forEach(renderTuckedItem);
        else cats.forEach(cat=>{
          // The drawer recreates the category groups, so sifting
          // 100+ tucked hub plates for one file is by type, not by
          // scroll.  Same smart flattening as the active rail:
          // 1 tucked in a category renders flat, 0 is hidden, 2+
          // gets a sub-header with an untuck-whole-category button.
          const inCat=tuckedMine.filter(x=>x.f.cat===cat);
          const disp=catDisplay(inCat.length);
          if(disp==='hidden') return;
          if(disp==='flat'){ renderTuckedItem(inCat[0]); return; }
          const head=document.createElement('div');
          head.className='cathead tuckedcat';
          const name=document.createElement('div');
          name.className='catname';
          name.textContent=cat+' ('+inCat.length+' tucked)';
          head.appendChild(name);
          const tb=document.createElement('button');
          tb.className='cattuck';
          tb.textContent='\u21a9';
          tb.title='Untuck whole category back into the flight flow';
          tb.setAttribute('aria-label',
            'Untuck all '+cat+' in '+sec.title);
          tb.onclick=()=>tuckCategory(si,cat,true);
          head.appendChild(tb); wrap.appendChild(head);
          inCat.forEach(renderTuckedItem);
        });
        const all=document.createElement('button');
        all.className='untuckall';
        all.textContent='Untuck all in '+sec.title+' (Shift+X)';
        all.onclick=()=>untuckSection(si); wrap.appendChild(all);
      }
    }
    rail.appendChild(wrap);
    attachDrag(grip, wrap, si);
  });
  const reset=document.createElement('button');
  reset.id='resetorder'; reset.textContent='Reset section order (0)';
  reset.onclick=resetOrder; rail.appendChild(reset);
}
function applyOrder(keepServer){
  renderRail(); saveOrder();
  const idx=flat.findIndex(f=>f.server===keepServer);
  show(idx<0?0:idx, true);
}
function moveSection(si, delta){
  const pos=order.indexOf(si), next=pos+delta;
  if(pos<0||next<0||next>=order.length) return;
  const keep=flat[cur].server;
  [order[pos],order[next]]=[order[next],order[pos]];
  applyOrder(keep);
}
function resetOrder(){
  const keep=flat.length?flat[cur].server:0;
  order=packet.sections.map((_,i)=>i);
  saveOrder();  // order resets; tucked items stay tucked
  renderRail();
  const idx=flat.findIndex(f=>f.server===keep);
  show(idx<0?0:idx, true);
}
function rerenderKeep(){
  const keep=flat.length?flat[cur].server:0;
  renderRail(); saveOrder();
  const idx=flat.findIndex(f=>f.server===keep);
  show(idx<0?0:idx, true);
}
function nextVisible(from, dir){
  // Next untucked page in flight flow; -1 if none that way.
  for(let i=from+dir;i>=0&&i<flat.length;i+=dir)
    if(!tucked.has(flat[i].server)) return i;
  return -1;
}
function step(dir){
  const idx=nextVisible(cur, dir);
  if(idx>=0) show(idx);
}
function tuckItem(idx){
  tucked.add(flat[idx].server);
  if(idx===cur){
    // Advance to the next visible page (else previous, else stay).
    let dest=nextVisible(cur,1);
    if(dest<0) dest=nextVisible(cur,-1);
    renderRail(); saveOrder();
    show(dest<0?cur:dest);
  } else rerenderKeep();
}
function untuckItem(idx){
  tucked.delete(flat[idx].server);
  rerenderKeep();
}
function untuckSection(si){
  flat.forEach(f=>{ if(f.sec===si) tucked.delete(f.server); });
  expanded.delete(si);
  rerenderKeep();
}
function tuckCategory(si, cat, untuck){
  // Whole-category tuck/untuck: same tucked state as per-item tuck,
  // so drawer, j/k skip and persistence compose unchanged.
  const inCat=flat.filter(f=>f.sec===si&&f.cat===cat);
  if(untuck){ inCat.forEach(f=>tucked.delete(f.server)); rerenderKeep();
    return; }
  const curTucked=inCat.some(f=>f.server===flat[cur].server);
  inCat.forEach(f=>tucked.add(f.server));
  if(curTucked){
    let dest=nextVisible(cur,1);
    if(dest<0) dest=nextVisible(cur,-1);
    renderRail(); saveOrder(); show(dest<0?cur:dest);
  } else rerenderKeep();
}
function attachDrag(grip, wrap, si){
  // Pointer events: one path for mouse and touch.  Reorder only when
  // the pointer crosses the target section's midpoint (plus a small
  // hysteresis band) — crossing a tall section's edge alone no
  // longer flip-flops the order (the jitter Julian felt at KATL).
  // Near the rail's top/bottom edge the rail auto-scrolls, so a
  // section taller than the viewport can still be dragged; for
  // those, Shift+J/K remains the reliable path (see help).
  grip.addEventListener('pointerdown', e=>{
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    wrap.classList.add('dragging');
    let lastY=e.clientY, scrollTimer=null;
    const rail=$('rail');
    const tryReorder=y=>{
      const secs=[...document.querySelectorAll('#rail .sec')];
      const target=secs.find(el=>{
        const r=el.getBoundingClientRect();
        return y>=r.top && y<=r.bottom;
      });
      if(!target || target===wrap) return;
      const from=order.indexOf(si), to=order.indexOf(+target.dataset.sec);
      if(from<0||to<0||from===to) return;
      const r=target.getBoundingClientRect(), mid=r.top+r.height/2;
      const HYST=10;
      if(to>from && y<mid+HYST) return;   // dragging down: pass midpoint
      if(to<from && y>mid-HYST) return;   // dragging up: pass midpoint
      const keep=flat[cur].server;
      order.splice(from,1); order.splice(to,0,si);
      applyOrder(keep);
      wrap=document.querySelector('#rail .sec[data-sec="'+si+'"]')||wrap;
      wrap.classList.add('dragging');
    };
    const move=ev=>{
      lastY=ev.clientY;
      tryReorder(lastY);
      const rr=rail.getBoundingClientRect(), EDGE=56;
      const dy = lastY<rr.top+EDGE ? -Math.ceil((rr.top+EDGE-lastY)/4)
               : lastY>rr.bottom-EDGE ? Math.ceil((lastY-(rr.bottom-EDGE))/4)
               : 0;
      if(dy && !scrollTimer){
        scrollTimer=setInterval(()=>{
          const rr2=rail.getBoundingClientRect();
          const d = lastY<rr2.top+EDGE ? -12
                  : lastY>rr2.bottom-EDGE ? 12 : 0;
          if(!d){ clearInterval(scrollTimer); scrollTimer=null; return; }
          rail.scrollTop+=d;
          tryReorder(lastY);
        }, 30);
      }
    };
    const up=()=>{
      if(scrollTimer) clearInterval(scrollTimer);
      document.removeEventListener('pointermove',move);
      document.removeEventListener('pointerup',up);
      document.removeEventListener('pointercancel',up);
      document.querySelectorAll('#rail .sec.dragging')
        .forEach(el=>el.classList.remove('dragging'));
      saveOrder();
    };
    document.addEventListener('pointermove',move);
    document.addEventListener('pointerup',up);
    document.addEventListener('pointercancel',up);
  });
}
async function load(){
  packet = await (await fetch('/api/packet.json')).json();
  storeKey = signature(); loadOrder();
  if(packet.expired.length) document.body.classList.add('expired');
  const eds = Object.entries(packet.editions).map(([p,e]) =>
    `<span class="ed">${p} <b>${e.effective} \u2192 ${e.superseded}</b></span>`).join('');
  $('strip').className = packet.expired.length ? 'expired' : '';
  $('strip').innerHTML = `<b>KNEEBOARD</b>${packet.expired.length?' <b style="color:#e63946">EXPIRED — GROUND STUDY ONLY</b>':''}`
    + eds + `<span class="ed">generated ${packet.generated}</span>`
    + `<button onclick="toggle('disc')">NOTAMs / disclaimer</button>`;
  $('discbody').innerHTML = packet.disclaimer.map(l=>`<p>${l}</p>`).join('');
  renderRail();
  const first=flat.findIndex(f=>!tucked.has(f.server));
  show(first<0?0:first);
}
function pageRotation(){
  return flat.length ? (rotations[flat[cur].server]||0) : 0;
}
function applyRotation(){
  // Fit-to-pane: at 90/270 the wrapper takes the pane's dimensions
  // swapped, so its rotated bounding box is exactly the pane — the
  // page fills it, aspect preserved, nothing clipped.  The scale
  // term is computed from the pane so any future wrapper sizing
  // still fits; today it evaluates to 1.
  const stage=$('stage'), wrap=$('rotwrap');
  const W=stage.clientWidth, H=stage.clientHeight;
  if(!W||!H) return;
  const deg=pageRotation(), odd=(deg%180!==0);
  const w=odd?H:W, h=odd?W:H;
  const bw=odd?h:w, bh=odd?w:h;   // rotated bounding box
  const s=Math.min(W/bw, H/bh);
  wrap.style.width=w+'px'; wrap.style.height=h+'px';
  wrap.style.transform='translate(-50%,-50%) rotate('+deg+'deg) '+
    'scale('+s+')';
  $('rotate').innerHTML='\u27f3 Rotate'+(deg?' '+deg+'\u00b0':'');
}
function rotatePage(reset){
  if(!flat.length) return;
  const server=flat[cur].server;
  const deg=reset?0:((rotations[server]||0)+90)%360;
  if(deg) rotations[server]=deg; else delete rotations[server];
  saveOrder(); applyRotation();
}
window.addEventListener('resize', applyRotation);
function show(i, keepView){
  if(!flat.length) return;
  cur=Math.max(0,Math.min(flat.length-1,i));
  document.querySelectorAll('#rail .item').forEach(el=>el.classList.remove('active'));
  const el=$('item-'+cur); if(el){ el.classList.add('active');
    el.scrollIntoView({block:'nearest'}); }
  const src='/page/'+flat[cur].server+'#zoom='+zoom+'&toolbar=0&navpanes=0';
  if(!keepView || !$('view').src.endsWith(src)) $('view').src=src;
  applyRotation();
  const visible=flat.filter(f=>!tucked.has(f.server));
  $('pos').textContent = tucked.has(flat[cur].server)
    ? 'tucked — '+flat[cur].label
    : (visible.indexOf(flat[cur])+1)+' / '+visible.length+
      ' — '+flat[cur].label;
}
document.addEventListener('keydown',e=>{
  if(e.key==='J'||e.key===']') moveSection(flat[cur].sec, 1);
  else if(e.key==='K'||e.key==='[') moveSection(flat[cur].sec, -1);
  else if(e.key==='j'||e.key==='ArrowDown'||e.key==='ArrowRight') step(1);
  else if(e.key==='k'||e.key==='ArrowUp'||e.key==='ArrowLeft') step(-1);
  else if(e.key==='r') rotatePage(false);
  else if(e.key==='R') rotatePage(true);
  else if(e.key==='x') tuckItem(cur);
  else if(e.key==='X') untuckSection(flat[cur].sec);
  else if(e.key==='0') resetOrder();
  else if(e.key>='1'&&e.key<='9'){
    const si=order[+e.key-1];
    if(si!==undefined){
      let idx=flat.findIndex(f=>f.sec===si&&!tucked.has(f.server));
      if(idx<0) idx=flat.findIndex(f=>f.sec===si);
      if(idx>=0) show(idx); }
  }
  else if(e.key==='+'||e.key==='='){ zoom=Math.min(400,zoom+25); show(cur); }
  else if(e.key==='-'){ zoom=Math.max(25,zoom-25); show(cur); }
  else if(e.key==='f'){ document.fullscreenElement?document.exitFullscreen()
                        :document.documentElement.requestFullscreen(); }
  else if(e.key==='?') toggle('help');
  else if(e.key==='Escape'){ $('help').classList.remove('open');
                             $('disc').classList.remove('open'); }
});
$('rotate').onclick=()=>rotatePage(false);
$('next').onclick=()=>step(1);
$('prev').onclick=()=>step(-1);
load();
</script></body></html>
"""


def make_handler(packet, sections, args):
    flat = [item for s in sections for item in s["items"]]
    cache = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # keep the terminal quiet
            pass

        def send_bytes(self, body, ctype, status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self.send_bytes(PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/api/packet.json":
                return self.send_bytes(json.dumps(packet).encode(),
                                       "application/json")
            if self.path.startswith("/page/"):
                try:
                    idx = int(self.path.split("/")[2].split("#")[0])
                    item = flat[idx]
                except (ValueError, IndexError):
                    return self.send_error(404)
                if idx not in cache:
                    try:
                        if item["kind"] == "enroute":
                            buf = kb.find_enroute_pdf(
                                args.target, item["edition"],
                                item["chart"], args.enroute_max_px)
                            cache[idx] = buf.read()
                        else:
                            with open(item["src"], "rb") as f:
                                cache[idx] = f.read()
                    except Exception as e:  # never drop the connection
                        return self.send_bytes(
                            ("Page failed to load: %s" % e).encode(),
                            "text/plain; charset=utf-8", status=500)
                return self.send_bytes(cache[idx], "application/pdf")
            return self.send_error(404)

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[2])
    ap.add_argument("airports", nargs="*", help="airport IDs, e.g. KVLD KATL")
    ap.add_argument("--target", default="./charts")
    ap.add_argument("--chart", action="append", default=[],
                    help="visual chart name, e.g. Atlanta, Charlotte_TAC")
    ap.add_argument("--enroute", action="append", default=[],
                    help="enroute chart name, e.g. ENR_L19")
    ap.add_argument("--supplement", action="append", default=[],
                    help="Chart Supplement volume prefix, e.g. SE, NE")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default localhost; 0.0.0.0 = LAN, "
                         "no auth — trusted networks only)")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--enroute-max-px", type=int, default=6000)
    ap.add_argument("--allow-expired", action="store_true",
                    help="serve expired editions watermarked (ground study)")
    ap.add_argument("--today", default=None, help="testing: YYYY-MM-DD")
    args = ap.parse_args(argv)
    if not (args.airports or args.chart or args.enroute or args.supplement):
        ap.error("give at least one airport ID or --chart/--enroute/"
                 "--supplement")

    packet, sections = build_packet(args)

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            # Client navigating away mid-page (broken pipe / reset) is
            # normal browsing, not a server fault: stay quiet.
            import sys
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    server = Server((args.host, args.port),
                    make_handler(packet, sections, args))
    n = sum(len(s["items"]) for s in sections)
    print("Kneeboard viewer: %d page(s), %d section(s)%s"
          % (n, len(sections),
             "  [EXPIRED - watermarked]" if packet["expired"] else ""))
    print("Open http://%s:%d  (Ctrl-C to stop)"
          % ("127.0.0.1" if args.host == "0.0.0.0" else args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

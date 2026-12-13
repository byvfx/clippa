// War room: acting on items: decisions, undo, select and bulk edits, the item window, style checks.

// ---------- actions ----------

const SENDING = new Set();  // a double tap sends once; a different action or note still goes
async function act(ref, action, extra = {}) {  // true when done, false when it failed, null for a double tap
  if (action === "approve" && planWaits(ref)) { toast(PLAN_WAITS + "."); return false; }  // #534: every Approve, compare's too
  const send = JSON.stringify([ref, action, extra]);
  if (SENDING.has(send)) return null;
  SENDING.add(send); BUSY.add(ref); renderQueue();
  try {
    const r = await api("/api/action", { ref, action, ...extra });
    const i = STATE.items.findIndex(x => x.ref === ref);
    if (i >= 0) { STATE.items[i] = { ...STATE.items[i], ...r.row }; MUTATED++; }
    if (OPEN === ref) rebase(action, extra);
    // r.word: the server's word for it, the same the bot and Clippa chat say (#499)
    // #511: a retake note's item leaves this list, and its plan comes to the Retakes tab (r.goto);
    // the server words it by the stream's own [retake] confirm
    // #529: a reject whose reason reads like a fix offers a retake there and then, as Discord's reply does
    const fix = action === "reject" && r.row?.retake_offer;
    toast(`${r.word || "Done"}: ${ref.split("/")[1].split("_")[0]}${r.note ? " — " + r.note : ""}${fix ? " — that reads like a fix." : ""}`, false, r.undo,
      r.goto === "retakes" ? ["Retakes", () => {
        if ($("#modal").open) { closeModal(); if ($("#modal").open) return; }  // kept open for unsaved edits
        goPage("queue"); TAB = "retakes"; SEL = null; renderQueue(); }]
      : fix ? ["Make it a retake", () => retakeFix(ref)] : null);
    if (OPEN === ref) fillModalState(STATE.items.find(x => x.ref === ref));
    refresh();
    return true;
  } catch (e) { toast(e.message, true); return false; }
  finally { SENDING.delete(send); BUSY.delete(ref); renderQueue(); }
}
function retakeFix(ref) {  // #306: a reject that reads like a fix, sent back as a retake note from its reason
  const i = STATE.items.find(x => x.ref === ref), n = prompt("Make it a retake instead? What should change (its reject reason to start from):", i?.comment || "");
  if (n === null) return;
  if (!n.trim()) { toast("That needs some text.", true); return; }
  act(ref, "changes", { text: n.trim() });
}
const RTFIX_AT = new Map();  // #529: when each item's Make it a retake first showed: its entrance runs 2.6 s
function upsert(row) { const k = STATE.items.findIndex(x => x.ref === row.ref); if (k >= 0) { STATE.items[k] = { ...STATE.items[k], ...row }; MUTATED++; } }

// ---------- #23 undo ----------

async function undo(id) {
  try {
    const r = await api("/api/undo", { id });
    (r.rows || []).forEach(upsert);
    const f = r.failed || [];
    toast(`Undone (${r.undone})${f.length ? `; ${f.length} failed: ${f[0].ref.split("/")[1]}: ${f[0].error}` : ""}${r.note ? " — " + r.note : ""}`, !!f.length);
    if ($("#tool").open && $("#tool").dataset.kind === "undo") showUndo();
    renderQueue(); refresh();
  } catch (e) { toast(e.message, true); }
}
// #528: undoing a retake note sends the item back to how it was reviewed; the retake it led to stays
function retakeStays(a) {
  const made = (a.retakes && a.retakes.made) || [], planned = (a.retakes && a.retakes.planned) || [];
  return (made.length ? ` <span style="color:var(--amber)" title="Undo sends it back to how it was reviewed. The retake stays (made, or on its way): once it is made, undo it under Retakes.">· retake stays</span>` : "")
    + (planned.length ? ` <span style="color:var(--amber)" title="Its retake plan still waits for an answer under Retakes.">· plan stays</span>` : "");
}
async function showUndo() {
  const d = $("#tool"); d.dataset.kind = "undo";
  let list = [];
  try { list = (await api("/api/undo")).actions; } catch (e) { return toast(e.message, true); }
  d.innerHTML = `<div class="m-head"><b>Recent war room actions</b><span class="sp" style="color:var(--faint);font-size:12px">the last 20, newest first</span><button class="x" aria-label="Close" title="Close (Esc)" data-close>${ic("close")}</button></div>
    <div class="tbody"><div class="undo-list">${list.map(a => `<span class="f">${esc(ago(a.at))}</span>
      <span class="${a.undone ? "gone" : ""}">${esc(a.label)}${a.uploaded ? ` <span style="color:var(--amber)" title="An upload can't be undone: change it in YouTube Studio">· ${a.uploaded} on YouTube</span>` : ""}${retakeStays(a)}</span>
      ${a.undone ? `<span class="f">undone</span>` : `<button class="btn" data-undo="${esc(a.id)}">Undo</button>`}`).join("")
      || `<span></span><span class="f">Nothing yet.</span><span></span>`}</div></div>`;
  if (!d.open) d.showModal();
}

// ---------- #17 select, bulk actions, find and replace ----------

// A selection survives a filter change, but only what is on screen gets acted on.
function picked() { return [...PICK].filter(r => VISIBLE.includes(r)); }
function renderBulk() {
  const n = picked().length, b = $("#bulk");
  const off = [...PICK].filter(r => !VISIBLE.includes(r) && STATE.items.some(i => i.ref === r)).length;
  b.hidden = !n;
  if (!n) return;
  const gap = gaps().length;
  b.innerHTML = `<b>${n} selected</b>${off ? `<span style="color:var(--amber)" title="Picked under another tab or filter. Bulk actions leave them out until they're on screen again.">+ ${off} not shown, left out</span>` : ""}
    <button class="btn good" data-bulk="approve">${ic("check")}Approve</button>
    <button class="btn" data-bulk="hold">Hold</button><button class="btn" data-bulk="release">Release</button>
    <button class="btn" data-bulk="pin" title="Publish at for all of them">${ic("pin")}Pin…</button>
    <button class="btn warn" data-bulk="changes">${ic("edit")}Same retake note…</button>
    <button class="btn bad" data-bulk="reject">${ic("close")}Reject…</button>
    <button class="btn" data-bulk="reopen">${ic("reopen")}Reopen</button>
    ${gap ? `<button class="btn" data-bulk="fill" title="Also select the ${gap} between the first and last selected (shift-click does this with a mouse)">${ic("gaps")}Fill the gaps</button>` : ""}
    <button class="btn" data-bulk="replace">Find and replace…</button>
    <button class="btn" data-bulk="clear">Clear</button>`;
}
// #206: shift-click's range, for a phone: what lies between the first and last selected on screen
function gaps() {
  const at = picked().map(r => VISIBLE.indexOf(r));
  return at.length < 2 ? [] : VISIBLE.slice(Math.min(...at), Math.max(...at) + 1).filter(r => !PICK.has(r));
}
function pick(ref, on, range) {
  if (range && LASTPICK && VISIBLE.includes(LASTPICK) && VISIBLE.includes(ref)) {
    const [a, b] = [VISIBLE.indexOf(LASTPICK), VISIBLE.indexOf(ref)].sort((x, y) => x - y);
    VISIBLE.slice(a, b + 1).forEach(r => on ? PICK.add(r) : PICK.delete(r));
  } else on ? PICK.add(ref) : PICK.delete(ref);
  LASTPICK = ref;
  renderQueue();
}
async function bulk(action) {
  const refs = picked(), n = refs.length;
  if (action === "clear") { PICK.clear(); renderQueue(); return; }
  if (action === "fill") { gaps().forEach(r => PICK.add(r)); renderQueue(); return; }
  if (action === "replace") return showReplace();
  const extra = {};
  let api_action = action;
  if (action === "hold" || action === "release") { api_action = "hold"; extra.on = action === "hold"; }
  if (action === "pin") {
    const t = ask(`Publish at for ${n} items: YYYY-MM-DD HH:MM, or a date (each gets that day's first slot, so give times to spread them); empty unpins`, false);
    if (t === null) return; extra.text = t;
  }
  if (action === "changes") {
    const t = ask(`What should change, for all ${n}? Clippa re-cuts each from this note:`, true);
    if (!t || !retakeOk(n)) return; extra.text = t;
  }
  if (action === "reject") { const t = ask(`Why reject all ${n}? (kept as a scoring example)`, true); if (!t) return; extra.text = t; }
  if (!["changes", "pin", "reject"].includes(action) && !confirm(`${action[0].toUpperCase() + action.slice(1)} ${n} item${n > 1 ? "s" : ""}?`)) return;
  refs.forEach(r => BUSY.add(r)); renderQueue();
  const inTab = TABS[TAB];  // the tab they were picked on: the page may be on another by the answer
  try {
    const r = await api("/api/bulk", { action: api_action, refs, ...extra });
    for (const row of r.rows || []) {  // moved off that tab: done with; a failed one stays picked
      upsert(row);
      if (!inTab(STATE.items.find(i => i.ref === row.ref) || row)) PICK.delete(row.ref);
    }
    const f = r.failed || [];
    toast(`${r.done ? `${r.word || action}: ${r.done} item${r.done === 1 ? "" : "s"}` : "Nothing done"}${f.length ? `, ${f.length} failed (${f[0].ref.split("/")[1]}: ${f[0].error})` : ""}`, !!f.length && !r.done, r.undo);
    refresh();
  } catch (e) { toast(e.message, true); }
  finally { refs.forEach(r => BUSY.delete(r)); renderQueue(); }
}
const REP_FIELDS = { title: "Title", description: "Description", hashtags: "Hashtags", tags: "Tags", playlist: "Playlist" };
let REP_LAST = "", REP_REFS = [];  // the inputs the last dry run was for: Apply needs a preview of exactly these
function repBody(dry) {
  return { refs: REP_REFS, find: $("#rFind").value, replace: $("#rRepl").value, dry_run: dry,
    fields: Object.keys(REP_FIELDS).filter(f => $(`#rf_${f}`).checked),
    word: $("#rWord").checked, case: $("#rCase").checked, regex: $("#rRegex").checked };
}
function showReplace() {
  REP_REFS = picked();  // fixed while the window is open: a refresh can't change what Apply touches
  const d = $("#tool"), n = REP_REFS.length; d.dataset.kind = "replace";
  d.innerHTML = `<div class="m-head"><b>Find and replace</b><span style="color:var(--faint);font-size:12px">in ${n} selected item${n > 1 ? "s" : ""}, through Kitsu</span><button class="x" aria-label="Close" title="Close (Esc)" data-close>${ic("close")}</button></div>
    <div class="tbody">
      <input class="search" id="rFind" placeholder="Find">
      <input class="search" id="rRepl" placeholder="Replace with (empty deletes it)">
      <div>${Object.entries(REP_FIELDS).map(([f, l]) => `<label><input type="checkbox" id="rf_${f}" ${["title", "description", "hashtags"].includes(f) ? "checked" : ""}>${l}</label>`).join("")}</div>
      <div><label><input type="checkbox" id="rWord" checked>Whole words</label><label><input type="checkbox" id="rCase">Match case</label><label><input type="checkbox" id="rRegex">Regular expression</label></div>
      <div><button class="btn" id="rPrev">Preview (dry run)</button> <button class="btn primary" id="rApply" disabled>Apply</button></div>
      <div class="rep-list" id="rList"><span class="f">Preview first: every line that would change is listed before anything is written.</span></div>
    </div>`;
  const stale = () => { $("#rApply").disabled = JSON.stringify(repBody(true)) !== REP_LAST; };
  d.querySelectorAll("input").forEach(el => el.addEventListener("input", stale));
  $("#rPrev").onclick = async () => {
    const body = repBody(true);
    try {
      const r = await api("/api/replace", body);
      const lines = r.items.reduce((s, it) => s + it.lines.length, 0);
      $("#rList").innerHTML = `<div class="f">${r.items.length} of ${r.checked} items would change, ${lines} lines:</div>` + r.items.map(it => `<div class="it">
        <b>${esc(it.short)}</b>${it.uploaded ? ` <span style="color:var(--amber)">· on YouTube already: ${"YouTube title" in it.values ? `the title is renamed there too${Object.keys(it.values).length > 1 ? "; the rest is Kitsu only" : ""}` : "Kitsu only; the live video keeps its text"}</span>` : ""}
        ${it.lines.map(l => `<div><span class="f">${esc(l.field)}</span> <del>${esc(l.before)}</del><br><span class="f">${" ".repeat(l.field.length)}</span> <ins>${esc(l.after)}</ins></div>`).join("")}</div>`).join("");
      REP_LAST = JSON.stringify(body);
      // inputs changed while the preview was out: Apply waits for a preview of those
      $("#rApply").disabled = !r.items.length || JSON.stringify(repBody(true)) !== REP_LAST;
      $("#rApply").textContent = `Apply to ${r.items.length} item${r.items.length === 1 ? "" : "s"}`;
    } catch (e) { $("#rList").innerHTML = `<span style="color:var(--red)">${esc(e.message)}</span>`; }
  };
  $("#rApply").onclick = async () => {
    $("#rApply").disabled = true;
    try {
      const r = await api("/api/replace", repBody(false));
      (r.rows || []).forEach(upsert);
      const f = r.failed || [];
      toast(`Replaced in ${r.done} items${f.length ? `; ${f.length} failed (${f[0].ref.split("/")[1]}: ${f[0].error})` : ""}`, !!f.length && !r.done, r.undo);
      d.close(); renderQueue(); refresh();
    } catch (e) { toast(e.message, true); $("#rApply").disabled = false; }
  };
  d.showModal(); $("#rFind").focus();
}

function ask(label, required) { const t = prompt(label); if (t === null) return null; if (required && !t.trim()) { toast("That needs some text.", true); return null; } return t.trim(); }

// On a phone the filters are a sheet from the bottom: Done, or a tap outside it, puts it away
// (that tap does only that, so it can't approve a card under the dimmed page).
function filtersOpen(on) { FOPEN = on; $("#filters").hidden = !on; $("#filterBtn").setAttribute("aria-expanded", String(on)); }
document.addEventListener("click", e => {
  if (FOPEN && PHONE.matches && document.body.dataset.view === "queue" && !e.target.closest("#filters, #filterBtn, #views")) { filtersOpen(false); e.preventDefault(); e.stopImmediatePropagation(); return; }
  const lv = e.target.closest("[data-live]");
  if (lv) { liveClick(e, lv); return; }
  if (LIVEMENU !== null) { LIVEMENU = null; renderLive(); }
  const v = e.target.closest("#views button[data-view], [data-go], [data-move]");  // not body[data-view]
  if (v?.dataset.view || v?.dataset.go) { setView(v.dataset.view || v.dataset.go); return; }
  if (v?.dataset.move) { move(+v.dataset.move); return; }
  const pop = e.target.closest("[data-pop]");
  if (pop) { popOut(pop.dataset.pop); return; }
  const pk = e.target.closest("[data-pick]");
  if (pk) { pick(pk.dataset.pick, pk.checked, e.shiftKey); return; }
  if (e.target.closest(".pickl")) return;
  const bk = e.target.closest("[data-bulk]");
  if (bk) { bulk(bk.dataset.bulk); return; }
  const un = e.target.closest("[data-undo]");
  if (un) { undo(un.dataset.undo); return; }
  if (e.target.closest("[data-close]")) { e.target.closest("dialog").close(); return; }
  if (e.target.id === "undoBtn") { showUndo(); return; }
  if (e.target.closest("#filterBtn")) { filtersOpen(!FOPEN); return; }
  if (e.target.closest("#filterDone")) { filtersOpen(false); $("#filterBtn").focus(); return; }
  const uf = e.target.closest("[data-unfilter]");
  if (uf) {
    const k = uf.dataset.unfilter, all = k === "all";
    if (all || k === "show") SHOW = ""; if (all || k === "kind") KINDF = ""; if (all || k === "st") ST = "";
    if (all || k === "sort") SORT = ""; if (all || k === "from") FROM = ""; if (all || k === "to") TO = "";
    if (all || k === "group") GROUP = "";
    document.activeElement?.blur(); SEL = null; renderQueue(); return;
  }
  const sk = e.target.closest("[data-seek]");
  if (sk) { const v = $("#modal video"); if (v) v.currentTime = +sk.dataset.seek; else toast("Play the video first."); return; }
  const fd = e.target.closest("[data-fold]");
  if (fd) { const s = fd.dataset.fold; FOLDED.has(s) ? FOLDED.delete(s) : FOLDED.add(s); renderQueue(); return; }
  if (e.target.id === "pickAll") { VISIBLE.forEach(r => PICK.add(r)); renderQueue(); return; }
  if (e.target.closest("a[href]")) return;  // links inside a clickable row (YouTube) just open
  const t = e.target.closest("[data-tab],[data-act],[data-open]");
  if (!t) return;
  if (t.dataset.tab) { TAB = t.dataset.tab; SEL = null; renderQueue(); return; }
  if (t.dataset.act) {
    const ref = t.dataset.ref, a = t.dataset.act;
    if (a === "changes") { const n = ask(`What should change? Clippa will ${STATE.retake_cost?.confirm ? "plan a re-cut / new cover from this note and wait for your Apply" : "re-cut / re-thumbnail it from this note"}${retakeCost()}:`, true); if (n) act(ref, "changes", { text: n }); }
    else if (a === "rtfix") retakeFix(ref);
    else if (a === "reject") { const n = ask("Why reject it? (kept as a scoring example)", true); if (n) act(ref, "reject", { text: n }); }
    else if (a === "approve" && OPEN === ref) keyAct("a", ref);  // in the item window: then the next item
    else act(ref, a);
    return;
  }
  if (t.dataset.open) {
    const r = t.dataset.open;
    openModal(r);
    if (OPEN === r && VISIBLE.includes(r) && SEL !== r) { SEL = r; renderQueue(); }  // docked: the grid shows which
  }
});
document.addEventListener("change", e => {
  // a filter changed: leave the box so the bar redraws with its chip (it doesn't while focus is in it)
  if (["showSel", "kindSel", "stSel", "sortSel", "groupSel", "fromD", "toD"].includes(e.target.id)) e.target.blur();
  if (e.target.id === "showSel") { SHOW = e.target.value; renderQueue(); }
  if (e.target.id === "kindSel") { KINDF = e.target.value; renderQueue(); }
  if (e.target.id === "stSel") { ST = e.target.value; renderQueue(); }
  if (e.target.id === "sortSel") { SORT = e.target.value; renderQueue(); }
  if (e.target.id === "groupSel") { GROUP = e.target.value; SEL = null; renderQueue(); }
  if (e.target.id === "fromD") { FROM = e.target.value; renderQueue(); }
  if (e.target.id === "toD") { TO = e.target.value; renderQueue(); }
});
document.addEventListener("input", e => { if (e.target.id === "q") { Q = e.target.value; searchTranscripts(); const pos = e.target.selectionStart; renderQueue(); const q = $("#q"); q.focus(); q.setSelectionRange(pos, pos); } });
// #202: Sync and Replan are busy from the click until the work is done, so a second click can't send again.
// Sync runs in a thread on serve: the button waits on /api/health until it is done, then refreshes.
let SYNCING = false, REPLANNING = false;
function renderBusy() {
  const s = SYNCING || !!STATE?.health?.sync?.running;
  $("#syncBtn").disabled = s; $("#syncBtn").innerHTML = ic("sync") + (s ? "Syncing…" : "Sync Kitsu");
  $("#replanBtn").disabled = REPLANNING; $("#replanBtn").innerHTML = ic("schedule") + (REPLANNING ? "Replanning…" : "Replan");
}
$("#syncBtn").onclick = async () => {
  if (SYNCING) return;
  SYNCING = true; renderBusy();
  try {
    await api("/api/sync", {});
    toast("Syncing from Kitsu…");
    for (const t0 = Date.now(); Date.now() - t0 < 600000;) {
      await new Promise(r => setTimeout(r, 2000));
      const s = (await api("/api/health")).sync;
      if (!s.running) { toast(s.error ? "Kitsu sync failed: " + s.error : "Synced from Kitsu", !!s.error); break; }
    }
  } catch (e) { toast(e.message, true); }
  finally { SYNCING = false; await refresh(); renderBusy(); }
};
$("#replanBtn").onclick = async () => {
  if (REPLANNING) return;
  REPLANNING = true; renderBusy();
  try { await api("/api/replan", {}); toast("Schedule replanned"); } catch (e) { toast(e.message, true); }
  finally { REPLANNING = false; renderBusy(); refresh(); }
};

// ---------- the item window ----------
// On the Review page at desk width it docks beside the grid (a non-modal dialog inside the page, so
// the queue stays in reach: J/K step it along); anywhere else, and on a phone, it opens on top.
const DOCK = matchMedia("(min-width: 1100px)");
function dockWanted() { return DOCK.matches && !PHONE.matches && document.body.dataset.view === "queue"; }
function docked() { const m = $("#modal"); return m.open && m.classList.contains("docked"); }
let SWAPS = 0;  // closes placeModal makes to reopen the item the other way: the close handler (panels.js) skips them
function placeModal() {  // open it, or move an open one, the way the page and the width want
  // on top it must leave the Review page: a dialog inside a hidden page has no box, even as a modal
  const m = $("#modal"), want = dockWanted(), home = want ? $('.page[data-page="queue"]') : document.body;
  if (m.open && m.classList.contains("docked") === want && m.parentElement === home) return;
  // its close event, sync or queued depending on the browser, must leave OPEN alone (panels.js)
  if (m.open) { SWAPS++; m.close(); }
  if (m.parentElement !== home) home.append(m);
  m.classList.toggle("docked", want);
  if (want) m.show(); else m.showModal();
}
DOCK.addEventListener("change", () => { if (OPEN && document.body.dataset.view === "queue") placeModal(); });
// the docked pane's width: drag its left edge; this browser keeps it
const PANE_W = /^\d{3,4}px$/;
if (PANE_W.test(store.get("warroom.paneW") || "")) $('.page[data-page="queue"]').style.setProperty("--pane-w", store.get("warroom.paneW"));
document.addEventListener("pointerdown", e => {
  if (!e.target.closest?.("#modal.docked .grip")) return;
  e.preventDefault();
  const page = $('.page[data-page="queue"]');
  const drag = ev => {
    const w = Math.round(Math.max(380, Math.min(innerWidth - 420, page.getBoundingClientRect().right - ev.clientX)));
    page.style.setProperty("--pane-w", `${w}px`);
  };
  const done = () => {
    removeEventListener("pointermove", drag); removeEventListener("pointerup", done); removeEventListener("pointercancel", done);
    const w = page.style.getPropertyValue("--pane-w");
    if (PANE_W.test(w)) store.set("warroom.paneW", w);
  };
  addEventListener("pointermove", drag); addEventListener("pointerup", done); addEventListener("pointercancel", done);
});

function openModal(ref, checked) {  // checked: the caller has already asked about unsaved text
  const i = STATE.items.find(x => x.ref === ref);
  if (!i) { toast("Not published to Kitsu yet"); return; }
  if (!checked && OPEN && OPEN !== ref && !discardOk()) return;  // docked, a click on another card swaps it
  // already open (its card clicked again, docked): keep what was typed, only move it if the page wants
  if (OPEN === ref && $("#modal").open) { placeModal(); return; }
  OPEN = ref;
  stopMusic();
  const m = $("#modal");
  const hist = STATE.retakes.filter(h => `${h.stream}/${h.key}` === ref);
  m.innerHTML = `<div class="grip" title="Drag to make the pane wider or narrower"></div>
    <div class="m-head"><span class="kind ${esc(i.kind)}">${esc(KIND[i.kind] || i.kind)}</span><b>${esc(i.short)}</b>${showTag(i.show, i.show_name)}
      <span id="mState" class="state ${esc(i.decision)}" style="position:static"></span>
      <button class="x" aria-label="Close" title="Close (Esc)" onclick="closeModal()">${ic("close")}</button></div>
    <div class="m-body">
      <div class="player">
        ${!i.video_url ? `<div class="empty">No preview file</div>` : PHONE.matches
          ? `<button class="tap ${i.kind === "short" ? "vertical" : ""}" id="mTap">${i.thumbnail_url ? `<img src="${i.thumbnail_url}" alt="">` : ""}<span><b>${ic("play")}</b>Play (phone size)</span></button>`
          : `<video controls preload="metadata" src="${i.video_url}"></video>`}
        <div class="pins" id="mPins" hidden></div>
        ${i.video_url && !PHONE.matches ? `<div class="row" style="margin-top:6px"><button class="btn" data-pop="${esc(i.ref)}" title="Open the video in its own window (O)">${ic("popout")}Pop out</button>
          <button class="btn" data-facepick="${esc(i.ref)}" title="Draw a box round a face on the paused frame: who it is, and keep it (B)">${ic("face")}Who's this?</button>
          <button class="btn" data-faces="${esc(i.stream)}" title="Name this stream's face groups">Faces</button></div>` : ""}
        ${i.thumbnail_url ? `<img src="${i.thumbnail_url}" alt="thumbnail">` : ""}
        ${i.thumbnail_url && i.kind !== "short" ? `<div class="row" style="margin-top:6px"><button class="btn" data-cover="${esc(i.ref)}" title="Frame, face box, photos and words; re-renders without model calls">${ic("image")}Edit cover</button></div>` : ""}
        <div class="kv">
          <b>Length</b><span>${mmss(i.duration_s)}</span>
          <b>Stream</b><span>${esc(i.stream)} · ${esc(i.date)} · <button class="lnk" data-heat="${esc(i.stream)}" data-heatfocus="${esc(i.ref)}" title="Where this sits in the stream, and how hot it ran">${ic("heat")}heat</button></span>
          ${i.score ? `<b>Score</b><span>${esc(i.score)} · ${esc(i.category)} · ${esc(i.found_by)}</span>` : ""}
          ${i.why ? `<b>Why</b><span>${esc(i.why)}</span>` : ""}
          <b>Revision</b><span>${esc(i.revision)} ${i.synced_at ? "· synced " + ago(i.synced_at) : ""}${i.revision > 1 ? ` · <button class="lnk" data-compare="${esc(i.ref)}" title="This cut beside the one before it: what the retake changed">${ic("expand")}compare</button>` : ""}</span>
          <b>Links</b><span><a href="${esc(i.kitsu_url)}" target="_blank">Kitsu</a>${i.youtube_url ? ` · <a href="${esc(i.youtube_url)}" target="_blank">YouTube</a>` : ""}</span>
          ${i.auto ? `<b>Auto</b><span>${esc(i.auto)}</span>` : ""}
          ${i.checks?.length ? `<b>Checks</b><span class="warn-line">${i.checks.map(c => ic("warn") + esc(c)).join("<br>")}</span>` : ""}
        </div>
        ${musicSection(i)}
        <div id="mRetakes">${retakeHist(hist)}</div>
      </div>
      <div class="form">
        <div class="row" id="mActs"></div>
        <label for="fChanges">Ask for changes (Clippa ${STATE.retake_cost?.confirm ? "plans the retake for your Apply" : "does the retake"}${STATE.retake_cost?.auto && STATE.retake_cost.avg_usd != null ? `, about ${usd(STATE.retake_cost.avg_usd)}` : ""})</label>
        <textarea id="fChanges" placeholder="e.g. start 5 s earlier · the thumbnail shows the back of his head · use the cams layout · or pause the video and Note here: 0:12 — cut here"></textarea>
        <div class="row"><button class="btn" id="bNoteHere" title="Pause the video and start a line of the note pinned to this moment">${ic("pin")}Note here</button><button class="btn warn" id="bChanges">${ic("edit")}Send retake note</button><button class="btn bad" id="bReject">${ic("close")}Reject with this as the reason</button></div>
        <label for="fTitle">YouTube title${i.uploaded ? ` <span style="color:var(--amber)">· on YouTube: saving a new one renames the video there too</span>` : ""}</label><input id="fTitle" maxlength="100" data-check="title"><div class="warn-line" id="w_title"></div>
        <label for="fDesc">Description</label><textarea id="fDesc" style="min-height:120px" data-check="description"></textarea><div class="warn-line" id="w_description"></div>
        <label for="fTags">Hashtags</label><input id="fTags" data-check="hashtags"><div class="warn-line" id="w_hashtags"></div>
        <div class="row"><button class="btn" id="bSave">Save title / description / hashtags</button></div>
        ${i.kind !== "short" ? `<label for="fThumb">Thumbnail words</label><input id="fThumb" maxlength="40" data-check="thumb_text"><div class="warn-line" id="w_thumb_text"></div><div class="row"><button class="btn" id="bThumb">Re-render thumbnail</button></div>` : ""}
        <label for="fPin">Pin release time</label><input id="fPin" type="datetime-local">
        <div class="hint" id="pinHint"></div>
        <div class="row"><button class="btn" id="bPin">Pin</button><button class="btn" id="bUnpin">Unpin</button>${i.kind !== "compilation" ? `<button class="btn" data-nextslot="${esc(ref)}" title="Pin to the next open slot its kind may take (a preview first)">${ic("next")}Next open slot</button>` : ""}</div>
      </div>
    </div>`;
  fillModalState(i, true);
  // the note stays in the box (and counts as unsaved) until it is sent, then goes unless it was changed meanwhile
  const note = async (action, n) => {
    if (await act(ref, action, { text: n }) && OPEN === ref && $("#fChanges").value.trim() === n) { $("#fChanges").value = ""; renderPins(STATE.items.find(x => x.ref === ref)); }
  };
  $("#bNoteHere").onclick = noteHere;
  $("#fChanges").oninput = () => renderPins(STATE.items.find(x => x.ref === ref));
  $("#bChanges").onclick = () => { const n = $("#fChanges").value.trim(); if (!n) return toast("Write what should change.", true); note("changes", n); };
  $("#bReject").onclick = () => { const n = $("#fChanges").value.trim(); if (!n) return toast("Write the reason in the box first.", true); note("reject", n); };
  $("#bSave").onclick = () => {
    // each box against what it was filled with (LOADED), not the item as refreshed since: a title
    // changed elsewhere while the window is open would make the box's old text count as an edit
    const cur = STATE.items.find(x => x.ref === ref), values = {};
    const was = (id, v) => LOADED[id] ?? (v || "").trim();
    if ($("#fTitle").value.trim() !== was("#fTitle", cur.title)) values["YouTube title"] = $("#fTitle").value;
    if ($("#fDesc").value.trim() !== was("#fDesc", cur.description)) values["YouTube description"] = $("#fDesc").value;
    if ($("#fTags").value.trim() !== was("#fTags", cur.hashtags)) values["Hashtags"] = $("#fTags").value;
    if (!Object.keys(values).length) return toast("Nothing changed.");
    const live = cur.uploaded && "YouTube title" in values;   // a public change: asked first
    if (live && !confirm(`Rename ${cur.short} on YouTube to “${values["YouTube title"].trim()}”?\n\nEveryone sees the new title at once`
      + (Object.keys(values).length > 1 ? "; the description and hashtags change in Kitsu only." : ".") + " Undo renames it back.")) return;
    act(ref, "edit", { values });
  };
  if ($("#bThumb")) $("#bThumb").onclick = () => act(ref, "thumbtext", { text: $("#fThumb").value });
  $("#bPin").onclick = () => { const v = $("#fPin").value; if (!v) return toast("Pick a date and time.", true); act(ref, "pin", { text: v.replace("T", " ") }); };
  $("#bUnpin").onclick = () => act(ref, "pin", { text: "" });
  showIssues(i.issues || []);
  wireMusic(i);
  m.querySelectorAll("[data-check]").forEach(el => el.addEventListener("input", () => checkSoon(ref)));
  if ($("#mTap")) $("#mTap").onclick = e => playLow(i, !!e.target.closest("[data-full]"));
  placeModal();  // J / K swap the item in an open one
  m.querySelector(".m-body").scrollTop = 0;
}
// #326: a note's lines that start with a time are pinned to that moment of the video (as
// retake.pins reads them): markers under the video, the note being written in amber and the
// last one sent in grey; a click seeks there.
const PIN_RE = /^\s*(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d+)?)\b\s*(?:[—–-]+|:)?\s*(.*?)\s*$/;
function notePins(text) {
  return (text || "").split("\n").map(l => PIN_RE.exec(l)).filter(m => m && !/^[ap]\.?m\b/i.test(m[4]))
    .map(m => ({ t: +(m[1] || 0) * 3600 + +m[2] * 60 + +m[3], text: m[4] }));
}
function renderPins(i) {
  const el = $("#mPins");
  if (!el || !i) return;
  const v = $("#modal video"), dur = v?.duration || i.duration_s || 0;
  const all = [...(i.decision === "changes_requested" ? notePins(i.comment) : []).map(p => ({ ...p, sent: true })),
    ...notePins($("#fChanges")?.value)].filter(p => p.t <= dur);
  el.hidden = !all.length || !dur;
  el.innerHTML = all.map(p => `<button class="pin${p.sent ? " sent" : ""}" style="left:${(p.t / dur * 100).toFixed(2)}%" data-seek="${p.t}"
    title="${esc(`${mmss(p.t)} — ${p.text || ""}${p.sent ? " (sent)" : ""}`)}" aria-label="${esc(`Go to ${mmss(p.t)}: ${p.text || ""}`)}"></button>`).join("");
}
function noteHere() {
  const v = $("#modal video"), f = $("#fChanges");
  if (!v) return toast("Play the video, then pause where the note goes.", true);
  v.pause();
  f.value = f.value.replace(/\s*$/, "");
  const t = Math.round(v.currentTime * 10) / 10;   // tenths: where it was paused, not the next second
  f.value += (f.value ? "\n" : "") + `${mmss(Math.floor(t))}${t % 1 ? (t % 1).toFixed(1).slice(1) : ""} — `;
  f.focus(); f.setSelectionRange(f.value.length, f.value.length);
  renderPins(STATE.items.find(x => x.ref === OPEN));
}
// the phone's video is made on Play: its length places the markers
document.addEventListener("loadedmetadata", e => { if (OPEN && e.target.closest?.("#modal")) renderPins(STATE.items.find(x => x.ref === OPEN)); }, true);

function retakeHist(hist) {  // the item's retakes, newest first; a plan waiting has its buttons
  return hist.length ? `<div class="form"><label>Retakes</label>${hist.map(h => `<div class="ev" style="padding:6px 0"><div class="w">${esc(ago(h.at))}${h.cost_usd != null ? " · " + usd(h.cost_usd) : ""}</div><q>${esc(h.comment)}</q>${retakeResult(h)}</div>`).join("")}</div>` : "";
}
async function retakeAnswer(ref, verb, tag = "", question = "") {
  let text = "";
  // #540: a plan's question is answered here; the answer is a change (it plans again with it)
  const label = question ? `Clippa asks: ${question}\n\nYour answer (Clippa plans it again: a model call)`
    : "What should it do instead? (Clippa plans it again: a model call)";
  if (verb === "change" && !(text = ask(label, true))) return;
  if (verb === "undo" && !confirm("Put back what this retake changed? The item goes back for review as a new revision.")) return;
  try { const r = await api(verb === "undo" ? "/api/retake/undo" : "/api/retake/answer", { ref, verb, text, tag }); toast(r.note); refresh(); }
  catch (e) { toast(e.message, true); }
}
document.addEventListener("click", e => { const b = e.target.closest?.("[data-rt]"); if (b) { b.disabled = true; retakeAnswer(b.dataset.ref, b.dataset.rt, b.dataset.tag, b.dataset.q || "").finally(() => { b.disabled = false; }); } });
function fillModalState(i, fields) {
  if (!i || !$("#mActs")) return;
  refreshMusic(i); renderPins(i);
  if ($("#mRetakes")) $("#mRetakes").innerHTML = retakeHist(STATE.retakes.filter(h => `${h.stream}/${h.key}` === i.ref));
  $("#mState").className = `state ${i.decision}`; $("#mState").textContent = (DEC[i.decision] || i.decision) + (i.hold ? " · held" : "");
  const r = esc(i.ref), queued = NAV.includes(i.ref);
  if (i.retake_offer && !RTFIX_AT.has(i.ref)) RTFIX_AT.set(i.ref, Date.now());
  const fresh = Date.now() - (RTFIX_AT.get(i.ref) ?? 0) < 2600;
  const acts = (queued ? `<button class="btn nav" data-move="-1" title="Previous (K, or swipe right)" aria-label="Previous">${ic("left")}</button>` : "")
    + (i.decision !== "approved" ? approveBtn(i.ref, "Approve, then the next item (A)") : "")
    + (REOPENS(i.decision) ? `<button class="btn" data-act="reopen" data-ref="${r}" title="Reopen: back to waiting for review (U)">${ic("reopen")}Reopen</button>` : "")
    // #529: after a reject that reads like a fix, one button says it, in its own look (not the pencil),
    // with an entrance the first time it shows for the item
    + (i.retake_offer ? `<button class="btn rtfix${fresh ? " fresh" : ""}" data-act="rtfix" data-ref="${r}" title="Its reject reason reads like a fix: send it back as a retake note instead (C)">${ic("sync")}Make it a retake</button>`
      : `<button class="btn warn" data-act="changes" data-ref="${r}" title="Retake note (C)" aria-label="Retake note">${ic("edit")}</button>`)
    + `<button class="btn bad" data-act="reject" data-ref="${r}" title="Reject (R)" aria-label="Reject">${ic("close")}</button>`
    // #512: its word on the phone too, and the hold's color while held: an icon alone didn't say which way a press goes
    + `<button class="btn${i.hold ? " warn" : ""}" id="bHold" title="${i.hold ? "Held: release it (H)" : "Hold: keep it out of the schedule (H)"}">${ic(i.hold ? "play" : "pause")}${i.hold ? "Release" : "Hold"}</button>`
    + (queued ? `<button class="btn nav" data-move="1" title="Next (J, or swipe left)" aria-label="Next">${ic("right")}</button>` : "");
  // the same buttons aren't drawn again: the refresh right after a reject would cut the entrance short
  if ($("#mActs").dataset.drawn !== acts) { $("#mActs").innerHTML = acts; $("#mActs").dataset.drawn = acts; }
  $("#bHold").onclick = () => {   // #512: a release on the phone asks first: it was easy to press by mistake
    if (i.hold && PHONE.matches && !confirm(`Release the hold on ${i.short}? Once approved, it can be scheduled again.`)) return;
    act(i.ref, "hold", { on: !i.hold });
  };
  $("#pinHint").textContent = i.scheduled ? `Scheduled ${new Date(i.scheduled).toLocaleString()}${i.publish_at ? " (pinned)" : ""}` : i.decision === "approved" ? "Approved, waiting for a free slot" : "Gets a slot once approved";
  if (fields) {
    $("#fTitle").value = i.title || ""; $("#fDesc").value = i.description || ""; $("#fTags").value = i.hashtags || "";
    if ($("#fThumb")) $("#fThumb").value = i.thumb_text || "";
    if (i.publish_at) $("#fPin").value = i.publish_at.replace(" ", "T").slice(0, 16);
    LOADED = Object.fromEntries(MODAL_FIELDS.filter(([id]) => $(id)).map(([id]) => [id, $(id).value.trim()]));
  }
}

// #202: closing the item window or moving to another item asks before throwing away typed text.
// A box counts as unsaved when it differs from what it was filled with and from what is saved now
// (after a Save, or a sync that changed the item underneath, it matches one of them).
const MODAL_FIELDS = [["#fTitle", "title", i => i.title], ["#fDesc", "description", i => i.description],
  ["#fTags", "hashtags", i => i.hashtags], ["#fThumb", "thumbnail words", i => i.thumb_text],
  ["#fPin", "release time", i => (i.publish_at || "").replace(" ", "T").slice(0, 16)], ["#fChanges", "retake note", () => ""]];
let LOADED = {};
function rebase(action, extra) {  // after a Save, Pin or Re-render, what was sent is the box's new baseline
  const v = extra.values || {};
  const sent = action === "edit" ? { "#fTitle": v["YouTube title"], "#fDesc": v["YouTube description"], "#fTags": v["Hashtags"] }
    : action === "pin" && extra.text ? { "#fPin": extra.text.replace(" ", "T") }  // Unpin leaves the box as it was
    : action === "thumbtext" ? { "#fThumb": extra.text } : {};
  for (const [id, s] of Object.entries(sent)) if (s !== undefined && id in LOADED) LOADED[id] = s.trim();
}
function unsaved() {
  const i = OPEN && STATE.items.find(x => x.ref === OPEN);
  if (!i || !$("#mActs")) return [];
  return MODAL_FIELDS.filter(([id, , saved]) => {
    const v = $(id)?.value.trim();
    return id in LOADED && v !== LOADED[id] && v !== (saved(i) || "").trim();
  }).map(([, name]) => name).concat(musicUnsaved() ? ["music fixes"] : []);
}
function discardOk() { const u = unsaved(); return !u.length || confirm(`Throw away the unsaved ${u.join(", ")}?`); }
$("#modal").addEventListener("cancel", e => { if (!discardOk()) e.preventDefault(); });  // Esc
addEventListener("beforeunload", e => { if (unsaved().length) e.preventDefault(); });
// ---------- style checks (#19) ----------

let CHECK_T = null;
function showIssues(issues) {
  document.querySelectorAll("#modal .warn-line").forEach(w => { w.textContent = ""; });
  for (const x of issues) { const w = $(`#w_${x.field}`); if (w) w.textContent += (w.textContent ? " · " : "") + x.msg; }
}
function checkSoon(ref) {  // same rules as the server, as you type
  clearTimeout(CHECK_T);
  CHECK_T = setTimeout(async () => {
    if (OPEN !== ref) return;
    const values = {};
    document.querySelectorAll("#modal [data-check]").forEach(el => { values[el.dataset.check] = el.value; });
    try { const r = await api("/api/check", { ref, values }); if (OPEN === ref) showIssues(r.issues); } catch { /* keep the last */ }
  }, 400);
}

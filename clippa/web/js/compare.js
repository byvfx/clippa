// War room: #327 a retake beside the cut before it. Both cuts play together from the start (side
// by side on a desk; on a phone one at a time, Before/After swapping at the same moment), with
// what changed above them and Approve under them.

let CMPWIN = 0;
const cmpWin = win => win === CMPWIN && $("#tool").open && $("#tool").dataset.kind === "compare";

async function showCompare(ref) {
  const d = $("#tool"), win = ++CMPWIN, i = STATE.items.find(x => x.ref === ref);
  $("#modal video")?.pause(); stopMusic();   // the item's own player: not under the two cuts
  d.dataset.kind = "compare"; d.classList.remove("cover"); d.classList.add("facesw");
  d.innerHTML = `<div class="m-head"><b>Compare</b><span style="color:var(--faint);font-size:12px">${esc(i?.short || ref)}</span>
    <button class="x" aria-label="Close" title="Close (Esc)" data-close>${ic("close")}</button></div><div class="tbody cmp">Loading…</div>`;
  if (!d.open) d.showModal();
  try {
    const r = await api("/api/compare?ref=" + encodeURIComponent(ref));
    if (!cmpWin(win)) return;
    d.querySelector(".tbody").innerHTML = compareBody(r, i);
    cmpWire(d, ref);
  } catch (e) {
    if (cmpWin(win)) d.querySelector(".tbody").innerHTML = `<span style="color:var(--red)">${esc(e.message)}</span>`;
  }
}

function compareBody(r, i) {
  const vertical = r.kind === "short", b = r.before, a = r.after;
  const side = (s, label) => `<figure class="cside" data-side="${label}">
      <figcaption><b>${label === "before" ? "Before" : "After"}</b> · rev ${esc(s.revision ?? "?")}${s.duration_s ? " · " + mmss(s.duration_s) : ""}</figcaption>
      <video class="${vertical ? "vertical" : ""}" controls playsinline preload="metadata" src="${esc(s.video_url)}"></video>
      ${s.cover_url && !vertical ? `<img loading="lazy" src="${esc(s.cover_url)}" alt="${label} cover">` : ""}
    </figure>`;
  return `${r.changes.length ? `<ul class="cchg">${r.changes.map(c => `<li>${esc(c)}</li>`).join("")}</ul>`
      : `<div class="hint">${b.window ? "No change to the cut, length, title or cover." : "Kept from before this retake: only the videos to compare."}</div>`}
    ${r.note ? `<div class="ev"><div class="w">Retake note${r.at ? " · " + esc(ago(r.at)) : ""}</div><q>${esc(r.note)}</q>${r.summary ? `<div>${esc(r.summary)}</div>` : ""}</div>` : ""}
    <div class="row"><button class="btn" id="cPlay">${ic("play")}Play both from the start</button><button class="btn" id="cPause">${ic("pause")}Pause both</button>
      <span class="seg cflip"><button data-cshow="before">Before</button><button class="on" data-cshow="after">After</button></span></div>
    <div class="cpair ${vertical ? "vertical" : ""}" data-show="after">${side(b, "before")}${side(a, "after")}</div>
    ${i && i.decision !== "approved" ? `<div class="row"><button class="btn good" id="cApprove">${ic("check")}Approve the new cut</button></div>` : ""}`;
}

function cmpWire(d, ref) {
  const [vb, va] = ["before", "after"].map(s => d.querySelector(`[data-side="${s}"] video`));
  const pair = d.querySelector(".cpair");
  let lead = va;   // the one the controls were last used on; the other follows it
  const follow = (from, to) => {
    from.addEventListener("play", () => { if (lead === from && to.paused && !PHONE.matches) to.play().catch(() => {}); });
    from.addEventListener("pause", () => { if (lead === from && !to.paused) to.pause(); });
    from.addEventListener("seeked", () => { if (lead === from && Math.abs(to.currentTime - from.currentTime) > 0.3) to.currentTime = from.currentTime; });
    from.addEventListener("pointerdown", () => { lead = from; });
    from.addEventListener("focus", () => { lead = from; });
  };
  follow(vb, va); follow(va, vb);
  $("#cPlay").onclick = () => {
    for (const v of [vb, va]) { v.pause(); v.currentTime = 0; }
    lead = pair.dataset.show === "before" ? vb : va;
    if (PHONE.matches) lead.play().catch(() => {});
    else for (const v of [vb, va]) v.play().catch(() => {});
  };
  $("#cPause").onclick = () => { vb.pause(); va.pause(); };
  d.querySelectorAll("[data-cshow]").forEach(btn => btn.onclick = () => {  // a phone shows one: the other takes over at the same moment
    const to = btn.dataset.cshow, from = pair.dataset.show;
    if (to === from) return;
    const [x, y] = to === "after" ? [vb, va] : [va, vb], playing = !x.paused;
    x.pause(); y.currentTime = x.currentTime; lead = y;
    if (playing) y.play().catch(() => {});
    pair.dataset.show = to;
    d.querySelectorAll("[data-cshow]").forEach(z => z.classList.toggle("on", z.dataset.cshow === to));
  });
  if ($("#cApprove")) $("#cApprove").onclick = async () => { if (await act(ref, "approve")) d.close(); };
}
document.addEventListener("click", e => { const c = e.target.closest?.("[data-compare]"); if (c) showCompare(c.dataset.compare); });
$("#tool").addEventListener("close", () => {
  if ($("#tool").dataset.kind !== "compare") return;
  CMPWIN++; $("#tool").querySelectorAll("video").forEach(v => v.pause());
});

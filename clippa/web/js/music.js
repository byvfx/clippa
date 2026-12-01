// #396 step 5: the music the check found in an item. The card's music badge (red for a known or claimed
// song left in), the Music filter, and the item window's Music list: each stretch played as the
// item has it (Fixed) or as the stream had it (Original), its fix changed, and Save cuts the
// item again (no model calls) and sends it back for review. The full editor is #408.

const MUSIC_FIXES = { erase: "Erase (keep the voices)", mute: "Mute (talk too)", cut: "Cut (Shorts drop it; others mute it)", keep: "Keep" };
const songLeft = m => m.fix === "keep" && (m.claimed || m.song);   // a song someone may claim, left in

function musicBadge(i) {
  const ms = i.music || [];
  if (!ms.length) return "";
  const risky = ms.filter(songLeft).length, pending = ms.filter(m => m.pending).length;
  const tip = ms.map(m => `${mmss(m.at)}–${mmss(m.until)} ${m.song || m.label}: ${m.fix}${m.pending ? " (saved, not cut yet)" : ""}`).join("\n");
  return `<span class="mus ${risky ? "risky" : ""}" title="${esc(tip)}">${ic("music")}${ms.length}${pending ? "…" : ""}</span>`;
}

function musicSection(i) {
  const ms = i.music || [];
  if (!ms.length) return "";
  const up = !!i.uploaded;
  const row = m => `<div class="mrow ${songLeft(m) ? "risky" : ""}" data-mid="${esc(m.id)}">
      <div class="mtop"><span class="mt" title="${esc(`stream ${mmss(m.start_s)}–${mmss(m.end_s)}`)}">${mmss(m.at)}–${mmss(m.until)}</span>
        <b>${esc(m.song || "music")}</b>${m.claimed ? `<span class="mtag bad" title="YouTube claimed this song before">claimed before</span>` : ""}
        <span class="mtag">${m.under_talk ? "under talk" : "music only"}</span></div>
      <div class="mctl">${up ? `<span class="mtag">${esc(m.fix)}</span>`
        : `<select data-mfix="${esc(m.id)}" aria-label="Fix for ${esc(mmss(m.at))}">${Object.entries({ ...MUSIC_FIXES, ...(m.fix === "replace" ? { replace: "Replace" } : {}) })
            .map(([k, v]) => `<option value="${k}" ${k === m.fix ? "selected" : ""}>${esc(v)}</option>`).join("")}</select>`}
        <button class="btn" data-mplay="fixed" title="Play it in this video">${ic("play")}Fixed</button>
        <button class="btn" data-mplay="original" title="Play the stream's own audio here">${ic("play")}Original</button></div>
      <div class="mwhy">${esc(m.why)}${m.hand && !/by hand/.test(m.why) ? " · set by hand" : ""}${m.pending ? ` · <span style="color:var(--amber)">saved, not cut again yet</span>` : ""}${m.applied !== m.fix && !m.pending ? ` · the cut ${esc(m.applied)}d it` : ""}</div>
    </div>`;
  return `<div class="form music" id="mMusic"><label>Music (${ms.length})</label>
    ${ms.map(row).join("")}
    ${up ? `<div class="hint">On YouTube already: ${i.studio_url ? `<a href="${esc(i.studio_url)}" target="_blank">its claims in Studio</a> (Erase song keeps the link and views)` : "fix it in Studio (Erase song)"}.</div>`
      : `<div class="row"><button class="btn" id="bMusic" disabled>Save music fixes</button><span class="hint" id="mMusicHint"></span></div>`}
    <audio id="mAudio" preload="none"></audio></div>`;
}

let MUSIC_STOP = null;
function wireMusic(i) {
  const box = $("#mMusic");
  if (!box) return;
  const changed = () => {
    const out = {};
    box.querySelectorAll("[data-mfix]").forEach(s => {
      const m = (i.music || []).find(x => x.id === s.dataset.mfix);
      if (m && (s.value !== m.fix || m.pending)) out[m.id] = s.value;   // a pending one: cut it again
    });
    return out;
  };
  const hint = () => {
    if (!$("#bMusic")) return;
    const n = Object.keys(changed()).length;
    $("#bMusic").disabled = !n;
    $("#mMusicHint").textContent = n ? `${n} to cut again: Save cuts this video again` : "";
  };
  box.querySelectorAll("[data-mfix]").forEach(s => s.addEventListener("change", hint));
  hint();
  box.querySelectorAll("[data-mplay]").forEach(b => b.addEventListener("click", () => {
    const m = (i.music || []).find(x => x.id === b.closest(".mrow").dataset.mid);
    if (m) playMusic(i, m, b.dataset.mplay);
  }));
  if ($("#bMusic")) $("#bMusic").onclick = async () => {
    const fixes = changed();
    if (!Object.keys(fixes).length) return;
    $("#bMusic").disabled = true;
    try {
      const r = await api("/api/music", { ref: i.ref, fixes });
      const k = STATE.items.findIndex(x => x.ref === i.ref);
      toast(r.note);
      if (k < 0) return;   // a refresh took it off the list meanwhile
      STATE.items[k] = { ...STATE.items[k], ...r.row };
      if (OPEN === i.ref) { const box2 = $("#mMusic"); if (box2) { box2.outerHTML = musicSection(STATE.items[k]); wireMusic(STATE.items[k]); } }
    } catch (e) { toast(e.message, true); $("#bMusic").disabled = false; }
  };
}

function stopMusic() {
  if (MUSIC_STOP) { MUSIC_STOP(); MUSIC_STOP = null; }
}

async function playMusic(i, m, which) {
  stopMusic();
  if (which === "fixed") {
    const v = $("#modal video");
    if (!v) return toast(PHONE.matches ? "Play the video first; then Fixed jumps to the stretch." : "No preview to play.", true);
    $("#mAudio")?.pause();
    v.currentTime = m.at; v.play().catch(() => {});
    const stop = () => { if (v.currentTime >= m.until) { v.pause(); stopMusic(); } };
    v.addEventListener("timeupdate", stop);
    MUSIC_STOP = () => v.removeEventListener("timeupdate", stop);
    return;
  }
  try {
    const r = await api(`/api/music/original?stream=${encodeURIComponent(i.stream)}&id=${encodeURIComponent(m.id)}`);
    const a = $("#mAudio");
    if (!a || OPEN !== i.ref) return;
    $("#modal video")?.pause();
    a.src = r.url; a.play().catch(e => toast(e.message, true));
  } catch (e) { toast(e.message, true); }
}

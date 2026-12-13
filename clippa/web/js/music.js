// #396 step 5: the music the check found in an item. The card's music badge (red for a known or claimed
// song left in), the Music filter, and the item window's Music list: each stretch played as the
// item has it (Fixed) or as the stream had it (Original), its fix changed (or marked Cleared, or
// This is a song, which teach the song library), and Save cuts the item again (no model calls)
// and sends it back for review. The full editor is #408. Below: the Settings page's Music tile.

const MUSIC_FIXES = { erase: "Erase (keep the voices)", mute: "Mute (talk too)", cut: "Cut (Shorts drop it; others mute it)", keep: "Keep" };
const MUSIC_MARKS = { cleared: "Cleared: leave it in, in every video", song: "This is a song: add it to the library" };
const songLeft = m => m.fix === "keep" && (m.claimed || m.song);   // a song someone may claim, left in
// Music that's no known song, left in by the check: "Keep, I listened" makes it a hand keep, so the
// review check stops warning, with nothing to cut again (a song's way out is Cleared)
const HEARD = "Keep, I listened: no warning";
const mayHear = m => m.fix === "keep" && !m.hand && !m.song;

function musicBadge(i) {
  const ms = i.music || [];
  if (!ms.length) return "";
  const risky = ms.filter(songLeft).length, pending = ms.filter(m => m.pending).length;
  const tip = ms.map(m => `${mmss(m.at)}–${mmss(m.until)} ${m.song || m.label}: ${m.fix}${m.pending ? " (saved, not cut yet)" : ""}`).join("\n");
  return `<span class="mus ${risky ? "risky" : ""}" title="${esc(tip)}">${ic("music")}${ms.length}${pending ? "…" : ""}</span>`;
}

// what the section is drawn from: the rows, and whether the item is up (the uploaded look)
const musicSig = i => JSON.stringify([i.music || [], !!i.uploaded, i.music_line || "", i.studio_url || ""]);
function musicSection(i) {
  const ms = i.music || [];
  if (!ms.length) return "";
  const up = !!i.uploaded;
  const row = m => `<div class="mrow ${songLeft(m) ? "risky" : ""}" data-mid="${esc(m.id)}">
      <div class="mtop"><span class="mt" title="${esc(`stream ${mmss(m.start_s)}–${mmss(m.end_s)}`)}">${mmss(m.at)}–${mmss(m.until)}</span>
        <b>${esc(m.song || "music")}</b>${m.claimed ? `<span class="mtag bad" title="YouTube claimed this song before">claimed before</span>` : ""}
        <span class="mtag">${m.under_talk ? "under talk" : "music only"}</span></div>
      <div class="mctl">${up ? `<span class="mtag">${esc(m.fix)}</span>`
        : `<select data-mfix="${esc(m.id)}" aria-label="Fix for ${esc(mmss(m.at))}">${Object.entries({ ...MUSIC_FIXES, ...(m.fix === "replace" ? { replace: "Replace" } : {}), ...(mayHear(m) ? { heard: HEARD } : {}) })
            .map(([k, v]) => `<option value="${k}" ${k === m.fix ? "selected" : ""}>${esc(v)}</option>`).join("")}
            <optgroup label="Teach the song library">${Object.entries(MUSIC_MARKS).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("")}</optgroup></select>`}
        <button class="btn" data-mplay="fixed" title="Play it in this video">${ic("play")}Fixed</button>
        <button class="btn" data-mplay="original" title="Play the stream's own audio here">${ic("play")}Original</button></div>
      <div class="msong" data-msong="${esc(m.id)}" hidden><input data-mtitle placeholder="Title (optional)" maxlength="200" aria-label="Song title">
        <input data-martist placeholder="Artist (optional)" maxlength="200" aria-label="Artist"></div>
      <div class="mwhy">${esc(m.why)}${m.hand && !/by hand/.test(m.why) ? " · set by hand" : ""}${m.pending ? ` · <span style="color:var(--amber)">saved, not cut again yet</span>` : ""}${m.applied !== m.fix && !m.pending ? ` · the cut ${esc(m.applied)}d it` : ""}</div>
    </div>`;
  return `<div class="form music" id="mMusic" data-sig="${esc(musicSig(i))}"><label>Music (${ms.length})</label>
    ${i.music_line ? `<div class="hint mline">${esc(i.music_line)}</div>` : ""}
    ${ms.map(row).join("")}
    ${up ? `<div class="hint">On YouTube already: ${i.studio_url ? `<a href="${esc(i.studio_url)}" target="_blank">its claims in Studio</a> (Erase song keeps the link and views)` : "fix it in Studio (Erase song)"}.</div>`
      : `<div class="row"><button class="btn" id="bMusic" disabled>Save music fixes</button><span class="hint" id="mMusicHint"></span></div>`}
    <audio id="mAudio" preload="none"></audio></div>`;
}

let MUSIC_STOP = null, MUSIC_REQ = 0;
// a fix chosen and not saved (the item window asks before throwing it away, as for typed text)
function musicUnsaved() {
  const i = OPEN && STATE.items.find(x => x.ref === OPEN);
  return !!i && [...document.querySelectorAll("#mMusic [data-mfix]")]
    .some(s => { const m = (i.music || []).find(x => x.id === s.dataset.mfix); return m && s.value !== m.fix; });
}
// the item's rows changed under an open window (its re-cut landed): drawn again, unless a fix
// was chosen and not saved
function refreshMusic(i) {
  const box = $("#mMusic");
  if (!box || OPEN !== i.ref || box.dataset.sig === musicSig(i) || musicUnsaved()) return;
  stopMusic();   // its <audio> is drawn again: a detached one would keep playing
  box.outerHTML = musicSection(i);
  wireMusic(i);
}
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
  const songs = fixes => Object.fromEntries(Object.keys(fixes).filter(k => fixes[k] === "song").map(k => {
    const d = box.querySelector(`[data-msong="${CSS.escape(k)}"]`);
    return [k, { title: d.querySelector("[data-mtitle]").value.trim(), artist: d.querySelector("[data-martist]").value.trim() }];
  }));
  const hint = () => {
    if (!$("#bMusic")) return;
    const f = changed(), n = Object.keys(f).length, taught = Object.values(f).filter(v => v in MUSIC_MARKS).length;
    const heard = Object.values(f).filter(v => v === "heard").length;
    $("#bMusic").disabled = !n;
    $("#mMusicHint").textContent = !n ? "" : taught
      ? `${n} to save: Cleared and This is a song add to the song library (Clippa knows it in every stream from then on)`
      : heard === n ? `${n} to save: kept as it is, and the review check stops warning (nothing to cut again)`
      : `${n} to save: Save cuts this video again`;
  };
  box.querySelectorAll("[data-mfix]").forEach(s => s.addEventListener("change", () => {
    box.querySelector(`[data-msong="${CSS.escape(s.dataset.mfix)}"]`).hidden = s.value !== "song";
    hint();
  }));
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
      const r = await api("/api/music", { ref: i.ref, fixes, songs: songs(fixes) });
      const k = STATE.items.findIndex(x => x.ref === i.ref);
      toast(r.note);
      if (k < 0) return;   // a refresh took it off the list meanwhile
      STATE.items[k] = { ...STATE.items[k], ...r.row };
      if (OPEN === i.ref) { const box2 = $("#mMusic"); if (box2) { box2.outerHTML = musicSection(STATE.items[k]); wireMusic(STATE.items[k]); } }
    } catch (e) { toast(e.message, true); $("#bMusic").disabled = false; }
  };
}

function stopMusic() {
  MUSIC_REQ++;   // an Original still being made is dropped when it comes
  if (MUSIC_STOP) { MUSIC_STOP(); MUSIC_STOP = null; }
  $("#mAudio")?.pause();   // an Original playing (Compare stops music through here too)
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
  const req = MUSIC_REQ;
  try {
    const at = m.src_at != null ? `&at=${m.src_at}` : "";   // from where this video has it
    const r = await api(`/api/music/original?stream=${encodeURIComponent(i.stream)}&id=${encodeURIComponent(m.id)}${at}`);
    const a = $("#mAudio");
    if (!a || OPEN !== i.ref || req !== MUSIC_REQ) return;   // another play since
    $("#modal video")?.pause();
    a.src = r.url; a.play().catch(e => toast(e.message, true));
  } catch (e) { toast(e.message, true); }
}

// ---------- the Settings page's Music tile: each show's [music] defaults (music_settings.json) ----------

const MS_KEYS = [
  ["strip", "Which music", { off: "Find it and list it; change nothing", all: "Every stretch gets its fix below",
    identified: "Only songs the library knows; other music is left in" }],
  ["under_talk", "Music under talk", { erase: "Remove the music, keep the voices (splits it on Modal: cents)",
    mute: "Silence the stretch, talk included", replace: "Erase, then lay cleared library music under the voices",
    keep: "Leave it in (it's still listed)" }],
  ["music_only", "Music on its own", { auto: "Mute a short one, cut a longer one (the limit below)",
    cut: "Drop it from Shorts; mute it in other videos", mute: "Silence it", replace: "Cleared library music instead",
    keep: "Leave it in" }],
  ["claimed", "A song claimed before", { erase: "Remove it, keep the voices", mute: "Silence the stretch, talk included",
    replace: "Erase, then cleared library music under the voices", keep: "Leave it in (YouTube will likely claim it again)" }],
];
const MS_NUM = ["mute_max_s", "warn_s"];   // seconds, typed in
let MS = null, MSWIN = 0, MSSAMPLE = null;
const msWin = win => win === MSWIN && $("#tool").open && $("#tool").dataset.kind === "music";

async function showMusicSettings() {
  const d = $("#tool"), win = ++MSWIN;
  d.dataset.kind = "music"; d.classList.remove("cover"); d.classList.add("facesw");
  d.innerHTML = `<div class="m-head"><b>Music</b><button class="x" aria-label="Close" title="Close (Esc)" data-close>${ic("close")}</button></div><div class="tbody">Loading…</div>`;
  if (!d.open) d.showModal();
  try {
    const data = await api("/api/music/settings");
    if (!msWin(win)) return;
    MS = { data, win, busy: false };
    renderMusicSettings();
  } catch (e) {
    const box = d.querySelector(".tbody");
    if (box) box.innerHTML = `<span style="color:var(--red)">${esc(e.message)}</span>`;
  }
}
function renderMusicSettings() {
  const { data, busy } = MS;
  const dis = busy ? " disabled" : "";
  const field = (s, [key, label, opts]) => {
    const v = s.values[key], set = key in s.set;
    const choices = Object.keys(opts).filter(k => (data.choices[key] || []).includes(k) && (k !== "replace" || s.library || v === "replace"));
    return `<div class="msf"><span class="msl">${esc(label)}</span>
      <select data-ms-show="${esc(s.key)}" data-ms-key="${key}"${dis}>${choices.map(k => `<option value="${k}" ${k === v ? "selected" : ""}>${esc(k)}</option>`).join("")}</select>
      <span class="by">${esc(opts[v] || "")}${set ? ` · set here <button class="lnk" data-ms-reset="${key}" data-ms-show="${esc(s.key)}"${dis}>use clipper.toml's</button>` : ""}</span></div>`;
  };
  const reset = (s, key) => key in s.set ? ` · set here <button class="lnk" data-ms-reset="${key}" data-ms-show="${esc(s.key)}"${dis}>use clipper.toml's</button>` : "";
  const secs = (s, key, label, hint) => `<div class="msf"><span class="msl">${esc(label)}</span><input type="number" min="0" max="600" step="1" value="${esc(s.values[key])}" data-ms-show="${esc(s.key)}" data-ms-key="${key}" aria-label="${esc(label)} (seconds)"${dis}> s
      <span class="by">${esc(hint)}${reset(s, key)}</span></div>`;
  const hold = s => { const v = s.values.block_upload ? "true" : "false";
    const opts = { true: "Hold its upload until it's fixed or cleared", false: "Flag it in the review check; upload anyway" };
    return `<div class="msf"><span class="msl">A song left in</span>
      <select data-ms-show="${esc(s.key)}" data-ms-key="block_upload"${dis}>${Object.keys(opts).map(k => `<option value="${k}" ${k === v ? "selected" : ""}>${k === "true" ? "hold" : "upload"}</option>`).join("")}</select>
      <span class="by">${esc(opts[v])}${reset(s, "block_upload")}</span></div>`; };
  const allow = s => s.allow.length
    ? s.allow.map(a => `<span class="mchip" title="${esc(a.name)}">${esc(a.song || a.name)}${a.tile ? `<button class="lnk" data-ms-unallow="${esc(a.name)}" data-ms-show="${esc(s.key)}" aria-label="Take ${esc(a.song || a.name)} off the list"${dis}>${ic("close")}</button>` : ""}</span>`).join("")
    : `<span class="by">none: mark a stretch Cleared in an item's Music list</span>`;
  const show = s => `<div class="nst msshow"><div class="nh"><b>${esc(s.name)}</b>${s.key ? "" : `<span class="by">a show's own settings below win over these</span>`}</div>
    ${MS_KEYS.map(k => field(s, k)).join("")}
    ${secs(s, "mute_max_s", "Mute up to", "music on its own, auto: longer is cut")}
    ${hold(s)}
    ${secs(s, "warn_s", "Warn past", "other music left in longer than this is a review-check warning")}
    <div class="msf"><span class="msl">Cleared</span><span class="mchips">${allow(s)}</span></div></div>`;
  $("#tool").innerHTML = `<div class="m-head"><b>Music</b><span style="color:var(--faint);font-size:12px">what the music check does on its own, per show · kept in ${esc(data.file)}, over clipper.toml · a stretch fixed by hand in an item always wins</span><button class="x" aria-label="Close" title="Close (Esc)" data-close>${ic("close")}</button></div>
    <div class="news msettings">
      ${data.detector === "off" ? `<div class="f" style="color:var(--amber)">The music check is off ([music] detector = "off" in clipper.toml): these apply once it's on.</div>` : ""}
      <div class="nbar"><span>Hear what erase does:</span><button class="btn" data-ms-play="original"${dis}>${ic("play")}Original</button><button class="btn" data-ms-play="fixed"${dis}>${ic("play")}Erased</button><span class="by" id="msSample"></span></div>
      <audio id="msAudio" preload="none"></audio>
      ${data.shows.map(show).join("")}
      <div class="by">These apply when a stream's music check runs (each new stream). A stream checked already keeps its fixes; change one in its item's Music list.</div>
    </div>`;
}
async function musicSettingsSave(body) {
  const { win } = MS;
  MS.busy = true; renderMusicSettings();
  try {
    const data = await api("/api/music/settings", body);
    if (!MS || !msWin(win)) return;
    MS.data = data; toast("Saved");
  } catch (e) { toast(e.message, true); }
  if (MS && msWin(win)) { MS.busy = false; renderMusicSettings(); }
}
async function musicSample(which) {
  const win = MS?.win;
  const here = () => MS && msWin(win);   // the dialog closed or reopened while this waited: play nothing
  try {
    const sample = MSSAMPLE || await api("/api/music/sample");
    if (!here()) return;
    MSSAMPLE = sample;
    if (!sample.stream) { $("#msSample").textContent = "Nothing erased yet: no sample to play."; return; }
    $("#msSample").textContent = `${sample.song}, in ${sample.item}`;
    const src = which === "fixed" ? sample.fixed
      : (await api(`/api/music/original?stream=${encodeURIComponent(sample.stream)}&id=${encodeURIComponent(sample.id)}&at=${sample.src_at}`)).url;
    const a = $("#msAudio");
    if (!here() || !a) return;
    a.src = src;
    a.ontimeupdate = which === "fixed" ? null : () => { if (a.currentTime >= sample.length_s) a.pause(); };
    a.play().catch(e => toast(e.message, true));
  } catch (e) { toast(e.message, true); }
}
document.addEventListener("click", e => {
  const t = e.target.closest?.("#musicBtn,[data-ms-reset],[data-ms-unallow],[data-ms-play]");
  if (!t) return;
  if (t.id === "musicBtn") return showMusicSettings();
  if (t.dataset.msPlay) return musicSample(t.dataset.msPlay);
  const show = t.dataset.msShow;
  if (t.dataset.msReset) return musicSettingsSave({ show, values: { [t.dataset.msReset]: null } });
  if (t.dataset.msUnallow) return musicSettingsSave({ show, unallow: [t.dataset.msUnallow] });
});
document.addEventListener("change", e => {
  const t = e.target.closest?.("[data-ms-key]");
  if (!t || !MS) return;
  const k = t.dataset.msKey;
  const v = MS_NUM.includes(k) ? (t.value.trim() === "" ? NaN : Number(t.value)) : k === "block_upload" ? t.value === "true" : t.value;
  if (Number.isNaN(v)) return renderMusicSettings();   // an emptied number: put the saved one back
  musicSettingsSave({ show: t.dataset.msShow, values: { [t.dataset.msKey]: v } });
});
$("#tool").addEventListener("close", () => {
  if ($("#tool").dataset.kind === "music") { $("#msAudio")?.pause(); MS = null; MSWIN++; MSSAMPLE = null; }
});

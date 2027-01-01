"""The music stage (#396 step 3): find the music in what will be published, and say what to
do about each stretch, before anything is cut.

`clippa music <stream>` reads only the picked spans (the segments to cut and the picks, each
padded by [music] pad_s), scores them for music every half second (clippa/modal_music.py's
tagger, on Modal or here), and writes music.json:

    {"version": 1, "windows": [[a, b], ...], "settings": {...}, "spans": [span, ...], ...}

A span is a stretch of music in stream time, in the shape the editor (#408) reads:

    {"id": "m015826", "kind": "music", "lane": "audio", "start_s", "end_s", "label",
     "state": "auto" | "hand", "who": "clippa" | <a name>,
     "music": {"under_talk": bool, "talk_share", "score"}, "match": null,
     "fix": "keep" | "erase" | "mute" | "cut" | "replace", "why": "...", "review": bool,
     "stems": {"start_s", "end_s", "voice", "music"} | null}

`fix` comes from [music] strip and the default handling (under_talk, music_only, mute_max_s);
a span set by hand (state "hand") wins and survives reruns. Erase and replace need the
voice stem: Demucs splits those spans only, cached in music/<id>.<start ms>-<end ms>.voice.flac and .music.flac.
The scores are cached too (music/scores.json), so a change of settings re-reads them
without a model call; --force scores again. Nothing here changes the sound: the cut applies
the fixes (Fixes, below: mute, and erase with the voice stem; a Short drops a cut stretch, the
rest mute it; replace erases for now), in the audio pass clippa/audioedit.py builds with the bleeps.
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from . import atomic, jsonstate, media, wiki
from .errors import ClipperError
from .timefmt import clock, length, now_iso

VERSION = 1
FIXES = ("keep", "erase", "mute", "cut", "replace")
SPLIT_PAD_S = 0.5            # the stems run this far past each span, for the cut's fades
TAG_SPEED = 200.0            # x realtime, the tagger on a GPU (laptop 4070-class, 2026-11-30)
SPLIT_SPEED = 10.0           # x realtime, Demucs on a GPU (54 s in 5.5 s, same day)
PIECE_S = 600.0              # the local tagger reads a window this much at a time (a whole number of chunks)
SETTING_KEYS = ("threshold", "min_s", "gap_s", "pad_s", "talk_share")   # what the spans depend on
MODEL = "panns-cnn14-sed"
ALLOWED = {"strip": ("off", "all", "identified"), "under_talk": ("erase", "mute", "replace", "keep"),
           "music_only": ("auto", "cut", "mute", "replace", "keep"), "run_on": ("modal", "local"),
           "separator": ("demucs", "none"), "matcher": ("local", "off"),
           "claimed": ("erase", "mute", "replace", "keep")}


def music_json(stream_dir: Path) -> Path:
    return stream_dir / "music.json"


def stem_dir(stream_dir: Path) -> Path:
    return stream_dir / "music"


# ---------- what will be published ----------

def picked(stream_dir: Path, cfg: dict | None = None) -> list[tuple[float, float]]:
    """The stream-time spans that will go out: segments to cut, and the picks; with cfg, also
    each pick's Short window as the Shorts resolve it (grown in its topic, or a retake's), which
    can run well past the pick."""
    out: list[tuple[float, float]] = []
    seg = stream_dir / "segments.json"
    if seg.exists():
        out += [(s["start_s"], s["end_s"]) for s in jsonstate.load(seg).get("segments", []) if s.get("cut")]
    cand = stream_dir / "candidates.json"
    if cand.exists():
        data = jsonstate.load(cand)
        by_id = {r["id"]: r for r in data.get("pass_a", [])}
        for p in (data.get("pass_b") or {}).get("picks", []):
            if (c := by_id.get(p["id"])) and "in_s" in c:
                out.append((c["in_s"], c["out_s"]))
    if cfg is not None:
        from .shorts import windows_of

        out += windows_of(stream_dir, cfg)
    return out


def windows(spans: list[tuple[float, float]], pad: float, length: float | None = None) -> list[list[float]]:
    """The spans padded and merged, in time order (clipped to [0, length])."""
    merged: list[list[float]] = []
    for a, b in sorted((max(0.0, a - pad), b + pad if length is None else min(length, b + pad)) for a, b in spans):
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([round(a, 3), round(b, 3)])
    return [[round(a, 3), round(b, 3)] for a, b in merged]


# ---------- scores -> spans ----------

def runs(scores: list[float], start: float, hop: float, threshold: float) -> list[list[float]]:
    """Stretches whose score is at or over threshold, in stream time."""
    out: list[list[float]] = []
    for i, s in enumerate(scores):
        if s < threshold:
            continue
        a = start + i * hop
        if out and abs(out[-1][1] - a) < 1e-6:
            out[-1][1] = a + hop
        else:
            out.append([a, a + hop])
    return out


def join_runs(stretches: list[list[float]], gap: float, min_len: float) -> list[list[float]]:
    """Stretches closer than gap joined, then those shorter than min_len let go."""
    out: list[list[float]] = []
    for a, b in sorted(stretches):
        if out and a - out[-1][1] < gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [[round(a, 3), round(b, 3)] for a, b in out if b - a >= min_len]


def talk_share(words: list[dict], a: float, b: float) -> float:
    """How much of [a, b) is someone talking: words over it, a music voice's (sung lyrics,
    when `clippa speakers` named one) not counted."""
    if b <= a:
        return 0.0
    said, upto = 0.0, a
    # two speakers' words over the same moment count once
    for ws, we in sorted((max(a, w["start"]), min(b, w["end"])) for w in words
                         if w.get("speaker") != "music" and "start" in w and "end" in w):
        if we > max(ws, upto):
            said += we - max(ws, upto)
            upto = we
    return round(min(1.0, said / (b - a)), 3)


def decide(span: dict, mc: dict) -> tuple[str, str]:
    """(fix, why) for a span from [music] strip, allow and the default handling; a song the
    library knows from a claim gets [music] claimed."""
    from .songs import allowed, songs_in

    under = span["music"]["under_talk"]
    where = "under talk" if under else "music only"
    match = span.get("match")
    if allowed(match, mc["allow"]):
        return "keep", f"{where}, cleared: left in ([music] allow)"
    if mc["strip"] == "off":
        return "keep", "strip off: found, left in"
    if mc["strip"] == "identified" and not match:
        return "keep", f"{where}, not a known song: left in ([music] strip = identified)"
    # The stretch is the unit the cut fixes: with several songs in it, a claimed one makes it claimed.
    if any(m.get("claimed") for m in songs_in(match)):
        fix, key = mc["claimed"], "claimed"
        where += ", a song claimed before"
    elif under:
        fix, key = mc["under_talk"], "under_talk"
    elif mc["music_only"] == "auto":
        long = span["end_s"] - span["start_s"] > mc["mute_max_s"]
        fix, key = ("cut" if long else "mute"), f"music_only auto, mute_max_s {mc['mute_max_s']}"
    else:
        fix, key = mc["music_only"], "music_only"
    why = f"{fix}: {where}, [music] {key}"
    if fix == "replace" and not mc["library"]:
        fix, why = "erase", f"erase: {where}, replace needs [music] library"
    if fix in ("erase", "replace") and mc["separator"] == "none":
        fix, why = "mute", f"mute: {where}, {fix} needs a separator ([music] separator)"
    return fix, why


def may_split(mc: dict) -> bool:
    """Whether the settings can give a found span erase or replace, so Demucs runs. A span set
    by hand can still ask for one (and the stage then says what's missing)."""
    return (mc["separator"] == "demucs" and mc["strip"] in ("all", "identified")
            and any(mc[k] in ("erase", "replace") for k in ("under_talk", "music_only", "claimed")))


def found_runs(windows_: list[list[float]], parts: list[dict], hop: float, mc: dict) -> list[list[float]]:
    """[start, end] of each stretch of music in the windows' scores."""
    # Joined across windows too: music over a short gap between two of them is one stretch.
    hits: list[list[float]] = []
    for (a, _b), part in zip(windows_, parts):
        hits += runs(part["music"], a, hop, mc["threshold"])
    return join_runs(hits, mc["gap_s"], mc["min_s"])


def run_key(a: float, b: float) -> str:
    return f"{a:.3f}-{b:.3f}"


def spans_from(windows_: list[list[float]], parts: list[dict], hop: float, words: list[dict], mc: dict,
               matches: dict | None = None) -> list[dict]:
    """The music spans of every window's scores, each with its fix. matches: the song library's
    match for a stretch, by run_key (match_runs)."""
    out = []
    for a, b in found_runs(windows_, parts, hop, mc):
        match = (matches or {}).get(run_key(a, b))
        sc = _mean_score(windows_, parts, hop, a, b)
        share = talk_share(words, a, b)
        span = {"id": f"m{int(a):06d}", "kind": "music", "lane": "audio", "start_s": a, "end_s": b,
                "label": "", "state": "auto", "who": "clippa",
                "music": {"under_talk": share >= mc["talk_share"], "talk_share": share, "score": sc},
                "match": match, "stems": None}
        span["fix"], span["why"] = decide(span, mc)
        kind = "under talk" if span["music"]["under_talk"] else "only"
        more = f" and {len(match['also'])} more" if match and match.get("also") else ""
        span["label"] = f"{song_name(match)}{more} {kind}" if match else f"music {kind}"
        span["review"] = span["fix"] == "cut" and b - a > mc["cut_review_s"]
        out.append(span)
    return out


def songs_refs(cfg: dict) -> list[dict]:
    from .songs import refs

    return refs(cfg)


def song_name(match: dict) -> str:
    from .songs import name

    return name(match)


def match_runs(stream_dir: Path, found: list[list[float]], cfg: dict, src_id: dict | None, *,
               cached_only: bool = False) -> dict:
    """The song library's match for each stretch, by run_key: {key: match or None}. Cached in
    music/matches.json for the library and source they were made with, so a rerun reads the
    source only for stretches it hasn't matched. cached_only: none read (a dry run)."""
    from .media import source_file
    from .songs import Library, folder, refs, stamp

    mc = cfg["music"]
    if mc["matcher"] != "local" or not found:
        return {}
    # The library named from refs.json alone (the references whose clips are there, as Library
    # loads them), so a dry run reads and writes no clip or print.
    rs = [r for r in refs(cfg) if (folder(cfg) / f"{r['id']}.flac").exists()]
    if not rs:
        return {}
    path = stem_dir(stream_dir) / "matches.json"
    cache = jsonstate.read(path, {}) or {}
    if not (cache.get("stamp") == stamp(rs) and cache.get("min") == mc["match_min"]
            and same_source(cache.get("source"), src_id)):
        cache = {}
    known = dict(cache.get("spans") or {})
    todo = [(a, b) for a, b in found if run_key(a, b) not in known]
    if todo and not cached_only:
        from .fingerprint import decode

        try:
            src = source_file(stream_dir)
        except ClipperError as e:
            print(f"song library: can't read the source to match ({e}); left unmatched", flush=True)
            return {k: v for k, v in known.items() if v}
        lib = Library(cfg)
        t0 = time.time()
        failed = 0
        for a, b in todo:
            try:
                known[run_key(a, b)] = lib.identify(decode(src, a, b - a), mc["match_min"])
            except media.ToolMissing:   # no ffmpeg at all: known songs would go out as unmatched
                raise
            except ClipperError:   # unread: unmatched, and tried again next run
                failed += 1
        if failed:
            print(f"song library: ffmpeg couldn't read {failed} stretches of {src.name}; left unmatched",
                  flush=True)
        hits = sum(1 for a, b in todo if known.get(run_key(a, b)))
        print(f"song library ({len(lib)} references): matched {hits} of {len(todo)} stretches "
              f"in {time.time() - t0:.0f}s", flush=True)
        stem_dir(stream_dir).mkdir(exist_ok=True)
        jsonstate.write(path, {"stamp": lib.stamp, "min": mc["match_min"], "source": src_id,
                               "spans": known, "at": now_iso()}, indent=None)
    return {k: v for k, v in known.items() if v}


def _mean_score(windows_: list[list[float]], parts: list[dict], hop: float, a: float, b: float) -> float:
    vals = []
    for (wa, _wb), part in zip(windows_, parts):
        for i, s in enumerate(part["music"]):
            if a <= wa + i * hop < b:
                vals.append(s)
    return round(sum(vals) / len(vals), 3) if vals else 0.0


def keep_hand(new: list[dict], old: list[dict]) -> list[dict]:
    """A span set by hand wins: it stays, and a found span over any of it goes. Every span
    then has an id of its own (a hand span may come without one)."""
    hand = [s for s in old if s.get("state") == "hand"]
    for h in hand:
        if not isinstance(h.get("start_s"), (int, float)) or not isinstance(h.get("end_s"), (int, float)):
            raise ClipperError(f"music.json: a hand span has no start_s/end_s: {h}")
        if h.get("fix") not in FIXES:
            raise ClipperError(f"music.json: hand span at {clock(h['start_s'])} has fix {h.get('fix')!r}, "
                               f"not one of {', '.join(FIXES)}")
        # One written by hand may have only start_s, end_s, state and fix: the rest of a span's
        # shape is filled in, so the report and the cut can read it.
        for k, v in (("kind", "music"), ("lane", "audio"), ("label", "music (by hand)"), ("who", "hand"),
                     ("why", f"{h['fix']}: set by hand"), ("review", False), ("match", None), ("stems", None)):
            h.setdefault(k, v)
        if not isinstance(h.get("music"), dict):
            h["music"] = {}

    def overlaps(s: dict) -> bool:
        return any(min(s["end_s"], h["end_s"]) > max(s["start_s"], h["start_s"]) for h in hand)

    out = sorted([s for s in new if not overlaps(s)] + hand, key=lambda s: s["start_s"])
    taken: set[str] = set()
    # Hand spans' own ids first, so they keep them; a second hand span with the same id (stems are
    # filed by id) and a found span on a taken one get _2, _3...
    for s in sorted(out, key=lambda s: not (s.get("state") == "hand" and s.get("id"))):
        base, n = s.get("id") or f"m{int(s['start_s']):06d}", 1
        s["id"] = base
        while s["id"] in taken:
            n += 1
            s["id"] = f"{base}_{n}"
        taken.add(s["id"])
    return out


def keep_stems(new: list[dict], old: list[dict], sdir: Path, *, reuse: bool = True) -> None:
    """A span whose stems were split before (same bounds, files there) keeps them. Stems a span
    already carries (a hand span's, from music.json) stay only if their files are there, so missing
    ones are split again. Either way they must still cover the span and its SPLIT_PAD_S (a hand
    span moved since was split for other times). reuse False (another source, or --force): none
    are kept."""
    def fits(st, s: dict) -> bool:
        return stems_fit(st, s, sdir)

    by_id = {s["id"]: s for s in old if s.get("stems")} if reuse else {}
    for s in new:
        if s.get("stems") and not (reuse and fits(s["stems"], s)):
            s["stems"] = None
        o = by_id.get(s["id"])
        if o and o["start_s"] == s["start_s"] and o["end_s"] == s["end_s"] and fits(o["stems"], s):
            s["stems"] = o["stems"]


def stems_fit(st, s: dict, sdir: Path) -> bool:
    """Whether stems `st` are there and cover span `s` and its SPLIT_PAD_S."""
    return (isinstance(st, dict)
            and all(isinstance(st.get(k), str) and (sdir / st[k]).exists() for k in ("voice", "music"))
            and isinstance(st.get("start_s"), (int, float)) and isinstance(st.get("end_s"), (int, float))
            and st["start_s"] <= max(0.0, s["start_s"] - SPLIT_PAD_S) + 0.01
            and st["end_s"] >= s["end_s"] + SPLIT_PAD_S - 0.01)


def source_id(stream_dir: Path) -> dict | None:
    """Which file the scores and stems are read from: its size and mtime, as audio.wav.src
    records for transcribe. None with no source (pruned after the first run) or none to stat."""
    from .media import source_file

    try:
        st = source_file(stream_dir).stat()
    except (ClipperError, OSError):
        return None
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def same_source(was, now: dict | None) -> bool:
    """Whether what was read from `was` still holds for the source now: the same size, and the
    mtime within the share's rounding. No source now (pruned) can't say otherwise, so yes."""
    from .transcribe import MTIME_ROUNDING_S

    if now is None:
        return True
    if not isinstance(was, dict) or type(was.get("mtime_ns")) is not int:
        return False
    return was.get("size") == now["size"] and abs(was["mtime_ns"] - now["mtime_ns"]) <= MTIME_ROUNDING_S * 10**9


def _hand(spans) -> list[dict]:
    return [s for s in spans or [] if isinstance(s, dict) and s.get("state") == "hand"]


# ---------- the cut applies them (step 3b) ----------

# What the cut does for each fix. replace erases until there's a library to lay under it (step 4).
# cut: a Short drops the stretch (Fixes.drops); segments and clips can't drop time yet (#309), so
# they mute it. An erase with no stems mutes.
APPLIED = {"mute": "mute", "cut": "mute", "erase": "erase", "replace": "erase"}
MIN_DROP_S = 0.5    # a cut stretch shorter than this, once off the words, is left muted


class Fixes:
    """music.json's fixes as the cut applies them, to any stretch of the stream."""

    def __init__(self, spans: list[dict], sdir: Path):
        self.sdir = sdir
        self.spans = []
        for s in spans:
            if s.get("fix") not in APPLIED:
                continue
            if not (isinstance(s.get("start_s"), (int, float)) and isinstance(s.get("end_s"), (int, float))):
                raise ClipperError(f"music.json: a span to {s['fix']} has no start_s/end_s: {s}")
            self.spans.append(s)
        self.spans.sort(key=lambda s: s["start_s"])

    def __bool__(self) -> bool:
        return bool(self.spans)

    def _over(self, start: float, end: float, drops=frozenset()):
        for s in self.spans:
            a, b = max(start, s["start_s"]), min(end, s["end_s"])
            if b - a < 0.01:
                continue
            how = "cut" if s["fix"] == "cut" and _sid(s) in drops else APPLIED[s["fix"]]
            if how == "erase" and not stems_fit(s.get("stems"), s, self.sdir):
                how = "mute"
            yield s, a, b, how

    def within(self, start: float, end: float, drops=frozenset()) -> list[dict]:
        """The fixes over [start, end) of the stream, in the item's time (0 = start): what the
        cut of it applies, for its sidecar (and whether it has to be cut again). drops: the ids
        of the cut fixes a Short drops (Fixes.drops); the rest are muted."""
        # A span set by hand may have no id until `clippa music` runs again: named as it would be.
        # An erase names the stem it plays (bounds and file time), so a stem split again makes
        # the item's audio, and so its record, change too.
        return [{"id": _sid(s), "start_s": round(a - start, 3), "end_s": round(b - start, 3),
                 "fix": s["fix"], "applied": how, **({"stem": self._stem_id(s)} if how == "erase" else {})}
                for s, a, b, how in self._over(start, end, drops)]

    def _stem_id(self, s: dict) -> str:
        st = s["stems"]
        try:
            mtime = (self.sdir / st["voice"]).stat().st_mtime_ns
        except OSError:
            mtime = 0
        return f"{st['voice']}:{st['start_s']}-{st['end_s']}:{mtime}"

    def drops(self, start: float, end: float, words: list[dict], fps: float = 30,
              keep_s: float = 0.0) -> list[dict]:
        """The cut fixes over a Short's window [start, end) as stretches to take out, in its
        time, the shape tighten.cuts gives a pause ({"from", "to"}, plus "music": the span's id).
        An edge inside a word moves out of it, so no word is cut in two (one wholly inside goes:
        that's music with little talk), then in onto whole frames of fps, as a pause's do.
        keep_s: a Short must keep this much ([shorts] min_s); drops that would leave less are
        none, and those stretches are muted instead."""
        out = []
        near = [w for w in words if w.get("end", 0) > start and w.get("start", end) < end]
        for s, a, b, _ in self._over(start, end):
            if s["fix"] != "cut":
                continue
            for w in near:
                if w["start"] < a < w["end"]:
                    a = w["end"]
                if w["start"] < b < w["end"]:
                    b = w["start"]
            x = math.ceil((a - start) * fps - 1e-6) / fps
            y = math.floor((b - start) * fps + 1e-6) / fps
            if y - x >= MIN_DROP_S:
                out.append({"from": round(x, 3), "to": round(y, 3), "music": _sid(s)})
        if end - start - sum(d["to"] - d["from"] for d in out) < keep_s:
            return []
        return out

    def edits(self, start: float, end: float, seek: float) -> list:
        """The audio edits for a cut of [start, end), on a clock where stream time `seek` is 0.
        Nothing starts before the seek, should it land past `start`. Erases set by hand may overlap:
        each stem plays only where no earlier one does, or the voice would double."""
        from .audioedit import Edit

        out, erased = [], seek
        for s, a, b, how in self._over(max(start, seek), end):
            if how == "erase":
                a = max(a, erased)
                if b - a < 0.01:
                    continue
                erased = b
                st = s["stems"]
                out.append(Edit(a - seek, b - seek, "erase", "music", stem=str(self.sdir / st["voice"]),
                                stem_at=st["start_s"] - seek))
            else:
                out.append(Edit(a - seek, b - seek, "mute", "music"))
        return out


def _sid(s: dict) -> str:
    return s.get("id") or f"m{int(s['start_s']):06d}"


def fixes(stream_dir: Path, cfg: dict) -> Fixes | None:
    """What the cut applies from music.json (cfg resolved for the stream), or None: the check is
    off, or there's nothing to change. [music] strip = "off" applies only what was set by hand."""
    mc = cfg["music"]
    if mc["detector"] == "off":
        return None
    spans = (jsonstate.read(music_json(stream_dir), {}) or {}).get("spans") or []
    if mc["strip"] == "off":
        spans = _hand(spans)
    return Fixes(spans, stem_dir(stream_dir)) or None


def applied_note(found: list[dict]) -> str:
    """`, 2 music fixes (1 erased, 1 muted)` for a cut's line, or nothing."""
    if not found:
        return ""
    n = {"erase": 0, "mute": 0, "cut": 0}
    for f in found:
        n[f["applied"]] += 1
    parts = [f"{n[k]} {w}" for k, w in (("erase", "erased"), ("mute", "muted"), ("cut", "cut out")) if n[k]]
    return f", {len(found)} music fix{'es' if len(found) > 1 else ''} ({', '.join(parts)})"


# ---------- the models ----------

def tag_local(src: Path, wins: list[list[float]]) -> dict:
    """The tagger on this machine, PIECE_S of a window at a time from the source."""
    from . import modal_music as mm

    try:
        tagger = mm.Tagger(mm._device())
    except ImportError as e:
        raise ClipperError(f"[music] run_on = \"local\" needs the music extra ({e.name} missing): "
                           f"uv sync --extra music ({wiki.page('Pipeline', 'music')})") from None
    t0, parts = time.time(), []
    for a, b in wins:
        music: list[float] = []
        speech: list[float] = []
        for p in range(int((b - a) // PIECE_S) + 1):
            start = a + p * PIECE_S
            dur = min(PIECE_S, b - start)
            if dur <= 0:
                break
            m, s = tagger.scores(mm.decode_span(str(src), start, dur, mm.TAG_SR, 1)[0])
            music += m
            speech += s
        parts.append({"music": music, "speech": speech})
    return {"hop_s": mm.HOP_S, "parts": parts, "where": f"local {tagger.device}",
            "timings": {"tag_s": round(time.time() - t0, 1)}}


def tag_modal(src: Path, wins: list[list[float]], mc: dict, runs_log: Path | None, stream: str) -> dict:
    """The tagger on Modal: each window's audio goes up as opus, one call for them all."""
    from . import modal_music as mm
    from .modalmon import tracked
    from .transcribe import modal_cost

    t0 = time.time()
    audio = [_encode_span(src, a, b - a, mm.TAG_SR, 1, "opus") for a, b in wins]
    print(f"encoded {len(wins)} windows, {sum(map(len, audio)) / 1e6:.0f} MB opus in {time.time() - t0:.0f}s",
          flush=True)
    with tracked(runs_log, "music", stream, mc["modal_gpu"], sum(b - a for a, b in wins)) as rec:
        t1 = time.time()
        out = _modal_music(mc).tag.remote(audio)
        cost = modal_cost(mc["modal_gpu"], time.time() - t1, out)
        rec.update(cost)
    print(f"modal {out['gpu']}: {cost['call_s']:.0f}s call ({out['timings']}), ~${cost['est_usd']:.3f}", flush=True)
    return {"hop_s": out["hop_s"], "parts": out["parts"], "where": f"modal {out['gpu']}", "modal": cost}


def to_split(spans: list[dict], mc: dict) -> list[dict]:
    """The spans that need voice and music stems (erase, replace) and haven't got them."""
    if mc["separator"] != "demucs":
        return []
    return [s for s in spans if s["fix"] in ("erase", "replace") and not s.get("stems")]


def split_spans(src: Path, spans: list[dict], sdir: Path, mc: dict, runs_log: Path | None, stream: str) -> dict | None:
    """Voice and music stems for the spans that need them (erase, replace) and lack them."""
    from . import modal_music as mm

    need = to_split(spans, mc)
    if not need:
        return None
    sdir.mkdir(exist_ok=True)
    bounds = {s["id"]: (max(0.0, s["start_s"] - SPLIT_PAD_S), s["end_s"] + SPLIT_PAD_S) for s in need}
    secs = sum(b - a for a, b in bounds.values())
    cost = None
    if mc["run_on"] == "modal":
        from .modalmon import tracked
        from .transcribe import modal_cost

        audio = {i: _encode_span(src, a, b - a, mm.SPLIT_SR, 2, "flac") for i, (a, b) in bounds.items()}
        with tracked(runs_log, "music_split", stream, mc["modal_gpu"], secs) as rec:
            t1 = time.time()
            out = _modal_music(mc).split.remote(audio)
            cost = modal_cost(mc["modal_gpu"], time.time() - t1, out)
            rec.update(cost)
        stems = out["stems"]
        print(f"modal {out['gpu']}: split {len(need)} spans ({secs:.0f}s), ~${cost['est_usd']:.3f}", flush=True)
    else:
        try:
            splitter = mm.Splitter(mm._device())
        except ImportError as e:
            raise ClipperError(f"Demucs isn't installed here ({e.name} missing): uv sync --extra music, "
                               "or [music] separator = \"none\"") from None
        stems = {}
        for i, (a, b) in bounds.items():
            voice, music = splitter.split(mm.decode_span(str(src), a, b - a, mm.SPLIT_SR, 2))
            stems[i] = (mm.encode_flac(voice, mm.SPLIT_SR), mm.encode_flac(music, mm.SPLIT_SR))
        print(f"split {len(need)} spans ({secs:.0f}s) here", flush=True)
    for s in need:
        a, b = bounds[s["id"]]
        # Named by their bounds too: until music.json takes this run's spans, the stems the old
        # one points at stay as they were (a run that fails at its lock leaves them right).
        at = f"{s['id']}.{round(a * 1000)}-{round(b * 1000)}"
        names = {"voice": f"{at}.voice.flac", "music": f"{at}.music.flac"}
        for k, data in zip(("voice", "music"), stems[s["id"]]):
            _write_bytes(sdir / names[k], data)
        s["stems"] = {"start_s": round(a, 3), "end_s": round(b, 3), **names}
    return cost


def _write_bytes(path: Path, data: bytes) -> None:
    with atomic.replacing(path) as tmp:
        tmp.write_bytes(data)


def _encode_span(src: Path, start: float, dur: float, sr: int, channels: int, fmt: str) -> bytes:
    """A span of the source as opus or flac bytes. Opus is always 48 kHz (libopus has no 32 kHz):
    the far side resamples to sr as it decodes. Timestamp gaps stay silence (modal_music.GAPS)."""
    from .modal_music import GAPS

    if fmt == "opus":
        codec, sr = ["-c:a", "libopus", "-b:a", "48k", "-f", "ogg"], 48000
    else:
        codec = ["-c:a", "flac", "-f", "flac"]
    return media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}",
                      "-protocol_whitelist", "file", "-i", str(src), "-vn", *GAPS, "-t", f"{dur:.3f}",
                      "-ac", str(channels), "-ar", str(sr), *codec, "-"],
                     f"read {src.name} at {start:.0f} s", capture_output=True).stdout


def _modal_music(mc: dict):
    import modal

    from .transcribe import modal_deployed

    try:
        cls = modal_deployed(modal.Cls.from_name, mc["modal_app"], "Music")
    except modal.exception.NotFoundError:
        raise ClipperError(f"the Modal app {mc['modal_app']} isn't deployed: clippa music --deploy") from None
    return (cls.with_options(gpu=mc["modal_gpu"]) if mc["modal_gpu"] else cls)()


def estimate(mc: dict, tag_s: float, split_s: float) -> str:
    """What a run would take: GPU time on Modal (and its price), or time here."""
    from .modal_music import GPU_PRICES

    gpu_s = tag_s / TAG_SPEED + split_s / SPLIT_SPEED
    if mc["run_on"] == "modal":
        gpu = mc["modal_gpu"] or "L4"
        # A cold start (~60 s: the image, the models into GPU memory) and the idle scaledown on top.
        return f"~{gpu_s / 60:.1f} GPU min on Modal {gpu}, ~${(gpu_s + 90) / 3600 * GPU_PRICES.get(gpu, 0):.2f}"
    return f"here: ~{gpu_s / 60:.1f} min on a GPU, roughly 20x that on a CPU"


# ---------- the stage ----------

def run(stream_dir: Path, cfg: dict, *, force: bool = False, dry_run: bool = False) -> dict | None:
    """Score the picked spans for music and write music.json (see the module's doc)."""
    from .media import source_file
    from .transcript import load_words

    mc = cfg["music"]
    if mc["detector"] == "off":
        print("music check off ([music] detector = \"off\")")
        return None
    if mc["detector"] != "tagger":
        raise ClipperError(f"[music] detector must be \"tagger\" or \"off\", not {mc['detector']!r}")
    for k in ALLOWED:
        if mc[k] not in ALLOWED[k]:
            raise ClipperError(f"[music] {k} must be one of {', '.join(ALLOWED[k])}, not {mc[k]!r}")
    wins = windows(picked(stream_dir, cfg), mc["pad_s"])
    if not wins:
        print("nothing picked yet (no segments or picks): no music check")
        return None
    path, sdir = music_json(stream_dir), stem_dir(stream_dir)
    old = jsonstate.read(path, {}) or {}
    cache = jsonstate.read(sdir / "scores.json", {}) or {}
    src_id = source_id(stream_dir)
    # Scores and stems hold for the source they were read from: a re-download or a --fixup that
    # replaces it reads again. With the source pruned, what's cached is all there is, and stands.
    fresh = (not force and cache.get("windows") == wins and cache.get("model") == MODEL
             and same_source(cache.get("source"), src_id))
    reuse_stems = not force and same_source(old.get("source"), src_id)
    secs = sum(b - a for a, b in wins)
    words = load_words(stream_dir) if (stream_dir / "words.jsonl").exists() else []
    if dry_run:
        if fresh:
            found = found_runs(wins, cache["parts"], cache["hop_s"], mc)
            matches = match_runs(stream_dir, found, cfg, src_id, cached_only=True)
            spans = keep_hand(spans_from(wins, cache["parts"], cache["hop_s"], words, mc, matches),
                              old.get("spans", []))
            keep_stems(spans, old.get("spans", []), sdir, reuse=reuse_stems)
            split = sum(s["end_s"] - s["start_s"] + 2 * SPLIT_PAD_S for s in to_split(spans, mc))
            what = "scores cached, no tagger call" + (f"; split {length(split)}: {estimate(mc, 0, split)}"
                                                      if split else "; nothing to split")
        else:
            what = f"tagger: {estimate(mc, secs, 0)}" + (
                "; then Demucs on what gets erased or replaced" if mc["separator"] == "demucs" else "")
        if mc["matcher"] == "local" and (n := len(songs_refs(cfg))):
            what += f"; matched against {n} songs' references on this CPU (no cost)"
        print(f"{len(wins)} windows, {length(secs)} of picked audio; {what}")
        return None
    src = None if fresh else source_file(stream_dir)
    modal_cost = None
    if not fresh:
        print(f"tagging {len(wins)} windows, {length(secs)} ({estimate(mc, secs, 0)})", flush=True)
        if mc["run_on"] == "modal":
            tagged = tag_modal(src, wins, mc, cfg["paths"]["modal_runs"], stream_dir.name)
            modal_cost = tagged.get("modal")
        else:
            tagged = tag_local(src, wins)
        cache = {"model": MODEL, "windows": wins, "hop_s": tagged["hop_s"], "parts": tagged["parts"],
                 "where": tagged["where"], "source": src_id, "at": now_iso()}
        sdir.mkdir(exist_ok=True)
        jsonstate.write(sdir / "scores.json", cache, indent=None)
    matches = match_runs(stream_dir, found_runs(wins, cache["parts"], cache["hop_s"], mc), cfg, src_id)
    found = spans_from(wins, cache["parts"], cache["hop_s"], words, mc, matches)
    split_cost, split_done = None, []
    # Hand edits saved while the models ran must not be lost: the spans are built from the hand
    # spans read last, and written only if music.json still has those (checked under its lock).
    # Otherwise again with the new ones: the scores are cached and stems split so far are kept.
    for _ in range(3):
        old_spans = json_copy(old.get("spans") or [])   # keep_hand gives a hand span an id: compare the file's
        hand_read = json_copy(_hand(old_spans))
        spans = keep_hand(json_copy(found), old_spans)
        keep_stems(spans, old_spans, sdir, reuse=reuse_stems)
        keep_stems(spans, split_done, sdir)   # this run's own splits, from another try
        if to_split(spans, mc):
            cost = split_spans(src or source_file(stream_dir), spans, sdir, mc, cfg["paths"]["modal_runs"],
                               stream_dir.name)
            split_cost = _add_cost(split_cost, cost)
            split_done = [s for s in spans if s.get("stems")]
        data = {"version": VERSION, "detector": mc["detector"], "model": MODEL, "windows": wins, "source": src_id,
                "settings": {k: mc[k] for k in ("strip", "under_talk", "music_only", "mute_max_s", "claimed",
                                                "matcher", "match_min", "allow", *SETTING_KEYS)},
                "spans": spans, "at": now_iso(),
                **({"modal": {"tag": modal_cost, "split": split_cost}} if modal_cost or split_cost else {})}
        with jsonstate.update(path, {}) as cur:
            if _hand(cur.get("spans")) == hand_read:
                cur.clear()
                cur.update(data)
                break
            old = json_copy(cur)
    else:
        raise ClipperError(f"{stream_dir.name}: music.json kept changing by hand while this ran; run it again")
    prune_stems(sdir, data["spans"])
    print(report(data))
    return data


def prune_stems(sdir: Path, spans: list[dict], min_age_s: float = 3600) -> None:
    """Delete the stems no span names any more (a span whose bounds moved was split again under a
    new name). Only those an hour old: another run's fresh splits aren't in music.json yet."""
    keep = {n for s in spans for n in ((s.get("stems") or {}).get("voice"), (s.get("stems") or {}).get("music")) if n}
    now = time.time()
    for f in [*sdir.glob("*.voice.flac"), *sdir.glob("*.music.flac")]:
        try:
            if f.name not in keep and now - f.stat().st_mtime > min_age_s:
                f.unlink()
        except OSError:   # gone meanwhile, or the share is busy: the next run tries again
            pass


def json_copy(x):
    return json.loads(json.dumps(x))


def _add_cost(a: dict | None, b: dict | None) -> dict | None:
    """Two split calls' Modal costs as one (a second try splits only what the first didn't)."""
    if not a or not b:
        return a or b
    return {**b, **{k: round(a[k] + b[k], 4) for k in a if isinstance(a.get(k), (int, float))
                    and isinstance(b.get(k), (int, float))}}


def report(data: dict) -> str:
    spans = data["spans"]
    if not spans:
        return "no music found in what goes out"
    total = sum(s["end_s"] - s["start_s"] for s in spans)
    by_fix: dict[str, int] = {}
    for s in spans:
        by_fix[s["fix"]] = by_fix.get(s["fix"], 0) + 1
    lines = [f"{len(spans)} music stretches, {total / 60:.1f} min: "
             + ", ".join(f"{n} {k}" for k, n in sorted(by_fix.items()))]
    lines += [f"  {clock(s['start_s'])}-{clock(s['end_s'])} {s['label']} -> {s['fix']}"
              + (" (check by ear)" if s.get("review") else "") + _unsplit(s) for s in spans[:20]]
    if len(spans) > 20:
        lines.append(f"  +{len(spans) - 20} more in music.json")
    if any(_unsplit(s) for s in spans[20:]):
        lines.append("  more erase/replace stretches have no stems: they need [music] separator = \"demucs\"")
    return "\n".join(lines)


def _unsplit(s: dict) -> str:
    """What's missing for a stretch set (by hand) to erase or replace that has no stems: only
    [music] separator = "none" leaves one unsplit (a failed split stops the run)."""
    if s["fix"] in ("erase", "replace") and not s.get("stems"):
        return " (no stems: needs [music] separator = \"demucs\")"
    return ""


# ---------- by hand, from the war room's Music list (step 5) ----------

def set_fixes(stream_dir: Path, fixes: dict, who: str, heard: set[str] = frozenset()) -> list[dict]:
    """Fixes chosen by hand for spans music.json has ({span id: fix}): each becomes a hand span
    (state "hand"), so it wins over [music] strip and survives reruns. Returns what changed,
    [{id, start_s, end_s, label, was, fix}]; a span already on that fix is left as it is, except
    one in heard (Keep, I listened): kept by hand from now on, so the review check's warning
    goes, with nothing to cut again."""
    if not isinstance(fixes, dict) or not fixes:
        raise ClipperError("no music fixes to set")
    bad = sorted(f"{k}={v!r}" for k, v in fixes.items() if v not in FIXES)
    if bad:
        raise ClipperError(f"not a music fix: {', '.join(bad)} (one of {', '.join(FIXES)})")
    path = music_json(stream_dir)
    if not path.exists():
        raise ClipperError(f"{stream_dir.name} has no music.json: the music check hasn't run on it")
    out = []
    with jsonstate.update(path, {}) as data:   # nothing is written if this raises
        spans = {_sid(s): s for s in data.get("spans") or [] if isinstance(s, dict)}
        gone = sorted(k for k in fixes if k not in spans)
        if gone:
            raise ClipperError(f"{stream_dir.name}: no music span {', '.join(gone)} any more "
                               "(the check ran again since the page loaded): reload and try again")
        for sid, fix in fixes.items():
            s = spans[sid]
            if s.get("fix") == fix:
                if sid in heard and s.get("state") != "hand":
                    s.update(id=sid, state="hand", who=who, why=f"keep: listened to by {who}", review=False)
                continue
            was = s.get("fix")
            s.update(id=sid, state="hand", fix=fix, who=who, why=f"{fix}: set by hand ({who}; was {was})",
                     review=False)
            out.append({"id": sid, "start_s": s["start_s"], "end_s": s["end_s"],
                        "label": s.get("label") or "music", "was": was, "fix": fix})
    return out


def change_line(changes: list[dict]) -> str:
    """The changes as one line, for Kitsu, Discord and the retake record:
    `kept 0:42-1:10 "Free Bird" under talk; cut 1:55-2:03 music only`."""
    verb = {"keep": "kept", "erase": "erased", "mute": "muted", "cut": "cut", "replace": "replaced"}
    return "; ".join(f"{verb.get(c['fix'], c['fix'])} {clock(c['start_s'])}-{clock(c['end_s'])} {c['label']} "
                     + (f"(was {c['was']})" if c["was"] != c["fix"] else "(cut again)") for c in changes)


def item_rows(spans: list[dict], side: dict) -> list[dict]:
    """music.json's spans over one item, for the war room's Music list: each with where it plays
    in the item (at, until; seconds into its file) and what its cut applied. side: the item's
    cut sidecar (in_s/out_s for a clip or Short, start_s/end_s and cut_start_s for a segment, and
    "music", the fixes its cut applied). A span whose fix differs from what the cut applied is
    pending: saved, not re-cut yet. A compilation's sidecar has no window: its segments have
    the lists."""
    start = side.get("cut_start_s", side.get("in_s", side.get("start_s")))
    end = side.get("out_s", side.get("end_s"))
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return []
    # A tightened Short plays without its pauses: a span it doesn't list is placed through them.
    pauses = (side.get("tightened") or {}).get("pauses") or []
    if pauses:
        from .tighten import Timeline

        tl = Timeline(pauses, end - start)
    else:
        tl = None
    cut = {m["id"]: m for m in side.get("music") or [] if isinstance(m, dict) and m.get("id")}
    out = []
    for s in spans:
        if not isinstance(s, dict):
            continue
        sid, m = _sid(s), s.get("match") or None
        done = cut.get(sid)
        # as the cut has it (Fixes._over): any overlap it could apply, or one it lists
        if not done and min(end, s["end_s"]) - max(start, s["start_s"]) < 0.01:
            continue
        # A Short's own times (it may drop stretches before this one) when its cut listed it.
        at = done["start_s"] if done else round(max(s["start_s"], start) - start, 3)
        until = done["end_s"] if done else round(min(s["end_s"], end) - start, 3)
        if tl and not done:
            at, until = tl(at), tl(until)
            if until <= at:   # wholly in a pause: not in the Short
                continue
        out.append({"id": sid, "start_s": s["start_s"], "end_s": s["end_s"], "at": at, "until": until,
                    "src_at": round(max(s["start_s"], start), 3),   # the stream's time at `at`
                    "label": s.get("label") or "music", "song": song_name(m) if m else "",
                    "claimed": any(x.get("claimed") for x in [m, *(m.get("also") or [])]) if m else False,
                    "under_talk": bool((s.get("music") or {}).get("under_talk")),
                    "fix": s.get("fix"), "why": s.get("why") or "", "hand": s.get("state") == "hand",
                    "applied": done["applied"] if done else "keep",
                    "pending": (done["fix"] if done else "keep") != s.get("fix")})
    return out


def comp_rows(spans: list[dict], comp_side: dict, part_sides: list[dict]) -> list[dict]:
    """item_rows for a compilation: it joins its segments' files, so each part's rows (from
    that segment's sidecar, which has the fixes its cut applied) are moved to where the part
    starts in it. comp_side["parts"]: [file start, end, offset] per part, in stream time
    (cut.part_offsets); part_sides: the segments' sidecars, in the same order."""
    out: dict[str, dict] = {}
    for (a, b, off), side in zip(comp_side.get("parts") or [], part_sides, strict=False):
        for r in item_rows(spans, {"cut_start_s": a, "end_s": b, "music": (side or {}).get("music")}):
            if r["at"] >= b - a:   # in the part's file past where the join stops (its outpoint)
                continue
            r = {**r, "at": round(r["at"] + off, 3), "until": round(min(r["until"], b - a) + off, 3)}
            if r["id"] in out:   # a stretch over two parts: one row
                out[r["id"]]["until"] = max(out[r["id"]]["until"], r["until"])
                out[r["id"]]["pending"] |= r["pending"]
                if r["applied"] == "keep":   # left in in one part: it can be heard in the join
                    out[r["id"]]["applied"] = "keep"
            else:
                out[r["id"]] = r
    return sorted(out.values(), key=lambda r: r["at"])


def spans_of(sdir: Path) -> list[dict]:
    """music.json's spans; [] without one."""
    path = music_json(sdir)
    if not path.exists():
        return []
    return [s for s in (jsonstate.read_or(path, {}) or {}).get("spans") or [] if isinstance(s, dict)]


def item_music(sdir: Path, described: dict, spans: list[dict] | None = None) -> dict[str, list[dict]]:
    """{item key: its Music list rows} (item_rows, comp_rows) for a stream's described items
    (actions.describe: each with its cut "file"); {} without a music.json. spans: music.json's,
    when the caller has them."""
    spans = spans_of(sdir) if spans is None else spans
    if not spans:
        return {}
    out, seg_files = {}, None
    for key, r in described.items():
        f = r.get("file")
        side = jsonstate.read_or(Path(f).with_suffix(".json"), {}) if f else {}
        side = side if isinstance(side, dict) else {}
        if isinstance(side.get("part_music"), list):   # a compilation: the fixes of the files it joined, as joined (#306)
            rows = comp_rows(spans, side, [{"music": m} for m in side["part_music"]])
        elif side.get("part_files"):   # cut before part_music: through the files it joined
            parts = [jsonstate.read_or((sdir / f).with_suffix(".json"), {}) or {} for f in side["part_files"]]
            rows = comp_rows(spans, side, parts)
        elif side.get("parts"):   # one cut before part_files: through its segments' files
            if seg_files is None:
                seg_files = {s["id"]: s["file"] for s in
                             (jsonstate.read_or(sdir / "segments.json", {}) or {}).get("segments", [])}
            parts = [jsonstate.read_or((sdir / "segments" / seg_files.get(i, "")).with_suffix(".json"), {}) or {}
                     if seg_files.get(i) else {} for i in side.get("segments") or []]
            rows = comp_rows(spans, side, parts)
        else:
            rows = item_rows(spans, side)
        if rows:
            out[key] = rows
    return out


def findings(rows: list[dict], spans: list[dict], mc: dict) -> list[tuple[str, str]]:
    """The review check's music kind (#396 step 6) for one item's rows (item_rows), as its file
    has them (what the cut applied): a known song left in and not cleared ([music] allow) is
    BAD, and holds the upload with [music] block_upload; unidentified music left in over
    [music] warn_s is a WARN, unless someone set it to keep by hand (a hand erase not cut yet
    still warns). [(level, text)]."""
    from .checkup import BAD, WARN
    from .songs import allowed

    by = {_sid(s): s for s in spans}
    out = []
    for r in rows:
        if r.get("applied", "keep") != "keep":
            continue
        where = f"{clock(r['at'])}-{clock(r['until'])}"
        later = "; a fix is saved, not cut yet" if r.get("pending") else ""
        if r.get("song"):
            if allowed((by.get(r["id"]) or {}).get("match"), mc["allow"]):
                continue
            out.append((BAD, f"{where} {r['song']} left in" + (" (claimed before)" if r.get("claimed") else "")
                        + later))
        elif not (r.get("hand") and r.get("fix") == "keep") and r["until"] - r["at"] > mc["warn_s"]:
            out.append((WARN, f"{where} music left in, not a known song{later}"))
    return out


def held_songs(sdir: Path, mc: dict, files: dict[str, Path]) -> dict[str, str]:
    """{item key: why it's held} for the items whose file has a known song left in (findings'
    BAD), with [music] block_upload; {} without it. files: {key: the item's cut file}."""
    from .checkup import BAD

    if not mc["block_upload"] or not files:
        return {}
    path = music_json(sdir)
    try:   # not read_or: a music.json that can't be read holds everything, not nothing
        data = jsonstate.read(path, {}) if path.exists() else {}
    except (OSError, ValueError):
        return {k: "music.json can't be read; [music] block_upload" for k in files}
    spans = [s for s in (data.get("spans") if isinstance(data, dict) else None) or [] if isinstance(s, dict)]
    if not spans:
        return {}
    out = {}
    for key, rows in item_music(sdir, {k: {"file": f} for k, f in files.items()}, spans).items():
        bad = [t for level, t in findings(rows, spans, mc) if level == BAD]
        if bad:
            out[key] = bad[0] + (f" (+{len(bad) - 1} more)" if len(bad) > 1 else "") + "; [music] block_upload"
    return out


DONE_VERB = {"erase": "erased", "mute": "muted", "cut": "cut", "replace": "replaced", "keep": "left in"}


def summary(rows: list[dict]) -> str:
    """An item's music in one line, for its Discord card and the war room:
    `2 music stretches erased; 1 song: "Free Bird (Edit)", Lynyrd Skynyrd`. "" for none."""
    if not rows:
        return ""
    n = len(rows)
    by: dict[str, int] = {}
    for r in rows:
        by[r.get("applied") or "keep"] = by.get(r.get("applied") or "keep", 0) + 1
    what = f"{n} music stretch{'es' if n != 1 else ''}"
    if len(by) == 1:
        what += f" {DONE_VERB.get(next(iter(by)), next(iter(by)))}"
    else:
        what += " (" + ", ".join(f"{c} {DONE_VERB.get(k, k)}" for k, c in
                                 sorted(by.items(), key=lambda kv: list(DONE_VERB).index(kv[0])
                                        if kv[0] in DONE_VERB else 9)) + ")"
    songs = list(dict.fromkeys(r["song"] for r in rows if r.get("song")))
    if songs:
        what += f"; {len(songs)} song{'s' if len(songs) != 1 else ''}: " + ", ".join(songs[:3]) + (
            f" and {len(songs) - 3} more" if len(songs) > 3 else "")
    if p := sum(1 for r in rows if r.get("pending")):
        what += f"; {p} change{'s' if p != 1 else ''} not cut yet"
    return what


def deploy() -> None:
    """Deploy (or update) the Modal app in clippa/modal_music.py."""
    import sys

    from . import modal_music

    media.run([sys.executable, "-m", "modal", "deploy", modal_music.__file__], "deploy the music app", tool="modal",
              env={**os.environ, "PYTHONIOENCODING": "utf-8"})

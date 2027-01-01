"""Vertical Shorts: each Pass B pick's short window as a 1080x1920 video.

Usage:
    clippa shorts <stream> [--items t33,w19] [--layout watch] [--force] [--rescene] [--check]

For every pick in candidates.json (pass_b) this renders shorts/v<NN>_<id>_<slug>.mp4:
  1. the clip's window (in_s..out_s; [shorts] window = "short" uses scoring's 15-60 s
     short_in_s..short_out_s instead), widened by whole transcript lines to at least min_s
     (two lines of setup before for each line after, inside the clip's topic segment),
     at most max_s; the short window also ends on a sentence end or an end_pause_s pause;
     snapped to word gaps with pad_s of room, cut with [bleep] applied;
  2. a layout: a stack of panels, each a crop of the source frame scaled to the full
     width, e.g. the video being watched on top and the webcams under it. Layouts are
     per show ([shows.<key>.shorts.layouts]). One vision call labels a frame every
     scene_step_s; where the stream cuts to another scene the Short switches layout at
     the cut (placed on the frame with the highest ffmpeg scene score). Or set one layout
     for the whole Short: --layout, the Kitsu "Layout" column, or "layout" in shorts.json;
  3. burned-in captions from words.jsonl, a few words at a time with the spoken word
     highlighted, masked like every other caption ([bleep]);
  4. audio normalized to [shorts] lufs (two-pass loudnorm) with short fades.
Writes shorts.json (per-Short state: window, layout, how it was chosen) and an upload
metadata draft per Short in metadata/shorts/ (the clip's draft plus #Shorts), and a 9:16
tabloid cover beside each new Short from its clip's thumbnail choice (thumbs.shorts_only;
`clippa thumbs` redraws them too). Unchanged Shorts, and Shorts already uploaded
(schedule.json), are skipped unless --force.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import re
import statistics
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from itertools import pairwise
from pathlib import Path

from . import atomic, jsonstate, media, music, tighten
from .bleep import Bleeper
from .config import DEFAULTS, for_stream
from .cut import encode_args, ffmpeg_cut, keyframe_before
from .errors import ClipperError
from .llm import Claude
from .media import source_file
from .prompts import Prompts
from .segments import slug
from .states import numbered_picks
from .transcript import load_words, outside_voice_s

CENTER = {"description": "anything else: the middle of the frame",
          "panels": [{"src": [0.0, 0.0, 1.0, 1.0]}], "caption_y": 0.72}


# ---------- window ----------

def snap_window(words: list[dict], a: float, b: float, pad: float) -> tuple[float, float]:
    """Move a..b out to word gaps: start pad before the first word that ends after a, end
    pad after the last word that starts before b, never into a neighbouring word."""
    inside = [i for i, w in enumerate(words) if w["end"] > a and w["start"] < b]
    if not inside:
        return a, b
    i, j = inside[0], inside[-1]
    start = words[i]["start"] - pad
    if i > 0:
        start = max(start, (words[i - 1]["end"] + words[i]["start"]) / 2)
    end = words[j]["end"] + pad
    if j + 1 < len(words):
        end = min(end, (words[j]["end"] + words[j + 1]["start"]) / 2)
    return max(0.0, round(start, 3)), round(end, 3)


def grow_window(words: list[dict], a: float, b: float, min_s: float, max_s: float,
                lo: float, hi: float) -> tuple[float, float]:
    """Widen a..b to at least min_s by whole transcript lines (WhisperX segments): two
    earlier lines (setup) for each later one, never past lo..hi or longer than max_s."""
    spans: dict[int, list[float]] = {}
    for w in words:
        s = spans.setdefault(w["seg"], [w["start"], w["end"]])
        s[0], s[1] = min(s[0], w["start"]), max(s[1], w["end"])
    lines = sorted(tuple(v) for v in spans.values())
    before = [s for s in lines if s[1] <= a + 0.05 and s[0] >= lo][::-1]  # nearest first
    after = [s for s in lines if s[0] >= b - 0.05 and s[1] <= hi]
    turn = 0
    while b - a < min_s and (before or after):
        take_before = before and (turn % 3 != 2 or not after)
        s = before[0] if take_before else after[0]
        na, nb = (s[0], b) if take_before else (a, s[1])
        if nb - na > max_s:
            (before if take_before else after).clear()
            continue
        a, b = na, nb
        (before if take_before else after).pop(0)
        turn += 1
    return a, b


SENTENCE_END = re.compile(r"[.!?…][\"')\]]*$")


def end_on_sentence(words: list[dict], a: float, b: float, min_s: float, max_s: float,
                    hi: float, pause_s: float) -> float:
    """Move the end b to a sentence end (a word ending in . ! ?) or a pause of pause_s
    after a word: forward to the first one that keeps a..b within max_s and hi, else back
    to the last one that leaves at least min_s. Unchanged if neither exists."""
    def ends(k: int) -> bool:
        return bool(SENTENCE_END.search(words[k]["word"].strip())) or (
            k + 1 < len(words) and words[k + 1]["start"] - words[k]["end"] >= pause_s)

    last = [k for k, w in enumerate(words) if a < w["end"] and w["start"] < b]
    if not last:
        return b
    j = last[-1]
    if words[j]["end"] - a <= max_s and ends(j):
        return b
    for k in range(j + 1, len(words)):
        if words[k]["end"] - a > max_s or words[k]["end"] > hi:
            break
        if ends(k):
            return words[k]["end"]
    for k in range(j, -1, -1):
        if words[k]["end"] - a < min_s:
            break
        if words[k]["end"] - a <= max_s and ends(k):
            return words[k]["end"]
    return b


def short_window(c: dict, sc: dict, words: list[dict], segs: list[dict],
                 end_of_stream: float) -> tuple[float, float]:
    """A pick's Short window (step 1 above): its clip or short window, grown inside its
    topic segment, ended on a sentence, snapped to word gaps, at most max_s."""
    if sc["window"] == "short":
        a, b = c.get("short_in_s", c["in_s"]), c.get("short_out_s", c["out_s"])
    else:
        a, b = c["in_s"], c["out_s"]
    topic = next((s for s in segs if s["start_s"] <= c["in_s"] < s["end_s"]), None)
    lo, hi = (topic["start_s"], topic["end_s"]) if topic else (0.0, end_of_stream)
    a, b = grow_window(words, a, b, sc["min_s"], sc["max_s"] - 2 * sc["pad_s"],
                       min(lo, a), max(hi, b))
    if sc["window"] == "short" and sc["end_pause_s"] > 0:  # don't stop mid-sentence
        b = end_on_sentence(words, a, b, sc["min_s"], sc["max_s"] - 2 * sc["pad_s"],
                            max(hi, b), sc["end_pause_s"])
    a, b = snap_window(words, a, b, sc["pad_s"])
    return a, min(b, a + sc["max_s"])


def windows_of(stream_dir: Path, cfg: dict) -> list[tuple[float, float]]:
    """Every pick's Short window as `run` resolves it (short_window, or a retake's saved
    window_override): the stream time the Shorts publish, for the music check (#396)."""
    cfg = for_stream(cfg, stream_dir)
    sc = cfg["shorts"]
    cand = stream_dir / "candidates.json"
    if not cand.exists():
        return []
    cands = jsonstate.load(cand)
    segs = []
    if (stream_dir / "segments.json").exists():
        segs = jsonstate.load(stream_dir / "segments.json")["segments"]
    end_of_stream = (jsonstate.read(stream_dir / "meta.json", {}) or {}).get("duration_s") or float("inf")
    words = load_words(stream_dir) if (stream_dir / "words.jsonl").exists() else []
    state = jsonstate.read(stream_dir / "shorts.json", {}) or {}
    by_id = {r["id"]: r for r in cands.get("pass_a", [])}
    out = []
    for i, p in numbered_picks((cands.get("pass_b") or {}).get("picks", [])):
        c = by_id.get(p["id"])
        if not c or "in_s" not in c:
            continue
        a, b = short_window(c, sc, words, segs, end_of_stream)
        if override := (state.get(f"v{i:02d}_{p['id']}") or {}).get("window_override"):
            a, b = override
        out.append((a, b))
    return out


# ---------- layout ----------

def layouts_of(sc: dict) -> dict[str, dict]:
    out = dict(sc.get("layouts") or {})
    out.setdefault("center", CENTER)
    return out


def pickable(layouts: dict) -> dict[str, dict]:
    """The layouts scene detection may choose. pick = false marks another way of showing a
    scene that already has a layout (Kino's watch_hosts: the watch scene's cams only), so
    it would only compete with that one; it is chosen by hand (--layout, Kitsu, a retake)."""
    return {n: lay for n, lay in layouts.items() if lay.get("pick", True)}


def panel_heights(layout: dict, out_h: int) -> list[int]:
    """Each panel's height in the rendered Short, top to bottom. Panels without an "h" share
    what's left of out_h."""
    panels = layout["panels"]
    fixed = sum(p.get("h", 0) for p in panels)
    free = [p for p in panels if not p.get("h")]
    rest = (out_h - fixed) // max(1, len(free))
    heights = [p.get("h") or rest for p in panels]
    if free and rest > 0:   # the floor division's remainder goes to the last free panel
        last = max(i for i, p in enumerate(panels) if not p.get("h"))
        heights[last] += out_h - fixed - rest * len(free)
    if sum(heights) != out_h:
        raise ClipperError(f"layout panels add up to {sum(heights)} px, not {out_h}")
    # Even heights, the last panel taking the difference: vstack of odd-height 4:2:0
    # panels writes a chroma row past its frame (ffmpeg 7.1 aborts, malloc corrupted).
    heights = [h // 2 * 2 for h in heights[:-1]]
    heights.append(out_h - sum(heights))
    return heights


def panel_crops(layout: dict, W: int, H: int, out_w: int, out_h: int,
                faces: dict[int, tuple[float, float]] | None = None) -> list[tuple]:
    """(x, y, w, h, panel_h) per panel: the panel's src box (fractions of the frame),
    cut down to the aspect of its slot (out_w x panel_h) around its focus point. Panels
    without an "h" share what's left of out_h. faces: panel index -> where the face sits
    in that panel's box (0-1 of the box, from face_centers); the window is centred on it."""
    panels = layout["panels"]
    heights = panel_heights(layout, out_h)
    crops = []
    for i, (p, ph) in enumerate(zip(panels, heights)):
        x, y, w, h = (p["src"][0] * W, p["src"][1] * H, p["src"][2] * W, p["src"][3] * H)
        focus = p.get("focus", [0.5, 0.5])
        fx, fy = focus if isinstance(focus, list) else (0.5, 0.5)
        face = (faces or {}).get(i)
        aspect = out_w / ph
        if w / h > aspect:  # too wide: keep the height, narrow around the focus
            nw = h * aspect
            if face:  # the window centred on the face, kept inside the box
                fx = min(max((face[0] * w - nw / 2) / max(w - nw, 1e-9), 0.0), 1.0)
            x += (w - nw) * fx
            w = nw
        else:
            nh = w / aspect
            if face:
                fy = min(max((face[1] * h - nh / 2) / max(h - nh, 1e-9), 0.0), 1.0)
            y += (h - nh) * fy
            h = nh
        even = lambda v: int(v) // 2 * 2
        crops.append((even(x), even(y), even(w), even(h), ph))
    return crops


def wants_faces(layouts: dict) -> bool:
    return any(p.get("focus") == "face" for lay in layouts.values() for p in lay.get("panels", []))


def face_centers(layout: dict, faces: list[dict], a: float, b: float) -> dict[int, tuple[float, float]]:
    """Panel index -> the median centre (0-1 of the panel's box) of the faces found in that
    box during a..b of stream time, for panels with focus = "face". A face elsewhere
    in the frame (the video being watched) doesn't count. Nothing in the window (the
    streamer stepped out, a still) falls back to the whole stream: where they usually sit.
    faces: faces.json "faces" (box = [x, y, w, h] as fractions of the frame)."""
    out = {}
    for i, p in enumerate(layout["panels"]):
        if p.get("focus") != "face":
            continue
        bx, by, bw, bh = p["src"]
        inside = [((f["box"][0] + f["box"][2] / 2 - bx) / bw, (f["box"][1] + f["box"][3] / 2 - by) / bh, f["t"])
                  for f in faces]
        inside = [(x, y, t) for x, y, t in inside if 0 <= x <= 1 and 0 <= y <= 1]
        here = [(x, y) for x, y, t in inside if a <= t < b] or [(x, y) for x, y, _ in inside]
        if here:
            mid = statistics.median
            out[i] = (round(mid([x for x, _ in here]), 2), round(mid([y for _, y in here]), 2))
    return out


def scene_faces(layouts: dict, scenes: list[list], faces: list[dict] | None, a: float) -> list[dict]:
    """Per scene of a Short starting at a (stream time), the face centres of its layout's
    face panels (face_centers), or {} when the stream has no faces.json."""
    return [face_centers(layouts[n], faces, a + s, a + e) if faces else {} for s, e, n in scenes]


def sample_frames(src: Path, a: float, dur: float, step: float, out_dir: Path) -> list[tuple[float, Path]]:
    """A small frame every step seconds of src[a, a+dur], in an empty folder: (time in the Short, jpg)."""
    media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{a:.3f}",
               "-t", f"{dur:.3f}",
               "-protocol_whitelist", "file", "-i", str(src), "-vf", f"fps=1/{step},scale=768:-2",
               "-q:v", "5", str(out_dir / "f%03d.jpg")], f"read frames of {src.name}")
    frames = sorted(out_dir.glob("f*.jpg"))
    return [(k * step, f) for k, f in enumerate(frames)]


def label_frames(claude: Claude, prompts: Prompts, sc: dict, layouts: dict,
                 frames: list[tuple[float, Path]]) -> list[str] | None:
    """One layout name per frame, scene_batch frames per vision call (with 25-45 frames in
    one call the labels drifted from run to run), or None if a batch doesn't come back."""
    n = max(1, sc["scene_batch"])
    labels: list[str] = []
    for k in range(0, len(frames), n):
        got = label_batch(claude, prompts, sc, layouts, frames[k:k + n])
        if got is None:
            return None
        labels += got
    return labels


def label_batch(claude: Claude, prompts: Prompts, sc: dict, layouts: dict,
                frames: list[tuple[float, Path]]) -> list[str] | None:
    """prompts: version set to [shorts] layout_prompt_version (prompts/shorts_layout_<v>.md)."""
    import base64

    names = list(layouts)
    # With a screenshot of every real layout, "center" (anything else) only invited
    # mistakes: a zoomed or busy screen box got called center.
    if all(layouts[n].get("example") for n in names if n != "center") and len(names) > 2:
        names = [n for n in names if n != "center"]
    prompts.vars["layouts"] = "\n".join(f"- {n}: {layouts[n].get('description', '')}" for n in names)
    system = prompts.get("shorts_layout").rstrip()
    # A screenshot per layout ("example") anchors the labels: without them the model
    # judged by what played in the screen box (a zoomed-in face read as "center").
    content = []
    for n in names:
        ex = layouts[n].get("example")
        if ex and Path(ex).exists():
            content += [{"type": "text", "text": f"Reference screenshot of layout {n}:"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(Path(ex).read_bytes()).decode()}}]
    if content:
        content.append({"type": "text", "text": "Now the frames to label:"})
    for i, (t, f) in enumerate(frames, 1):
        content += [{"type": "text", "text": f"Frame f{i:02d} ({t:.0f} s):"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.b64encode(f.read_bytes()).decode()}}]
    # One required key per frame: a free-length list came back short or long ~40% of the time.
    keys = [f"f{i:02d}" for i in range(1, len(frames) + 1)]
    schema = {"type": "object", "additionalProperties": False, "required": keys,
              "properties": {k: {"type": "string", "enum": names} for k in keys}}
    out, _ = claude.json_call(sc["layout_model"], system, content, schema, sc["layout_effort"])
    labels = [(out or {}).get(k) for k in keys]
    return labels if all(labels) else None


def scene_runs(labels: list[str], step: float, min_scene: float) -> list[list]:
    """Runs of equal labels as [first frame, last frame, name]; a run between two others
    that is shorter than min_scene is folded into its longer neighbour until none is
    left (one stray frame can't flip the layout)."""
    runs: list[list] = []
    for i, n in enumerate(labels):
        if runs and runs[-1][2] == n:
            runs[-1][1] = i
        else:
            runs.append([i, i, n])
    while len(runs) > 2:
        # Only runs between two others fold: a short run at the start or end is a scene
        # the window just catches the edge of (a stream cut 4 s in still needs its crop).
        k = min(range(1, len(runs) - 1), key=lambda j: runs[j][1] - runs[j][0])
        if (runs[k][1] - runs[k][0] + 1) * step >= min_scene:
            break
        nbrs = [j for j in (k - 1, k + 1) if 0 <= j < len(runs)]
        into = max(nbrs, key=lambda j: runs[j][1] - runs[j][0])
        runs[into][0], runs[into][1] = min(runs[into][0], runs[k][0]), max(runs[into][1], runs[k][1])
        del runs[k]
        merged: list[list] = []
        for r in runs:  # neighbours that now share a name become one run
            if merged and merged[-1][2] == r[2]:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        runs = merged
    return runs


def find_cut(src: Path, a: float, t0: float, t1: float, fps: int = 20) -> float:
    """The scene change between t0 and t1 (times in the Short). Stream scene switches are
    often animated (slides, fades), so frame-to-frame scores stay low; instead each frame,
    as a tiny grey thumbnail, is compared with the first and the last: the cut is the
    first frame that looks more like the new scene than the old one, for good."""
    w, h = 64, 36
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{a + t0:.3f}",
                          "-t", f"{t1 - t0:.3f}", "-protocol_whitelist", "file", "-i", str(src), "-an", "-vf",
                          f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                         capture_output=True, check=False).stdout
    frames = [raw[k:k + w * h] for k in range(0, len(raw) - w * h + 1, w * h)]
    if len(frames) < 3:
        return round((t0 + t1) / 2, 3)
    first, last = frames[0], frames[-1]
    dist = lambda x, y: sum(abs(p - q) for p, q in zip(x, y, strict=True))
    newer = [dist(f, last) < dist(f, first) for f in frames]
    k = next((k for k in range(len(newer)) if all(newer[k:])), len(newer) - 1)
    return round(min(t1, t0 + k / fps), 3)


def detect_scenes(need_claude, prompts: Prompts, sc: dict, layouts: dict, src: Path, a: float,
                  dur: float) -> tuple[list[list] | None, str]:
    """([start, end, layout] stretches covering 0..dur, or None if labelling failed; how).
    A vision model labels a frame every scene_step_s, with the show's reference
    screenshots (layouts/<show>/<layout>.jpg) as anchors. Matching frames to those
    screenshots by pixels was tried and failed: a bright page or a webcam filling the
    screen box looked like the other layout."""
    step = sc["scene_step_s"]
    with tempfile.TemporaryDirectory(prefix="clippa-frames-") as own:   # two renders of a Short each have theirs
        frames = sample_frames(src, a, dur, step, Path(own))
        labels = label_frames(need_claude(), prompts, sc, layouts, frames) if frames else None
    how = "model"
    if not labels:
        return None, how
    runs = scene_runs(labels, step, sc["min_scene_s"])
    times = [k * step for k in range(len(labels))]
    scenes, start = [], 0.0
    for prev, nxt in pairwise(runs):
        cut = find_cut(src, a, times[prev[1]], times[nxt[0]])
        scenes.append([start, cut, prev[2]])
        start = cut
    scenes.append([start, round(dur, 3), runs[-1][2]])
    return scenes, how


def example_dir(cfg: dict) -> Path:
    """Reference screenshots of this show's layouts: <paths.layouts>/<show>/<layout>.jpg."""
    return cfg["paths"]["layouts"] / ((cfg.get("show") or {}).get("key") or "default")


def with_examples(layouts: dict, cfg: dict) -> dict:
    d = example_dir(cfg)
    return {n: {**lay, "example": str(d / f"{n}.jpg")}
            if not lay.get("example") and (d / f"{n}.jpg").exists() else lay
            for n, lay in layouts.items()}


def save_example(stream_dir: Path, cfg: dict, name: str, at: float) -> Path:
    """The source frame at `at` s as the reference screenshot of layout `name`."""
    cfg = for_stream(cfg, stream_dir)
    if name not in layouts_of(cfg["shorts"]):
        raise ClipperError(f"no layout {name!r}; this show has {', '.join(layouts_of(cfg['shorts']))}")
    out = example_dir(cfg) / f"{name}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    with atomic.replacing(out, ".jpg") as tmp:
        media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.3f}",
                   "-protocol_whitelist", "file", "-i", str(source_file(stream_dir)),
                   "-frames:v", "1", "-vf", "scale=768:-2", "-q:v", "3", str(tmp)],
                  f"read a frame of {stream_dir.name}")
    print(f"{out}  (layout {name}, {stream_dir.name} at {at:.1f} s)")
    return out


def scenes_label(scenes: list[list]) -> str:
    """'watch' for one scene, else e.g. 'cams 0:00 > watch 0:38' (the Kitsu Layout column)."""
    if len(scenes) == 1:
        return scenes[0][2]
    return " > ".join(f"{n} {int(s) // 60}:{int(s) % 60:02d}" for s, _, n in scenes)


def choose_layout(layout: str | None, rv: dict, prev: dict, layouts: dict, a: float, b: float,
                  again: bool) -> tuple[list[list] | None, str]:
    """(scenes, how) for the window a..b, or (None, "") when the frames have to be
    labelled (detect_scenes). Layout: --layout, then a changed Kitsu "Layout" column, then
    one set earlier by hand (shorts.json "layout", a retake): one layout for the whole
    Short. Otherwise each scene keeps the layout it got (shorts.json "scenes") while the
    window is the same. again (--rescene, --check): label what the model chose again.
    rv: the item in review.json; prev: its shorts.json entry."""
    dur = round(b - a, 3)
    # The column only counts once someone changed it from what Clippa last proposed.
    kitsu_layout = ((rv.get("fields") or {}).get("Layout") or ""
                    if "Layout" in rv.get("edited", []) else "")
    by_model = prev.get("layout_by", "model") in ("model", "only")
    same_window = [prev.get("in_s"), prev.get("out_s")] == [a, b]
    if layout:
        return [[0.0, dur, layout]], "cli"
    if kitsu_layout in layouts and kitsu_layout != prev.get("layout"):
        return [[0.0, dur, kitsu_layout]], "kitsu"
    # a model's pick is for the window it looked at: a moved window is looked at again (an entry
    # from before the window was kept counts as the same)
    moved = prev.get("in_s") is not None and not same_window
    if prev.get("layout") in layouts and not (by_model and (again or moved)):
        return [[0.0, dur, prev["layout"]]], prev.get("layout_by", "model")
    if (prev.get("scenes") and same_window and not again
            and all(n in layouts for _s, _e, n in prev["scenes"])):   # a layout since removed: label again
        return prev["scenes"], prev.get("layout_by", "model")
    if len(pickable(layouts)) == 1:
        return [[0.0, dur, next(iter(pickable(layouts)))]], "only"
    return None, ""


SIG_SETTINGS = ("crf", "cut_crf", "fade_in_s", "fade_out_s", "true_peak", "lra", "fps")


def short_signature(sc: dict, codec: str, a: float, b: float, scenes: list[list],
                    layouts: dict, faces: list[dict] | None = None, tight: dict | None = None,
                    music: list[dict] | None = None) -> str:
    """What a Short is made from; the file is rendered again when it changes. faces: per
    scene, the face centres its crop follows (scene_faces); left out when there are none,
    so Shorts made before face framing keep their signature. tight: the [edit] tighten
    settings when its pauses are cut, likewise left out when they aren't. music: the music
    check's fixes over it (music.Fixes.within), left out when there are none."""
    sig_base = {"a": a, "b": b, "captions": sc["captions"], "codec": codec,
                "style": {k: v for k, v in sc.items() if k.startswith("caption_")},
                "lufs": sc["lufs"], "w": sc["width"], "h": sc["height"]}
    if faces and any(faces):
        sig_base["faces"] = [{str(i): list(c) for i, c in f.items()} for f in faces]
    if tight:
        sig_base["tighten"] = tight
    if music:
        sig_base["music"] = music
    # the encode and audio settings, those changed from the defaults only: Shorts made before
    # they were in the signature keep theirs until one of them is changed
    enc = {k: sc[k] for k in SIG_SETTINGS if k in sc and sc[k] != DEFAULTS["shorts"].get(k)}
    if enc:
        sig_base["enc"] = enc
    # A panel's `cam` mark is for the review checks (#259), not the picture: left out, so
    # marking a layout's webcams doesn't render every Short again.
    def drawn(lay: dict) -> dict:
        if not any(isinstance(p, dict) and "cam" in p for p in lay.get("panels", [])):
            return lay
        return {**lay, "panels": [{k: v for k, v in p.items() if k != "cam"} if isinstance(p, dict) else p
                                  for p in lay["panels"]]}
    # One scene keeps the signature it always had, so Shorts made before scene
    # detection aren't re-rendered when it finds the same single layout.
    return signature({**sig_base, "layout": drawn(layouts[scenes[0][2]]), "name": scenes[0][2]}
                     if len(scenes) == 1 else
                     {**sig_base, "scenes": [[s, e, n, drawn(layouts[n])] for s, e, n in scenes]})


# ---------- captions ----------

def ass_color(hex_rgb: str, alpha: int = 0) -> str:
    h = hex_rgb.lstrip("#")
    return f"&H{alpha:02X}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = round(t * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def chunks(words: list[dict], sc: dict) -> list[list[dict]]:
    out: list[list[dict]] = []
    for w in words:
        cur = out[-1] if out else None
        if (cur is None or len(cur) >= sc["caption_max_words"]
                or w["start"] - cur[-1]["end"] > sc["caption_gap_s"]
                or len(" ".join(x["text"] for x in cur + [w])) > sc["caption_max_chars"]
                or re.search(r"[.?!]$", cur[-1]["word"])):
            out.append([w])
        else:
            cur.append(w)
    return out


def write_ass(words: list[dict], t0: float, dur: float, sc: dict, scenes: list[tuple],
              bleeper: Bleeper, path: Path) -> int:
    """Captions for t0..t0+dur: chunks of a few words; while a word is spoken it is drawn
    in the highlight colour, a little bigger. scenes: (start, end, layout) in the Short;
    each caption sits at its scene's caption_y, and no chunk runs across a scene cut.
    Returns the number of caption events."""
    W, H = sc["width"], sc["height"]

    def scene_at(t: float) -> int:
        return next((k for k, s in enumerate(scenes) if t < s[1]), len(scenes) - 1)

    ws = []
    for w in words:
        if w["end"] <= t0 or w["start"] >= t0 + dur:
            continue
        text = re.sub(r"[{}\\]", "", bleeper.mask(w["word"].strip()))
        if sc["caption_uppercase"]:
            text = text.upper()
        if text:
            ws.append({**w, "text": text, "start": max(0.0, w["start"] - t0),
                       "end": min(dur, w["end"] - t0)})
    hi = ass_color(sc["caption_highlight"])
    lines = []
    groups = [g for k in range(len(scenes))
              for g in chunks([w for w in ws if scene_at(w["start"]) == k], sc)]
    for gi, g in enumerate(groups):
        layout = scenes[scene_at(g[0]["start"])][2]
        pos = f"{{\\pos({W // 2},{int(layout.get('caption_y', 0.7) * H)})}}"
        nxt = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else dur
        g_end = min(g[-1]["end"] + 0.25, nxt)
        # the tail after the last word stops at its scene's end, not shown in the old place
        g_end = min(g_end, max(scenes[scene_at(g[0]["start"])][1], g[-1]["end"]))
        for i, w in enumerate(g):
            a = w["start"]
            b = g[i + 1]["start"] if i + 1 < len(g) else g_end
            if b - a < 0.02:
                continue
            text = " ".join(
                f"{{\\c{hi}\\fscx{sc['caption_pop']}\\fscy{sc['caption_pop']}}}{x['text']}{{\\r}}"
                if k == i else x["text"] for k, x in enumerate(g))
            lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Cap,,0,0,0,,{pos}{text}")
    style = ",".join(str(v) for v in [
        "Cap", sc["caption_font"], sc["caption_size"], ass_color(sc["caption_color"]),
        ass_color(sc["caption_highlight"]), ass_color(sc["caption_outline"]), "&H80000000",
        -1, 0, 0, 0, 100, 100, 1, 0, 1, sc["caption_outline_px"], sc["caption_shadow_px"],
        5, 60, 60, 0, 1])
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 2\n"  # noqa: UP031
        "ScaledBorderAndShadow: yes\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, "
        "PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, "
        "StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\nStyle: %s\n\n[Events]\nFormat: Layer, Start, "
        "End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n%s\n"
        % (W, H, style, "\n".join(lines)), encoding="utf-8")
    return len(lines)


# ---------- render ----------

def measure_loudness(video: Path, sc: dict) -> dict:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats",
                        "-protocol_whitelist", "file", "-i", str(video), "-vn", "-af",
                        (f"loudnorm=I={sc['lufs']}:TP={sc['true_peak']}:LRA={sc['lra']}"
                         ":print_format=json"), "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       check=False)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr)
    if not m:
        raise ClipperError(f"loudnorm measurement failed for {video.name}")
    return json.loads(m.group(0))


def esc_path(p: Path) -> str:
    return p.resolve().as_posix().replace(":", "\\:")  # filtergraph-escaped (C\:/...)


def stack(graph: list[str], src: str, crops: list[tuple], W: int, tag: str) -> str:
    """Filters that cut src into its panels and stack them; returns the output label."""
    n = len(crops)
    graph.append(f"[{src}]split={n}" + "".join(f"[{tag}s{i}]" for i in range(n)) if n > 1
                 else f"[{src}]null[{tag}s0]")
    for i, (x, y, w, h, ph) in enumerate(crops):
        graph.append(f"[{tag}s{i}]crop={w}:{h}:{x}:{y},scale={W}:{ph}:flags=lanczos,setsar=1[{tag}p{i}]")
    graph.append("".join(f"[{tag}p{i}]" for i in range(n))
                 + (f"vstack=inputs={n}" if n > 1 else "null") + f"[{tag}]")
    return tag


def video_graph(parts: list[tuple], ass: Path | None, sc: dict, codec: str, keep: str = "") -> list[str]:
    """The picture's filters for render, ending in [vout]: each scene stretch cropped to its
    panels, joined, captioned."""
    W = sc["width"]
    k = len(parts)
    # After fps the time base is one frame, so N lines the kept frames up exactly; STARTPTS
    # keeps the cut's first frame where it was against the sound (often a frame in).
    pick = f",select='{keep}',setpts=STARTPTS+N" if keep else ""
    graph = [f"[0:v]fps={sc['fps']}{pick}" + (f",split={k}" + "".join(f"[v{j}]" for j in range(k))
                                               if k > 1 else "[v0]")]
    outs = []
    for j, (s, e, crops) in enumerate(parts):
        src = f"v{j}"
        if k > 1:  # this stretch only, its clock restarted for concat
            bounds = ":".join(([f"start={s:.3f}"] if j else []) + ([f"end={e:.3f}"] if j < k - 1 else []))
            graph.append(f"[v{j}]trim={bounds},setpts=PTS-STARTPTS[t{j}]")
            src = f"t{j}"
        outs.append(stack(graph, src, crops, W, f"c{j}"))
    # concat leaves the stream with no frame rate on ffmpeg 7 (the hub's), and h264_qsv won't
    # open without one ("Current frame rate is unsupported", #429): fps sets it again.
    tail = "".join(f"[{o}]" for o in outs) + (f"concat=n={k}:v=1:a=0,fps={sc['fps']}" if k > 1 else "null")
    if ass:
        fonts = f":fontsdir='{esc_path(Path(sc['caption_fontsdir']))}'" if sc["caption_fontsdir"] else ""
        tail += f",subtitles=filename='{esc_path(ass)}'{fonts}"
    if codec == "h264_qsv":
        tail += ",format=nv12"
    graph.append(tail + "[vout]")
    return graph


def render(src_cut: Path, dst: Path, parts: list[tuple], ass: Path | None, dur: float,
           sc: dict, codec: str, keep: str = "") -> dict:
    """parts: (start, end, crops) per scene stretch of the Short, in order, on its own
    clock. keep: the stretches of src_cut to keep (tighten.Timeline.select); empty = all."""
    loud = measure_loudness(src_cut, sc)
    graph = video_graph(parts, ass, sc, codec, keep)
    fo = min(sc["fade_out_s"], dur / 4)
    # The sound in frames one video frame long, so aselect keeps the same stretches select does.
    per_frame = round(48000 / sc["fps"])
    graph.append(
        "[0:a]" + (f"aresample=48000,asetnsamples=n={per_frame}:p=0,aselect='{keep}',asetpts=STARTPTS+N/SR/TB,"
                   if keep else "")
        + f"loudnorm=I={sc['lufs']}:TP={sc['true_peak']}:LRA={sc['lra']}"
        f":measured_I={loud['input_i']}:measured_TP={loud['input_tp']}"
        f":measured_LRA={loud['input_lra']}:measured_thresh={loud['input_thresh']}"
        f":offset={loud['target_offset']}:linear=true,aresample=48000,"
        f"afade=t=in:d={sc['fade_in_s']},afade=t=out:st={max(0.0, dur - fo):.3f}:d={fo:.3f}[aout]")
    script = atomic.beside(dst, ".txt")
    script.write_text(";\n".join(graph), encoding="utf-8")
    try:
        with atomic.replacing(dst, ".mp4") as tmp:
            media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                       "-protocol_whitelist", "file", "-i", str(src_cut),
                       "-/filter_complex", str(script), "-map", "[vout]", "-map", "[aout]",
                       "-t", f"{dur:.3f}", *encode_args(codec, sc["crf"]),
                       "-movflags", "+faststart", str(tmp)], f"render {dst.name.split('.')[0]}")
    finally:
        atomic.drop(script)
    return {"input_lufs": float(loud["input_i"]), "lufs": sc["lufs"]}


def on_short(fixed: list[dict], tl) -> list[dict]:
    """A Short's music fixes (in its window's time) as the rendered Short plays them: moved past
    the pauses taken out. One the Short dropped (applied "cut") stays, at the point it was cut
    out; any other that fell wholly in a pause isn't in the Short, so goes."""
    out = []
    for f in fixed:
        a, b = tl(f["start_s"]), tl(f["end_s"])
        if b > a or f["applied"] == "cut":
            out.append({**f, "start_s": a, "end_s": b})
    return out


@contextlib.contextmanager
def work_files(work: Path, key: str, keep: bool) -> Iterator[tuple[Path, Path]]:
    """(the cut, the captions) a render makes on the way, under names of its own: another render of this
    Short has another window. They go when it is done; keep, or a render that fails, leaves them as
    <key>.cut.mp4 and <key>.ass to look at."""
    work.mkdir(parents=True, exist_ok=True)
    names = [work / f"{key}.cut.mp4", work / f"{key}.ass"]
    for name in names:
        atomic.sweep(name)
    mine = [atomic.beside(name, name.suffix) for name in names]
    try:
        yield mine[0], mine[1]
    except BaseException:
        keep = True
        raise
    finally:
        for f, name in zip(mine, names):
            if keep and f.exists():
                with contextlib.suppress(OSError):   # the render's own error is the one to report
                    atomic.replace(f, name)
            atomic.drop(f)


def cut_and_render(stream_dir: Path, cfg: dict, src: Path, words: list[dict], bleepers: tuple,
                   layouts: dict, scenes: list[list], a: float, b: float, work: Path,
                   key: str, dst: Path, codec: str,
                   faces: list[dict] | None = None,
                   tight: bool = False, fixes=None) -> tuple[int, int, dict, list[dict], float]:
    """Cut a..b from the source (audio bleeped, and the music check's fixes applied: fixes,
    a music.Fixes), crop each scene to its layout (its face panels framed on the face: faces,
    per scene, from scene_faces), burn in the captions and render dst. bleepers: (audio,
    captions). tight: cut the dead air out ([edit] tighten). Returns (bleeps, captions,
    loudness, the pauses cut, the Short's length)."""
    sc, edit = cfg["shorts"], cfg["edit"]
    audio_bleeper, bleeper = bleepers
    dur = round(b - a, 3)
    with work_files(work, key, sc["keep_work"]) as (cut, captions):
        n_bleeps = ffmpeg_cut(src, cut, a, b, sc["cut_codec"] or cfg["cut"]["clip_codec"], sc["cut_crf"],
                              keyframe=keyframe_before(stream_dir, src, a),
                              bleep=(audio_bleeper, words), fixes=fixes)
        # The music check's cut stretches go, with or without tightening; the pauses then have what's
        # left of the room over min_s.
        dropped = fixes.drops(a, b, words, sc["fps"], sc["min_s"]) if fixes else []
        gone = sum(d["to"] - d["from"] for d in dropped)
        pauses = tighten.cuts(words, a, b, tighten.quiet_spans(cut, edit), edit,
                              audio_bleeper.pad if audio_bleeper.on else 0.0,
                              max(0.0, dur - sc["min_s"] - gone), sc["fps"]) if tight else []
        pauses = tighten.merge(pauses + dropped)
        tl = tighten.Timeline(pauses, dur)
        if pauses:  # the scenes and captions move onto the tightened clock; a scene that was all pause goes
            faces = faces or [{}] * len(scenes)
            kept = [(s, f) for s, f in zip(tl.scenes(scenes), faces) if s[1] > s[0]]
            scenes, faces = [s for s, _ in kept], [f for _, f in kept]
            # A word inside a dropped stretch (sung lyrics) goes with it, not into the captions.
            words = tl.words([w for w in words if a - 1 <= w["start"] <= b + 1
                              and not any(d["from"] <= w["start"] - a and w["end"] - a <= d["to"] for d in dropped)], a)
        W, H = media.size(cut)
        parts = [(s, e, panel_crops(layouts[n], W, H, sc["width"], sc["height"], (faces or [{}] * len(scenes))[j]))
                 for j, (s, e, n) in enumerate(scenes)]
        ass = captions if sc["captions"] else None
        n_caps = write_ass(words, a, tl.length, sc, [(s, e, layouts[n]) for s, e, n in scenes],
                           bleeper, ass) if ass else 0
        loud = render(cut, dst, parts, ass, tl.length, sc, codec, tl.select(sc["fps"]) if pauses else "")
    return n_bleeps, n_caps, loud, pauses, tl.length


# ---------- metadata ----------

def write_draft(stream_dir: Path, clip_video: Path, short_video: Path, pick: dict,
                sc: dict) -> None:
    """The clip's upload draft with the Shorts hashtag first (YouTube files any vertical
    video under 3 minutes as a Short; the tag helps it surface there)."""
    src = stream_dir / "metadata" / "clips" / f"{clip_video.stem}.json"
    draft = jsonstate.load(src) if src.exists() else {
        "title": pick["title"], "description": pick.get("reason", ""), "hashtags": [], "tags": []}
    tag = sc["hashtag"].lstrip("#")
    old_line = " ".join(f"#{h.lstrip('#')}" for h in draft.get("hashtags", []))
    draft["hashtags"] = [tag] + [h for h in draft.get("hashtags", [])
                                 if h.lstrip("#").lower() != tag.lower()]
    new_line = " ".join(f"#{h.lstrip('#')}" for h in draft["hashtags"])
    desc = draft.get("description", "").rstrip()
    if old_line and desc.endswith(old_line):
        desc = desc[:-len(old_line)].rstrip()
    draft["description"] = f"{desc}\n\n{new_line}".strip()
    draft["chapters"] = []
    out = stream_dir / "metadata" / "shorts" / f"{short_video.stem}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    if jsonstate.read_or(out, None) != draft:
        jsonstate.write(out, draft)


def still_wanted(stream_dir: Path, state_path: Path, key: str, pick: dict, cand: dict, prev: dict, how: str) -> bool:
    """Whether what this render was made from still stands: the pick's number, title and points, and what a
    retake set for the Short. Not when a rescore or a retake changed one meanwhile: another render has, or
    will have, the Short as it is now."""
    def chosen(row: dict) -> str | None:   # the layout a person gave it
        return row.get("layout") if row.get("layout_by", "model") not in ("model", "only") else None
    cands = jsonstate.load(stream_dir / "candidates.json")
    now = next((p for i, p in numbered_picks(cands["pass_b"].get("picks", [])) if f"v{i:02d}_{p['id']}" == key), None)
    c = next((r for r in cands["pass_a"] if r["id"] == pick["id"]), None)
    row = jsonstate.read(state_path, {}).get(key, {})
    return (now is not None and c is not None and now["title"] == pick["title"]
            and all(c.get(k) == cand.get(k) for k in ("in_s", "out_s", "short_in_s", "short_out_s"))
            and all(row.get(k) == prev.get(k) for k in ("window_override", "tighten"))
            and (how in ("cli", "kitsu") or chosen(row) == chosen(prev)))


def save_short(stream_dir: Path, state_path: Path, made: Path, dst: Path, side: dict, clip_video: Path,
               pick: dict, sc: dict, sig: str, words_sig: str = "", wanted: Callable[[], bool] = lambda: True) -> bool:
    """The rendered video `made` put in place as dst, with its sidecar, upload draft and shorts.json entry;
    the files of an earlier title go. All of it holding shorts.json's lock, so of two renders of a Short
    one's files and entry are left, whole. False, with nothing changed, when it isn't wanted any more."""
    try:
        with jsonstate.locked(state_path):
            if not wanted():
                return False
            atomic.replace(made, dst)
            _record(stream_dir, state_path, dst, side, clip_video, pick, sc, sig, words_sig)
            return True
    finally:
        atomic.drop(made)


def _record(stream_dir: Path, state_path: Path, dst: Path, side: dict, clip_video: Path,
            pick: dict, sc: dict, sig: str, words_sig: str) -> None:
    key = side["key"]
    for old in dst.parent.glob(f"{key}_*.mp4"):  # a retitled pick leaves its old file
        if old != dst and not atomic.is_temp(old.name):   # one another render is writing
            with jsonstate.locked(old.with_suffix(".json")):   # refresh_unchanged may be changing it
                old.unlink(missing_ok=True)
                old.with_suffix(".json").unlink(missing_ok=True)
                old.with_suffix(".jpg").unlink(missing_ok=True)
    with jsonstate.locked(dst.with_suffix(".json")):
        jsonstate.write(dst.with_suffix(".json"), side)
    write_draft(stream_dir, clip_video, dst, pick, sc)
    multi = {"scenes": side["scenes"]} if "scenes" in side else {}
    # The pauses cut, in stream seconds: a retake reads them to place a note's times.
    pauses = [[round(side["in_s"] + c["from"], 3), round(side["in_s"] + c["to"], 3)]
              for c in side.get("tightened", {}).get("pauses", [])]
    with jsonstate.update(state_path, {}) as state:
        old = state.get(key) or {}  # as the file has it now
        state[key] = {"file": f"shorts/{dst.name}", "layout": side["layout"], **multi,
                      "layout_by": side["layout_by"], "in_s": side["in_s"], "out_s": side["out_s"],
                      **{k: old[k] for k in ("window_override", "tighten") if old.get(k) is not None},
                      **({"pauses_cut": pauses} if pauses else {}),
                      "sig": sig, **({"words_sig": words_sig} if words_sig else {})}


def words_signature(words: list[dict], a: float, b: float, bleeper: Bleeper, audio: Bleeper) -> str:
    """What a Short's captions and bleeps are made from: the window's words and times, and
    which of them are bleeped (the mode only when one is). Kept beside `sig` in shorts.json
    rather than in it, so Shorts made before it was kept aren't all rendered again."""
    ws = [[round(w["start"], 2), round(w["end"], 2), w["word"], bleeper.hit(w["word"]),
           audio.on and audio.hit(w["word"])] for w in words if a - 1 <= w["start"] < b]
    return signature({"words": ws, "mode": audio.mode if any(w[3] or w[4] for w in ws) else ""})


def refresh_unchanged(stream_dir: Path, state_path: Path, prev: dict, key: str, dst: Path,
                      clip_video: Path, pick: dict, sc: dict, how: str, outside_s: float | None,
                      words_sig: str) -> None:
    """A Short whose picture is unchanged still gets its clip's draft as it is now, its
    outside-voice seconds (speakers named since), and who chose its layout (a --layout that
    picked the same one owns it now)."""
    write_draft(stream_dir, clip_video, dst, pick, sc)
    side_path = dst.with_suffix(".json")
    now = {"source_audio_s": outside_s, "layout_by": how}
    with jsonstate.locked(side_path):   # read under the lock: another render's new title may have removed it
        side = jsonstate.read_or(side_path, {}) or {}
        if side and {**side, **now} != side:
            jsonstate.write(side_path, {**side, **now})
    if prev.get("layout_by") != how or prev.get("words_sig") != words_sig:
        with jsonstate.update(state_path, {}) as state:
            if key in state and state[key].get("file") == prev.get("file"):   # not that render's row
                state[key].update(layout_by=how, words_sig=words_sig)


# ---------- stage ----------

def run(stream_dir: Path, cfg: dict, ids: list[str] | None = None, layout: str | None = None,  # noqa: C901
        force: bool = False, rescene: bool = False, check: bool = False,
        tight: bool | None = None, tries: int = 2) -> list[dict]:
    """rescene: label the scenes again for Shorts whose layout the model chose (re-renders
    the ones that come out different). check: print each Short's scenes, render nothing.
    tight: False keeps the chosen Shorts' pauses from now on ([edit] tighten), True lifts
    that again; None leaves it as it is. tries: how often more to render one that changed meanwhile."""
    cfg = for_stream(cfg, stream_dir)
    sc = cfg["shorts"]
    codec = sc["codec"] or cfg["cut"]["clip_codec"]
    layouts = layouts_of(sc)
    if sc["default_layout"] not in layouts:
        raise ClipperError(f"shorts.default_layout {sc['default_layout']!r} isn't one of {list(layouts)}")
    if layout and layout not in layouts:
        raise ClipperError(f"no layout {layout!r}; this show has {', '.join(layouts)}")
    cands = jsonstate.load(stream_dir / "candidates.json")
    segs = []
    if (stream_dir / "segments.json").exists():
        segs = jsonstate.load(stream_dir / "segments.json")["segments"]
    end_of_stream = jsonstate.load(stream_dir / "meta.json")["duration_s"]
    by_id = {r["id"]: r for r in cands["pass_a"]}
    picks = cands["pass_b"].get("picks", [])
    words = load_words(stream_dir)
    src = source_file(stream_dir)
    bleeper = Bleeper({**cfg["bleep"], "patterns": cfg["bleep"]["patterns"]
                       if cfg["bleep"]["mode"] != "off" else []})
    audio_bleeper = Bleeper(cfg["bleep"])
    fx = music.fixes(stream_dir, cfg)
    # shorts.json is re-read per Short and changed under its lock: a retake can set a
    # window_override while this runs, and a whole-file write would drop it.
    state_path = stream_dir / "shorts.json"
    review = jsonstate.read(stream_dir / "review.json", {})
    sched = jsonstate.read(cfg["paths"]["schedule"], {})
    uploaded = {e["key"] for e in sched.get("entries", [])  # on YouTube already: their files
                if e.get("status") == "uploaded"}          # stay what was uploaded
    out_dir, work = stream_dir / "shorts", stream_dir / "shorts" / "work"
    out_dir.mkdir(exist_ok=True)
    layouts = with_examples(layouts, cfg)
    # Panels with focus = "face" follow the face found in their box (clippa faces).
    faces = (jsonstate.read(stream_dir / "faces.json", {}).get("faces") or None) if wants_faces(layouts) else None
    if wants_faces(layouts) and not faces:
        print(f"  no faces.json in {stream_dir.name}: face panels keep their middle (clippa faces {stream_dir.name})")
    layout_prompts = Prompts(cfg)
    claude = None

    def need_claude() -> Claude:
        nonlocal claude
        claude = claude or Claude(cfg)
        return claude

    done, again = [], []
    for i, p in numbered_picks(picks):
        if ids and p["id"] not in ids and f"v{i:02d}" not in ids:
            continue
        c = by_id[p["id"]]
        key = f"v{i:02d}_{p['id']}"
        if f"{stream_dir.name}/{key}" in uploaded and not force:
            continue
        a, b = short_window(c, sc, words, segs, end_of_stream)
        dst = out_dir / f"{key}_{slug(p['title'])}.mp4"
        if tight is not None and not check:  # --no-tighten keeps this Short's pauses; --tighten lifts that
            with jsonstate.update(state_path, {}) as state:
                entry = state.setdefault(key, {})
                if tight:
                    entry.pop("tighten", None)
                else:
                    entry["tighten"] = False
        prev = jsonstate.read(state_path, {}).get(key, {})
        if prev.get("window_override"):  # set by a retake: used as it is
            a, b = prev["window_override"]
        dur = round(b - a, 3)
        # One layout for the whole Short, or else frames through the window are labelled
        # (detect_scenes) and each scene gets its own layout. --force keeps them.
        scenes, how = choose_layout(layout, review.get(key, {}), prev, layouts, a, b,
                                    rescene or check)
        if scenes is None:
            scenes, how = detect_scenes(need_claude, layout_prompts, sc, pickable(layouts), src, a, dur)
            if scenes is None:
                print(f"  {key}: frame labels didn't come back whole; using {sc['default_layout']}")
                scenes = [[0.0, dur, sc["default_layout"]]]
        label = scenes_label(scenes)
        if check:
            was = prev.get("scenes") and scenes_label(prev["scenes"]) or prev.get("layout", "-")
            print(f"{key}  {dur:5.1f}s  {label}" + (f"   (now: {was})" if was != label else ""),
                  flush=True)
            continue
        t = time.time()
        in_scenes = scene_faces(layouts, scenes, faces, a)
        # In the window's time, before any cuts; the stretches it drops (as cut_and_render will).
        fixed = fx.within(a, b, {d["music"] for d in fx.drops(a, b, words, sc["fps"], sc["min_s"])}) if fx else []
        cut_tight = cfg["edit"]["tighten"] and prev.get("tighten") is not False  # --no-tighten
        sig = short_signature(sc, codec, a, b, scenes, layouts, in_scenes,
                              {**{k: cfg["edit"][k] for k in tighten.KEYS}, "min_s": sc["min_s"],
                               "fps": sc["fps"], "bleep_pad": audio_bleeper.pad if audio_bleeper.on else 0.0}
                              if cut_tight else None, fixed)
        clips = sorted(c for c in (stream_dir / "clips").glob(f"{i:02d}_{p['id']}_*.mp4") if not atomic.is_temp(c.name))
        clip_video = clips[0] if clips else dst
        outside_s = outside_voice_s(words, a, b, cfg["meta"]["cast"])
        wsig = words_signature(words, a, b, bleeper, audio_bleeper)
        if (not force and dst.exists() and prev.get("sig") == sig
                and prev.get("words_sig", wsig) == wsig):   # none kept yet: as before
            refresh_unchanged(stream_dir, state_path, prev, key, dst, clip_video, p, sc, how, outside_s, wsig)
            continue
        if dur < sc["min_s"]:  # grow_window found no whole lines to add (#77 L16)
            print(f"  {key}: {dur:.1f} s is under [shorts] min_s ({sc['min_s']} s)", flush=True)
        atomic.sweep(dst)
        made = atomic.beside(dst, ".mp4")   # save_short puts it in place, if it is still wanted then
        n_bleeps, n_caps, loud, pauses, length = cut_and_render(
            stream_dir, cfg, src, words, (audio_bleeper, bleeper), layouts, scenes,
            a, b, work, key, made, codec, in_scenes, cut_tight, fx)
        if pauses:  # the review card's scene times as the tightened Short plays them
            label = scenes_label([s for s in tighten.Timeline(pauses, dur).scenes(scenes) if s[1] > s[0]])
        multi = {"scenes": scenes} if len(scenes) > 1 else {}
        side = {**p, "key": key, "in_s": a, "out_s": b, "duration_s": length, "layout": label,
                **multi, "layout_by": how, "bleeps": n_bleeps, "captions": n_caps, **loud,
                "category": c.get("category"), "score_a": c.get("score"),
                "source_audio_s": outside_s,
                "clip": clip_video.name if clip_video != dst else "",
                **({"tightened": {"removed_s": round(dur - length, 3), "pauses": pauses}} if pauses else {}),
                **({"music": on_short(fixed, tighten.Timeline(pauses, dur))} if fixed else {})}
        if not save_short(stream_dir, state_path, made, dst, side, clip_video, p, sc, sig, wsig,
                          functools.partial(still_wanted, stream_dir, state_path, key, p, c, prev, how)):
            print(f"  {key}: its title, points or layout changed while it rendered; rendering it as it is now", flush=True)
            again.append(p["id"])
            continue
        done.append(side)
        tightened = f", cut {tighten.label(pauses)}" if pauses else ""
        print(f"{key}  {length:5.1f}s  {label:<8} ({how})  {n_caps} captions, {n_bleeps} bleeps"
              f"{music.applied_note(fixed)}{tightened}, "
              f"{loud['input_lufs']:.1f} -> {sc['lufs']} LUFS  -> {dst.name} ({time.time() - t:.0f}s)",
              flush=True)
    if claude and claude.cost:
        print(f"layout picks cost ${claude.cost:.4f}")
    if check:
        return []
    with jsonstate.update(state_path, {}):  # marks the stage done
        pass
    print(f"{len(done)} shorts rendered, {len(picks) - len(done)} unchanged or skipped")
    if done:  # their vertical covers, from the clips' thumbnail choices (no model calls)
        from . import thumbs
        try:
            thumbs.shorts_only(stream_dir, cfg, {s["key"] for s in done})
        except Exception as e:  # noqa: BLE001  # a cover is optional; the Short is done
            print(f"  warning: Short covers: {type(e).__name__}: {e}")
    if again and not tries:
        raise ClipperError(f"{stream_dir.name}: {', '.join(again)} kept changing while rendered; when that is done: "
                           f"clippa shorts {stream_dir.name} --items {','.join(again)}")
    if again:   # not forced: the run that changed it may have rendered it already
        done += run(stream_dir, cfg, again, layout, tries=tries - 1)
    return done


def signature(d: dict) -> str:
    return hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:16]

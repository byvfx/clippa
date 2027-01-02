"""Retakes: act on "retake" notes by itself, then send the item back for review.

Usage:
    clippa retake                     every item set to retake with a note not handled yet
    clippa retake <stream> [--items c03] [--dry-run]
    clippa retake <stream> --items c03 --comment "start 5 s earlier" --dry-run   (try a note)

When an item is set to "retake" with a comment (in Kitsu, or with Discord's Changes
button), a model reads the note with the item's transcript, cut points and thumbnail and
returns edits from a fixed list: trim the start/end, a Short's layout, the title /
description / hashtags, a new thumbnail (picked again with the note as guidance) or new
thumbnail words. Clippa applies them (re-cuts only that video, re-renders its captions
and thumbnail), publishes a new Kitsu revision waiting for approval with a "[clippa]
Retake applied: ..." note, and posts a fresh Discord card. What it can't do (cutting out
a middle part, effects) it says in a note on the task, and the item stays in retake.

#306: with [retake] confirm (the default) a note makes a plan and changes nothing yet: the
plan, in plain words with the times it will really cut at (snapped to word gaps), goes to the
war room, Discord (Apply / Change it / Cancel) and Kitsu as a note, and waits in retakes.json
("proposed"). Apply (result "go") makes the stored plan, with no second model call. Change it
(result "replan") plans again from the note, the plans so far and the replies, as one
conversation; a reply note in Kitsu does the same, or applies on "apply" / "yes", or cancels
on "cancel". confirm = false applies a plan straight away, as before.

Each note is handled once (retakes.json per stream records what was done). `clippa bot`
runs this after every card refresh and right after a Changes button ([retake] auto).

The war room's Music list (#396 step 5) queues a retake of its own: the music fixes set by
hand are already in music.json, and the entry (result "queued", its plan {"music": changes})
needs no model: the stems a new erase needs are split, every video over those stretches that
isn't up yet is cut again, and it goes back for review the same way.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from . import atomic, jsonstate
from .config import base, for_stream, stream_dir
from .errors import ClipperError, stops_run

LOCK_STALE_S = 600    # a lock untouched this long was left by a run that died (#515)
LOCK_BEAT_S = 60      # a running retake touches its lock this often
LOCK_HANG_S = 3600    # ... until this long after its last progress: a hung run lets the lock go stale

SHORT_CHOICES = ("tighten",)   # #508: a shorts.json key a person sets, kept as it is now by an Undo
LAYOUT_KEYS = ("layout", "scenes", "layout_by")   # ...and these, when a person chose the layout
BEFORE_DIR = "review/before"   # #327: each retaken item as it was, for the war room's Compare
PLAN_DIR = "review/plans"      # #306: a trim plan's before/after preview


# ---------- finding work ----------

def review_dirs(cfg: dict) -> list[Path]:
    return sorted(p.parent for p in cfg["paths"]["streams"].glob("*/review_state.json"))


def note_id(r: dict) -> str:
    """The Kitsu comment id; reviews synced before ids were kept use a hash of the text."""
    text = r.get("comment", "")
    return r.get("comment_id") or "text:" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def pending(cfg: dict, stream: str | None = None) -> list[tuple[Path, str, dict]]:
    """(stream dir, item key, review.json entry) for retakes with a note not handled yet.
    Reads review.json as of the last sync."""
    dirs = [stream_dir(cfg, stream)] if stream else review_dirs(cfg)
    out = []
    for d in dirs:
        done = handled_notes(jsonstate.read(d / "retakes.json", {}))
        for key, r in jsonstate.read(d / "review.json", {}).items():
            if r.get("decision") == "changes_requested" and r.get("comment") \
                    and handled_id(key, note_id(r)) not in done:
                out.append((d, key, r))
    return out


def handled_id(key: str, cid: str) -> str | tuple[str, str]:
    """A note id as the handled set keeps it: a legacy text hash with its item (the same words
    on two items are two notes), a Kitsu comment id as it is (one note, wherever it was taken)."""
    return (key, cid) if cid.startswith("text:") else cid


def refuse_handled(it, cid: str) -> None:
    """`clippa retake --items` on a note retakes.json has taken already: again, it would replan
    (a paid call) or trim once more. ClipperError; --comment tries a new note."""
    if handled_id(it.key, cid) in handled_notes(jsonstate.read(it.stream_dir / "retakes.json", {})):
        raise ClipperError(f"{it.ref}'s note was handled already; pass --comment to try a new one")


def handled_notes(retakes: dict) -> set:
    """The notes (and replies) retakes.json has taken, as handled_id gives them."""
    return {handled_id(key, str(c or "")) for key, hs in retakes.items() for h in hs
            for c in (h["comment_id"], *h.get("reply_ids", []))}


def queued(cfg: dict, stream: str | None = None) -> list[tuple[Path, str, dict]]:
    """(stream dir, item key, retakes.json entry) for the music retakes the war room queued."""
    return [(d, key, h) for d in ([stream_dir(cfg, stream)] if stream else review_dirs(cfg))
            for key, hs in jsonstate.read(d / "retakes.json", {}).items()
            for h in hs if h.get("result") == "queued"]


OPEN = ("proposed", "replan", "go")   # #306: a plan not made or dropped yet


def answered(cfg: dict, stream: str | None = None) -> list[tuple[Path, str, dict]]:
    """(stream dir, item key, retakes.json entry) for the plans someone applied ("go") or asked
    to change ("replan"), which the next run makes or plans again."""
    return [(d, key, h) for d in ([stream_dir(cfg, stream)] if stream else review_dirs(cfg))
            for key, hs in jsonstate.read(d / "retakes.json", {}).items()
            for h in hs if h.get("result") in ("go", "replan")]


def waiting(sdir: Path, key: str) -> dict | None:
    """The item's plan waiting for an answer (result "proposed"), if any."""
    hs = (jsonstate.read_or(sdir / "retakes.json", {}) or {}).get(key) or []
    return next((h for h in reversed(hs) if h.get("result") == "proposed"), None)


def has_edits(p: dict) -> bool:
    th = p.get("thumbnail") or {}
    return bool(p.get("trim") or p.get("story_parts") or p.get("layout") or p.get("title") or p.get("description")
                or p.get("hashtags") or p.get("music") or th.get("redo") or th.get("text")
                or p.get("clear"))


def plan_tag(h: dict) -> str:
    """Which plan, and which round of it, an answer is for (Copilot on #488): an Apply on an
    old message never makes a newer plan. A plan cut down while it waited (it went up) is a new
    revision: the button on the old one doesn't apply it."""
    rev = h.get("revision") or 0
    return (hashlib.sha1(h["comment_id"].encode("utf-8")).hexdigest()[:8] + f".{len(h.get('talk') or [])}"
            + (f".r{rev}" if rev else ""))


def answer(cfg: dict, sdir: Path, key: str, verb: str, who: str, text: str = "", tag: str = "") -> dict:
    """A person's answer to the item's waiting plan: apply, change (text: what to do instead)
    or cancel. Returns the entry as written; ClipperError when no plan waits or the answer
    can't go with it. Apply and change are made by the next `clippa retake`. tag: the plan
    the answer was given on (plan_tag), refused when another one waits now."""
    if verb not in ("apply", "change", "cancel"):
        raise ClipperError(f"unknown answer {verb!r}: apply, change or cancel")
    if verb == "change" and not text.strip():
        raise ClipperError("say what it should do instead")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with jsonstate.update(sdir / "retakes.json", {}) as data:
        h = next((h for h in reversed(data.get(key, [])) if h.get("result") == "proposed"), None)
        if h is None:
            raise ClipperError("no retake plan is waiting for an answer on this item")
        if tag and tag != plan_tag(h):
            raise ClipperError("the plan has changed since that one was shown: answer the one waiting now")
        if verb == "apply" and h.get("replan_failed"):
            # the plan shown is the one before the change asked for: never applied for it
            raise ClipperError("the plan couldn't be made again after the change asked for: "
                               "Change it once more, or cancel it")
        if verb == "apply" and not has_edits(h.get("plan") or {}):
            raise ClipperError("this plan changes nothing: answer it with Change it, or cancel it")
        if verb == "change":
            h.setdefault("talk", []).append({"who": who, "text": text.strip(), "at": now,
                                             "summary": (h.get("plan") or {}).get("summary") or "",
                                             "words": h.get("words") or []})
            h["result"] = "replan"
        else:
            h.update(result="go" if verb == "apply" else "cancelled", answered_by=who, answered_at=now)
        out = dict(h)
    if verb == "cancel":
        _kitsu_note(cfg, sdir, key, f"Retake plan cancelled{f' by {who}' if who else ''}; nothing was changed.")
    return out


def _said(words: str) -> re.Pattern:
    """A reply that is only these phrases, one or more ("Yes, do it!", "ok go ahead")."""
    return re.compile(rf"(?i)\W*(?:{words})(?:\W+(?:{words}))*\W*")


YES = _said("apply|apply it|yes|yep|yeah|sure|go|go ahead|ok|okay|do it|looks good|lgtm|sounds good|perfect")
NO = _said("cancel|cancel it|no|nope|never ?mind|stop|leave it|drop it|forget it")
# #540: while a plan asks a question, "yes" or "no" answers it; only these still act as the buttons
APPLY_WORD = _said("apply|apply it|apply the plan")
CANCEL_WORD = _said("cancel|cancel it|cancel the plan|stop|never ?mind|drop it|forget it")


# #306: a reject whose reason asks for a fix ("say PPP, not Andy") is offered as a retake instead
FIX = re.compile(r"(?i)\b(?:say|should(?:n't)?|instead|cut|trim|start|starts|end|ends|earlier|later|sooner|"
                 r"title|cover|thumb(?:nail)?|words?|caption|layout|crop|spell(?:ed|ing)?|typo|rename|shorter|"
                 r"longer|tighter|change|fix|remove|drop the|add|wrong name|misspel\w*|cuts? off|too long|"
                 r"too short)\b")


def reads_like_a_fix(reason: str) -> bool:
    """A reject's reason that names something a retake could change (the cut, the title, the
    cover), not why the moment isn't worth a video."""
    return bool(FIX.search(reason or ""))


def _kitsu_note(cfg: dict, sdir: Path, key: str, text: str) -> str | None:
    """A [clippa] note on the item's task, keeping its status; its id. Printed, not raised, when
    Kitsu is down (the plan is in retakes.json either way): None."""
    from . import actions, review

    try:
        st = jsonstate.read(sdir / "review_state.json", {})[key]
        made = actions._comment(review.connect(cfg["review"]), actions.Item(sdir, key, st), None,
                                f"{review.NOTE_PREFIX} {text}")
    except Exception as e:  # noqa: BLE001 - a note, not the record
        print(f"  {sdir.name}/{key}: note not in Kitsu: {type(e).__name__}: {e}")
        return None
    return (made or {}).get("id") if isinstance(made, dict) else None


def queue_music(sdir: Path, key: str, changes: list[dict], line: str, who: str,
                items: list[str] | None = None) -> dict:
    """A music retake for `clippa retake` to make (see the module's doc); returns its entry.
    items: the videos it cuts again, which `clippa schedule` holds back until it has
    (music_held), so none goes up with the old sound."""
    entry = {"comment_id": f"music:{time.time():.3f}", "comment": f"Music, set by {who}: {line}",
             "at": datetime.now(UTC).isoformat(timespec="seconds"), "plan": {"music": changes},
             "cost_usd": 0, "result": "queued", "who": who, "items": sorted(items or [key])}
    record(sdir, key, entry)
    return entry


def music_held(sdir: Path) -> set[str]:
    """Item keys a music change will cut again and hasn't yet: its retake is queued, failed, or
    cut and not sent for review, or a compilation it couldn't cut again (old_sound). The latest
    music change over an item decides."""
    last = _last_music(sdir)
    return {k for k, h in last.items()
            if h.get("result") in ("queued", "error") or h.get("publish") == "pending"} | old_sound(sdir, last)


def old_sound(sdir: Path, last: dict[str, dict] | None = None) -> set[str]:
    """Compilations a music change couldn't cut again (a part is on YouTube, so its file stays as
    it is): they still have the old sound, so they wait. A person who approves one in Kitsu after
    that (set it to another status and back) lets it go up as it is; Studio's Erase song can
    fix it there."""
    last = _last_music(sdir) if last is None else last
    held = {k: h for k, h in last.items() if k in (h.get("held") or [])}
    if not held:
        return set()
    review = jsonstate.read_or(sdir / "review.json", {}) or {}
    return {k for k, h in held.items()
            if not (review.get(k, {}).get("decision") == "approved"
                    and _later(review[k].get("updated_at"), h.get("held_at") or h.get("at")))}


def _later(a: str | None, b: str | None) -> bool:
    """a is after b (ISO times; Kitsu's have no zone and are UTC)."""
    def t(x: str) -> datetime:
        d = datetime.fromisoformat(x.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    try:
        return bool(a and b) and t(a) > t(b)
    except ValueError:
        return False


def _last_music(sdir: Path) -> dict[str, dict]:
    """{item key: the latest music retake over it}."""
    last: dict[str, dict] = {}
    for hs in (jsonstate.read_or(sdir / "retakes.json", {}) or {}).values():
        for h in hs:
            if not (h.get("plan") or {}).get("music"):
                continue
            for k in h.get("items") or []:
                if k not in last or h.get("at", "") >= last[k].get("at", ""):
                    last[k] = h
    return last


def music_hits(sdir: Path, changes: list[dict]) -> dict[str, tuple[dict, tuple[float, float]]]:
    """{item key: (its review_state entry, its window)} for the videos over the changed stretches."""
    hit = {}
    for k, st in (jsonstate.read_or(sdir / "review_state.json", {}) or {}).items():
        try:
            w = window(sdir, st)
        except (StopIteration, KeyError, ValueError):   # its pick or segment is gone: nothing to cut
            w = None
        if not w:
            continue
        a = w[0]
        if st["kind"] == "segment":   # its file starts at the keyframe before (cut_start_s): fixes there too
            side = jsonstate.read_or(sdir / Path(st["file"].replace("\\", "/")).with_suffix(".json"), {}) or {}
            a = min(a, side.get("cut_start_s", a))
        if any(min(w[1], c["end_s"]) - max(a, c["start_s"]) > 0.01 for c in changes):
            hit[k] = (st, w)
    return hit


# ---------- the plan ----------

SCHEMA_BASE = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "trim", "layout", "title", "description", "hashtags",
                 "thumbnail", "unsupported", "question"],
    "properties": {
        "summary": {"type": "string"},
        "trim": {"anyOf": [{"type": "null"}, {
            "type": "object", "additionalProperties": False, "required": ["start_s", "end_s"],
            "properties": {"start_s": {"type": "number"}, "end_s": {"type": "number"}}}]},
        "layout": {"type": ["string", "null"]},
        "title": {"type": ["string", "null"]},
        "description": {"type": ["string", "null"]},
        "hashtags": {"type": ["string", "null"]},
        "thumbnail": {"anyOf": [{"type": "null"}, {
            "type": "object", "additionalProperties": False,
            "required": ["redo", "guidance", "text"],
            "properties": {"redo": {"type": "boolean"}, "guidance": {"type": "string"},
                           "text": {"type": ["string", "null"]}}}]},
        "unsupported": {"type": ["string", "null"]},
        "question": {"type": ["string", "null"]},   # #306 (retake_v3): asked instead of a guess
    },
}
STORY_PARTS = {"anyOf": [{"type": "null"}, {   # #545 (retake_v5): a story's single parts
    "type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["part", "start_s", "end_s", "leave_out"],
        "properties": {"part": {"type": "string"}, "start_s": {"type": ["number", "null"]},
                       "end_s": {"type": ["number", "null"]}, "leave_out": {"type": "boolean"}}}}]}


def comp_row(data: dict, st: dict) -> dict:
    """The compilation's row in segments.json (data)."""
    name = Path(st["file"].replace("\\", "/")).name
    return next(c for c in data.get("compilations", []) if c["file"] == name)


def comp_segments(sdir: Path, st: dict) -> list[dict]:
    """A compilation's segments (segments.json rows, copies), in order, each with the in and out
    points its part has in the compilation (#306: parts_override, its own when it was trimmed)."""
    data = jsonstate.read(sdir / "segments.json", {})
    comp = comp_row(data, st)
    by_id, over = {s["id"]: s for s in data["segments"]}, comp.get("parts_override") or {}
    out = []
    for i in comp["segments"]:
        seg = dict(by_id[i])
        if i in over:
            seg["start_s"], seg["end_s"] = over[i]
        out.append(seg)
    return out


def window(sdir: Path, st: dict) -> tuple[float, float] | None:
    """The item's current in/out points in stream seconds; a compilation's are its first
    part's start and its last part's end."""
    kind = st["kind"]
    if kind == "pick":
        c = pick_record(jsonstate.read(sdir / "candidates.json", {}), st)
        return c["in_s"], c["out_s"]
    if kind == "short":
        s = jsonstate.read(sdir / "shorts.json", {})[short_key(st)]
        return s["in_s"], s["out_s"]
    if kind == "segment":
        s = next(x for x in jsonstate.read(sdir / "segments.json", {})["segments"] if x["id"] == st["id"])
        return s["start_s"], s["end_s"]
    if kind == "compilation":
        segs = comp_segments(sdir, st)
        return segs[0]["start_s"], segs[-1]["end_s"]
    return None


def pick_record(data: dict, st: dict) -> dict:
    """A clip's pass_a record (candidates.json data), by its id, once its key's number is still
    that id's: after a rescore over a new windows.json the id (t12) can name another moment,
    whose number differs (scoring.retire_numbers), and a trim there would cut the wrong clip."""
    from .states import number_history

    try:
        n = int(Path(st.get("file", "").replace("\\", "/")).name.split("_", 1)[0])
    except ValueError:   # not a numbered clip file: the id alone, as before
        n = None
    had = number_history(data.get("pass_b") or {})
    if n is not None and had and had.get(st["id"]) != n:
        raise ClipperError(f"clip {n:02d} ({st['id']}) is not one of the current picks since a rescore: "
                           "its moment can't be found to trim")
    return next(r for r in data["pass_a"] if r["id"] == st["id"])


def short_key(st: dict) -> str:
    """shorts.json key (v01_t20) of a Short's review_state entry."""
    return Path(st["file"].replace("\\", "/")).stem.split("_", 2)[0] + "_" + st["id"]


def context(cfg: dict, sdir: Path, key: str, st: dict, row: dict) -> str:
    from .shorts import layouts_of
    from .transcript import load_words, transcript_lines

    kind = {"pick": "clip", "short": "Short", "segment": "segment",
            "compilation": "compilation"}[st["kind"]]
    lines = [f"Item: {kind} {key}", f"Title: {row['title']}"]
    if row.get("hook"):
        lines.append(f"Hook: {row['hook']}")
    if row.get("description"):
        lines.append(f"Description: {row['description'][:600]}")
    if row.get("hashtags"):
        lines.append(f"Hashtags: {row['hashtags']}")
    thumbs = jsonstate.read(sdir / "thumbnails.json", {})
    th = thumbs.get(f"{Path(st['file'].replace(chr(92), '/')).parent.name}/"
                    f"{Path(st['file'].replace(chr(92), '/')).stem}")
    if th:
        lines.append(f"Thumbnail: words {th['text']!r}, frame at {th['t']:.0f} s into the "
                     f"video" + (f" (picked because: {th['why']})" if th.get("why") else ""))
    elif st["kind"] != "short":
        lines.append("Thumbnail: none yet")
    if st["kind"] == "short":
        lays = layouts_of(cfg["shorts"])
        cur = jsonstate.read(sdir / "shorts.json", {}).get(short_key(st), {}).get("layout", "")
        lines.append(f"Layout: {cur}. Layouts: " + "; ".join(
            f"{n} = {v.get('description', '')}" for n, v in lays.items()))
    win = window(sdir, st)
    if win:
        a, b = win
        words = load_words(sdir)
        if st["kind"] == "compilation":
            segs = comp_segments(sdir, st)
            lines.append(f"Current cut: starts at {a:.1f} s (start of its first part), ends at "
                         f"{b:.1f} s (end of its last part). Parts: " + "; ".join(
                             f"{s['start_s']:.1f}-{s['end_s']:.1f} s {s['title']!r}" for s in segs))
        else:
            lines.append(f"Current cut: {a:.1f} to {b:.1f} s ({b - a:.0f} s long)")
        if is_story(sdir):
            lines += story_lines(cfg, sdir)
        pauses = (jsonstate.read(sdir / "shorts.json", {}).get(short_key(st), {}).get("pauses_cut")
                  if st["kind"] == "short" else None)
        if pauses:  # [edit] tighten: the video runs shorter than its stream times say
            lines.append(f"Pauses cut out of this Short ({sum(y - x for x, y in pauses):.1f} s in all, "
                         "so a time into the video is that much earlier than in the stream after "
                         "each one): " + ", ".join(f"{x:.1f}-{y:.1f} s" for x, y in pauses))
        pad = cfg["retake"]["context_s"]
        if st["kind"] in ("segment", "compilation") and b - a > 4 * pad:
            parts = [(max(0, a - pad), a + pad, "around the start"),
                     (b - pad, b + pad, "around the end")]
        else:
            parts = [(max(0, a - pad), b + pad, "the video and around it")]
        for x, y, label in parts:
            lines.append(f"\nTranscript {label} ({x:.0f}-{y:.0f} s):")
            lines += transcript_lines(words, x, y, speakers=False)
    return "\n".join(lines)


# #326: a line of a note that starts with a time is pinned to that moment of the video, as
# the war room's Note here writes it ("0:12 — cut here"); typed by hand in Kitsu or Discord too.
PIN = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d+)?)\b\s*(?:[—–-]+|:)?\s*(.*?)\s*$")


def pins(note: str) -> list[tuple[float, str]]:
    """(seconds into the video, what it says) for each line of the note pinned to a moment."""
    out = []
    for line in (note or "").splitlines():
        m = PIN.match(line)
        if m and not re.match(r"(?i)[ap]\.?m\b", m.group(4)):   # "10:30 pm": a time of day
            h, mi, s, text = m.groups()
            out.append((int(h or 0) * 3600 + int(mi) * 60 + float(s), text))
    return out


PAST_END = -1.0   # stream_time: the time is past the video's end


def compilation_timeline(sdir: Path, side: dict, preview: Path | None) -> list[list[float]]:
    """[stream start, end, offset] per part of the compilation as the reviewer saw it. The cut
    (its sidecar's parts) stops each part where the next one's file begins; its review preview,
    when review.render_previews joined the segments' own previews, plays every segment file
    whole, so back-to-back segments replay their keyframe lead-ins and it runs longer. The
    preview's length says which it is (a preview made again to fit the upload size is the cut's)."""
    parts = [list(p) for p in side.get("parts") or []]
    segs = {}
    for f in (sdir / "segments").glob("*.json"):
        d = jsonstate.read_or(f, {})
        if isinstance(d, dict):
            segs[d.get("id")] = d
    whole, t = [], 0.0
    for sid in side.get("segments") or []:
        s = segs.get(sid) or {}
        a, b = s.get("cut_start_s", s.get("start_s")), s.get("end_s")
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            return parts
        whole.append([a, b, round(t, 3)])
        t += b - a
    if not whole or not preview or not preview.is_file():
        return parts or whole
    from .media import duration

    try:
        d = duration(preview)
    except Exception:  # noqa: BLE001 - an unreadable preview: the cut's own timeline
        return parts or whole
    cut = sum(b - a for a, b, _ in parts) if parts else None
    return whole if cut is None or abs(d - t) < abs(d - cut) else parts


def stream_time(sdir: Path, st: dict, v: float, preview: Path | None = None) -> float | None:
    """Time v into the item's video on the stream's clock, from its cut sidecar: where its file
    starts (a segment's keyframe lead-in included), through a Short's cut pauses and a
    compilation's parts (as preview, the video the reviewer watched, has them). PAST_END past the end; None when the sidecar can't say."""
    side = jsonstate.read_or(sdir / Path(st["file"].replace("\\", "/")).with_suffix(".json"), {})
    if not isinstance(side, dict):
        return None
    if st["kind"] == "compilation":
        parts = compilation_timeline(sdir, side, preview)
        for a, b, off in parts:
            if v < off + (b - a):
                return round(a + max(0.0, v - off), 3)
        return PAST_END if parts else None
    start = side.get("cut_start_s", side.get("in_s", side.get("start_s")))
    end = side.get("out_s", side.get("end_s"))
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return None
    pauses = (side.get("tightened") or {}).get("pauses") or []
    if pauses:
        from .tighten import Timeline

        v = Timeline(pauses, end - start).source(v)
    return round(start + v, 3) if start + v <= end + 0.5 else PAST_END


def pinned_lines(sdir: Path, st: dict, note: str, preview: Path | None = None) -> list[str]:
    """The note's pinned moments for the planner, each on both clocks, so it needn't work out
    where "here" is."""
    from .timefmt import clock

    out = []
    for v, text in pins(note):
        t = stream_time(sdir, st, v, preview)
        where = ("its stream time is unknown" if t is None else "past the end of the video" if t == PAST_END
                 else f"{t:.1f} s in the stream")
        out.append(f"- {clock(v)} into the video = {where}: {text or '(no words)'}")
    if not out:
        return []
    return ["", "Moments the reviewer pinned (they paused the video there and wrote this; the "
            "stream time is exact, so use it, snapped to the nearest line, rather than guessing "
            "where the note means):", *out]


def plan(cfg: dict, sdir: Path, key: str, st: dict, row: dict, note: str,
         talk: list[dict] | None = None) -> tuple[dict, float]:
    """The model's edits for the note; talk (#306): the plans so far and the replies to them."""
    from .llm import Claude
    from .prompts import Prompts
    from .shorts import layouts_of

    rc = cfg["retake"]
    prompts = Prompts(cfg)
    prompts.vars["shorts_max_s"] = cfg["shorts"]["max_s"]
    prompts.vars["short_thumbnail"] = (
        "A Short's cover is drawn from its clip's cover (the same frame and words, vertical): a new "
        "Short cover or new words change its clip's cover too." if short_covers(cfg) else "Shorts have no thumbnail.")
    schema = json.loads(json.dumps(SCHEMA_BASE))
    if st["kind"] == "short":
        schema["properties"]["layout"] = {"anyOf": [{"type": "null"}, {
            "type": "string", "enum": list(layouts_of(cfg["shorts"]))}]}
    story = is_story(sdir)
    if story:   # #545: a part of it shortened or left out, not only the video's own ends
        schema["properties"]["story_parts"] = STORY_PARTS
        schema["required"].append("story_parts")
    claude = Claude(cfg)
    user = "\n".join([context(cfg, sdir, key, st, row), *pinned_lines(sdir, st, note, sdir / "review" / f"{key}.mp4")]) \
        + f"\n\nReviewer's retake note:\n{note}"
    for t in talk or []:
        user += ("\n\nYour plan:\n" + "\n".join(f"- {w}" for w in [t.get("summary") or "", *t.get("words", [])] if w)
                 + f"\n\nReviewer's reply:\n{t['text']}")
    if talk:
        # #507: a correction lost to the system prompt's rules, and the model kept its old trim
        user += ("\n\nPlan again from the whole conversation: the last reply corrects or adds to "
                 "your plan, and it wins over your earlier plan. A number of seconds in it is "
                 "exact: count it from the current cut above, not from your earlier plan, unless "
                 "the reply says it is on top of that plan (\"another second\", \"one more\"). "
                 "Write the full plan, not only what changed.")
    out, meta = claude.json_call(rc["model"], prompts.get("retake"), user, schema, rc["effort"])
    if out is None:
        out = {"summary": "", "trim": None, "layout": None, "title": None, "description": None,
               "hashtags": None, "thumbnail": None, "question": None,
               "unsupported": f"The model declined this note ({meta.get('refusal')})."}
    if st["kind"] != "short":
        out["layout"] = None
    if not story:
        out.pop("story_parts", None)
    if st["kind"] == "short" and not short_covers(cfg):
        out["thumbnail"] = None
    return out, claude.cost


def short_covers(cfg: dict) -> bool:
    """#306: Shorts' covers go up ([youtube] short_thumbnails), drawn from their clips' enquirer
    covers, so a retake may plan one."""
    return bool(cfg["youtube"]["short_thumbnails"]) and cfg["thumbnail"]["style"] == "enquirer"


def clip_of(sdir: Path, st: dict) -> str | None:
    """The review key of the clip a Short is cut from (its cover is drawn from that one's): the
    clip its shorts.json entry names ("clip": 03_t12_<slug>.mp4), else the one of its number
    (v03_t12 is cut from c03_t12); not just any with its id, which a rescore can give to another
    moment."""
    state = jsonstate.read_or(sdir / "review_state.json", {}) or {}
    side = (jsonstate.read_or(sdir / "shorts.json", {}) or {}).get(short_key(st)) or {}
    n = side["clip"].split("_", 1)[0] if side.get("clip") else short_key(st).split("_", 1)[0][1:]
    key = f"c{n}_{st['id']}"
    x = state.get(key) or {}
    return key if x.get("kind") == "pick" and x.get("id") == st["id"] else None


def clip_up(cfg: dict, sdir: Path, clip: str | None) -> bool:
    """The Short's clip is on YouTube: its cover there can't change (a Short's is drawn from it)."""
    from . import actions

    return bool(clip and (actions.describe(cfg, sdir, links=False).get(clip) or {}).get("uploaded"))


# ---------- applying it ----------

def nearest_cut(words: list[dict], t: float, pad: float, start: bool, fallback: float) -> float:
    """#507: a start or end asked for inside a word goes to the nearer of the gaps on either side
    of it (snap_window always goes outward, keeping the word: up to a word and a pad further from
    what was asked). Outside a word: fallback (snap_window's, which keeps clear of the next one)."""
    k = next((i for i, w in enumerate(words) if w["start"] < t < w["end"]), None)
    if k is None:
        return fallback

    def gap(i: int) -> float | None:   # the cut in the gap before words[i] (i == len: after the last)
        prev = words[i - 1] if i > 0 else None
        nxt = words[i] if i < len(words) else None
        if start:   # the video begins on nxt
            if nxt is None:
                return None
            return max(0.0, nxt["start"] - pad if prev is None else max(nxt["start"] - pad, (prev["end"] + nxt["start"]) / 2))
        if prev is None:   # the video stops after prev
            return None
        return prev["end"] + pad if nxt is None else min(prev["end"] + pad, (prev["end"] + nxt["start"]) / 2)

    cuts = [c for c in (gap(k), gap(k + 1)) if c is not None]
    return round(min(cuts, key=lambda c: abs(c - t)), 3) if cuts else fallback


def snap_trim(cfg: dict, sdir: Path, st: dict, trim: dict) -> tuple[float, float] | None:
    from .shorts import grow_window, snap_window
    from .transcript import load_words

    meta = jsonstate.read(sdir / "meta.json", {})
    end = float(meta.get("duration_s") or trim["end_s"])
    a = max(0.0, float(trim["start_s"]))
    b = min(float(trim["end_s"]), end)
    if b - a < 3:
        raise ValueError(f"trim {a:.1f}-{b:.1f} s is too short")
    sc = cfg["shorts"]
    words = load_words(sdir)
    cur = window(sdir, st)
    sa, sb = snap_window(words, a, b, sc["pad_s"])  # never in the middle of a word
    if not cur:
        a, b = sa, sb
    else:  # an end the note didn't move stays exactly where it is, one it did goes to the nearest gap (#507)
        a = nearest_cut(words, a, sc["pad_s"], True, sa) if abs(a - cur[0]) >= 0.3 else cur[0]
        b = nearest_cut(words, b, sc["pad_s"], False, sb) if abs(b - cur[1]) >= 0.3 else cur[1]
    # #77 L16: no Short under min_s. Snapping can drop silence at the ends, so the
    # check comes after it, and the grown window is snapped again.
    if st["kind"] == "short" and b - a < sc["min_s"]:
        a, b = grow_window(words, a, b, sc["min_s"], sc["max_s"] - 2 * sc["pad_s"], 0.0, end)
        a, b = snap_window(words, a, b, sc["pad_s"])
    if st["kind"] == "short":
        b = min(b, a + sc["max_s"])
    if b - a < 3:  # snapping can shrink a window with little speech in it
        raise ValueError(f"trim {a:.1f}-{b:.1f} s is too short")
    if cur and abs(cur[0] - a) < 0.3 and abs(cur[1] - b) < 0.3:
        return None  # what it already is
    return round(a, 3), round(b, 3)


def kept_by(sdir: Path, st: dict) -> list[str]:
    """#306: the compilations with this segment in them, which keep their cut when it's trimmed
    (each changes only when it is retaken itself)."""
    if st["kind"] != "segment":
        return []
    comps = (jsonstate.read_or(sdir / "segments.json", {}) or {}).get("compilations") or []
    return [f"comp-{c['file'].removesuffix('.mp4')}" for c in comps if st["id"] in c["segments"]]


def trim_words(cur: tuple[float, float], win: tuple[float, float], asked: dict,
               lengths: tuple[float, float] | None = None, k: float | None = None,
               limits: bool = False) -> list[str]:
    """A trim in plain words: which end moves by how much (on the stream's clock), the new
    length, and whether snapping moved it from what was asked. lengths: (now, after) when they
    aren't the windows' (trim_lengths); k: the keyframe the new cut starts on."""
    from .timefmt import clock, length

    (a0, b0), (a, b) = cur, win
    now, after = lengths or (b0 - a0, b - a)
    out = []
    for what, d, t in (("Starts", a - a0, a), ("Ends", b - b0, b)):
        if abs(d) >= 0.3:
            out.append(f"{what} {abs(d):.1f} s {'later' if d > 0 else 'earlier'} (at {clock(t)} in the stream)"
                       + (f"; the video starts {a - k:.1f} s before that, on the keyframe (its cut copies the stream)"
                          if what == "Starts" and k is not None and a - k >= 0.3 else ""))
    # an end that landed off what was asked, even back where it was; not one asked to stay (within 0.5 s)
    off = [(what, t - asked[f"{what.lower()}_s"]) for what, t0, t in (("Start", a0, a), ("End", b0, b))
           if abs(t - asked[f"{what.lower()}_s"]) >= 0.3
           and (abs(t - t0) >= 0.3 or abs(asked[f"{what.lower()}_s"] - t0) >= 0.5)]
    far = [f"{what.lower()}s {abs(d):.1f} s {'later' if d > 0 else 'earlier'} than asked"
           for what, d in off if abs(d) >= 1.0]   # #507: say how far, not only that it moved
    # limits: a Short grown to min_s or held to max_s (settle_plan knows), not only a word gap
    why = "at a clean cut between words, within a Short's length limits" if limits else "at the nearest clean cut between words"
    out.append(f"Runs {length(after)} instead of {length(now)}"
               + (f"; {' and '.join(far)}, {why}" if far
                  else "; moved to a clean cut between words, within a Short's length limits" if off and limits
                  else "; moved to the nearest clean cut, between words" if off else ""))
    return out


SECONDS = re.compile(r"(?<![\d:.])(\d+(?:\.\d+)?)\s*(?:s\b|secs?\b|seconds?\b)", re.IGNORECASE)


# what a number in a summary is about: the word before it that names an end or a length
CLAIM = re.compile(r"\b(start|begin|open|end|stop|finish|run|long|length|instead)(?:s|es)?\b", re.IGNORECASE)
ABOUT = {"start": "start", "begin": "start", "open": "start", "end": "end", "stop": "end", "finish": "end",
         "run": "after", "long": "after", "length": "after", "instead": "now"}


def summary_agrees(summary: str, cur: tuple[float, float], win: tuple[float, float],
                   lengths: tuple[float, float] | None = None) -> bool:
    """#507: whether each number of seconds in the model's summary is true of the trim, read
    against what it's about: an end ("Start 3 s later": how far that end moves, that way, within
    0.75 s or 15%, or its stream time, new or kept) or a length ("Runs 41 s": the new one;
    "instead of 60 s": the old; lengths: trim_lengths' when they aren't the windows'). A number
    about neither can't be checked, and fails. A replan once said "End 1 s earlier, at 9205.8 s"
    over a trim that ended 2 s earlier, at 9207.9."""
    (a0, b0), (a, b) = cur, win
    now, after = lengths or (b0 - a0, b - a)
    ends = {"start": (a - a0, a, a0), "end": (b - b0, b, b0)}
    for clause in re.split(r"[;]|\.(?!\d)", summary or ""):
        nums = list(SECONDS.finditer(clause))
        for i, m in enumerate(nums):
            n = float(m.group(1))
            kws = [k for k in CLAIM.finditer(clause) if k.start() < m.start()] \
                or [k for k in CLAIM.finditer(clause) if k.start() > m.end()][:1]
            about = ABOUT[kws[-1].group(1).lower()] if kws else None
            stop = nums[i + 1].start() if i + 1 < len(nums) else len(clause)
            way = re.search(r"\b(later|earlier)\b", clause[(nums[i - 1].end() if i else 0):stop], re.IGNORECASE)
            sign = 0 if not way else 1 if way.group(1).lower() == "later" else -1
            if about in ends:
                d, t, t0 = ends[about]
                was = re.search(r"\b(stays?|kept|keeps?|still|was|from|instead)\b", clause, re.IGNORECASE)
                ok = (abs(n - abs(d)) <= max(0.75, 0.15 * abs(d)) and abs(d) >= 0.3 and (sign == 0 or sign * d > 0)
                      or abs(n - t) <= 1.0 or bool(was) and abs(n - t0) <= 1.0)   # the old time only as the old one
            elif about in ("after", "now"):
                ok = abs(n - (after if about == "after" else now)) <= 1.0
            else:
                ok = False
            if not ok:
                return False
    return True


STREAM_TIME = re.compile(r"\s*\((?:at\s+)?(?P<b>\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)\)"
                         r"|(?P<lead>,)?\s+at\s+(?P<a>\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)\b(?P<tail>,(?=\s))?",
                         re.IGNORECASE)


def drop_stream_times(summary: str, cur: tuple[float, float], win: tuple[float, float]) -> str:
    """#521: a summary that summary_agrees let through without the stream times it quotes ("Start
    3 s later (9169.4 s)", "the end stays at 9209.6 s"): the lines below give them as h:mm:ss.
    Only a bracketed or "at" number within 1 s of an end's time, new or old, goes; a move or a
    length stays. "" when only an end's name is left ("Start at 9169.4 s." would be "Start.")."""
    times = (*cur, *win)

    text = summary or ""

    def cut(m: re.Match) -> str:
        n = float(m.group("b") or m.group("a"))
        clause = re.split(r"[;]|\.(?!\d)", text[:m.start()])[-1]
        kws = list(CLAIM.finditer(clause))
        if kws and ABOUT[kws[-1].group(1).lower()] in ("after", "now"):   # a length ("Runs (40 s)"), kept
            return m.group(0)
        if not any(abs(n - t) <= 1.0 for t in times):
            return m.group(0)
        return "," if m.group("lead") and m.group("tail") else ""   # "later, at 9169 s, on the laugh"

    out = re.sub(r"\s+([;.,])", r"\1", STREAM_TIME.sub(cut, text)).strip()
    said = [w for w in re.findall(r"[A-Za-z]+", CLAIM.sub("", out)) if w.lower() not in ("the", "a", "it", "its")]
    return out if said or out == text.strip() else ""   # "Start." says nothing; "Start later." does


def trim_lengths(sdir: Path, st: dict, cur: tuple[float, float],
                 win: tuple[float, float]) -> tuple[tuple[float, float], float | None]:
    """((how long it runs now, how long it will), the keyframe the new cut starts on or None)
    for trim_words. A segment's file, and a compilation's part, starts on the keyframe before
    its start (the cut copies the stream), and a compilation runs its parts, not the stream
    between them (Copilot on #488)."""
    (a0, b0), (a, b) = cur, win
    if st["kind"] == "short":   # a tightened Short runs without its pauses ([edit] tighten)
        side = jsonstate.read_or(sdir / Path(st["file"].replace("\\", "/")).with_suffix(".json"), {}) or {}
        base = side.get("in_s", a0)
        pauses = [(base + c["from"], base + c["to"]) for c in (side.get("tightened") or {}).get("pauses") or []]

        def gone(x: float, y: float) -> float:
            return sum(max(0.0, min(t, y) - max(f, x)) for f, t in pauses)
        return (b0 - a0 - gone(a0, b0), b - a - gone(a, b)), None
    if st["kind"] not in ("segment", "compilation"):
        return (b0 - a0, b - a), None
    k = None
    if abs(a - a0) >= 0.3:
        try:
            from .cut import keyframe_before
            from .media import source_file

            k = keyframe_before(sdir, source_file(sdir), a)
        except Exception:  # noqa: BLE001 - no source or no ffprobe: the words go without it
            k = None
    side = jsonstate.read_or(sdir / Path(st["file"].replace("\\", "/")).with_suffix(".json"), {}) or {}
    if st["kind"] == "segment":
        lead = side.get("cut_start_s", a0)
        return (b0 - lead, b - (lead if abs(a - a0) < 0.3 else k if k is not None else a)), k
    parts = side.get("parts") or []   # [file start, end, offset in the join] each
    if parts:
        first, now = parts[0][0], sum(e - f for f, e, _ in parts)
        start = first if abs(a - a0) < 0.3 else k if k is not None else a
        return (now, now - (start - first) - (parts[-1][1] - b)), k
    try:
        gaps = (b0 - a0) - sum(x["end_s"] - x["start_s"] for x in comp_segments(sdir, st))
    except (KeyError, StopIteration, ValueError):
        gaps = 0.0
    return (b0 - a0 - gaps, b - a - gaps), k


def settle_plan(cfg: dict, sdir: Path, st: dict, row: dict, p: dict) -> list[str]:  # noqa: C901
    """#306: the plan as it will happen, in plain words, one line an edit. Fixes it in place:
    the trim's snapped window (p["window"], what apply cuts), no edit a video that's up can't
    take (only its title changes there), and what it can't do in p["unsupported"]."""
    cant = [p["unsupported"].strip()] if (p.get("unsupported") or "").strip() else []
    p.pop("window", None)
    if row.get("uploaded"):
        gone = [w for k, w in (("trim", "the cut"), ("layout", "the layout"), ("thumbnail", "the cover"),
                               ("description", "the description"), ("hashtags", "the hashtags"))
                if p.get(k) or (k == "trim" and p.get("story_parts"))]   # #545: a story's parts are its cut
        if gone:
            p.update(trim=None, layout=None, thumbnail=None, description=None, hashtags=None)
            if "story_parts" in p:
                p["story_parts"] = None
        # an Undo's way back to the old video, layout, cover or story: none of those can change now
        restores = [k for k in ("cut_restore", "layout_restore", "cover_restore", "story_restore") if p.get(k)]
        for k in restores:
            p.pop(k)
        if gone or restores:
            cant.append(f"It's on YouTube already, so {' and '.join(gone) or 'the video'} can't change there "
                        "(only its title can); a new upload would be a new video.")
    lines = []
    if st["kind"] == "segment" and is_story(sdir):
        p.setdefault("story_parts", None)
        if p.get("trim") or p.get("story_parts"):   # #545: an edit of story.json, said as it will be
            lines += settle_story(cfg, sdir, st, p, cant)
    elif p.get("trim"):
        try:
            win = snap_trim(cfg, sdir, st, p["trim"])
            if win and st["kind"] == "compilation":
                comp_edits(comp_segments(sdir, st), *win)   # refuses a trim that cuts a part away
            others = kept_by(sdir, st) if win else []
            cur = window(sdir, st)
        except (ValueError, ClipperError, KeyError, StopIteration) as e:   # its pick or segment gone too
            win, others, cur = None, [], None
            cant.append(f"Not the trim: {e or type(e).__name__}.")
        if win and cur:
            p["window"] = list(win)
            lengths, k = trim_lengths(sdir, st, cur, win)
            if not summary_agrees(p.get("summary") or "", cur, win, lengths):   # #507: the words below say what it cuts
                p["summary_dropped"], p["summary"] = p.get("summary"), ""
            elif p.get("summary") and (shown := drop_stream_times(p["summary"], cur, win)) != p["summary"]:
                p["summary_model"], p["summary"] = p["summary"], shown   # the model's words, kept for a look later
            sc = cfg["shorts"]
            asked = float(p["trim"]["end_s"]) - float(p["trim"]["start_s"])
            limits = st["kind"] == "short" and (asked < sc["min_s"] or win[1] - win[0] >= sc["max_s"] - 0.01)
            lines += trim_words(cur, win, p["trim"], lengths, k, limits=limits)
            if others:
                lines.append(f"{', '.join(others)} keep{'s' if len(others) == 1 else ''} {'its' if len(others) == 1 else 'their'} "
                             "cut (a compilation changes only when it's retaken itself)")
        else:
            p["trim"] = None
    if p.get("layout"):
        cur = jsonstate.read_or(sdir / "shorts.json", {}).get(short_key(st), {}).get("layout")
        if p["layout"] == cur:
            p["layout"] = None
        else:
            lines.append(f"Layout {cur or '?'} -> {p['layout']}")
    if p.get("title"):
        lines.append(f"Title: {p['title'].strip()}" + (" (renames the video on YouTube)" if row.get("uploaded") else ""))
    if p.get("description"):
        lines.append("A new description")
    if p.get("hashtags"):
        lines.append(f"Hashtags: {p['hashtags'].strip()}")
    th = p.get("thumbnail") or {}
    if st["kind"] == "short" and (th.get("redo") or th.get("text")):   # #306: drawn from its clip's
        clip = clip_of(sdir, st) if short_covers(cfg) else None
        up = clip_up(cfg, sdir, clip)
        if not clip or up:
            p["thumbnail"] = th = {}
            cant.append("Not the cover: " + (
                "a Short's cover is its clip's, and that one is on YouTube already." if up else
                "a Short's cover is its clip's, and this one has no clip in review." if short_covers(cfg)
                else "Shorts' covers aren't on ([youtube] short_thumbnails)."))
        else:
            th["clip"] = clip
            lines.append(f"The Short's cover is drawn from its clip's: {sdir.name}/{clip.split('_')[0]}'s cover changes too")
    if (p.get("cover_restore") or {}).get("clip") and clip_up(cfg, sdir, p["cover_restore"]["clip"]):
        p.pop("cover_restore")   # an Undo of a Short's cover: its clip went up since
        cant.append("Not the cover: a Short's cover is its clip's, and that one is on YouTube already.")
    if th.get("redo"):
        lines.append("A new cover" + (f": {th['guidance'].strip()}" if (th.get("guidance") or "").strip() else ""))
    if th.get("text"):
        lines.append(f"Cover words: {th['text'].strip()}")
    p["unsupported"] = " ".join(cant) or None
    if p["unsupported"]:
        lines.append(f"Can't do: {p['unsupported']}")
    if (p.get("question") or "").strip():
        lines.append(f"Question: {p['question'].strip()}")
    return lines


def story_summary_agrees(summary: str, info: dict, now: float, after: float) -> bool:
    """#545: whether each number of seconds in a story plan's summary is something the edit
    makes, read against what it's about, as summary_agrees does (Grok on #546): a start or an
    end, the seconds the video loses there or a part edit's move of that end; a length, the
    new one ("runs") or the old ("instead of"); anything else ("shorten P03 by 3 s"), any of
    those or a part it leaves out. Within 0.75 s or 15%."""
    mv = info.get("moves") or {}
    ends = {"start": [info.get("start", 0.0), *mv.get("start", [])], "end": [info.get("end", 0.0), *mv.get("end", [])]}
    anything = [now - after, *ends["start"], *ends["end"], *mv.get("dropped", [])]
    for clause in re.split(r"[;]|\.(?!\d)", summary or ""):
        nums = list(SECONDS.finditer(clause))
        for i, m in enumerate(nums):
            n = float(m.group(1))
            kws = [k for k in CLAIM.finditer(clause) if k.start() < m.start()] \
                or [k for k in CLAIM.finditer(clause) if k.start() > m.end()][:1]
            about = ABOUT[kws[-1].group(1).lower()] if kws else None
            # Grok on #546: a story's edit only cuts, so a start goes later and an end earlier; the
            # way said after this number (before the next), else before it, is this one's
            stop = nums[i + 1].start() if i + 1 < len(nums) else len(clause)
            way = re.search(r"\b(later|earlier|sooner)\b", clause[m.end():stop], re.IGNORECASE) \
                or re.search(r"\b(later|earlier|sooner)\b", clause[(nums[i - 1].end() if i else 0):m.start()], re.IGNORECASE)
            wrong = way and about in ("start", "end") and \
                (way.group(1).lower() == "later") != (about == "start")
            if about in ("after", "now"):
                ok = abs(n - (after if about == "after" else now)) <= 1.0
            else:
                ok = not wrong and any(d >= 0.3 and abs(n - d) <= max(0.75, 0.15 * d) for d in ends.get(about, anything))
            if not ok:
                return False
    return True


def snap_parts(cfg: dict, sdir: Path, edits: list[dict]) -> list[dict]:
    """A story's part edits with each new start or end at the nearest gap between words of the
    story's own video (its words.jsonl, on the video's clock), never inside a word. A gap that
    falls within 0.3 s of the part's own edge, where the edit is refused, gives way to the one on
    the other side of the word, inside the part (Grok on #546)."""
    from . import story_edit
    from .transcript import load_words

    try:
        words = load_words(sdir)
        span = {x["part"]["id"]: (x["t0"], x["t1"]) for x in
                story_edit.pieces(cfg, sdir, jsonstate.read(sdir / "story.json", {}) or {}) if "part" in x}
    except (OSError, ValueError, KeyError, ClipperError):
        return edits
    pad, out = cfg["shorts"]["pad_s"], []
    for e in edits:
        e = dict(e)
        t0, t1 = span.get(e.get("part"), (None, None))
        for k, start in (("start_s", True), ("end_s", False)):
            if e.get(k) is None:
                continue
            t = float(e[k])
            v = nearest_cut(words, t, pad, start, t)
            if t0 is not None and (v <= t0 + 0.3 if start else v >= t1 - 0.3):
                v = inward_gap(words, t, pad, start, v)
            e[k] = round(v, 3)
        out.append(e)
    return out


def inward_gap(words: list[dict], t: float, pad: float, start: bool, fallback: float) -> float:
    """The gap on the inner side of the word t is in: after it for a start (the part begins on
    the next word), before it for an end (the part ends on the word before)."""
    k = next((i for i, w in enumerate(words) if w["start"] < t < w["end"]), None)
    if k is None:
        return fallback
    if start:
        nxt = words[k + 1]["start"] if k + 1 < len(words) else None
        return words[k]["end"] + pad if nxt is None else max(words[k]["end"], min(words[k]["end"] + pad, (words[k]["end"] + nxt) / 2))
    prev = words[k - 1]["end"] if k > 0 else None
    return words[k]["start"] - pad if prev is None else min(words[k]["start"], max(words[k]["start"] - pad, (prev + words[k]["start"]) / 2))


def settle_story(cfg: dict, sdir: Path, st: dict, p: dict, cant: list[str]) -> list[str]:
    """#545: a story's trim and part edits as story_edit.trim_plan makes them: its lines, the
    new length from the edit itself, and no edit at all when it would change nothing (an end
    that lands in a card, which is kept whole), said in cant, so there's no Apply."""
    from .story_edit import trim_plan
    from .timefmt import length

    try:
        cur = window(sdir, st)
        if not cur:
            raise ValueError("no cut to trim")
        win = cur
        if p.get("trim"):
            try:
                win = snap_trim(cfg, sdir, st, p["trim"])
            except (ValueError, ClipperError) as e:
                if not p.get("story_parts"):
                    raise
                cant.append(f"Not the trim: {e or type(e).__name__}.")   # Grok on #546: the part edits stand
                win = None
            if win is None:   # the trim is the cut as it is (or refused): the part edits alone
                if not p.get("story_parts"):
                    raise ValueError("the trim is the cut as it is")
                p["trim"], win = None, cur
        if p.get("story_parts"):   # Grok on #546: a part's new end at a gap between words, as a trim's
            p["story_parts"] = snap_parts(cfg, sdir, p["story_parts"])
        info: dict = {}
        data, words, (now, after) = trim_plan(cfg, sdir, *win, parts=p.get("story_parts"), info=info)
    except (ValueError, ClipperError, OSError, KeyError, StopIteration, TypeError) as e:
        p.update(trim=None, story_parts=None)
        cant.append(f"Not the trim: {e or type(e).__name__}.")
        return []
    if data == jsonstate.read(sdir / "story.json", {}):
        p.update(trim=None, story_parts=None)
        cant.append("Not the trim: it would change nothing in the story ("
                    + ("; ".join(words) or "the times asked for move nothing") + ").")
        return []
    p["window"] = list(info["window"])   # where it really starts and ends: a card an end lands in is kept
    if not story_summary_agrees(p.get("summary") or "", info, now, after):
        p["summary_dropped"], p["summary"] = p.get("summary"), ""   # Grok on #546: as summary_agrees does
    out = list(words)
    if abs(after - now) >= 0.5:
        out.append(f"Runs {length(after)} instead of {length(now)}")
    return [*out, "The story is cut again from its parts (one from another site is downloaded again)"]


def preview_pieces(cur: tuple[float, float], win: tuple[float, float], s: float) -> list[tuple[float, str]]:
    """(stream time, label) of each s-second piece of a trim's preview: for each end the trim
    moves, its last (or first) s seconds as the video is and as the plan makes it."""
    return [(x, label) for x, _n, label in preview_spans(cur, win, s)]


def preview_spans(cur: tuple[float, float], win: tuple[float, float],
                  s: float) -> list[tuple[float, float, str]]:
    """preview_pieces with each piece's length: s seconds, or less where the video (as it is,
    or as the plan makes it) is shorter, so no piece shows footage outside it."""
    (a0, b0), (a, b) = cur, win
    out = []
    if abs(a - a0) >= 0.3:
        out += [(max(0.0, a0), min(s, b0 - a0), "BEFORE - how it starts now"),
                (max(0.0, a), min(s, b - a), "AFTER - how it would start")]
    if abs(b - b0) >= 0.3:
        x0, x = max(0.0, a0, b0 - s), max(0.0, a, b - s)
        out += [(x0, b0 - x0, "BEFORE - how it ends now"), (x, b - x, "AFTER - how it would end")]
    return [p for p in out if p[1] > 0]


def trim_preview(cfg: dict, sdir: Path, key: str, cid: str, cur: tuple[float, float],
                 win: tuple[float, float], src: Path | None = None) -> str | None:
    """#306: a short low-res video of the trim (preview_pieces, each labelled), from the stream's
    source with local ffmpeg: PLAN_DIR/<key>.<plan>.mp4, its path in the stream, or None when
    [retake] preview_s is 0, nothing moves or it can't be made (a plan goes out without it).
    src: the video the times are in, when it isn't the stream's source (a story's own)."""
    import subprocess

    from .cut import encode_args
    from .media import source_file
    from .receipts import esc, first_font

    s = float(cfg["retake"]["preview_s"] or 0)
    pieces = preview_spans(cur, win, s) if s > 0 else []
    if not pieces:
        return None
    try:
        src = src or source_file(sdir)
        rc = cfg["review"]
        codec = rc["preview_codec"] or cfg["cut"]["clip_codec"]
        codec = "libx264" if codec in ("copy", "h264_vaapi") else codec   # one filter graph, no hwupload
        try:
            font = first_font(cfg["receipts"]["text_fonts"])
        except (ClipperError, KeyError):
            font = None
        dst = sdir / PLAN_DIR / f"{key}.{re.sub(r'[^A-Za-z0-9_-]+', '-', cid)}.mp4"
        dst.parent.mkdir(parents=True, exist_ok=True)
        inputs = [a for x, n, _ in pieces
                  for a in ("-protocol_whitelist", "file", "-ss", f"{x:.3f}", "-t", f"{n:.3f}", "-i", str(src))]
        args = [x if x != "192k" else "96k" for x in encode_args(codec, rc["preview_quality"])]
        for labelled in ([True, False] if font else [False]):   # an ffmpeg without drawtext: no labels
            graph = []
            for i, (_, _n, label) in enumerate(pieces):
                draw = (f",drawtext=fontfile={esc(font)}:text='{label}':x=(w-tw)/2:y=h-th-24:fontsize=26:"
                        "fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=8") if labelled else ""
                graph.append(f"[{i}:v:0]setpts=PTS-STARTPTS,scale=-2:360,fps={rc['preview_fps']},setsar=1{draw}[v{i}];"
                             f"[{i}:a:0]aresample=48000,asetpts=PTS-STARTPTS[a{i}]")
            graph.append("".join(f"[v{i}][a{i}]" for i in range(len(pieces)))
                         + f"concat=n={len(pieces)}:v=1:a=1[vc][a];[vc]{'format=nv12' if codec == 'h264_qsv' else 'null'}[v]")
            try:
                with atomic.replacing(dst, ".mp4") as tmp:
                    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                                    "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]", *args,
                                    "-movflags", "+faststart", str(tmp)], check=True, capture_output=True)
                break
            except subprocess.CalledProcessError as e:
                if not labelled:
                    tail = (e.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
                    raise ClipperError(f"ffmpeg: {tail[0] if tail else e}") from None
        for old in dst.parent.glob(f"{key}.*.mp4"):   # the item's earlier plans' previews
            if old != dst and not atomic.is_temp(old.name):
                old.unlink(missing_ok=True)
        return dst.relative_to(sdir).as_posix()
    except (OSError, ClipperError) as e:
        print(f"  {sdir.name}/{key}: no trim preview: {type(e).__name__}: {e}", flush=True)
        return None


def is_story(sdir: Path) -> bool:
    return (jsonstate.read_or(sdir / "meta.json", {}) or {}).get("kind") == "story"


def story_lines(cfg: dict, sdir: Path) -> list[str]:
    """#545: the story's video piece by piece on its own clock, so a note about one part
    ("make the Denny Love part shorter") can be planned as an edit of that part."""
    from . import story_edit

    try:
        seq = story_edit.pieces(cfg, sdir, jsonstate.read(sdir / "story.json", {}) or {})
    except (ClipperError, OSError, KeyError, ValueError):
        return []
    names = {"tldr": "the short version", "close": "where it stands"}
    out = ["Story pieces, on the video's clock (cards are narration, kept whole):"]
    for x in seq:
        if "part" in x:
            q = x["part"]
            out.append(f"  {x['t0']:.1f}-{x['t1']:.1f} s part {q['id']}: {q.get('chapter') or ''!r}, "
                       f"{q.get('channel') or '?'}{', ' + q['date'] if q.get('date') else ''}")
        else:
            out.append(f"  {x['t0']:.1f}-{x['t1']:.1f} s card {x['card']}"
                       + (f" ({names[x['card']]})" if x["card"] in names else " (lead-in)"))
    return out


def trim_story(cfg: dict, sdir: Path, st: dict, a: float, b: float, p: dict) -> None:
    """#306: a story's video trimmed: story.json edited (story_edit.trim_edit; an Undo puts the
    kept one back) and the story cut again, its draft's chapters from the new cut."""
    from . import story_edit

    if p.get("story_restore"):
        data = jsonstate.read(sdir / p["story_restore"], {})
        if not data:
            raise ClipperError(f"the edit before the retake is gone ({p['story_restore']})")
    else:
        data, _ = story_edit.trim_edit(cfg, sdir, a, b, parts=p.get("story_parts"))
    story_edit.apply_trim(cfg, sdir, data)
    seg = next(x for x in jsonstate.read(sdir / "segments.json", {})["segments"] if x["id"] == st["id"])
    side = jsonstate.read_or((sdir / "segments" / seg["file"]).with_suffix(".json"), {}) or {}
    rewrite_draft(cfg, sdir / "metadata" / "segments" / f"{Path(seg['file']).stem}.json", side.get("chapters") or [])


def trim_pick(cfg: dict, sdir: Path, st: dict, a: float, b: float) -> None:
    from .cut import cut_picks

    with jsonstate.update(sdir / "candidates.json", {}) as data:
        rec = pick_record(data, st)
        was = {k: rec[k] for k in ("in_s", "out_s", "orig_in_s", "orig_out_s") if k in rec}
        rec.setdefault("orig_in_s", rec["in_s"])
        rec.setdefault("orig_out_s", rec["out_s"])
        rec["in_s"], rec["out_s"] = a, b
    try:
        cut_picks(sdir, cfg, ids=[st["id"]])
    except BaseException:   # the cut failed: the points go back with the video still the old one
        with jsonstate.update(sdir / "candidates.json", {}) as data:
            rec = next(r for r in data["pass_a"] if r["id"] == st["id"])
            for k in ("orig_in_s", "orig_out_s"):
                rec.pop(k, None)
            rec.update(was)
        raise


def trim_short(cfg: dict, sdir: Path, st: dict, a: float, b: float) -> None:
    from . import shorts

    with jsonstate.update(sdir / "shorts.json", {}) as data:  # the worker may be rendering
        rec = data.setdefault(short_key(st), {})
        was = rec.get("window_override")
        rec["window_override"] = [a, b]
    try:
        shorts.run(sdir, cfg, ids=[short_key(st).split("_")[0]])
    except BaseException:   # the render failed: the old window stays, as the video does
        with jsonstate.update(sdir / "shorts.json", {}) as data:
            rec = data.setdefault(short_key(st), {})
            if was is None:
                rec.pop("window_override", None)
            else:
                rec["window_override"] = was
        raise


def shift_chapters(chapters: list[dict], delta: float, dur: float) -> list[dict]:
    out = [{**c, "t": round(c["t"] - delta, 1)} for c in chapters]
    out = [c for c in out if -60 < c["t"] < dur - 30]
    if out:
        out[0]["t"] = 0.0
        out = [c for i, c in enumerate(out) if i == 0 or c["t"] > 0]
    return out if len(out) >= 3 else []


def rewrite_draft(cfg: dict, path: Path, chapters: list[dict]) -> None:
    from .bleep import Bleeper
    from .meta import description

    if not path.exists():
        return
    bc = cfg["bleep"]
    mask = Bleeper({**bc, "patterns": bc["patterns"] if bc["mode"] != "off" else []}).mask
    with jsonstate.update(path, {}) as d:
        d["chapters"] = chapters
        d["description"] = mask(description(d["lead"], d["body"], chapters, d["credit"],
                                            d["hashtags"]))


def trim_segment(cfg: dict, sdir: Path, st: dict, a: float, b: float) -> None:
    """Re-cut the segment and shift its chapters. #306: the compilations it is part of keep
    their cut: each gets the segment's old in and out points as its own (parts_override), so
    it neither changes now nor takes the trim when it is cut again."""
    from .cut import cut_segments

    if (jsonstate.read(sdir / "meta.json", {}) or {}).get("kind") == "story":
        story = sdir.name.removeprefix("story-")
        raise ClipperError(f"a story's video is an edit of other videos: trim its parts in {sdir.name}/story.json, "
                           f"then clippa story cut {story}")
    sid = st["id"]
    with jsonstate.update(sdir / "segments.json", {}) as data:
        seg = next(x for x in data["segments"] if x["id"] == sid)
        before_seg = dict(seg)
        before_over = {c["file"]: json.loads(json.dumps(c.get("parts_override")))
                       for c in data.get("compilations", []) if sid in c["segments"]}
        delta, was = a - seg["start_s"], [seg["start_s"], seg["end_s"]]
        seg.setdefault("orig_start_s", seg["start_s"])
        seg.setdefault("orig_end_s", seg["end_s"])
        seg["start_s"], seg["end_s"], seg["duration_s"] = a, b, round(b - a, 1)
        for c in data.get("compilations", []):
            if sid in c["segments"]:
                over = c.setdefault("parts_override", {})
                over.setdefault(sid, was)
                if abs(over[sid][0] - a) < 0.05 and abs(over[sid][1] - b) < 0.05:
                    del over[sid]   # the segment is back to the compilation's part (an Undo)
                if not over:
                    c.pop("parts_override")
    try:
        cut_segments(sdir, cfg, ids=[sid])
    except BaseException:   # the cut failed: the points (and its compilations' parts) go back
        with jsonstate.update(sdir / "segments.json", {}) as data:
            row = next(x for x in data["segments"] if x["id"] == sid)
            row.clear()
            row.update(before_seg)
            for c in data.get("compilations", []):
                if c["file"] in before_over:
                    if before_over[c["file"]] is None:
                        c.pop("parts_override", None)
                    else:
                        c["parts_override"] = before_over[c["file"]]
        raise
    draft = sdir / "metadata" / "segments" / f"{Path(seg['file']).stem}.json"
    if draft.exists():
        rewrite_draft(cfg, draft, shift_chapters(jsonstate.read(draft, {}).get("chapters", []),
                                                 delta, seg["duration_s"]))


def comp_chapters(cfg: dict, sdir: Path, c: dict) -> None:
    """The compilation's description chapters, from its cut (compilations/<topic>.json): each
    part's title at its offset, then the chapters of that part's segment that fall inside it."""
    side = jsonstate.read_or(sdir / "compilations" / c["file"].replace(".mp4", ".json"), {}) or {}
    segs = {x["id"]: x for x in (jsonstate.read_or(sdir / "segments.json", {}) or {}).get("segments", [])}
    ch = []
    for part, (src_a, src_b, off) in zip(side.get("chapters", []), side.get("parts") or []):
        ch.append({"t": part["start_s"], "title": part["title"]})
        sd = segs.get(part["id"])
        if not sd:
            continue
        sfile = (sdir / "segments" / sd["file"]).with_suffix(".json")
        file_a = (jsonstate.read_or(sfile, {}) or {}).get("cut_start_s", sd["start_s"])   # where its video starts
        sdraft = jsonstate.read_or(sdir / "metadata" / "segments" / f"{Path(sd['file']).stem}.json", {}) or {}
        for x in sdraft.get("chapters", [])[1:]:
            t = off + file_a + x["t"] - src_a
            if off + 5 < t < off + (src_b - src_a) - 5:
                ch.append({"t": round(t, 1), "title": x["title"]})
    rewrite_draft(cfg, sdir / "metadata" / "compilations" / c["file"].replace(".mp4", ".json"), ch)


def comp_edits(segs: list[dict], a: float, b: float) -> list[tuple[dict, float, float]]:
    """(segment, new start, new end) for a compilation trimmed to a-b: its start is the first
    part's, its end the last's; the parts between stay as they are."""
    first, last = segs[0], segs[-1]
    out = []
    if abs(a - first["start_s"]) >= 0.3:
        out.append((first, a, b if first is last else first["end_s"]))
    if abs(b - last["end_s"]) >= 0.3 and not (out and first is last):
        out.append((last, last["start_s"], b))
    for seg, x, y in out:
        if y - x < 3:
            raise ClipperError(f"the trim would cut away all of its part {seg['id']}")
    return out


def trim_compilation(cfg: dict, sdir: Path, st: dict, a: float, b: float) -> None:
    """Trim the compilation's first and/or last part. #306: only the compilation changes: the
    moved parts get their own in and out points (parts_override) and are cut from the stream
    for it; the segments' own videos, and other compilations, stay as they are."""
    from .cut import cut_compilations

    if (jsonstate.read(sdir / "meta.json", {}) or {}).get("kind") == "story":
        raise ClipperError(f"a story's video is an edit of other videos: trim its parts in {sdir.name}/story.json, "
                           f"then clippa story cut {sdir.name.removeprefix('story-')}")
    edits = comp_edits(comp_segments(sdir, st), a, b)
    with jsonstate.update(sdir / "segments.json", {}) as data:
        c = comp_row(data, st)
        by_id = {x["id"]: x for x in data["segments"]}
        over = c.setdefault("parts_override", {})
        for seg, x, y in edits:
            over[seg["id"]] = [x, y]
        for sid in [k for k, (x, y) in over.items()   # back to the segment's own: no override
                    if abs(x - by_id[k]["start_s"]) < 0.05 and abs(y - by_id[k]["end_s"]) < 0.05]:
            del over[sid]
        if not over:
            c.pop("parts_override")
    cut_compilations(sdir, cfg, topics=[c["topic"]])
    comp_chapters(cfg, sdir, c)


def thumb_asset_id(st: dict) -> str:
    return st["id"]  # thumbs asset ids: s02, t20, comp-<topic>


def keep_file(src: Path, dst: Path, link: bool) -> None:
    """dst as src is now: with link, a hard link (free; only for a file that is replaced rather
    than written into, as a preview is) where the share allows; else a copy with its times."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with atomic.replacing(dst) as tmp:
        try:
            if not link:
                raise OSError
            os.link(src, tmp)
        except OSError:
            shutil.copy2(src, tmp)


def keep_before(sdir: Path, key: str, st: dict, row: dict, cfg: dict | None = None) -> dict:
    """#327: what the item is before a retake changes it (its revision, cut, length, title and
    cover words), with its preview and cover kept in BEFORE_DIR, for the war room's Compare.
    Never stops the retake: a file that can't be kept is left out. cfg: the stream's, whose
    render settings a kept cut is put back under only (keep_cut); without it none is kept."""
    from .thumbs import video_key

    rev = st.get("revision")
    out = {"revision": rev, "duration_s": row.get("duration_s"), "title": row.get("title") or "",
           "thumb_text": row.get("thumb_text") or "", "description": row.get("description") or "",
           "hashtags": row.get("hashtags") or ""}
    if st["kind"] != "short":   # #306: the cover's choice, for an Undo (a Short's is its clip's)
        vk = video_key(sdir / st["file"].replace("\\", "/"))
        if th := (jsonstate.read_or(sdir / "thumbnails.json", {}) or {}).get(vk):
            out["thumb"] = {"key": vk, "entry": th}
    try:
        win = window(sdir, st)
        out["window"] = [round(win[0], 3), round(win[1], 3)] if win else None
    except (KeyError, StopIteration, TypeError, IndexError, OSError):
        out["window"] = None
    if st["kind"] == "short":
        sh = jsonstate.read_or(sdir / "shorts.json", {}).get(short_key(st)) or {}
        out["layout"] = sh.get("layout", "")
        # the label of a Short with several scenes ("cams 0:00 > watch 0:30") isn't a layout:
        # an Undo puts back what choose_layout reads (Copilot on #489)
        out["layout_state"] = {k: sh.get(k) for k in ("layout", "scenes", "layout_by")}
        if (clip := clip_of(sdir, st)) and (cover := keep_clip_cover(sdir, key, rev, clip)):
            out["clip_thumb"] = cover
    if cfg and st["kind"] in ("pick", "short") and (cut := keep_cut(sdir, key, st, rev, cfg)):
        out["cut"] = cut   # #508: an Undo puts this file back rather than cutting again
    if is_story(sdir) and (sdir / "story.json").is_file():   # #306: its edit, for an Undo
        dst = sdir / BEFORE_DIR / f"{key}.r{rev}.story.json"
        try:
            keep_file(sdir / "story.json", dst, link=False)
            out["story"] = dst.relative_to(sdir).as_posix()
        except OSError as e:
            print(f"  {sdir.name}/{key}: couldn't keep the story's edit before the retake: {e}", flush=True)
    # the preview is replaced (render_preview: tmp + replace), a cover written into (draw.save)
    for name, src, link in (("preview", sdir / "review" / f"{key}.mp4", True),
                            ("cover", (sdir / st["file"].replace("\\", "/")).with_suffix(".jpg"), False)):
        dst = sdir / BEFORE_DIR / f"{key}.r{rev}{src.suffix}"
        try:
            if src.is_file():
                keep_file(src, dst, link)
                out[name] = dst.relative_to(sdir).as_posix()
        except OSError as e:
            print(f"  {sdir.name}/{key}: couldn't keep the {name} before the retake: {e}", flush=True)
    if out.get("cut"):   # put back with the cut, so the preview isn't made again either; one made
        # before the video was (a forced re-render it never caught up with) isn't of this cut
        def of_this_cut(rel: str) -> bool:
            try:
                return (sdir / rel).stat().st_mtime >= (sdir / out["cut"]["video"]).stat().st_mtime
            except OSError:
                return False
        out["cut"].update({k: out[k] for k in ("preview", "cover") if out.get(k) and of_this_cut(out[k])})
    return out


def render_settings(cfg: dict, kind: str) -> str:
    """#508: a fingerprint of every setting a pick's or a Short's encode reads, the ones its
    stage's own check leaves out too (cut_picks compares only the points and the music fixes; a
    Short's signature leaves out crf, fades and loudness limits): an Undo puts a kept cut back
    only under the same ones, else it cuts again (Copilot on #524)."""
    from .shorts import signature

    return signature({k: cfg.get(k) for k in (("cut", "bleep", "shorts", "edit") if kind == "short"
                                              else ("cut", "bleep"))})


def keep_cut(sdir: Path, key: str, st: dict, rev, cfg: dict) -> dict | None:
    """#508: a pick's or a Short's video and sidecar as they are before a retake, and what its
    stage reads to tell whether that video is still current (the pick's exact in/out points in
    candidates.json, the Short's shorts.json entry with its render signature). The video is a
    hard link (a cut is replaced, never written into); a share that can't link keeps none. None
    when it can't be kept: an Undo then cuts again, as before."""
    rel = st["file"].replace("\\", "/")
    src = sdir / rel
    if not src.is_file() or not src.with_suffix(".json").is_file():
        return None
    try:
        if st["kind"] == "short":
            entry = (jsonstate.read_or(sdir / "shorts.json", {}) or {}).get(short_key(st))
            if not entry or not entry.get("sig"):
                return None
            state = {"entry": entry}
        else:
            rec = next(r for r in jsonstate.read(sdir / "candidates.json", {})["pass_a"] if r["id"] == st["id"])
            state = {"inout": [rec["in_s"], rec["out_s"]]}
        video = sdir / BEFORE_DIR / f"{key}.r{rev}.cut{src.suffix}"
        side = video.with_suffix(".json")
        video.parent.mkdir(parents=True, exist_ok=True)
        with atomic.replacing(video) as tmp:
            os.link(src, tmp)   # a link only: a copy of every retaken video isn't worth an encode saved
        keep_file(src.with_suffix(".json"), side, link=False)
    except (OSError, KeyError, StopIteration, TypeError) as e:
        print(f"  {sdir.name}/{key}: couldn't keep the cut before the retake: {e}", flush=True)
        return None
    return {"file": rel, "video": video.relative_to(sdir).as_posix(),
            "side": side.relative_to(sdir).as_posix(), "settings": render_settings(cfg, st["kind"]), **state}


def restore_cut(cfg: dict, sdir: Path, key: str, st: dict, kept: dict, layout: bool = False) -> str | None:
    """#508: an Undo of a pick's or a Short's retake: its kept video, sidecar, preview and (a
    Short's) cover put back, with the in/out points or shorts.json entry they were made from,
    then its stage run as usual. The stage keeps the video when nothing it is made from has
    changed since (cut_picks' unchanged_pick, the Short's render signature), so the Undo is a
    copy, not an encode; otherwise it cuts again from the old points, as an Undo did before.
    The files get a new mtime: a new revision for review. None when the kept cut is gone, the
    item names another file now, or a render setting changed since (render_settings): the caller
    cuts again. layout: the Undo puts the Short's layout back too; otherwise one a person chose
    since stands (and the signature then cuts again)."""
    from . import shorts
    from .cut import cut_picks

    rel = st["file"].replace("\\", "/")
    video, side = sdir / kept.get("video", ""), sdir / kept.get("side", "")
    if kept.get("file") != rel or not video.is_file() or not side.is_file():
        print(f"  {sdir.name}/{key}: the cut before the retake isn't kept"
              f"{' (the item is another file now)' if kept.get('file') != rel else ''}; cutting again", flush=True)
        return None
    cfg = for_stream(cfg, sdir)   # as keep_before had it
    if kept.get("settings") != render_settings(cfg, st["kind"]):
        print(f"  {sdir.name}/{key}: its encode settings changed since the retake; cutting again", flush=True)
        return None
    dst = sdir / rel
    t = time.time()
    # the video, then its sidecar, then what the stage compares: a copy that fails part way never
    # leaves the retake's video beside the old cut's record, which the stage would take as current
    keep_file(video, dst, link=True)
    os.utime(dst, (t, t))
    with jsonstate.locked(dst.with_suffix(".json")):   # shorts.refresh_unchanged may be changing it
        keep_file(side, dst.with_suffix(".json"), link=False)
    if st["kind"] == "short":
        with jsonstate.update(sdir / "shorts.json", {}) as data:
            cur = data.get(short_key(st)) or {}
            entry = {k: v for k, v in kept["entry"].items() if k not in SHORT_CHOICES}
            if not entry.get("window_override") and {"in_s", "out_s"} <= entry.keys():   # its exact points,
                # whatever [shorts] pad_s says now
                entry["window_override"] = [entry["in_s"], entry["out_s"]]
            # a choice made since the retake (--no-tighten, a --layout) stands: the signature then tells
            keep = [*SHORT_CHOICES, *(() if layout or cur.get("layout_by", "model") in ("model", "only")
                                      else LAYOUT_KEYS)]
            data[short_key(st)] = {**{k: v for k, v in entry.items() if k not in keep},
                                   **{k: cur[k] for k in keep if k in cur}}
    else:
        with jsonstate.update(sdir / "candidates.json", {}) as data:
            rec = next(r for r in data["pass_a"] if r["id"] == st["id"])
            rec.setdefault("orig_in_s", rec["in_s"])
            rec.setdefault("orig_out_s", rec["out_s"])
            rec["in_s"], rec["out_s"] = kept["inout"]
    mark = (dst.stat().st_ino, dst.stat().st_mtime_ns)
    if st["kind"] == "short":
        recut = bool(shorts.run(sdir, cfg, ids=[short_key(st).split("_")[0]]))
    else:
        cut_picks(sdir, cfg, ids=[st["id"]])
        recut = not dst.is_file() or (dst.stat().st_ino, dst.stat().st_mtime_ns) != mark
    if recut:   # its preview is made again from the new cut, and a re-rendered Short's cover drawn
        print(f"  {sdir.name}/{key}: cut again: something it is made from changed since the retake "
              f"(its layout, captions, music fixes or the cut settings)", flush=True)
        return "cut again from the old points (its settings changed since the retake)"
    extra = [("preview", sdir / "review" / f"{key}.mp4")]
    if st["kind"] == "short":   # a pick's cover is put back by cover_restore, with its thumbnails entry
        extra.append(("cover", dst.with_suffix(".jpg")))
    for name, to in extra:
        if kept.get(name) and (sdir / kept[name]).is_file():
            keep_file(sdir / kept[name], to, link=name == "preview")
            os.utime(to, (t, t))   # no older than the video: the preview stands (review.current_preview)
    return "the kept video put back (no new encode)"


def keep_clip_cover(sdir: Path, key: str, rev, clip: str) -> dict | None:
    """#306: a Short's cover is drawn from its clip's thumbnails.json entry: that entry, and the
    clip's cover picture, for an Undo of a Short's cover (Copilot on #489)."""
    from .thumbs import video_key

    cst = (jsonstate.read_or(sdir / "review_state.json", {}) or {}).get(clip) or {}
    if not cst.get("file"):
        return None
    clip_file = sdir / cst["file"].replace("\\", "/")
    vk = video_key(clip_file)
    th = (jsonstate.read_or(sdir / "thumbnails.json", {}) or {}).get(vk)
    src = clip_file.with_suffix(".jpg")
    if not th or not src.is_file():
        return None
    dst = sdir / BEFORE_DIR / f"{key}.r{rev}.clip.jpg"
    try:
        keep_file(src, dst, link=False)
    except OSError as e:
        print(f"  {sdir.name}/{key}: couldn't keep its clip's cover before the retake: {e}", flush=True)
        return None
    return {"clip": clip, "key": vk, "entry": th, "file": dst.relative_to(sdir).as_posix()}


def prune_before(sdir: Path, key: str, keep: dict) -> None:
    """Once a retake is applied, the files kept for older ones go: only the newest applied
    retake is compared. Not before: a retake that fails or does nothing leaves the last applied
    one's files in place (keep: that retake's "before")."""
    mine = {keep.get("preview"), keep.get("cover"), keep.get("story"), (keep.get("clip_thumb") or {}).get("file"),
            (keep.get("cut") or {}).get("video"), (keep.get("cut") or {}).get("side")}
    for old in (sdir / BEFORE_DIR).glob(f"{key}.r*"):
        if old.relative_to(sdir).as_posix() not in mine and not atomic.is_temp(old.name):
            old.unlink(missing_ok=True)


def apply(cfg: dict, sdir: Path, key: str, st: dict, p: dict, who: str,  # noqa: C901
          rename_live: bool = False, held: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Make the plan's edits. Returns (what changed, item keys whose video changed).
    rename_live: a person said yes to this plan's title, so a video that's up is renamed too.
    held: gets the compilations a music change couldn't fix (recut_music)."""
    from . import actions, shorts, thumbs
    from .meta import captions_only

    done, videos, thumb_ids, feedback = [], [], [], {}
    item = actions.Item(sdir, key, st)
    old = None
    restored = None
    if p.get("cut_restore") and st["kind"] in ("pick", "short"):   # an Undo (#508)
        try:   # the cut as the retake left it, for the "cut a -> b" line
            old = window(sdir, st)
        except (KeyError, StopIteration, TypeError):
            old = None
        try:
            restored = restore_cut(cfg, sdir, key, st, p["cut_restore"],
                                   layout=bool(p.get("layout") or p.get("layout_restore")))
        except OSError as e:   # the share refused a copy: cut again, as before
            print(f"  {sdir.name}/{key}: couldn't put the kept cut back ({e}); cutting again", flush=True)
    if p.get("trim") or p.get("story_parts"):   # #545: a story's parts alone keep its window
        win = tuple(p["window"]) if p.get("window") else snap_trim(cfg, sdir, st, p["trim"]) if p.get("trim") else None
        if win:
            old = old or window(sdir, st)
            a, b = win
            if restored:
                a, b = window(sdir, st)   # the exact points put back
            elif st["kind"] == "pick":
                trim_pick(cfg, sdir, st, a, b)
            elif st["kind"] == "short":
                trim_short(cfg, sdir, st, a, b)
            elif st["kind"] == "segment" and is_story(sdir):
                trim_story(cfg, sdir, st, a, b, p)
            elif st["kind"] == "segment":
                trim_segment(cfg, sdir, st, a, b)
            elif st["kind"] == "compilation":
                trim_compilation(cfg, sdir, st, a, b)
            videos.append(key)
            if st["kind"] != "short":
                thumb_ids.append(thumb_asset_id(st))
            done.append("the story cut again from its new edit" if st["kind"] == "segment" and is_story(sdir)
                        else f"cut {old[0]:.1f}-{old[1]:.1f} s -> {a:.1f}-{b:.1f} s ({b - a:.0f} s)")
    if restored:
        done.append(restored)
        videos.append(key)
    if p.get("music"):
        done_m, videos_m = recut_music(cfg, sdir, p["music"], held)
        done += done_m
        videos += [k for k in videos_m if k not in videos]
    if p.get("layout_restore") and st["kind"] == "short":   # an Undo: the scenes as they were
        with jsonstate.update(sdir / "shorts.json", {}) as data:
            sh = data.setdefault(short_key(st), {})
            for k, v in p["layout_restore"].items():
                if v is None:
                    sh.pop(k, None)
                else:
                    sh[k] = v
        shorts.run(sdir, cfg, ids=[short_key(st).split("_")[0]])
        videos.append(key)
        done.append(f"layout back to {p['layout']}")
    elif p.get("layout") and st["kind"] == "short":
        cur = jsonstate.read(sdir / "shorts.json", {}).get(short_key(st), {}).get("layout")
        if p["layout"] != cur:
            shorts.run(sdir, cfg, ids=[short_key(st).split("_")[0]], layout=p["layout"])
            videos.append(key)
            done.append(f"layout {cur} -> {p['layout']}")
    meta_values = {col: p[k].strip() for k, col in (("title", "YouTube title"),
                                                   ("description", "YouTube description"),
                                                   ("hashtags", "Hashtags")) if p.get(k)}
    meta_values.update({{"description": "YouTube description", "hashtags": "Hashtags"}[k]: ""
                        for k in p.get("clear") or [] if k in ("description", "hashtags")})   # an Undo
    if meta_values:
        actions.edit_meta(cfg, item, meta_values, who, rename_live=rename_live)   # unconfirmed: never renames
        done.append("new " + ", ".join(c.replace("YouTube ", "").lower() for c in meta_values))
    th = p.get("thumbnail") or {}
    if th.get("redo") and st["kind"] != "short":
        if thumb_asset_id(st) not in thumb_ids:
            thumb_ids.append(thumb_asset_id(st))
        feedback[thumb_asset_id(st)] = th.get("guidance") or ""
    if videos and st["kind"] != "short":
        captions_only(sdir, cfg)
    if (p.get("cover_restore") or {}).get("clip"):   # an Undo of a Short's cover: its clip's, both drawn again
        done += restore_short_cover(cfg, sdir, st, p["cover_restore"], th, who)
        th = {}
    elif p.get("cover_restore"):   # an Undo: the cover as it was, no pick
        restore_cover(sdir, st, p["cover_restore"])
        thumb_ids = [i for i in thumb_ids if i != thumb_asset_id(st)]
        done.append("the cover as it was")
    if thumb_ids:
        thumbs.run(sdir, cfg, ids=thumb_ids, force=bool(feedback), kitsu=False, feedback=feedback)
        if feedback:
            done.append("new thumbnail")
        elif thumb_ids:
            done.append("thumbnail re-picked for the new cut")
    if th.get("text") and st["kind"] != "short":
        actions.thumbtext(cfg, item, th["text"], who)
        done.append(f"thumbnail words {th['text']!r}")
    if st["kind"] == "short" and th.get("clip") and (th.get("redo") or th.get("text")):
        done += short_cover(cfg, sdir, st, th, who)
    return done, list(dict.fromkeys(videos))   # a trim and a layout (or a restore) both name the item


def restore_cover(sdir: Path, st: dict, kept: dict) -> None:
    """The cover a retake replaced: its thumbnails.json entry and its picture, both kept by
    keep_before (the entry's cut_key matches the cut put back, so `clippa thumbs` keeps it)."""
    src = sdir / kept["file"]
    if not src.is_file():
        raise ClipperError(f"the cover before the retake is gone ({kept['file']})")
    with jsonstate.update(sdir / "thumbnails.json", {}) as data:
        data[kept["key"]] = kept["entry"]
    keep_file(src, (sdir / st["file"].replace("\\", "/")).with_suffix(".jpg"), link=False)


def restore_short_cover(cfg: dict, sdir: Path, st: dict, kept: dict, th: dict, who: str) -> list[str]:
    """#306: a Short's cover put back: its clip's thumbnails.json entry and picture as they were
    (keep_clip_cover), the clip's cover words in Kitsu when they changed, and the Short's cover
    drawn again from it (no model call)."""
    from . import actions
    from . import review as kitsu
    from .thumbs.stage import shorts_only

    clip = actions.Item(sdir, kept["clip"], jsonstate.read(sdir / "review_state.json", {})[kept["clip"]])
    restore_cover(sdir, clip.state, kept)
    out = [f"the cover as it was (its clip {clip.key.split('_')[0]}'s too)"]
    if th.get("text"):   # the column too, or the next sync draws the retake's words again
        actions.thumbtext(cfg, clip, th["text"], who)
        out.append(f"cover words {th['text']!r}")
    shorts_only(sdir, cfg, short_keys={short_key(st)}, kitsu=True)
    try:
        kitsu.attach_thumbnails(sdir, for_stream(cfg, sdir), keys=[clip.key])
    except Exception as e:  # noqa: BLE001 - the cover is back here; Kitsu's thumbnail catches up on the next sync
        print(f"  {clip.short}: cover not attached in Kitsu: {type(e).__name__}: {e}", flush=True)
    return out


def undoable(sdir: Path, key: str) -> dict | None:
    """The item's last applied retake, if an Undo can put it back (last_undoable)."""
    return last_undoable((jsonstate.read_or(sdir / "retakes.json", {}) or {}).get(key) or [])


def last_undoable(hs: list[dict]) -> dict | None:
    """Of an item's retakes (retakes.json's list), the newest applied one if an Undo can put it
    back: with what it changed kept (keep_before), not a music change (the Music list sets
    those), and no plan open."""
    if any(h.get("result") in OPEN for h in hs):
        return None
    # the newest that changed something, or may have (an error part way); a cancelled plan or
    # one with nothing to make changed nothing
    h = next((h for h in reversed(hs) if h.get("result") in ("applied", "error", "queued")), None)
    if not h or h.get("result") != "applied" or h.get("undone_by") or (h.get("plan") or {}).get("music"):
        return None
    return h if (h.get("before") or {}).get("revision") is not None else None


def undoable_newest_first(streams: Path) -> list[tuple[Path, str, dict]]:
    """Every item's retake an Undo can put back (last_undoable), newest first: (its stream dir, its
    key, the retake). "undo the retake" with no item named takes the first that still can (#528)."""
    out = []
    for p in streams.glob("*/retakes.json"):
        for key, hs in (jsonstate.read_or(p, {}) or {}).items():
            if h := last_undoable(hs or []):
                out.append((p.parent, key, h))
    # made last, as near as retakes.json says: a plan applied after a yes (answered_at) was made
    # then, not when it was proposed ("at"; Grok on #531)
    return sorted(out, key=lambda x: max(str(x[2].get("at", "")), str(x[2].get("answered_at", ""))), reverse=True)


def standing_since(sdir: Path, key: str, at: str) -> dict | None:
    """The item's newest retake made at or after `at` (an ISO time, UTC as retakes.json writes it)
    that still stands: applied and not undone, or a plan still open. Not an Undo's own entry or a
    Music list change. The war room's action Undo of a retake note leaves it as it is (#528)."""
    hs = (jsonstate.read_or(sdir / "retakes.json", {}) or {}).get(key) or []
    for h in reversed(hs):
        if h.get("undo_of") or (h.get("plan") or {}).get("music"):
            continue   # whenever made: a music row queued while a plan waited sits after that plan
        stands = h.get("result") in OPEN or (h.get("result") == "applied" and not h.get("undone_by"))
        if str(h.get("at", "")) < at:
            # a note sent while a plan waited answers it in place: a "talk" turn (change it) or
            # answered_at (apply), and the entry keeps its own older "at", applied or not
            talk = h.get("talk") or []
            touched = max(str(talk[-1].get("at", "")) if talk else "", str(h.get("answered_at", "")))
            return h if stands and touched >= at else None
        if stands:
            return h
    return None


def undo_cut(sdir: Path, b: dict, cur: tuple[float, float] | None, out: dict, p: dict) -> list[str]:
    """An Undo's cut, set in out: the window as it was before the retake, and a story's edit
    with it; or (#545) only the story's edit, when the retake (its plan p) edited it and a
    part's edit left its length as it was. Not for a retake that never touched the edit
    (a title or a cover): a hand edit of story.json since stays (Grok on #546)."""
    if b.get("window") and cur and (abs(cur[0] - b["window"][0]) >= 0.3 or abs(cur[1] - b["window"][1]) >= 0.3):
        a0, b0 = b["window"]
        out.update(trim={"start_s": a0, "end_s": b0}, window=[a0, b0])
        if b.get("story"):   # a story: its edit as it was, cut again
            out["story_restore"] = b["story"]
        return [f"The cut back to {a0:.1f}-{b0:.1f} s ({b0 - a0:.0f} s)"]
    if cur and (p.get("story_parts") or p.get("trim")) and story_changed(sdir, b):
        out.update(trim={"start_s": cur[0], "end_s": cur[1]}, window=list(cur), story_restore=b["story"])
        return ["The story's edit back as it was"]
    return []


def story_changed(sdir: Path, b: dict) -> bool:
    """#545: the story's edit differs from the one kept before the retake: a part's edit can
    leave its length (its window) as it was, and an Undo still puts the edit back."""
    return bool(b.get("story")) and is_story(sdir) and (
        (jsonstate.read_or(sdir / b["story"], {}) or {}) != (jsonstate.read_or(sdir / "story.json", {}) or {}))


def undo_plan(sdir: Path, st: dict, h: dict) -> tuple[dict, list[str]]:
    """The plan that puts back what retake h changed, from its "before", and its words."""
    p, b = h.get("plan") or {}, h["before"]
    out = {"summary": f"Undo the retake: {h.get('summary') or '; '.join(h.get('applied') or [])}".strip(),
           "trim": None, "layout": None, "title": None, "description": None, "hashtags": None,
           "thumbnail": None, "unsupported": None, "question": None, "undo_of": h["comment_id"]}
    words = []
    try:
        cur = window(sdir, st)
    except (KeyError, StopIteration, ValueError):
        cur = None
    words += undo_cut(sdir, b, cur, out, p)
    if p.get("layout") and b.get("layout") and (b.get("layout_state") or " " not in b["layout"]):
        out["layout"] = b["layout"]   # several scenes: their list (layout_state), not the label
        if b.get("layout_state"):
            out["layout_restore"] = b["layout_state"]
        words.append(f"Layout back to {b['layout']}")
    for k, what in (("title", "Title"), ("description", "Description"), ("hashtags", "Hashtags")):
        if not p.get(k) or k not in b:   # not changed, or kept before Undo was (no value to go back to)
            continue
        if b[k]:
            out[k] = b[k]
            words.append(f"{what} back to {b[k][:80]}" if k != "description" else "The description as it was")
        elif k != "title":   # it had none: cleared again
            out.setdefault("clear", []).append(k)
            words.append(f"{what} cleared, as before the retake")
    if b.get("cut") and (out["trim"] or (st.get("kind") == "short" and out["layout"])):
        out["cut_restore"] = b["cut"]   # #508: the kept video put back when it is still current
    th = p.get("thumbnail") or {}
    if st.get("kind") == "short" and th.get("clip") and (th.get("redo") or th.get("text")) and b.get("clip_thumb"):
        ct = b["clip_thumb"]   # a Short's cover: its clip's as it was, both drawn again
        out["cover_restore"] = ct
        words.append(f"The cover as it was (its clip {ct['clip'].split('_')[0]}'s too)")
        old = (ct.get("entry") or {}).get("text") or ""
        if th.get("text") and old:
            out["thumbnail"] = {"redo": False, "guidance": "", "text": old, "clip": ct["clip"]}
            words.append(f"Cover words back to {old}")
        return out, words
    # a story's part edit is a re-cut too, and re-picks its cover (Grok on #546)
    if (th.get("redo") or p.get("trim") or p.get("story_parts")) and b.get("thumb") and b.get("cover"):
        out["cover_restore"] = {**b["thumb"], "file": b["cover"]}
        words.append("The cover as it was")
    if th.get("text") and b.get("thumb_text"):
        out["thumbnail"] = {"redo": False, "guidance": "", "text": b["thumb_text"]}
        words.append(f"Cover words back to {b['thumb_text']}")
    return out, words


def undo(cfg: dict, sdir: Path, key: str, who: str) -> dict:
    """#306: put the item's last applied retake back (undoable): a new entry, already said yes
    to (result "go"), that the next `clippa retake` makes and sends for review as a new revision.
    ClipperError when there's nothing to undo, or the video is on YouTube already."""
    from . import actions

    h = undoable(sdir, key)
    if not h:
        raise ClipperError("there's no retake to undo on this item (only its last one, once it's made)")
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    if (actions.describe(for_stream(cfg, sdir), sdir, links=False).get(key) or {}).get("uploaded"):
        raise ClipperError("it's on YouTube already: its cut can't change there")
    p, words = undo_plan(sdir, st, h)
    if not has_edits(p) and not p.get("cover_restore"):
        raise ClipperError("the retake changed nothing an Undo can put back")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    entry = {"comment_id": f"undo:{time.time():.3f}", "comment": p["summary"], "at": now, "plan": p,
             "words": words, "cost_usd": 0, "result": "go", "answered_by": who, "answered_at": now,
             "undo_of": h["comment_id"]}
    record(sdir, key, entry)
    return entry


def short_cover(cfg: dict, sdir: Path, st: dict, th: dict, who: str) -> list[str]:
    """#306: a Short's new cover, made on its clip's (th["clip"]): a new pick for the clip with
    the note's guidance, or new words in its clip's column; either redraws both covers."""
    from . import actions, thumbs

    clip = actions.Item(sdir, th["clip"], jsonstate.read(sdir / "review_state.json", {})[th["clip"]])
    out = []
    if th.get("redo"):
        thumbs.run(sdir, cfg, ids=[st["id"]], force=True, kitsu=True, feedback={st["id"]: th.get("guidance") or ""})
        out.append(f"new cover, picked again for its clip {clip.key.split('_')[0]}")
    if th.get("text"):
        actions.thumbtext(cfg, clip, th["text"], who)
        out.append(f"cover words {th['text']!r} (its clip's too)")
    return out


def recut_music(cfg: dict, sdir: Path, changes: list[dict],
                held: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Every video over the stretches whose music fix changed, cut again with music.json as it
    is now (the stems a new erase needs split first). One that's on YouTube already stays as
    it is: Studio's Erase song is the fix there. Returns (what was done, item keys re-cut);
    held gets the compilations left with the old sound (_recut_comps)."""
    from . import actions, music, shorts
    from .cut import cut_picks, cut_segments

    if cfg["music"]["detector"] == "off":
        raise ClipperError("the music check is off for this stream ([music] detector), so the cut "
                           "applies no music fixes")
    if any(c["fix"] in ("erase", "replace") for c in changes):
        music.run(sdir, cfg)   # scores cached: only the new erases' stems (Modal, cents)
    rows = actions.describe(cfg, sdir)
    state = jsonstate.read(sdir / "review_state.json", {})
    hit = music_hits(sdir, changes)
    done, videos, up = [music.change_line(changes)], [], []
    over, segs = set(), []   # every segment over the change; those cut again
    for k, (st, _w) in hit.items():
        if st["kind"] == "segment":
            over.add(st["id"])
        if rows.get(k, {}).get("uploaded"):
            up.append(k.split("_")[0])
        elif st["kind"] == "pick":
            cut_picks(sdir, cfg, ids=[st["id"]])
            videos.append(k)
        elif st["kind"] == "short":
            shorts.run(sdir, cfg, ids=[short_key(st).split("_")[0]])
            videos.append(k)
        elif st["kind"] == "segment":
            segs.append(st["id"])
            videos.append(k)
        # a compilation is joined from its segments' files, below
    if segs:
        if (jsonstate.read_or(sdir / "meta.json", {}) or {}).get("kind") == "story":
            raise ClipperError("a story's video is an edit of other videos: fix the music in its parts' "
                               f"streams, then clippa story cut {sdir.name.removeprefix('story-')}")
        cut_segments(sdir, cfg, ids=segs)   # the same in and out points: only the sound changes
    videos += _recut_comps(cfg, sdir, rows, state, over, set(segs), done, changes, held)
    if up:
        done.append(f"not cut again, on YouTube already (Studio's Erase song): {', '.join(sorted(up))}")
    return done, sorted(set(videos))


def _recut_comps(cfg: dict, sdir: Path, rows: dict, state: dict, over: set[str], cut: set[str],
                 done: list[str], changes: list[dict] | None = None,
                 held: list[str] | None = None) -> list[str]:
    """Join again the compilations with a part over the change (over), from their segments' new
    files (cut). One on YouTube stays as it is, and so does one whose part over the change is on
    YouTube: its file wasn't cut again, so the join would bring nothing new. #306: a part with a
    file of its own is over the change by its own in and out points, whatever its segment's are
    now (a segment trimmed after its compilation kept the old ones). Returns their keys. One
    left out because a part is up still has the old sound: it goes into held, and music_held
    keeps it from uploading."""
    from .cut import PARTS_DIR, cut_compilations, own_file, slug

    comps, keys = [], []
    data = jsonstate.read_or(sdir / "segments.json", {}) or {}
    by_id = {s["id"]: s for s in data.get("segments", [])}
    for c in data.get("compilations", []):
        ck = f"comp-{c['file'].removesuffix('.mp4')}"
        # #306: a part with a file of its own is cut again from the stream with the compilation
        own = {i: (a, b) for i, (a, b) in (c.get("parts_override") or {}).items()
               if i in by_id and own_file(by_id[i], a, b)}
        own_hit = False
        for i, (a, b) in own.items():
            side = jsonstate.read_or(sdir / "compilations" / PARTS_DIR / f"{slug(c['topic'])}.{i}.json", {}) or {}
            a = min(a, side.get("cut_start_s", a))   # its file starts on the keyframe before
            own_hit |= any(min(b, x["end_s"]) - max(a, x["start_s"]) > 0.01 for x in changes or [])
        if not (over & set(c["segments"]) or own_hit) or rows.get(ck, {}).get("uploaded"):
            continue   # not over it, or up (listed with the others): its file stays as YouTube has it
        if stale := sorted(over & set(c["segments"]) - cut - set(own)):
            done.append(f"{ck} not cut again: its part {', '.join(stale)} is on YouTube already, so that "
                        "part's file stays as it is; held back from upload (it has the old sound): "
                        "approve it again in Kitsu to upload it as it is")
            if held is not None and ck in state:
                held.append(ck)
            continue
        comps.append(c)
        if ck in state:
            keys.append(ck)
    if comps:
        cut_compilations(sdir, cfg, topics=[c["topic"] for c in comps])
    return keys


def run_queued(cfg: dict, sdir: Path, key: str, entry: dict) -> dict:
    """Make one queued music retake and send it back for review (see the module's doc)."""
    from . import actions, review

    cfg = for_stream(cfg, sdir)
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    short = f"{sdir.name}/{key.split('_')[0]}"
    t = time.time()
    row = actions.describe(cfg, sdir, links=False).get(key) or {}   # files only: no Kitsu for this
    entry = _settle(sdir, key, entry, before=keep_before(sdir, key, st, row, cfg))
    held: list[str] = []   # compilations the change couldn't fix: still held (music_held)
    try:
        done, videos = apply(cfg, sdir, key, st, entry["plan"], entry.get("who") or "war room", held=held)
    except Exception as e:
        _settle(sdir, key, entry, result="error", error=f"{type(e).__name__}: {e}")
        gazu = review.connect(cfg["review"])
        actions._comment(gazu, actions.Item(sdir, key, st), None,
                         f"{review.NOTE_PREFIX} Music change failed: {type(e).__name__}: {e}")
        discord_message(cfg, sdir, f"⚠️ Music change for `{short}` failed: {type(e).__name__}: {e}")
        raise
    prune_before(sdir, key, entry.get("before") or {})
    entry = _settle(sdir, key, entry, result="applied", applied=done, publish="pending",
                    videos=videos, summary=done[0], seconds=round(time.time() - t), held=held,
                    **({"held_at": datetime.now(UTC).isoformat(timespec="seconds")} if held else {}))
    print(f"{short}: {'; '.join(done)} ({time.time() - t:.0f}s)")
    if videos:
        publish_retake(cfg, sdir, key, entry)
    else:   # nothing to cut again (all up already): nothing new for Kitsu
        _settle(sdir, key, entry, publish="done")
    return entry


def _run_all_queued(cfg: dict, todo: list[tuple[Path, str, dict]], lock: Lock) -> list[dict]:
    out = []
    for sdir, key, h in todo:
        lock.touch()
        try:
            out.append(run_queued(cfg, sdir, key, h))
        except Exception as e:  # recorded on the entry; the rest go on
            if stops_run(e):
                raise
            print(f"{sdir.name}/{key}: music change failed: {type(e).__name__}: {e}")
    return out


def _run_all_answered(cfg: dict, todo: list[tuple[Path, str, dict]], lock: Lock) -> list[dict]:
    out = []
    for sdir, key, h in todo:
        lock.touch()
        try:
            out.append(run_answered(cfg, sdir, key, h))
        except Exception as e:  # recorded on the entry; the rest go on
            if stops_run(e):
                raise
            print(f"{sdir.name}/{key}: retake failed: {type(e).__name__}: {e}")
    return out


def _settle(sdir: Path, key: str, entry: dict, **values) -> dict:
    """Update a retakes.json entry in place (by its comment_id); returns it as written."""
    with jsonstate.update(sdir / "retakes.json", {}) as data:
        for h in data.get(key, []):
            if h["comment_id"] == entry["comment_id"]:
                h.update(values)
                return dict(h)
    return {**entry, **values}


def record(sdir: Path, key: str, entry: dict) -> None:
    with jsonstate.update(sdir / "retakes.json", {}) as data:
        data.setdefault(key, []).append(entry)


def discord_message(cfg: dict, sdir: Path, text: str, components: list[dict] | None = None,
                    files: list[Path] | None = None) -> str:
    """Post text in the stream's review thread; its link ("" when Discord is off or the link
    can't be made). An old stream's thread is out of sight in Discord's app, so the review
    channel also gets a one-line link to the message (notify.point_to, #509)."""
    from . import actions, notify

    cfg = for_stream(cfg, sdir)   # its show's [discord] settings, guild_id for the link
    if not cfg["discord"]["enabled"] or not cfg["discord"]["review_channel_id"]:
        return ""
    api = notify.Rest(cfg)
    dpath = sdir / "discord.json"
    dstate = jsonstate.read(dpath, {})
    thread_id, thread = notify.stream_thread(api, cfg, sdir, dstate, list(actions.describe(cfg, sdir).values()))
    notify.save_state(dpath, dstate)
    payload = {"content": text[:1900], **({"components": components} if components else {})}
    if files:
        payload["attachments"] = [{"id": i, "filename": f.name} for i, f in enumerate(files)]
    msg = api("POST", f"/channels/{thread_id}/messages", payload, files=files or None)
    link = notify.message_link(cfg, thread_id, (msg or {}).get("id", ""))
    notify.point_to(api, cfg, thread, link, text)
    return link


def process(cfg: dict, sdir: Path, key: str, note: str, comment_id: str,
            dry_run: bool = False) -> dict:
    """Plan a new note; with [retake] confirm, propose the plan, otherwise make it. A note on an
    item whose plan is waiting is a reply to that plan (#306)."""
    from . import actions, review

    cfg = for_stream(cfg, sdir)
    state = jsonstate.read(sdir / "review_state.json", {})
    st = state[key]
    if (note_of := review.reply_parent(comment_id)) is not None:   # #530: never a note to plan from
        if dry_run:
            print(f"{sdir.name}/{key}: a reply under a retake plan's note in Kitsu: {note!r}")
            return {"comment_id": comment_id, "comment": note, "result": "reply"}
        return kitsu_reply(cfg, sdir, key, note, comment_id, note_of)
    if not dry_run and (h := waiting(sdir, key)):
        return reply(cfg, sdir, key, h, note, comment_id)
    row = actions.describe(cfg, sdir)[key]
    t = time.time()
    p, cost = plan(cfg, sdir, key, st, row, note)
    try:
        words = settle_plan(cfg, sdir, st, row, p)
    except Exception as e:   # handled, so not planned (and paid for) again on every run
        if not dry_run:
            record(sdir, key, {"comment_id": comment_id, "comment": note, "plan": p, "cost_usd": round(cost, 4),
                               "at": datetime.now(UTC).isoformat(timespec="seconds"),
                               "result": "error", "error": f"{type(e).__name__}: {e}"})
        raise
    print(f"{row['short']}: {note!r}\n  plan: {json.dumps(p, ensure_ascii=False)}  (${cost:.3f})", flush=True)
    entry = {"comment_id": comment_id, "comment": note,
             "at": datetime.now(UTC).isoformat(timespec="seconds"),
             "plan": p, "words": words, "cost_usd": round(cost, 4)}
    if dry_run:
        return entry
    if cfg["retake"]["confirm"]:
        entry["preview"] = plan_preview(cfg, sdir, key, st, entry)
        entry["result"] = "proposed"
        record(sdir, key, entry)
        propose(cfg, sdir, key, entry)
        return entry
    return carry_out(cfg, sdir, key, st, row, entry, "clippa retake", recorded=False, t=t)


def plan_preview(cfg: dict, sdir: Path, key: str, st: dict, h: dict) -> str | None:
    """The trim preview of a plan that moves the cut (trim_preview), else None."""
    win = (h.get("plan") or {}).get("window")
    if not win:
        return None
    try:
        cur = window(sdir, st)
    except (KeyError, StopIteration, ValueError):
        return None
    if not cur:
        return None
    rounds = len(h.get("talk") or [])
    src = sdir / st["file"].replace("\\", "/") if is_story(sdir) else None   # its times are its video's own
    return trim_preview(cfg, sdir, key, f"{h['comment_id']}.{rounds}", cur, tuple(win), src)


def reply(cfg: dict, sdir: Path, key: str, h: dict, note: str, comment_id: str) -> dict:
    """A note left on an item whose plan is waiting (a Kitsu comment, Discord's Changes):
    "apply" / "yes" applies the plan, "cancel" / "no" drops it, anything else changes it. While
    the plan asks a question, "yes" and "no" answer it: only "apply" and "cancel" act (#540)."""
    asks = bool(((h.get("plan") or {}).get("question") or "").strip())   # #540: "no" answers it, not cancels
    verb = reply_verb(note, asks)
    missed = missed_notes(cfg, sdir, key, h, comment_id)
    # Copilot on #488: a correction the sync passed over, then "apply": planned again with it
    fixes = [(i, t) for i, t in missed if reply_verb(t, asks) == "change"] if verb != "cancel" else []
    # every missed reply is taken here, so none comes up again later (the sync passes over taken
    # Kitsu replies, #530): this, the newest answer, stands for them, and with a correction among
    # them an "apply" left after it was for the plan before it, so the new one is asked again
    h = _settle(sdir, key, h, reply_ids=[*h.get("reply_ids", []), *(i for i, _ in missed), comment_id])
    if fixes:   # planned again with it, and asked again
        note = "\n".join([t for _, t in fixes] + ([note] if verb == "change" else []))
        verb = "change"
    if verb == "apply" and not has_edits(h.get("plan") or {}):
        verb = "change"   # "yes" to a plan that only asks: the answer to its question
    h = answer(cfg, sdir, key, verb, "Kitsu", note)
    return h if verb == "cancel" else run_answered(cfg, sdir, key, h)


def kitsu_reply(cfg: dict, sdir: Path, key: str, note: str, comment_id: str, note_of: str) -> dict:
    """#530: a Reply under a plan's note in Kitsu answers that plan, as a new comment does. One
    under an earlier round's note, or once no plan waits, is refused with a note, as an old
    Discord message's button is, and taken once (its id in the plan's reply_ids)."""
    h = waiting(sdir, key)
    # a plan proposed before its note's id was kept takes a reply under any plan note
    if h is not None and h.get("kitsu_note_id", note_of) == note_of:
        return reply(cfg, sdir, key, h, note, comment_id)
    hs = jsonstate.read(sdir / "retakes.json", {}).get(key) or []
    to = h or next((x for x in reversed(hs) if x.get("kitsu_note_id") == note_of), None) or (hs[-1] if hs else None)
    said = note if len(note) <= 60 else note[:57] + "..."
    if to is None:
        print(f"  {sdir.name}/{key}: a reply under a retake plan's note, but no plan in retakes.json: {said!r}")
        return {"comment_id": comment_id, "comment": note, "result": "refused"}
    with jsonstate.update(sdir / "retakes.json", {}) as data:   # appended under the lock: taken once
        for x in data.get(key, []):
            if x["comment_id"] == to["comment_id"] and comment_id not in x.get("reply_ids", []):
                x["reply_ids"] = [*x.get("reply_ids", []), comment_id]
    if h is None:
        why = "came after the plan was answered, so it changed nothing"
    else:   # no note of its own when Kitsu was down as it was shown: nothing to reply under
        why = ("was under an earlier plan's note; answer the plan waiting now: "
               + ("reply under its newest note, or " if h.get("kitsu_note_id") else "") + "in the war room or on Discord")
    _kitsu_note(cfg, sdir, key, f"Your reply \"{said}\" {why}.")
    print(f"  {sdir.name}/{key}: Kitsu reply {said!r} refused: {why}")
    return {"comment_id": comment_id, "comment": note, "result": "refused"}


def reply_verb(note: str, asks: bool = False) -> str:
    """apply, cancel or change: what a reply to a waiting plan says. asks: the plan asks a
    question, so "yes" or "no" is its answer (a change), and only "apply" / "cancel" act (#540)."""
    bare = re.sub(r"(?i)\b(?:thanks|thank you|please)\b", " ", note)   # "yes please", "no thanks"
    yes, no = (APPLY_WORD, CANCEL_WORD) if asks else (YES, NO)
    return ("change" if not re.search(r"\w", bare) else "apply" if yes.fullmatch(bare)
            else "cancel" if no.fullmatch(bare) else "change")


def missed_notes(cfg: dict, sdir: Path, key: str, h: dict, comment_id: str) -> list[tuple[str, str]]:
    """(comment id, text), oldest first, of the notes left on the item's Kitsu task since its
    plan was shown, and before comment_id (when Kitsu has it), that no answer has taken: the
    sync keeps only the newest, so a correction followed by "apply" before it ran shows only
    the "apply". [] when Kitsu can't say."""
    from . import review

    try:
        st = jsonstate.read(sdir / "review_state.json", {})[key]
        gazu = review.connect(cfg["review"])
        comments = gazu.task.all_comments_for_task(gazu.task.get_task(st["task_id"]))
    except Exception as e:  # noqa: BLE001 - the reply is taken as it is
        print(f"  {sdir.name}/{key}: earlier replies not checked in Kitsu: {type(e).__name__}: {e}")
        return []
    seen = {h.get("comment_id"), *h.get("reply_ids", []), comment_id}
    # from the note the plan was made from (Grok on #537: "at" is stamped after the model call, so a
    # correction left while it planned would be older than it); then the latest round's ask
    src = next((review._when(c) for c in comments if c.get("id") == h.get("comment_id")), "")
    since = max([src or h.get("at") or ""] + [t.get("at") or "" for t in h.get("talk") or []])[:19]   # Kitsu's are UTC too
    # #530: replies under this plan's note too (under any plan note for one kept before its id was)
    replies = [r for r in review.plan_replies(comments)
               if h.get("kitsu_note_id", review.reply_parent(r["id"])) == review.reply_parent(r["id"])]
    every = sorted([*comments, *replies], key=review._when)
    # only those before this answer (Grok on #537): reply() takes them all with it, and one left
    # after it is newer than this answer, so it comes up on the next sync and has its say
    upto = next((review._when(c) for c in every if c.get("id") == comment_id), None)
    out = []
    for c in every:
        text = (c.get("text") or "").strip()
        if text and c.get("id") not in seen and not text.startswith(review.NOTE_PREFIXES) \
                and review._when(c)[:19] > since and (upto is None or review._when(c) < upto):
            out.append((c["id"], text))
    return out


def same_cut(words: list[str], p: dict, before: dict) -> list[str]:
    """#507: a replan that cuts exactly where the last plan did says so, after the trim's
    lines, rather than reading like the correction was taken in."""
    if not p.get("window") or p["window"] != before.get("window") \
            or p.get("story_parts") != before.get("story_parts"):   # #545: a story's part edits too
        return words
    at = next((i + 1 for i, w in enumerate(words) if w.startswith("Runs ")), len(words))
    return [*words[:at], "The same cut as the last plan", *words[at:]]


def run_answered(cfg: dict, sdir: Path, key: str, h: dict) -> dict:
    """Make a plan someone applied, or plan again one they asked to change."""
    from . import actions

    cfg = for_stream(cfg, sdir)
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    row = actions.describe(cfg, sdir)[key]
    t = time.time()
    if h["result"] == "replan":
        try:
            p, cost = plan(cfg, sdir, key, st, row, h["comment"], talk=h.get("talk"))
            words = settle_plan(cfg, sdir, st, row, p)
        except Exception as e:   # waiting again, not planned on every run: Change it once more
            # the plan kept is the one before the change: Apply is refused until a plan is made
            _settle(sdir, key, h, result="proposed", error=f"{type(e).__name__}: {e}", replan_failed=True)
            raise
        words = same_cut(words, p, h.get("plan") or {})
        print(f"{row['short']}: replanned after {h['talk'][-1]['text']!r}\n  plan: "
              f"{json.dumps(p, ensure_ascii=False)}  (${cost:.3f})", flush=True)
        h = _settle(sdir, key, h, plan=p, words=words, result="proposed", error="", replan_failed=False,
                    cost_usd=round((h.get("cost_usd") or 0) + cost, 4),
                    preview=plan_preview(cfg, sdir, key, st, {**h, "plan": p}))
        propose(cfg, sdir, key, h)
        return h
    plan_clip = ((h["plan"].get("thumbnail") or {}).get("clip") or (h["plan"].get("cover_restore") or {}).get("clip")
                 if st["kind"] == "short" else None)
    # it went up while the plan waited, or the Short's clip did (its cover is drawn from that
    # one's): what it can do there now, asked again (Copilot on #488, #489)
    if row.get("uploaded") or clip_up(cfg, sdir, plan_clip):
        p = json.loads(json.dumps(h["plan"]))
        try:
            words = settle_plan(cfg, sdir, st, row, p)
        except Exception as e:   # waiting again, not tried on every run
            _settle(sdir, key, h, result="proposed", answered_by="", error=f"{type(e).__name__}: {e}")
            raise
        if p != h["plan"]:
            print(f"{row['short']}: on YouTube since the plan was made, or its clip is; asking again", flush=True)
            h = _settle(sdir, key, h, plan=p, words=words, result="proposed", answered_by="", error="",
                        revision=(h.get("revision") or 0) + 1)
            propose(cfg, sdir, key, h)
            return h
    who = h.get("answered_by") or "clippa retake"
    return carry_out(cfg, sdir, key, st, row, h, who, recorded=True, t=t, rename_live=True)


def propose(cfg: dict, sdir: Path, key: str, h: dict) -> None:
    """The waiting plan where the note was left: a note on the Kitsu task and a Discord message
    with Apply / Change it / Cancel (the war room reads retakes.json)."""
    p, words = h["plan"], h.get("words") or []
    short = f"{sdir.name}/{key.split('_')[0]}"   # the card buttons' ref (actions.Item.short)
    rounds = len(h.get("talk") or [])
    q = (p.get("question") or "").strip()   # #540: a plan that asks is answered, not changed
    body = (p.get("summary") or "").strip() + "".join(f"\n- {w}" for w in words if not (q and w.startswith("Question: ")))
    if q:
        body = f"It asks: {q}" + (f"\n{body}" if body else "")
    answers = ("Answer it in the war room or on Discord, or reply here with your answer (or \"cancel\")."
               if q and not has_edits(p) else
               "Apply, " + ("answer" if q else "change") + " or cancel it in the war room or on Discord, or reply here: "
               "\"apply\", \"cancel\", or " + ("your answer." if q else "what it should do instead."))
    kitsu_id = _kitsu_note(cfg, sdir, key, f"Retake plan{f' (round {rounds + 1})' if rounds else ''}, waiting for a yes: "
                f"{body}\n" + ("A preview of the trim, before and after, is in the war room and on Discord.\n"
                               if h.get("preview") else "")
                + answers)
    buttons = [("rtapply", "Apply", 3)] if has_edits(p) else []
    buttons += [("rtanswer", "Answer", 1) if q else ("rtchange", "Change it", 1), ("rtcancel", "Cancel", 4)]
    preview = sdir / h["preview"] if h.get("preview") else None
    try:
        link = discord_message(cfg, sdir, f"🔁 **Retake plan** `{short}` (${h.get('cost_usd') or 0:.2f} so far): {body}"
                        + ("\n(the video: each end it moves, before and after)" if preview else "")
                        + f"\n> {(h['talk'][-1]['text'] if rounds else h['comment'])[:300]}",
                        [{"type": 1, "components": [{"type": 2, "style": style, "label": label,
                                                     "custom_id": f"clippa:{action}:{short}~{plan_tag(h)}"}
                                                    for action, label, style in buttons]}],
                        files=[preview] if preview and preview.is_file() else None)
    except Exception as e:  # noqa: BLE001 - the war room and Kitsu have it
        print(f"  {short}: plan not on Discord: {type(e).__name__}: {e}")
        link = ""
    if h.get("comment_id"):
        # the war room links this round's message (#509), and a Kitsu reply answers this round's
        # note (#530), never an earlier one's (None: none was made, so every plan note is earlier)
        _settle(sdir, key, h, kitsu_note_id=kitsu_id,
                **({"discord_url": link} if link or h.get("discord_url") else {}))


def carry_out(cfg: dict, sdir: Path, key: str, st: dict, row: dict, entry: dict, who: str,
              recorded: bool, t: float, rename_live: bool = False) -> dict:
    """Make the entry's plan and send the item back for review; recorded: the entry is in
    retakes.json already (a plan someone applied)."""
    from . import actions, review

    short = row["short"]
    p, note = entry["plan"], entry["comment"]

    def save(**values) -> dict:
        nonlocal entry
        if recorded:
            entry = _settle(sdir, key, entry, **values)
        else:
            entry.update(values)
            record(sdir, key, entry)
        return entry

    entry["before"] = keep_before(sdir, key, st, row, for_stream(cfg, sdir))
    if recorded:
        entry = _settle(sdir, key, entry, before=entry["before"])
    try:
        done, videos = apply(cfg, sdir, key, st, p, who, rename_live=rename_live)
    except Exception as e:
        save(result="error", error=f"{type(e).__name__}: {e}")
        gazu = review.connect(cfg["review"])
        actions._comment(gazu, actions.Item(sdir, key, st), None,
                         f"{review.NOTE_PREFIX} Retake failed: {type(e).__name__}: {e}")
        discord_message(cfg, sdir, f"⚠️ Retake for `{short}` failed: {type(e).__name__}: {e}")
        raise
    unsupported = (p.get("unsupported") or "").strip()
    if not done:
        msg = unsupported or "Nothing in the note maps to an edit Clippa can make."
        save(result="unsupported", applied=[])   # handled before Kitsu: never planned again (#75)
        gazu = review.connect(cfg["review"])
        actions._comment(gazu, actions.Item(sdir, key, st), None, f"{review.NOTE_PREFIX} Retake not applied: {msg}")
        discord_message(cfg, sdir, f"🔁 Retake for `{short}` not applied: {msg}\n> {note[:300]}")
        print(f"  not applied: {msg}")
        return entry
    # #75: recorded as handled now, before Kitsu and Discord: if they're down, the note isn't
    # planned and re-cut again on every pass; finish_pending() retries what follows.
    prune_before(sdir, key, entry.get("before") or {})
    save(result="applied", applied=done, publish="pending", videos=sorted(videos),
         unsupported=unsupported, summary=p.get("summary") or "", seconds=round(time.time() - t))
    if entry.get("undo_of"):   # that retake is put back: not undone twice
        _settle(sdir, key, {"comment_id": entry["undo_of"]}, undone_by=entry["comment_id"])
    print(f"  applied: {'; '.join(done)} ({time.time() - t:.0f}s)")
    publish_retake(cfg, sdir, key, entry)
    return entry


def publish_retake(cfg: dict, sdir: Path, key: str, entry: dict) -> None:
    """The Kitsu revision, notes and Discord card for an applied retake; marks the entry done."""
    from . import notify, review

    cfg = for_stream(cfg, sdir)
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    short = f"{sdir.name}/{key.split('_')[0]}"
    done, unsupported = entry["applied"], entry.get("unsupported", "")
    is_music = bool((entry.get("plan") or {}).get("music"))
    summary = entry.get("summary") or "; ".join(done)
    # A retry after Discord failed: Kitsu's half is done, and doing it again would find the
    # revision unchanged and put back to waiting an item someone approved meanwhile.
    if entry.get("kitsu") != "done":
        _publish_kitsu(cfg, sdir, key, entry, st, short, summary, is_music)
        _mark(sdir, key, entry, kitsu="done")
    # the videos it re-cut too: each went back to waiting in Kitsu, and review.json must say so
    # before a replan (with Discord off, no whole-stream sync follows)
    review.sync(sdir, cfg, keys=list(dict.fromkeys([key, *entry.get("videos", [])])), quiet=True)
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    if cfg["discord"]["enabled"] and cfg["discord"]["review_channel_id"]:
        notify.post(sdir, cfg, keys=[key], force=True, undo=not is_music,
                    note=f"🔁 **Retake** `{short}`: {summary}"
                         + (f"\nNot done: {unsupported}" if unsupported else ""))
    _mark(sdir, key, entry, publish="done", revision=st.get("revision"))
    print(f"  {short}: in Kitsu as rev {st.get('revision')}")


def _publish_kitsu(cfg: dict, sdir: Path, key: str, entry: dict, st: dict, short: str,
                   summary: str, is_music: bool) -> None:
    """publish_retake's Kitsu half: the revision and the notes on the item and its re-cuts."""
    from . import actions, review

    done, note, unsupported = entry["applied"], entry["comment"], entry.get("unsupported", "")
    gazu = review.connect(cfg["review"])
    before = st.get("revision")
    # only what this retake made: the item and the videos it re-cut, never the whole stream
    review.publish(sdir, cfg, keys=[key, *entry.get("videos", [])])
    st = jsonstate.read(sdir / "review_state.json", {})[key]
    text = (f"{review.NOTE_PREFIX} Retake applied: {summary}\n"
            + "\n".join(f"- {d}" for d in done)
            + (f"\nNot done: {unsupported}" if unsupported else "")
            + ("" if is_music else f"\nNote: {note}"))   # a music change's note is its summary
    # A new revision is already waiting for approval; otherwise put it back there.
    actions._comment(gazu, actions.Item(sdir, key, st),
                     None if st.get("revision") != before else "wfa", text)
    for k in entry.get("videos", []):
        if k != key and k in jsonstate.read(sdir / "review_state.json", {}):
            actions._comment(gazu, actions.Item(sdir, k, jsonstate.read(sdir / "review_state.json", {})[k]),
                             None, f"{review.NOTE_PREFIX} Re-cut for a music change made on {short}: {summary[:200]}"
                             if is_music else f"{review.NOTE_PREFIX} Re-cut because {short} was trimmed "
                                              f"(retake: {note[:200]})")


def _mark(sdir: Path, key: str, entry: dict, **fields) -> None:
    """Set fields on this retake's entry in retakes.json (and on `entry`)."""
    entry.update(fields)
    with jsonstate.update(sdir / "retakes.json", {}) as data:
        for h in data.get(key, []):
            if h["comment_id"] == entry["comment_id"]:
                h.update(fields)


def unpublished(cfg: dict) -> list[tuple[Path, str, dict]]:
    """Retakes applied while Kitsu or Discord was down, not yet published."""
    return [(d, key, h) for d in review_dirs(cfg)
            for key, hs in jsonstate.read(d / "retakes.json", {}).items()
            for h in hs if h.get("publish") == "pending"]


def finish_pending(cfg: dict, lock: Lock | None = None) -> None:
    """Publish the unpublished retakes now (no new plan). Call it holding the Lock, or two
    runs can publish the same one; pass it to touch it before each (#515)."""
    for d, key, h in unpublished(cfg):
        if lock:
            lock.touch()
        try:
            publish_retake(cfg, d, key, h)
        except Exception as e:  # noqa: BLE001  # try again next run
            print(f"{d.name}/{key}: retake still not in Kitsu: {type(e).__name__}: {e}")


# ---------- command ----------

def _proc(pid: int | str) -> str | None:
    """A process's start time (/proc/<pid>/stat's field 22, clock ticks since boot): "" when there
    is no such process, None where this can't be told (no /proc: Windows, macOS)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return "" if Path("/proc/self/stat").exists() else None
    except OSError:
        return None
    fields = stat.rsplit(")", 1)[-1].split()   # the name in brackets may hold spaces
    return fields[19] if len(fields) > 19 else None


def _pid_space() -> str | None:
    """Which pids this process can see: the boot and the pid namespace. Two containers with host
    networking share a hostname but not their pids, so the host alone can't say a pid is dead."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        return f"{boot}:{os.readlink('/proc/self/ns/pid')}".replace(" ", "")
    except OSError:
        return None


def _holder(held: str) -> str:
    """ " (<host> pid <pid>, since 21:39)" from a lock's text, or "" when it can't be read."""
    parts = held.split()
    try:
        return f" ({parts[0]} pid {parts[1]}, since {time.strftime('%H:%M', time.localtime(float(parts[2])))})"
    except (IndexError, ValueError, OverflowError, OSError):
        return ""


LEFT_BEHIND: set[str] = set()   # this process's own locks it couldn't let go of: its next run takes them


class Lock:
    """One retake run at a time (the bot starts them in the background).

    The file holds "<host> <pid> <time> <pid space> <start time>", and a thread touches it every
    minute while the run makes progress. A run that died without letting go is seen at once when
    its lock was taken in the same pid space (the same container, or machine) and its pid is gone
    or now names a newer process (#515). Otherwise (another machine or container, a container
    restarted by a deploy, a lock from before #515) the lock is stale ten minutes after its last
    touch. A run that hangs stops touching it an hour after its last progress, as before, until it moves on."""

    def __init__(self, cfg: dict):
        self.path = cfg["paths"]["streams"] / ".retake.lock"
        space, start = _pid_space(), _proc(os.getpid())
        self.token = f"{socket.gethostname()} {os.getpid()} {time.time()}"
        if space and start:
            self.token += f" {space} {start}"
        self._stop = threading.Event()
        self._beat_thread: threading.Thread | None = None
        self.progress = time.monotonic()   # the last touch(): a hung run's beat stops (#515)
        self.lost = False                  # the lock was taken over: this run stops at its next item

    def dead(self, held: str) -> bool:
        """The lock's run is gone: same machine and pid space, and its pid is no longer that
        process. False whenever that can't be told."""
        parts = held.split()
        if len(parts) != 5 or parts[0] != socket.gethostname() or parts[3] != _pid_space():
            return False
        start = _proc(parts[1]) if parts[1].isdigit() else None
        return start is not None and start != parts[4]

    def _create(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        try:
            os.write(fd, self.token.encode())
        except OSError:
            with contextlib.suppress(OSError):   # not an empty lock nobody owns; the write's error stands
                os.close(fd)
                self.path.unlink(missing_ok=True)
            raise
        os.close(fd)
        return True

    def _take(self) -> None:
        """Take the lock, or over a dead or stale one. Taking, judging, taking over, touching and
        letting go all happen under `<lock>.lock` (jsonstate), so two runs can't both win and a takeover
        never deletes a lock made since it was judged. That guard is held for milliseconds; one
        left by a killed run is stale after jsonstate's two minutes."""
        try:
            with jsonstate.locked(self.path):
                self._take_guarded()
        except TimeoutError as e:
            if e.errno is not None:
                raise ClipperError(f"retake lock: the streams share timed out ({e})") from None
            raise ClipperError("another clippa retake is running (taking the lock)") from None
        except PermissionError as e:   # Windows or the share: a file still being deleted
            raise ClipperError(f"another clippa retake is running (its lock is busy: {e})") from None

    def _take_guarded(self) -> None:
        for _ in range(3):
            if self._create():
                return
            try:
                held = self.path.read_text(encoding="utf-8")
                age = time.time() - self.path.stat().st_mtime
            except FileNotFoundError:   # let go just now: create it again
                continue
            except OSError:             # being deleted on the share: still held
                held, age = "", 0.0
            dead = held in LEFT_BEHIND or self.dead(held)
            if age < LOCK_STALE_S and not dead:
                raise ClipperError(f"another clippa retake is running{_holder(held)}")
            try:   # a run before #515 takes and lets go without the guard
                if self.path.read_text(encoding="utf-8") != held:
                    continue
            except FileNotFoundError:
                continue
            why = "ended without letting go" if dead else "has not touched it in over ten minutes"
            print(f"retake: taking over the lock of a run that {why}{_holder(held)}")
            self.path.unlink(missing_ok=True)
        raise ClipperError("retake: could not take over the stale lock (it is still being deleted); try again")

    def __enter__(self):
        self._take()
        try:
            self.progress = time.monotonic()
            self._beat_thread = threading.Thread(target=self._beat, daemon=True, name="retake-lock")
            self._beat_thread.start()
        except BaseException:   # a SIGTERM just after the take: not a lock nobody owns
            self.__exit__(None, None, None)
            raise
        return self

    def ours(self) -> bool:
        try:
            return self.path.read_text(encoding="utf-8") == self.token
        except FileNotFoundError:
            return False
        except OSError:
            return True   # the share blinked: no news

    def _renew(self) -> bool:
        """Touch the lock if it is still ours, under the takeover guard, so a takeover can't
        come between the check and the touch (Copilot on #522). False once it is someone
        else's; True when it can't be told (the guard is busy, the share blinked)."""
        try:
            with jsonstate.locked(self.path, wait_s=10):
                if not self.ours():
                    return False
                os.utime(self.path)
        except (OSError, TimeoutError):
            pass   # the next beat or touch tries again
        return True

    def _beat(self) -> None:
        """Touch the lock while this run makes progress, so a killed run's goes stale (#515).
        Stops once the lock is let go or someone else's; pauses from an hour after the last
        touch() until the next one."""
        while not self._stop.wait(LOCK_BEAT_S):
            if time.monotonic() - self.progress > LOCK_HANG_S:
                continue   # hung: let it go stale, until a touch() says it moved on
            if not self._renew():
                self.lost = True
                return

    def touch(self) -> None:
        """Still running, and moving on to the next piece of work: a long run's lock isn't taken
        for stale (#77 L1). Stops the run when another one took the lock over."""
        self.progress = time.monotonic()
        if self.lost or not self._renew():
            self.lost = True
            raise ClipperError("the retake lock was taken over by another run; stopping this one")

    def __exit__(self, *exc):
        self._stop.set()
        t = self._beat_thread
        if t and t.is_alive():   # not mid-touch while the file is deleted (Windows refuses that)
            with contextlib.suppress(RuntimeError):
                t.join(timeout=5)
        try:  # only our own lock: one taken over as stale belongs to the newer run
            # Waits past jsonstate's staleness, so a guard a killed run left is taken over first.
            with jsonstate.locked(self.path, wait_s=jsonstate.STALE_S + 10):
                if self.path.read_text(encoding="utf-8") == self.token:
                    self.path.unlink()
        except (OSError, TimeoutError):
            # The share is stuck: left behind rather than deleted unguarded, where a takeover could
            # put its own in between (Copilot on #522). This process's next run takes it over
            # (LEFT_BEHIND), as does any in this pid space once it ends; elsewhere it is stale in
            # ten minutes.
            LEFT_BEHIND.add(self.token)


def run(cfg: dict, stream: str | None = None, item: str | None = None,
        comment: str | None = None, dry_run: bool = False, sync: bool = True) -> list[dict]:
    from . import actions, review

    root = base(cfg)
    if dry_run and sync:   # a sync writes review.json and can change Kitsu (cover text edits)
        print("dry run: retake notes as last synced (review.json), Kitsu not read")
        sync = False
    if item:
        it = actions.resolve(root, item, stream)
        if comment is None:
            if sync:
                review.sync(it.stream_dir, root, keys=[it.key], quiet=True)
            r = jsonstate.read(it.stream_dir / "review.json", {}).get(it.key, {})
            if not r.get("comment"):
                raise ClipperError(f"{it.ref} has no retake note; pass --comment to try one")
            comment, cid = r["comment"], note_id(r)
            refuse_handled(it, cid)
        else:
            cid = f"manual:{int(time.time())}"
        todo = [(it.stream_dir, it.key, {"comment": comment, "comment_id": cid})]
    else:
        if sync:
            for d in ([stream_dir(root, stream)] if stream else review_dirs(root)):
                try:
                    review.sync(d, root, quiet=True)
                except ClipperError as e:
                    print(f"{d.name}: not synced ({e})")
        todo = pending(root, stream)
    finish = not item and not dry_run and unpublished(root)
    music_q = [] if item or dry_run else queued(root, stream)
    answers = [] if item or dry_run else answered(root, stream)
    if not todo and not finish and not music_q and not answers:
        print("no retakes waiting")
        return []
    out, done = [], set()
    for again in range(3):
        try:
            lock = Lock(root).__enter__()
        except ClipperError:
            if not again:
                raise
            break   # another run took it after ours: it makes them
        try:
            if not item and not dry_run:   # what waits now: a run that ended since we looked made some (Copilot on #488)
                music_q, answers = queued(root, stream), answered(root, stream)
                todo = [] if again else pending(root, stream)   # notes come with a sync: the first pass has them
                done |= {work_id(d, k, h) for d, k, h in music_q + answers}
            out += _one_pass(root, lock, finish and not again, music_q, answers, todo, dry_run)
        finally:
            lock.__exit__(None, None, None)
        # An answer given while this ran found the lock taken (the war room's start_retake, the
        # bot's): made now. Looked for after the lock is let go, so one given later starts its own.
        if item or dry_run or not {work_id(d, k, h) for d, k, h in queued(root, stream) + answered(root, stream)} - done:
            break
    return out


def _one_pass(root: dict, lock: Lock, finish: bool, music_q: list, answers: list, todo: list,
              dry_run: bool) -> list[dict]:
    out = []
    if finish:
        finish_pending(root, lock)
    out += _run_all_queued(root, music_q, lock)
    out += _run_all_answered(root, answers, lock)   # #306: before new notes, so a reply finds its plan
    for sdir, key, r in todo[:root["retake"]["max_per_run"]]:
        lock.touch()
        try:
            out.append(process(root, sdir, key, r["comment"], note_id(r), dry_run))
        except Exception as e:  # one bad item shouldn't stop the rest
            if stops_run(e):
                raise  # the rest would be refused the same way (#281)
            print(f"{sdir.name}/{key}: retake failed: {type(e).__name__}: {e}")
    return out


def work_id(sdir: Path, key: str, h: dict) -> tuple:
    """A queued or answered retake, as a run took it: the same plan answered again (a second
    Change it) is new work."""
    return sdir.name, key, h.get("comment_id"), h.get("result"), len(h.get("talk") or [])

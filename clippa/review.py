"""Review in Kitsu: publish a stream's outputs as previews, read decisions back.

Kitsu layout (a TV-show production; everything lives inside the show's production):
    episode    one per stream (review.episode_name, default its date)
    sequence   one per topic segment, e.g. s02_the-quartering; its Segment task holds the
               segment preview, status and comments
    shot       one per clip, inside the segment its start falls in (s00_other if none),
               e.g. s10_the-quartering/c01_t20; its Horizontal task holds the preview
    shot       one per vertical Short too (`clippa shorts`), beside its clip, e.g.
               s10_the-quartering/v01_t20; its Vertical task holds the 9:16 preview and
               its "Layout" column names the crop layout (edit it, rerun clippa shorts)
    sequence   one per compilation too, e.g. comp-the-quartering; its Compilation task
               holds the whole long video (its segments' previews joined), its own status,
               metadata columns and thumbnail
    playlists  per episode: "Clips" (every clip), "Shorts" (every Short) and "Compilation: <topic>" (that topic's
               segment sequences in order, so the long video plays back to back)
The production is built from the "Clipping" project template (TEMPLATE below, created
or updated on every publish): TV-show type, 30 fps 1280x720 like the previews, Segment
and Horizontal task types, the review statuses, and custom columns (COLUMNS) on
sequences and shots. Publish fills a column when it is empty or still shows what publish
last wrote there (so a re-run of `clippa meta` reaches Kitsu), and never overwrites an
edit made in Kitsu or Discord; sync reads them back into review.json and lists which ones
were edited. The upload metadata lives in the YouTube title / description, Hashtags,
Tags (comma-separated) and Playlist columns, and `clippa upload` takes it from there,
falling back to the metadata JSON. Task types and
statuses are studio-wide definitions in Kitsu; only the template and this production
use ours.

Publishing uploads a low-res preview as a new revision with status "wfa" (waiting for
approval). The comment is the upload metadata draft (metadata/, from `clippa meta`) when
there is one, else the cut's own title and description. In Kitsu, set "approved" (or
"done") to approve, "retake" with a comment to ask for changes, or "rejected" to drop it;
`sync` writes those to review.json. The YouTube thumbnail (`clippa thumbs`, the .jpg
beside the video) is added to the same revision as a second preview file, and set as
the item's Kitsu thumbnail; edit its words in the "Thumbnail text" column and sync
re-renders the .jpg and attaches the new one. A compilation published as its own item
("compilations" in review.include) ships on its own approval; one that isn't ships when all
its segments are approved. The same decisions can be made from the CLI or
Discord (clippa/actions.py, `clippa bot`); those write to Kitsu too.

Auth: a Kitsu bot token in $KITSU_TOKEN (Kitsu > Bots); the bot needs a role that can
create projects, shots and tasks (Admin, or Studio Manager on an existing project).
"""

from __future__ import annotations

import bisect
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import jsonstate, tighten
from .config import for_stream
from .errors import ClipperError
from .media import drop_output_link
from .segments import slug
from .states import ENTITY, Decision

TASK_TYPES = {"Segment": ("#48bfe3", "Sequence"), "Horizontal": ("#5e60ce", "Shot"),
              "Compilation": ("#f77f00", "Sequence"), "Vertical": ("#ef476f", "Shot")}
FOLDERS = {"pick": "clips", "segment": "segments", "compilation": "compilations",
           "short": "shorts"}
OTHER_SEQUENCE = "s00_other"
# Kitsu task status (short name) -> review.json decision; any other status is pending.
DECISIONS = {"approved": Decision.APPROVED, "done": Decision.APPROVED, "retake": Decision.CHANGES,
             "rejected": Decision.REJECTED, "wfa": Decision.PENDING}

# The "Clipping" project template: production settings, task types, statuses and the
# custom columns (metadata descriptors) every clipping production gets.
TEMPLATE = {
    "name": "Clipping",
    "description": "Stream clipping: episodes are streams, sequences are topic segments, "
                   "shots are clips. Managed by Clippa (clippa/review.py).",
    "fps": "30", "ratio": "16:9", "resolution": "1280x720",  # matches review previews
    "production_type": "tvshow", "production_style": "motion-design",
}
TEMPLATE_SETTINGS = {"homepage": "sequences", "is_preview_download_allowed": True}
# (entity type, column name, data type, choices) -> filled by publish, read back by sync
COLUMNS = [
    ("Sequence", "YouTube title", "string", None),
    ("Sequence", "YouTube description", "textarea", None),
    ("Sequence", "Topic", "string", None),
    ("Sequence", "Source audio", "list", ["none", "some", "most"]),
    ("Shot", "YouTube title", "string", None),
    ("Shot", "YouTube description", "textarea", None),
    # The rest of the upload metadata (metadata/<folder>/<video>.json from `clippa meta`):
    # hashtags go at the end of the description, tags are comma-separated.
    ("Sequence", "Hashtags", "string", None),
    ("Sequence", "Tags", "textarea", None),
    ("Sequence", "Playlist", "string", None),
    ("Shot", "Hashtags", "string", None),
    ("Shot", "Tags", "textarea", None),
    ("Shot", "Playlist", "string", None),
    ("Shot", "Hook", "string", None),
    ("Shot", "Category", "list", ["fail", "win", "joke", "insight", "reaction", "hot_take"]),
    ("Shot", "Score", "number", None),
    # Segments: the model score (#258, segments.json score; 1-10), what the budget ranks by.
    ("Sequence", "Score", "number", None),
    ("Shot", "Found by", "list", ["chat", "transcript", "hand"]),
    # Shorts: the crop layout (a name from [shorts] layouts); edit it and rerun clippa shorts.
    ("Shot", "Layout", "string", None),
    # Shorts: seconds of voices that aren't the show's own people (speaker tags); over
    # [scoring] max_source_audio_s the Short is proposed held ([shorts] hold_source_audio).
    ("Shot", "Other voices", "number", None),
    # Shorts: the pauses [edit] tighten cut out ("4 pauses, 3.2 s"); empty when none were.
    ("Shot", "Tightened", "string", None),
    # Scheduling (clippa schedule): Publish at and Hold are yours to set; Scheduled is
    # written by Clippa with the slot it assigned.
    ("Sequence", "Publish at", "string", None),
    ("Sequence", "Hold", "boolean", None),
    ("Sequence", "Scheduled", "string", None),
    ("Shot", "Publish at", "string", None),
    ("Shot", "Hold", "boolean", None),
    ("Shot", "Scheduled", "string", None),
    # Written by clippa upload.
    ("Sequence", "YouTube URL", "url", None),
    ("Shot", "YouTube URL", "url", None),
    # Written by clippa rumble; set either one here to mark an item uploaded to Rumble.
    ("Sequence", "Rumble", "list", ["ready", "uploaded"]),
    ("Shot", "Rumble", "list", ["ready", "uploaded"]),
    ("Sequence", "Rumble URL", "url", None),
    ("Shot", "Rumble URL", "url", None),
    # The words on the YouTube thumbnail (thumbnails.json "text"); edit it and sync
    # re-renders the .jpg and re-attaches it here.
    ("Sequence", "Thumbnail text", "string", None),
    ("Shot", "Thumbnail text", "string", None),
    # What `clippa review check` found (#259), one line; empty when the item is clean.
    ("Sequence", "Checks", "textarea", None),
    ("Shot", "Checks", "textarea", None),
]
THUMB_COL = "Thumbnail text"
CHECKS_COL = "Checks"
# Columns only Clippa writes (what the checks found): a value there that differs from the
# proposal is never a person's edit, so the window doesn't take it for one.
ADVISORY = (CHECKS_COL,)
SEQUENCE_KINDS = ("segment", "compilation")
# Comments Clippa adds to record a column change (Hold, Publish at, title); sync never
# takes one of these as the reason for a decision.
NOTE_PREFIX = "[clippa]"
# Every prefix a bot note may start with: [clippa] since #286's pass 2, [clipper] on older notes.
NOTE_PREFIXES = ("[clipper]", "[clippa]")
# #530: retake.propose's note, the plan waiting for a yes; Kitsu's Reply under it answers the plan
PLAN_NOTE = re.compile(r"\[clipp(?:a|er)\] Retake plan(?: \(round \d+\))?, waiting for a yes")
REPLY_ID = "reply:"   # a reply's comment id in review.json and retakes.json: reply:<note id>/<reply id>


class Listing:
    """File existence and mtimes from one directory scan per folder, not one round trip
    per file: on the NAS share each stat costs tens of milliseconds."""

    def __init__(self):
        self._dirs: dict[Path, dict[str, os.DirEntry]] = {}

    def entry(self, p: Path) -> os.DirEntry | None:
        d = p.parent
        if d not in self._dirs:
            try:
                with os.scandir(d) as it:
                    self._dirs[d] = {e.name: e for e in it}
            except OSError:
                self._dirs[d] = {}
        return self._dirs[d].get(p.name)

    def exists(self, p: Path) -> bool:
        return self.entry(Path(p)) is not None

    def mtime(self, p: Path) -> float | None:
        e = self.entry(Path(p))
        return e.stat().st_mtime if e else None   # cached by the scan on Windows


UNREACHABLE = "Kitsu not reachable at"   # connect's error when the host doesn't answer


def connect(rc: dict):
    import gazu

    if not rc["host"] or "<" in rc["host"]:
        raise ClipperError("set [review] host to your Kitsu API URL (Kitsu URL + /api) in clipper.toml")
    token = os.environ.get(rc["token_env"], "")
    if not token:
        raise ClipperError(f"set ${rc['token_env']} to a Kitsu bot token (Kitsu > Bots)")
    gazu.cache.disable()  # cached "not found" lookups would hide what we just created
    gazu.set_host(rc["host"])
    gazu.set_token(token)
    if not gazu.client.host_is_up():
        raise ClipperError(f"{UNREACHABLE} {rc['host']}")
    return gazu


def sequence_name(seg: dict) -> str:
    return f"{seg['id']}_{slug(seg['topic'])}"


def full_title(cfg: dict | None, title: str) -> str:
    """The title in [meta] title_format, e.g. "KINO CASINO | <title>". Left as it is when
    it is already in that format, or when the format would pass YouTube's 100 characters."""
    title = " ".join((title or "").split())
    mc = (cfg or {}).get("meta", {})
    show, fmt = mc.get("show_name") or "", mc.get("title_format") or "{title}"
    prefix = fmt.split("{title}")[0].format(show=show, SHOW=show.upper()).strip()
    if not show or (prefix and title.lower().startswith(prefix.lower())):
        return title
    out = fmt.format(show=show, SHOW=show.upper(), title=title)
    return out if len(out) <= 100 else title


def bare_title(cfg: dict | None, title: str) -> str:
    """The title without [meta] title_format's show prefix ("KINO CASINO | "), for feeds
    that show only the first few words."""
    title = " ".join((title or "").split())
    mc = (cfg or {}).get("meta", {})
    show, fmt = mc.get("show_name") or "", mc.get("title_format") or "{title}"
    prefix = fmt.split("{title}")[0].format(show=show, SHOW=show.upper()).strip()
    if show and prefix and title.lower().startswith(prefix.lower()):
        return title[len(prefix):].strip() or title
    return title


def hashtag_line(text: str | list[str]) -> str:
    """'#A #B' from a list, or from text with or without the #s (commas allowed)."""
    words = text if isinstance(text, list) else (text or "").replace(",", " ").split()
    return " ".join(w if w.startswith("#") else f"#{w}" for w in (w.strip() for w in words) if w)


def draft_fields(draft: dict) -> dict:
    """Kitsu column values from an upload metadata draft. The description column holds the
    description without its closing hashtag line, which has a column of its own."""
    tags = hashtag_line(draft.get("hashtags", []))
    desc = draft["description"].rstrip()
    if tags and desc.endswith(tags):
        desc = desc[:-len(tags)].rstrip()
    return {"YouTube title": draft["title"], "YouTube description": desc, "Hashtags": tags,
            "Tags": ", ".join(draft.get("tags", [])), "Playlist": draft.get("playlist") or ""}


def items(stream_dir: Path, include: list[str], cfg: dict | None = None) -> list[dict]:
    """Every reviewable output of a stream that has been cut: segments, then clips. cfg
    gives titles the show name ([meta] title_format)."""
    cfg = for_stream(cfg, stream_dir) if cfg else cfg
    seg_data = jsonstate.load(stream_dir / "segments.json")
    cut_segs = sorted((s for s in seg_data["segments"] if s["cut"]), key=lambda s: s["start_s"])
    starts = [s["start_s"] for s in cut_segs]
    # the model score (#258): segments.json's, newer than a cut sidecar's when --score ran later
    scores = {s["id"]: s["score"] for s in seg_data["segments"] if "score" in s}
    score_whys = {s["id"]: s["score_why"] for s in seg_data["segments"] if s.get("score_why")}
    # once a score run covered the stream, a segment it left out has no score: "" clears the
    # column, rather than the cut sidecar's older score (one the auto floor could approve by)
    scored_run = bool(seg_data.get("score"))

    def segment_of(t: float) -> dict | None:
        i = bisect.bisect_right(starts, t) - 1
        return cut_segs[i] if i >= 0 and t < cut_segs[i]["end_s"] else None

    out = []
    if "segments" in include:
        for side in sorted((stream_dir / "segments").glob("*.json")):
            d = jsonstate.load(side)
            out.append({"kind": "segment", "key": sequence_name(d), "seq": sequence_name(d),
                        "seq_title": d["title"], "type": "Segment",
                        "file": side.with_suffix(".mp4"), "title": d["title"],
                        "description": d["description"],
                        "duration_s": d["end_s"] - d.get("cut_start_s", d["start_s"]),
                        "fields": {"Topic": d["topic"], "Source audio": d["source_share"],
                                   "Score": scores.get(d["id"], "" if scored_run else d.get("score"))},
                        "why": score_whys.get(d["id"], "" if scored_run else d.get("score_why", "")), "meta": d})
    if "picks" in include:
        for side in sorted((stream_dir / "clips").glob("*.json")):
            d = jsonstate.load(side)
            seg = segment_of(d["in_s"])
            n = side.name.split("_", 1)[0]  # clips/03_t12_<slug>.json: the pick's number (#77 L13)
            out.append({"kind": "pick", "key": f"c{n}_{d['id']}", "shot": f"c{n}_{d['id']}",
                        "seq": sequence_name(seg) if seg else OTHER_SEQUENCE,
                        "seq_title": seg["title"] if seg else "Clips outside a segment",
                        "type": "Horizontal", "file": side.with_suffix(".mp4"),
                        "title": d["title"], "description": d["reason"],
                        "duration_s": d["out_s"] - d["in_s"],
                        "fields": {"Hook": d["hook"], "Category": d.get("category"),
                                   "Score": d.get("score_a"),
                                   "Found by": found_by(d["id"])},
                        "why": d.get("reason", ""), "meta": d})
    if "shorts" in include:
        for side in sorted((stream_dir / "shorts").glob("v*.json")):
            d = jsonstate.load(side)
            seg = segment_of(d["in_s"])
            out.append({"kind": "short", "key": d["key"], "shot": d["key"],
                        "seq": sequence_name(seg) if seg else OTHER_SEQUENCE,
                        "seq_title": seg["title"] if seg else "Clips outside a segment",
                        "type": "Vertical", "file": side.with_suffix(".mp4"),
                        "title": d["title"], "description": d.get("reason", ""),
                        "duration_s": d["duration_s"],
                        "fields": {"Hook": d.get("hook"), "Category": d.get("category"),
                                   "Score": d.get("score_a"), "Layout": d["layout"],
                                   "Tightened": tighten.label(d.get("tightened", {}).get("pauses", [])),
                                   "Found by": found_by(d["id"]), **source_hold(d, cfg)},
                        "why": d.get("reason", ""), "meta": d})
    if "compilations" in include:
        for side in sorted((stream_dir / "compilations").glob("*.json")):
            d = jsonstate.load(side)
            key = f"comp-{side.stem}"
            out.append({"kind": "compilation", "key": key, "seq": key,
                        "seq_title": d["title"], "type": "Compilation",
                        "file": side.with_suffix(".mp4"), "title": d["title"],
                        "description": d["description"], "duration_s": d["duration_s"],
                        # its best segment's model score, as the scheduler ranks it (auto_min_compilation)
                        "fields": {"Topic": d["topic"],
                                   "Score": max((scores[i] for i in d["segments"] if i in scores), default="")},
                        "meta": {**d, "id": key},
                        "segments": d["segments"]})
    ls = Listing()
    out = [it for it in out if ls.exists(it["file"])]
    thumbs_path = stream_dir / "thumbnails.json"
    thumbs = jsonstate.read(thumbs_path, {})
    for it in out:
        it["thumb_key"] = f"{it['file'].parent.name}/{it['file'].stem}"
        if it["thumb_key"] in thumbs:
            it["fields"][THUMB_COL] = thumbs[it["thumb_key"]]["text"]
        # Prefer the upload metadata draft for what reviewers read and edit.
        draft = stream_dir / "metadata" / FOLDERS[it["kind"]] / f"{it['file'].stem}.json"
        if ls.exists(draft):
            upload = draft_fields(jsonstate.load(draft))
        else:
            upload = {"YouTube title": it["title"], "YouTube description": it["description"]}
        upload["YouTube title"] = full_title(cfg, upload["YouTube title"])
        it["title"], it["description"] = upload["YouTube title"], upload["YouTube description"]
        tags = upload.get("Hashtags")
        it["text"] = f"{it['title']}\n\n{it['description']}" + (f"\n\n{tags}" if tags else "")
        it["fields"] = {**upload, **{k: v for k, v in it["fields"].items() if v is not None}}
    return out


def to_review(stream_dir: Path, cfg: dict, todo: list[dict]) -> tuple[list[dict], list[str]]:
    """(what goes to review, the keys of the compilations that don't). #566: with a [schedule]
    stream_budget of compilation = 0 none is released unless pinned, so a new one isn't previewed
    or sent. One already in Kitsu stays (it may be pinned there). cfg: the stream's."""
    if (cfg["schedule"]["stream_budget"] or {}).get("compilation") != 0:
        return todo, []
    known = jsonstate.read(stream_dir / "review_state.json", {})
    out = [it["key"] for it in todo if it["kind"] == "compilation" and it["key"] not in known]
    return [it for it in todo if it["key"] not in out], out


LEFT_OUT = "review_left_out.json"   # {compilation key: when}: not sent to review, so approved by nobody


def note_left_out(stream_dir: Path, left: list[str], over: Iterable[str] = ()) -> None:
    """Keep which compilations a publish left out (to_review), for the scheduler: one is never
    released with its segments, even once the budget is raised, until it is in review
    (schedule.drop_unreviewed). So it stays noted while it is on its way there, and if that fails.
    over: tried since, and too big for Kitsu: those go with their segments again."""
    path = stream_dir / LEFT_OUT
    if not left and not (over and path.exists()):
        return
    at = datetime.now(UTC).isoformat(timespec="seconds")
    with jsonstate.update(path, {}) as st:
        for key in left:
            st.setdefault(key, at)
        for key in over:
            st.pop(key, None)


def source_hold(short: dict, cfg: dict | None) -> dict:
    """A Short's Other voices column and proposed Hold: held while its other voices
    (shorts.json source_audio_s) run over [scoring] max_source_audio_s. A proposal only:
    fill_columns never overwrites a Hold set or released by hand, and a re-cut under the
    limit releases a hold Clippa set."""
    s = short.get("source_audio_s")
    if s is None or not cfg:
        return {}
    out = {"Other voices": s}
    if cfg["shorts"]["hold_source_audio"]:
        out["Hold"] = "true" if s > cfg["scoring"]["max_source_audio_s"] else "false"
    return out


def project_name(cfg: dict) -> str:
    return cfg["review"]["project"] or cfg.get("meta", {}).get("show_name") or "Clipper"


def episode_name(stream_dir: Path, rc: dict, tz: str = "America/Los_Angeles") -> str:
    """{date} is the local air date (schedule.timezone), not UTC: an evening show in
    Pacific time starts on the next UTC day."""
    from zoneinfo import ZoneInfo

    meta = jsonstate.load(stream_dir / "meta.json")
    aired = datetime.fromisoformat(meta["started_at"]).astimezone(ZoneInfo(tz))
    if meta.get("kind") == "story":  # its own episode, not the show's that day (#84)
        return f"{aired:%Y-%m-%d} {stream_dir.name}"
    return rc["episode_name"].format(date=f"{aired:%Y-%m-%d}", stream_id=stream_dir.name,
                                     title=meta.get("title", ""))


def found_by(pick_id: str) -> str:
    return {"t": "transcript", "h": "hand"}.get(pick_id[:1], "chat")


def render_preview(src: Path, dst: Path, rc: dict, codec: str, again: bool = False) -> Path:
    """again: made anew though dst is newer than src (it is of another cut, #514); the old one
    stays until the new one replaces it."""
    if not again and dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst
    from .cut import encode_args

    vf = f"scale=-2:{rc['preview_height']}" + (",format=nv12" if codec == "h264_qsv" else "")
    args = [a if a != "192k" else "128k" for a in encode_args(codec, rc["preview_quality"])]
    tmp = dst.with_name(dst.stem + ".tmp.mp4")
    drop_output_link(tmp, dst.parent.name)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-protocol_whitelist", "file", "-i", str(src),
                    "-vf", vf, "-r", str(rc["preview_fps"]), *args,
                    "-movflags", "+faststart", str(tmp)], check=True)
    tmp.replace(dst)
    return dst


def fit_settings(max_mb: float, duration_s: float, fps: int) -> tuple[int, int, int, int]:
    """(height, fps, video kbps, audio kbps) that land a preview of duration_s at ~90% of
    max_mb. A long one (a 5 h compilation) drops to 360p or 240p and fewer frames rather than
    asking for a bitrate the encoder won't go down to (QSV overshot 150 kbps at 540p)."""
    total = max_mb * 8e3 * 0.9 / max(duration_s, 1)
    audio = 64 if total >= 600 else 32
    video = max(40, int(total) - audio)
    height = 540 if video >= 700 else 360 if video >= 250 else 240
    return height, (fps if video >= 250 else min(fps, 15)), video, audio


def render_to_size(src: Path, big: Path, duration_s: float, rc: dict, codec: str) -> Path:
    """A preview that fits Kitsu's upload limit (its proxy rejects bigger files), at the
    size fit_settings picks; one more pass aimed lower by the overshoot when the encoder
    doesn't hold the bitrate. Kept as <preview>.small.mp4 and reused while it's newer than
    the full preview and fits, or was this code's best (<preview>.small.over beside it: not
    encoded again until the full preview changes; push_previews skips it)."""
    dst = big.with_name(big.stem + ".small.mp4")
    over = dst.with_suffix(".over")
    limit = rc["max_upload_mb"] * 1e6
    if dst.exists() and dst.stat().st_mtime >= big.stat().st_mtime and (
            dst.stat().st_size <= limit or over.exists()):
        return dst
    height, fps, video_kbps, audio_kbps = fit_settings(rc["max_upload_mb"], duration_s,
                                                       rc["preview_fps"])
    vf = f"scale=-2:{height}" + (",format=nv12" if codec == "h264_qsv" else "")
    venc = "libx264" if codec in ("copy", "") else codec
    tmp = dst.with_name(dst.stem + ".tmp.mp4")
    audio_bytes = audio_kbps * 1e3 / 8 * duration_s
    why = f"{big.stat().st_size / 1e6:.0f} MB is over {rc['max_upload_mb']} MB"
    drop_output_link(tmp, dst.parent.name)
    for _ in range(2):
        print(f"preview {big.stem}: {why}; re-encoding at {height}p {fps} fps "
              f"{video_kbps} kbps", flush=True)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-protocol_whitelist", "file", "-i", str(src),
                        "-vf", vf, "-r", str(fps), "-c:v", venc,
                        "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps * 2}k",
                        "-bufsize", f"{video_kbps * 4}k", "-c:a", "aac", "-b:a", f"{audio_kbps}k",
                        "-ac", "1", "-movflags", "+faststart", str(tmp)], check=True)
        size = tmp.stat().st_size
        if size <= limit:
            break
        # the encoder overshot: aim the video (all but the fixed audio) lower by as much
        why = f"that came out at {size / 1e6:.0f} MB"
        video_kbps = max(20, int(video_kbps * max(limit * 0.9 - audio_bytes, 1)
                                 / max(size - audio_bytes, 1)))
    tmp.replace(dst)
    if size > limit:
        over.touch()
    else:
        over.unlink(missing_ok=True)
    return dst


def concat_previews(parts: list[Path], dst: Path, src: Path | None = None,
                    again: bool = False) -> Path:
    """Join segment previews (same encoder settings) into one, without re-encoding. Joined again
    when a part, or the compilation's own video (src), is newer than dst: a re-cut compilation
    kept its old preview, which then never went to Kitsu."""
    if not again and dst.exists() and all(dst.stat().st_mtime >= p.stat().st_mtime
                            for p in [*parts, *([src] if src else [])]):
        return dst
    listing = dst.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts),
                       encoding="utf-8")
    tmp = dst.with_name(dst.stem + ".tmp.mp4")
    try:
        drop_output_link(tmp, dst.parent.name)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat",
                        "-safe", "0", "-protocol_whitelist", "file", "-i", str(listing), "-c", "copy",
                        "-movflags", "+faststart", str(tmp)], check=True)
    finally:
        listing.unlink(missing_ok=True)
    tmp.replace(dst)
    return dst


def ensure_task_types(gazu) -> dict:
    return {tname: (gazu.task.get_task_type_by_name(tname, for_entity=entity)
                    or gazu.task.new_task_type(tname, color=color, for_entity=entity))
            for tname, (color, entity) in TASK_TYPES.items()}


def ensure_template(gazu) -> dict:
    """Create or update the Clipping project template (safe to rerun)."""
    pt = gazu.project_template
    tpl = pt.get_project_template_by_name(TEMPLATE["name"])
    if not tpl:
        tpl = pt.new_project_template(**TEMPLATE)
    tpl = pt.update_project_template({"id": tpl["id"], **TEMPLATE, **TEMPLATE_SETTINGS})
    have = {t["id"] for t in pt.all_task_types_for_project_template(tpl)}
    for i, tt in enumerate(ensure_task_types(gazu).values(), 1):
        if tt["id"] not in have:
            pt.add_task_type_to_project_template(tpl, tt, priority=i)
    have = {s["id"] for s in pt.all_task_statuses_for_project_template(tpl)}
    for i, short in enumerate(DECISIONS, 1):
        st = gazu.task.get_task_status_by_short_name(short)
        if st and st["id"] not in have:
            pt.add_task_status_to_project_template(tpl, st, priority=i)
    pt.set_project_template_metadata_descriptors(tpl, [
        {"entity_type": e, "name": n, "data_type": t, "choices": c or []}
        for e, n, t, c in COLUMNS])
    return pt.get_project_template(tpl["id"])


def column_fields(gazu, proj: dict) -> dict[tuple[str, str], str]:
    """(entity type, column name) -> key in the entity's data dict."""
    return {(d["entity_type"], d["name"]): d["field_name"]
            for d in gazu.project.all_metadata_descriptors(proj)}


# A review item is a Kitsu Shot (picks, Shorts) or Sequence (segments, compilations):
# ENTITY[kind]. These read and write its custom columns, keyed by field id (column_fields).

def entity_data(gazu, etype: str, eid: str) -> dict:
    """The item's custom columns as {field id: value}."""
    get = gazu.shot.get_sequence if etype == "Sequence" else gazu.shot.get_shot
    return get(eid).get("data") or {}


def write_data(gazu, etype: str, eid: str, data: dict) -> None:
    """Set some of the item's custom columns ({field id: value}); the others are kept."""
    update = gazu.shot.update_sequence_data if etype == "Sequence" else gazu.shot.update_shot_data
    update(eid, data)


def set_columns(gazu, fmap: dict, etype: str, eid: str, values: dict[str, str],
                strict: bool = False) -> dict:
    """Set columns by name ({"YouTube URL": url}). A column the production doesn't have is
    skipped, or with strict refused (run `clippa review publish` to add it). Returns
    what was written, by field id."""
    missing = [n for n in values if (etype, n) not in fmap]
    if missing and strict:
        raise ClipperError(f"Kitsu has no {etype} column {missing}; run clippa review publish")
    data = {fmap[(etype, n)]: v for n, v in values.items() if (etype, n) in fmap}
    if data:
        write_data(gazu, etype, eid, data)
    return data


def ensure_project(gazu, name: str) -> tuple[dict, dict]:
    """The show's production, built from the Clipping template. An existing production
    without our columns gets the template applied once (it only adds what's missing).
    Returns (project, {task type name: task type})."""
    tpl = ensure_template(gazu)
    proj = gazu.project.get_project_by_name(name)
    if not proj:
        proj = gazu.project.new_project(name, production_type=TEMPLATE["production_type"],
                                        production_style=TEMPLATE["production_style"],
                                        project_template=tpl)
    if not all(k in column_fields(gazu, proj) for k in ((e, n) for e, n, _, _ in COLUMNS)):
        gazu.project_template.apply_project_template(proj, tpl)
    have_types = {t["id"] for t in gazu.task.all_task_types_for_project(proj)}
    types = ensure_task_types(gazu)
    for i, tt in enumerate(types.values(), 1):
        if tt["id"] not in have_types:
            gazu.project.add_task_type(proj, tt, i)
    have_statuses = {s["id"] for s in gazu.task.all_task_statuses_for_project(proj)}
    for short in DECISIONS:
        st = gazu.task.get_task_status_by_short_name(short)
        if st and st["id"] not in have_statuses:
            gazu.project.add_task_status(proj, st)
    return gazu.project.get_project(proj["id"]), types


def ensure_task(gazu, entity: dict, task_type: dict) -> dict:
    found = gazu.task.all_tasks_for_entity_and_task_type(entity, task_type)
    return found[0] if found else gazu.task.new_task(entity, task_type)


def ensure_playlist(gazu, proj: dict, ep: dict, name: str, for_entity: str,
                    entries: list[tuple[dict, str]]) -> dict:
    """Playlist with exactly these (entity, preview_file_id) entries, in order of adding.
    Kitsu playlist names are unique per production (gazu's new_playlist returns any
    existing playlist of that name), so the episode is part of the name."""
    name = f"{ep['name']} · {name}"
    pl = gazu.playlist.get_playlist_by_name(proj, name)
    if not pl:
        pl = gazu.playlist.new_playlist(proj, name, episode=ep, for_entity=for_entity)
    if pl.get("episode_id") != ep["id"]:
        raise ClipperError(f"playlist {name!r} belongs to another episode")
    pl = gazu.playlist.get_playlist(pl)  # the full record; entry updates need its "shots"
    pl["shots"] = pl.get("shots") or []  # a new playlist reports None, not []
    have = {e.get("entity_id") for e in pl["shots"]}
    for entity, preview_id in entries:
        if entity["id"] in have:
            gazu.playlist.update_entity_preview(pl, entity, preview_id)
        else:
            gazu.playlist.add_entity_to_playlist(pl, entity, preview_file=preview_id)
    return pl


def video_id(path: Path) -> dict:
    """What publish records of an item's video (review_state.json's "video"), to tell later
    whether the video in Kitsu is still the one on disk."""
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def already_published(stream_dir: Path, it: dict, st: dict | None) -> bool:
    """Whether the item's video is the one its last revision in Kitsu was made from (#514), so
    publishing it again would only re-encode the same cut and send it back to waiting for
    approval: true even when its preview file is gone (`streams prune --cuts`, a deleted
    review/ folder). The same size and the mtime within the share's rounding, as transcribe
    compares a source. An entry from before "video" was recorded: the video is no newer than the
    preview that went up (a preview is always rendered after its video). A video that can't be
    read, an item never published, or one whose key now names another file, is not. Known limit:
    an old entry can't tell a cut put back with an older mtime (a copy that keeps it) from the
    one that went up; `--force` sends it."""
    if not st or not st.get("preview_id"):
        return False
    if st.get("file") and st["file"] != it["file"].relative_to(stream_dir).as_posix():
        return False   # the key names another video now (segments renumbered)
    try:
        now = video_id(it["file"])
    except OSError:
        return False
    was = st.get("video")
    if isinstance(was, dict) and type(was.get("mtime_ns")) is int:
        return same_video(was, now)
    sent = st.get("preview_mtime")
    return isinstance(sent, (int, float)) and now["mtime_ns"] <= sent * 10**9


def same_video(was: dict, now: dict) -> bool:
    """Two video_id()s of one file: the same size, the mtime within the share's rounding."""
    from .transcribe import MTIME_ROUNDING_S

    return (was.get("size") == now["size"] and type(was.get("mtime_ns")) is int
            and abs(was["mtime_ns"] - now["mtime_ns"]) <= MTIME_ROUNDING_S * 10**9)


def current_preview(dst: Path, it: dict, st: dict | None, stream_dir: Path) -> bool:
    """Whether the preview dst was made from the item's video as it is now. Newer than the
    video, as render_preview asks, and, when it is the preview that went up (no newer than the
    published preview_mtime), of the same file (segments renumbered) and the recorded video
    still: a cut put back with its old mtime (a copy that keeps it) is another size, and its
    cached preview is the wrong cut (#514). An entry from before "video" can't tell that case."""
    from .transcribe import MTIME_ROUNDING_S

    src = it["file"]
    if not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime:
        return False
    st = st or {}
    was, sent = st.get("video"), st.get("preview_mtime")
    if isinstance(sent, (int, float)) and dst.stat().st_mtime <= sent + MTIME_ROUNDING_S \
            and st.get("file") and st["file"] != src.relative_to(stream_dir).as_posix():
        return False
    if isinstance(was, dict) and isinstance(sent, (int, float)) \
            and dst.stat().st_mtime <= sent + MTIME_ROUNDING_S:
        return same_video(was, video_id(src))
    return True


def render_previews(stream_dir: Path, cfg: dict, todo: list[dict]) -> None:
    """Each item's low-res preview (it["preview"]), rendered before any upload (the local,
    slow part). A compilation's preview is its segments' previews joined (no re-encode),
    when they are all there. When some are gone (pruned) it is encoded from its own file: making
    the missing segment previews first would encode the same minutes, so it wouldn't be quicker.
    Without --force, publish leaves out a compilation whose video is unchanged (#514), so this is
    then a new cut."""
    rc = cfg["review"]
    codec = rc["preview_codec"] or cfg["cut"]["clip_codec"]
    prev_dir = stream_dir / "review"
    prev_dir.mkdir(exist_ok=True)
    sent = jsonstate.read(stream_dir / "review_state.json", {})
    segs = {it["meta"]["id"]: it for it in items(stream_dir, ["segments"], cfg)}

    def part(seg_id: str) -> Path | None:
        """A segment's preview, if it is of the segment's video as it is now (segments come
        first in todo, so one being published was just rendered): a re-cut segment's old preview
        joined into a compilation would send the old cut under the new one's stamp."""
        seg = segs.get(seg_id)
        if not seg:
            return None
        dst = prev_dir / f"{seg['key']}.mp4"
        try:
            return dst if current_preview(dst, seg, sent.get(seg["key"]), stream_dir) else None
        except OSError:
            return None
    # #306: a compilation with parts of its own (a retake trimmed it, or one of its segments)
    # isn't its segments' videos joined: its preview is made from its own file
    own = {f"comp-{c['file'].removesuffix('.mp4')}"
           for c in (jsonstate.read_or(stream_dir / "segments.json", {}) or {}).get("compilations", [])
           if c.get("parts_override")}
    for it in sorted(todo, key=lambda it: it["kind"] == "compilation"):
        t = time.time()
        # the video this preview is made from, taken first: push_previews records it, and a cut
        # replaced while this publish runs must not pass for the one that went up
        it["video"] = video_id(it["file"])
        dst = prev_dir / f"{it['key']}.mp4"
        # not of the video on disk now, whatever its mtime says: made again (its .small copy
        # follows, being older than the new preview)
        again = dst.exists() and not current_preview(dst, it, sent.get(it["key"]), stream_dir)
        parts = [part(s) for s in it.get("segments", [])]
        if it["kind"] == "compilation" and it["key"] not in own and parts and all(parts):
            it["preview"] = concat_previews(parts, dst, it["file"], again)
        else:
            it["preview"] = render_preview(it["file"], dst, rc, codec, again)
        if it["preview"].stat().st_size > rc["max_upload_mb"] * 1e6:
            it["preview"] = render_to_size(it["file"], it["preview"], it["duration_s"], rc, codec)
        print(f"preview {it['key']}: {it['preview'].stat().st_size / 1e6:.0f} MB "
              f"({time.time() - t:.0f}s)", flush=True)


def upload_preview(gazu, task: dict, wfa: dict, text: str, path: Path, normalize: bool) -> dict:
    """gazu's publish_preview in its three steps (the comment, the preview record, the file), so
    an upload that fails leaves no empty revision in Kitsu: its comment is removed again. A file
    read that fails is tried once more from a local copy: Windows can refuse requests' one big
    read of a preview on the NAS share (OSError EINVAL, a laptop publish of kick-139915441)."""
    import requests

    comment = gazu.task.add_comment(task, wfa, text)
    try:
        preview = gazu.task.create_preview(task, comment)
        try:
            preview = gazu.task.upload_preview_file(preview, str(path), normalize_movie=normalize)
        except OSError as e:
            if isinstance(e, requests.RequestException):  # the network, not the read
                raise
            print(f"  reading {path.name} failed ({e}); uploading a local copy", flush=True)
            # a temp file Windows still holds mustn't undo the upload that just went through
            with tempfile.TemporaryDirectory(prefix="clippa-preview-",
                                             ignore_cleanup_errors=True) as tmp:
                local = Path(tmp) / path.name
                shutil.copyfile(path, local)
                preview = gazu.task.upload_preview_file(preview, str(local),
                                                        normalize_movie=normalize)
    except BaseException:
        try:
            gazu.task.remove_comment(comment)  # and the empty preview with it
        except Exception as e:  # noqa: BLE001  # the upload's error is the one to raise
            print(f"  could not remove the comment of the failed upload: {e}", flush=True)
        raise
    gazu.task.set_main_preview(preview)
    return preview


def push_previews(gazu, stream_dir: Path, rc: dict, proj: dict, ep: dict, types: dict,
                  wfa: dict, todo: list[dict], force: bool) -> tuple[dict, list[str], list[str]]:
    """Each item whose preview changed (or all, with force) as a new revision of its
    task, with status wfa (waiting for approval); its ids in review_state.json. Returns
    (that state, the keys published, the keys skipped: a preview still over max_upload_mb).
    A skipped item already in Kitsu keeps its old revision, so its task goes back to wfa
    with a comment saying the new cut couldn't go up (once per preview)."""
    seqs: dict[str, dict] = {}

    def sequence(name: str, title: str) -> dict:
        if name not in seqs:
            seq = gazu.shot.get_sequence_by_name(proj, name, episode=ep)
            if not seq:
                seq = gazu.shot.new_sequence(proj, name, episode=ep)
                seq["description"] = title
                seq = gazu.shot.update_sequence(seq)
            seqs[name] = seq
        return seqs[name]

    state_path = stream_dir / "review_state.json"
    state = jsonstate.read(state_path, {})
    published: list[str] = []
    skipped: list[str] = []
    for it in todo:
        mtime = it["preview"].stat().st_mtime
        if not force and state.get(it["key"], {}).get("preview_mtime") == mtime:
            continue
        if (size := it["preview"].stat().st_size) > rc["max_upload_mb"] * 1e6:
            # Kitsu's proxy would refuse it and end the stage for every item after this one
            print(f"skipped {it['key']}: preview is {size / 1e6:.0f} MB, over [review] "
                  f"max_upload_mb ({rc['max_upload_mb']})", flush=True)
            skipped.append(it["key"])
            old = state.get(it["key"])
            if old and old.get("over_mtime") != mtime:
                # Kitsu still shows the previous cut: an approval of it doesn't cover this one
                from . import review_auto

                gazu.task.add_comment({"id": old["task_id"]}, wfa,
                                      f"A new cut is on disk ({it['file'].name}) but its "
                                      f"{size / 1e6:.0f} MB preview is over the "
                                      f"{rc['max_upload_mb']} MB upload limit: the video "
                                      "here is the previous cut. Check the file before "
                                      "approving.")
                review_auto.republished(stream_dir, it["key"])
                state[it["key"]] = {**old, "over_mtime": mtime}
                state = jsonstate.merge(state_path, state, [it["key"]])
            continue
        seq = sequence(it["seq"], it["seq_title"])  # after the skips: no empty sequence (Grok)
        if it["kind"] in SEQUENCE_KINDS:
            entity = seq
        else:
            entity = gazu.shot.get_shot_by_name(seq, it["shot"]) or gazu.shot.new_shot(
                proj, seq, it["shot"], nb_frames=int(it["duration_s"] * rc["preview_fps"]),
                description=it["title"], data={"file": it["file"].name})
        task = ensure_task(gazu, entity, types[it["type"]])
        t = time.time()
        preview = upload_preview(gazu, task, wfa, it["text"], it["preview"], rc["normalize"])
        old = state.get(it["key"], {})  # keep what we last proposed, for the columns
        if old:   # a new revision goes back to wfa: an automatic approval no longer stands
            from . import review_auto

            review_auto.republished(stream_dir, it["key"])
        # published_at: when it first went up for review (review_auto's grace window counts from it)
        state[it["key"]] = {**{k: old[k] for k in ("fields", "thumbnail_text") if k in old},
                            "published_at": old.get("published_at")
                            or datetime.now(UTC).isoformat(timespec="seconds"),
                            "kind": it["kind"], "id": it["meta"]["id"],
                            "file": it["file"].relative_to(stream_dir).as_posix(),
                            "sequence": it["seq"], "entity_id": entity["id"],
                            "task_id": task["id"], "preview_id": preview["id"],
                            "revision": preview.get("revision"), "preview_mtime": mtime,
                            **({"video": it["video"]} if it.get("video") else {}),
                            **links(rc, proj["id"], ep["id"], it["kind"], task["id"])}
        published.append(it["key"])
        state = jsonstate.merge(state_path, state, [it["key"]])  # a retake may write it too
        print(f"published {it['seq']}/{it.get('shot', '')} rev {preview.get('revision')} "
              f"({time.time() - t:.0f}s)", flush=True)
    return state, published, skipped


def columns_to_fill(values: dict, before: dict, current: dict, tf: str | None,
                    last_thumb: str | None) -> dict:
    """The columns (field id -> value) to write: the empty ones, and those still showing
    what we last proposed (before) when the proposal changed; a value edited in Kitsu or
    Discord is never overwritten. Thumbnail text (field tf) also follows a re-picked
    thumbnail while the column still shows what Clippa last wrote there (last_thumb)."""
    empty = (None, "")
    missing = {k: v for k, v in values.items()  # an empty value onto an empty column is no change
               if (current.get(k) in empty and v not in empty)
               or (k in before and current.get(k) == before[k] != v)}
    if tf in values and current.get(tf) == last_thumb != values[tf]:
        missing[tf] = values[tf]
    return missing


OWNED = ("Hold",)  # columns where only a value Clippa wrote counts as its proposal


def proposals_to_keep(fields: dict, before: dict, written: set[str],
                      columns: set[str] | None = None) -> dict:
    """What review_state.json keeps as our proposals (columns_to_fill's `before`): every
    field as proposed, except a column (of `columns`; None: every field) whose new proposal
    wasn't written and differs from what we proposed before. The column then shows a value of
    a person's (columns_to_fill writes over our own), even one a new draft happens to match:
    the earlier proposal stays, so it is never taken for ours and replaced by a later one. An
    OWNED column with no earlier proposal keeps none (a Hold put on a clean Short by hand)."""
    out = {n: str(v) for n, v in fields.items() if v is not None}
    for n in list(out) if columns is None else [n for n in out if n in columns]:
        if n not in written and before.get(n) != out[n]:
            if n in before:
                out[n] = before[n]
            elif n in OWNED:
                del out[n]
    return out


def fill_columns(gazu, proj: dict, todo: list[dict], state: dict, state_path: Path) -> dict:
    """Custom columns of the published items (columns_to_fill); what was proposed is kept
    in review_state.json (st["fields"]). Returns the state."""
    fmap = column_fields(gazu, proj)
    filled = 0
    for it in todo:
        st = state.get(it["key"])
        if not st:
            continue
        etype = ENTITY[it["kind"]]
        current = entity_data(gazu, etype, st["entity_id"])
        values = {fmap[(etype, n)]: str(v) for n, v in it["fields"].items()
                  if (etype, n) in fmap and v is not None}   # None: no value, never the text "None"
        before = {fmap[(etype, n)]: str(v) for n, v in st.get("fields", {}).items()
                  if (etype, n) in fmap}
        tf = fmap.get((etype, THUMB_COL))
        missing = columns_to_fill(values, before, current, tf, st.get("thumbnail_text"))
        if tf in missing:
            st["thumbnail_text"] = missing[tf]
        if missing:
            write_data(gazu, etype, st["entity_id"], missing)
            filled += 1
        written = {n for (e, n), fid in fmap.items() if e == etype and fid in missing}
        st["fields"] = proposals_to_keep(it["fields"], st.get("fields", {}), written,
                                         {n for (e, n) in fmap if e == etype})
    # Only what this pass changed (the proposals, the cover text), into the entries as they
    # are now: a retake may have published a newer revision of the same item meanwhile, and a
    # whole stale entry would put the old preview and video back over it.
    keys = [it["key"] for it in todo if it["key"] in state]
    with jsonstate.update(state_path, {}) as fresh:
        for k in keys:
            if k not in fresh:
                fresh[k] = state[k]
                continue
            fresh[k]["fields"] = state[k].get("fields", {})
            if "thumbnail_text" in state[k]:
                fresh[k]["thumbnail_text"] = state[k]["thumbnail_text"]
    state = fresh
    print(f"custom columns filled on {filled} items")
    return state


def make_playlists(gazu, stream_dir: Path, proj: dict, ep: dict, state: dict) -> None:
    """Playlists: every clip, every Short, and each compilation as its segments in
    stream order."""
    clips = [(gazu.shot.get_shot(st["entity_id"]), st["preview_id"])
             for key, st in sorted(state.items()) if st["kind"] == "pick"]
    if clips:
        ensure_playlist(gazu, proj, ep, "Clips", "shot", clips)
    shorts = [(gazu.shot.get_shot(st["entity_id"]), st["preview_id"])
              for key, st in sorted(state.items()) if st["kind"] == "short"]
    if shorts:
        ensure_playlist(gazu, proj, ep, "Shorts", "shot", shorts)
    seg_data = jsonstate.load(stream_dir / "segments.json")
    by_id = {st["id"]: st for st in state.values() if st["kind"] == "segment"}
    for comp in seg_data.get("compilations", []):
        if all(s in by_id for s in comp["segments"]):
            entries = [(gazu.shot.get_sequence(by_id[s]["entity_id"]), by_id[s]["preview_id"])
                       for s in comp["segments"]]
            ensure_playlist(gazu, proj, ep, f"Compilation: {comp['topic']}", "sequence", entries)
            print(f"playlist Compilation: {comp['topic']} ({len(entries)} segments)")


def publish(stream_dir: Path, cfg: dict, force: bool = False,
            only: list[str] | None = None, keys: list[str] | None = None) -> list[str]:
    """only: publish just these kinds of [review] include (e.g. re-cut Shorts without
    sending re-cut segments back for review too). keys: just these items (a retake's own
    videos), so nothing else in the stream is checked, previewed or sent again: an old stream
    whose previews were pruned would otherwise re-encode every one and put each back in
    Kitsu as a new revision waiting for approval. Covers that changed are still attached for
    the whole stream. A compilation the stream's budget never releases is left out (to_review)
    unless `only` names compilations. Returns the keys that got a new revision
    in Kitsu; their Discord cards are the caller's business (notify.publish_and_post), so
    this module never imports Discord."""
    cfg = for_stream(cfg, stream_dir)
    rc = cfg["review"]
    todo = items(stream_dir, [k for k in rc["include"] if not only or k in only], cfg)
    if keys is not None:
        todo = [it for it in todo if it["key"] in set(keys)]
    keep, left = (todo, []) if "compilations" in (only or []) else to_review(stream_dir, cfg, todo)
    note_left_out(stream_dir, left)
    todo = keep
    if left:
        print(f"not sent to review, the stream's compilation budget is 0: {', '.join(left)} "
              f"(to send: clippa review publish {stream_dir.name} --only compilations)", flush=True)
    if rc["checks"]:
        add_checks(stream_dir, cfg, todo)
    # #514: an item whose video is the one already in Kitsu isn't rendered or sent again, even
    # with its preview pruned: that would re-encode hours of an old stream and put approved,
    # uploaded videos back to waiting for approval. Its columns are still filled below.
    sent = {} if force else jsonstate.read(stream_dir / "review_state.json", {})
    same = {it["key"] for it in todo if already_published(stream_dir, it, sent.get(it["key"]))}
    if same:
        print(f"{len(same)} unchanged since they were published, not sent again "
              "(--force sends them)", flush=True)
    render_previews(stream_dir, cfg, [it for it in todo if it["key"] not in same])

    gazu = connect(rc)
    proj, types = ensure_project(gazu, project_name(cfg))
    wfa = gazu.task.get_task_status_by_short_name("wfa")
    ep_name = episode_name(stream_dir, rc, cfg["schedule"]["timezone"])
    ep = gazu.shot.get_episode_by_name(proj, ep_name) or gazu.shot.new_episode(proj, ep_name)
    state_path = stream_dir / "review_state.json"
    state, published, skipped = push_previews(gazu, stream_dir, rc, proj, ep, types, wfa,
                                              [it for it in todo if it["key"] not in same], force)
    note_left_out(stream_dir, [], skipped)
    # a skipped item's columns and cover would land on the old revision, the previous cut's
    shown = [it for it in todo if it["key"] not in skipped]
    state = fill_columns(gazu, proj, shown, state, state_path)
    make_playlists(gazu, stream_dir, proj, ep, state)
    print(f"{len(shown)} items in Kitsu: {rc['host'].removesuffix('/api')} "
          f"({project_name(cfg)} / {ep_name})"
          + (f"; {len(skipped)} skipped, over max_upload_mb: {', '.join(skipped)}" if skipped else ""))
    if cfg["thumbnail"]["kitsu"]:
        # not narrowed by keys: a retake's new cover on a clip redraws its Shorts' covers too, and
        # attaching skips every cover that hasn't changed (no encode, no new revision)
        covers = ([it["key"] for it in shown] if only
                  else [k for k in state if k not in skipped] if skipped else None)
        attach_thumbnails(stream_dir, cfg, gazu, keys=covers)
    return list(published)


def add_checks(stream_dir: Path, cfg: dict, todo: list[dict]) -> None:
    """Run the pre-flight checks (review_check) and put each item's summary in its Checks
    column ("" when clean, which clears an old finding)."""
    from . import review_check

    print("checks:", flush=True)
    try:
        found = review_check.run(stream_dir, cfg, todo)
    except Exception as e:  # noqa: BLE001  # advisory: the review goes out without them, flagged
        if getattr(e, "checks_saved", False):
            # run() saved what it checked and flagged the rest (no OpenCV, a spending limit) with
            # no signature, so they are checked again: publish with those, not a failed stage, and
            # leave the results that are still good alone.
            print(f"  {e}: the items it didn't check are flagged", flush=True)
            kept = review_check.load(stream_dir)
            found = {it["key"]: (kept.get(it["key"]) or {}).get("findings") or [] for it in todo}
            for it in todo:
                it["fields"][CHECKS_COL] = review_check.summary(found[it["key"]])
            return
        why = f"the checks didn't run: {type(e).__name__}: {str(e)[:200]}"
        print(f"  {why}", flush=True)
        found = {it["key"]: [{"text": why}] for it in todo}
        try:   # so the card, the war room and status don't read these items as clean
            review_check.record_failure(stream_dir, [it["key"] for it in todo], why)
        except Exception as e2:  # noqa: BLE001  # the Kitsu column still says it
            print(f"  and checks.json couldn't say so: {type(e2).__name__}: {e2}", flush=True)
    for it in todo:
        if it["key"] in found:
            it["fields"][CHECKS_COL] = review_check.summary(found[it["key"]])


def set_checks(stream_dir: Path, cfg: dict, summaries: dict[str, str]) -> list[str]:
    """Write each item's Checks column ({key: summary}, "" when clean) after the checks ran
    again outside a publish (review_auto's recheck), and keep it as the proposal in
    review_state.json so a later publish still owns the column. Items whose column already
    says so are left alone. Returns the keys written."""
    cfg = for_stream(cfg, stream_dir)
    state_path = stream_dir / "review_state.json"
    state = jsonstate.read(state_path, {})
    todo = {k: s for k, s in summaries.items()
            if k in state and (state[k].get("fields") or {}).get(CHECKS_COL, "") != s}
    if not todo:
        return []
    gazu = connect(cfg["review"])
    fmap = column_fields(gazu, gazu.project.get_project_by_name(project_name(cfg)))
    done = []
    try:
        for key, s in todo.items():
            st = state[key]
            if set_columns(gazu, fmap, ENTITY[st["kind"]], st["entity_id"], {CHECKS_COL: s}):
                done.append(key)
    finally:   # what Kitsu took is the proposal now, even when a later write failed
        if done:
            with jsonstate.update(state_path, {}) as now:
                for key in done:
                    if key in now:
                        now[key].setdefault("fields", {})[CHECKS_COL] = todo[key]
    return done


@contextmanager
def kitsu_deadline(seconds: float) -> Iterator[None]:
    """Every Kitsu request this thread makes inside gives up once `seconds` have gone, so a
    caller holding a lock over a few calls lets go in time (gazu itself never times out: a
    stalled Kitsu would hold it for good). A request past the deadline raises TimeoutError
    before it is sent. gazu's session is shared by the process; another thread's requests pass
    through untouched. The timeout bounds each connect and each wait for data (requests'
    meaning), not a response that keeps trickling in."""
    import threading

    import gazu

    session = gazu.client.default_client.session
    end = time.monotonic() + seconds
    send = session.request
    own = "request" in vars(session)   # already patched on the instance (nested)
    mine = threading.get_ident()

    def request(*args, **kw):
        if threading.get_ident() != mine:
            return send(*args, **kw)
        left = min(seconds, end - time.monotonic())   # (t0 + s) - t0 can round a hair over s
        if left <= 0:
            raise TimeoutError(f"Kitsu took over {seconds:.0f} s")
        asked = kw.get("timeout")
        kw["timeout"] = (tuple(min(left, t or left) for t in asked) if isinstance(asked, tuple)
                         else min(left, asked or left))
        return send(*args, **kw)

    session.request = request
    try:
        yield
    finally:
        if own:
            session.request = send
        else:
            del session.request


def attach_thumbnails(stream_dir: Path, cfg: dict, gazu=None, keys: list[str] | None = None) -> int:
    """Add each item's .jpg thumbnail to its latest published revision (beside the preview
    movie, so the player shows both) and make it the item's Kitsu thumbnail. Skips items
    whose thumbnail and revision haven't changed; replaces our own earlier upload."""
    cfg = for_stream(cfg, stream_dir)
    state_path = stream_dir / "review_state.json"
    state = jsonstate.load(state_path)
    todo = []
    for key, st in state.items():
        if keys is not None and key not in keys:
            continue
        jpg = (stream_dir / st["file"].replace("\\", "/")).with_suffix(".jpg")
        th = st.get("thumbnail") or {}
        if jpg.exists() and (th.get("movie_preview_id") != st["preview_id"]
                             or th.get("mtime") != jpg.stat().st_mtime):
            todo.append((key, st, jpg, th))
    if not todo:
        return 0
    gazu = gazu or connect(cfg["review"])
    done = {}
    for key, st, jpg, th in todo:
        comment = next((c for c in gazu.task.all_comments_for_task(st["task_id"])
                        if st["preview_id"] in [p if isinstance(p, str) else p.get("id")
                                                for p in c.get("previews") or []]), None)
        if comment is None:
            print(f"  thumbnail {key}: published revision not found in Kitsu; republish it")
            continue
        if th.get("preview_id") and th.get("movie_preview_id") == st["preview_id"]:
            gazu.task.remove_preview_from_comment(st["task_id"], comment, th["preview_id"])
        pf = gazu.task.add_preview(st["task_id"], comment, str(jpg), normalize_movie=False,
                                   revision=st.get("revision"), no_job=True)
        gazu.task.set_main_preview(pf)
        done[key] = {"preview_id": pf["id"], "movie_preview_id": st["preview_id"],
                     "mtime": jpg.stat().st_mtime}
    with jsonstate.update(state_path, {}) as state:  # a publish may be writing it too
        for key, th in done.items():
            if key in state:
                state[key]["thumbnail"] = th
    print(f"thumbnails attached in Kitsu: {len(done)}")
    return len(done)


def web_url(rc: dict) -> str:
    return rc["host"].rstrip("/").removesuffix("/api")


def links(rc: dict, project_id: str, episode_id: str, kind: str, task_id: str) -> dict:
    """Kitsu web links for an item: its task (preview player + comments) and its episode."""
    base = f"{web_url(rc)}/productions/{project_id}/episodes/{episode_id}"
    kind_path = "sequences" if kind in SEQUENCE_KINDS else "shots"
    return {"kitsu_url": f"{base}/{kind_path}/tasks/{task_id}",
            "episode_url": f"{base}/sequences"}


def ensure_links(stream_dir: Path, cfg: dict, gazu=None) -> dict:
    """review_state.json with kitsu_url/episode_url on every item (older publishes lack them)."""
    cfg = for_stream(cfg, stream_dir)
    state_path = stream_dir / "review_state.json"
    state = jsonstate.load(state_path)
    missing = [st for st in state.values() if "kitsu_url" not in st]
    if missing:
        gazu = gazu or connect(cfg["review"])
        for st in missing:
            task = gazu.task.get_task(st["task_id"])
            if st["kind"] in SEQUENCE_KINDS:
                ep_id = gazu.shot.get_sequence(st["entity_id"])["parent_id"]
            else:
                ep_id = gazu.shot.get_shot(st["entity_id"])["episode_id"]
            st.update(links(cfg["review"], task["project_id"], ep_id, st["kind"], task["id"]))
        # Re-read before writing: a publish may be updating this file at the same time.
        found = {k: {f: st[f] for f in ("kitsu_url", "episode_url")}
                 for k, st in state.items() if "kitsu_url" in st}
        with jsonstate.update(state_path, {}) as state:
            for k, st in state.items():
                if "kitsu_url" not in st and k in found:
                    st.update(found[k])
    return state


def decision_comment(gazu, task: dict) -> str:
    """The latest comment made with the task's current status (the reason for a reject
    or retake), skipping Clippa's own notes about column changes."""
    return decision_comment_entry(gazu, task)[1]


def _when(c: dict) -> str:
    return c.get("created_at") or c.get("date") or ""   # a reply may carry its time as "date"


def reply_parent(comment_id: str) -> str | None:
    """The plan note's id when comment_id is a reply under one (plan_replies), else None."""
    return comment_id[len(REPLY_ID):].split("/", 1)[0] if comment_id.startswith(REPLY_ID) else None


def plan_replies(comments: list[dict]) -> list[dict]:
    """#530: the replies left under Clippa's retake-plan notes (Kitsu's Reply on a comment), as
    comments: {"id": "reply:<note id>/<reply id>", "text", "created_at", "task_status_id": the
    note's}. Clippa's own (a [clippa] text) are left out; a reply to any other note isn't one.
    Every reply is under the same account as Clippa's notes on this install, so the text
    tells them apart, not the person."""
    out = []
    for c in comments:
        if not PLAN_NOTE.match((c.get("text") or "").strip()):
            continue
        for r in c.get("replies") or []:
            text = (r.get("text") or "").strip()
            if not text or text.startswith(NOTE_PREFIXES):
                continue
            rid = r.get("id") or hashlib.sha1(f"{_when(r)}|{text}".encode()).hexdigest()[:12]
            out.append({"id": f"{REPLY_ID}{c['id']}/{rid}", "text": text, "created_at": _when(r),
                        "task_status_id": c.get("task_status_id")})
    return out


def handled_replies(stream_dir: Path) -> set[str]:
    """The plan-note replies `clippa retake` has taken (answered with, or refused), from
    retakes.json's reply_ids: the sync passes over them (#530)."""
    data = jsonstate.read_or(stream_dir / "retakes.json", {}) or {}
    return {i for hs in data.values() for h in hs for i in h.get("reply_ids", []) if i.startswith(REPLY_ID)}


def decision_comment_entry(gazu, task: dict, skip: set[str] | frozenset[str] = frozenset()) -> tuple[str, str]:
    """(comment id, text) of decision_comment; ("", "") if there is none. A reply under a
    retake-plan note counts as a comment made with that note's status (#530); the newest answer
    wins. skip: replies already taken (handled_replies), so a note a refused reply was newer
    than comes up next (Grok on #537)."""
    found = gazu.task.all_comments_for_task(task)
    comments = sorted([*found, *(r for r in plan_replies(found) if r["id"] not in skip)], key=_when, reverse=True)
    for c in comments:
        text = (c.get("text") or "").strip()
        if c.get("task_status_id") == task["task_status_id"] and text \
                and not text.startswith(NOTE_PREFIXES):
            return c["id"], text
    return "", ""


def apply_thumbnail_text(stream_dir: Path, cfg: dict, gazu, fmap: dict,
                         edits: dict[str, tuple[dict, dict, dict]]) -> None:
    """Thumbnail text changed in Kitsu (by hand, or by actions.thumbtext): write it to
    thumbnails.json and re-render the .jpg, which also re-attaches it in Kitsu. edits:
    {key: (state entry, task, fields read from Kitsu)}. Text that can't be printed is put
    back to what the thumbnail shows, with a note on the task; cleaned-up text (extra
    symbols, case) is written back as printed."""
    cfg = for_stream(cfg, stream_dir)
    from . import thumbs

    tpath = stream_dir / "thumbnails.json"
    tstate = jsonstate.read(tpath, {})
    texts, applied = {}, {}
    for key, (st, task, fields) in edits.items():
        raw = fields[THUMB_COL]
        tkey = thumbs.video_key(stream_dir / st["file"].replace("\\", "/"))
        if tkey not in tstate:
            print(f"  {key}: no thumbnail to put {raw!r} on yet; run clippa thumbs")
            continue
        try:
            text = thumbs.check_text(cfg, raw)
        except ClipperError as e:
            text = tstate[tkey]["text"]
            note = f"{NOTE_PREFIX} Thumbnail text not used: {e}. Kept {text!r}"
            gazu.task.add_comment(task, gazu.task.get_task_status(task["task_status_id"]), note)
            print(f"  {key}: {note}")
        else:
            texts[tkey] = text
        if text != raw:
            etype = ENTITY[st["kind"]]
            write_data(gazu, etype, st["entity_id"], {fmap[(etype, THUMB_COL)]: text})
            fields[THUMB_COL] = text
        applied[key] = text
    for tkey, text in thumbs.set_texts(stream_dir, cfg, texts).items():
        print(f"  thumbnail {tkey}: {text}")
    # Re-read before writing: the re-render (attach_thumbnails) just wrote this file.
    with jsonstate.update(stream_dir / "review_state.json", {}) as state:
        for key, text in applied.items():
            if key in state:
                state[key]["thumbnail_text"] = text


def sync(stream_dir: Path, cfg: dict, keys: list[str] | None = None,
         quiet: bool = False) -> dict:
    """Read decisions and columns from Kitsu into review.json. keys: refresh only these
    items and keep the rest of review.json as it was."""
    cfg = for_stream(cfg, stream_dir)
    rc = cfg["review"]
    state = jsonstate.load(stream_dir / "review_state.json")
    review_path = stream_dir / "review.json"
    gazu = connect(rc)
    fmap = column_fields(gazu, gazu.project.get_project_by_name(project_name(cfg)))
    statuses = {s["id"]: s["short_name"] for s in gazu.task.all_task_statuses()}
    out = {}
    thumb_edits = {}
    taken = handled_replies(stream_dir)
    for key, st in state.items():
        if keys is not None and key not in keys:
            continue
        task = gazu.task.get_task(st["task_id"])
        status = statuses[task["task_status_id"]]
        etype = ENTITY[st["kind"]]
        data = entity_data(gazu, etype, st["entity_id"])
        fields = {n: data.get(f) for (e, n), f in fmap.items() if e == etype}
        if fields.get(THUMB_COL) and fields[THUMB_COL] != st.get("thumbnail_text"):
            thumb_edits[key] = (st, task, fields)
        proposed = st.get("fields", {})
        cid, comment = (decision_comment_entry(gazu, task, taken) if status in ("retake", "rejected")
                        else ("", ""))
        out[key] = {"kind": st["kind"], "id": st["id"], "file": st["file"],
                    "status": status, "decision": str(DECISIONS.get(status, Decision.PENDING)),
                    "comment": comment, "comment_id": cid,
                    "fields": fields,
                    "edited": sorted(n for n, v in fields.items()
                                     if n in proposed and n not in ADVISORY and (v or "") != proposed[n]),
                    "updated_at": task.get("updated_at")}
    if thumb_edits:
        apply_thumbnail_text(stream_dir, cfg, gazu, fmap, thumb_edits)
    # Merged under the lock: the bot and the war room both sync single items at once.
    with jsonstate.locked(review_path):
        have = jsonstate.read(review_path, {})
        if keys is not None:
            out = {**have, **out}
        # A whole-stream sync reads Kitsu for a while; a decision made meanwhile (the war
        # room, a button) already synced its item with a newer Kitsu updated_at: keep that.
        for k, cur in have.items():
            if k in out and (cur.get("updated_at") or "") > (out[k].get("updated_at") or ""):
                out[k] = cur
        # Published items as they are now, not when this sync began: one published and synced
        # meanwhile (the worker, another sync) keeps the decision that sync wrote.
        now_state = jsonstate.read(stream_dir / "review_state.json", state)
        for k in now_state:
            if k not in out and k in have:
                out[k] = have[k]
        out = {k: out[k] for k in now_state if k in out}  # state order; drops items no longer published
        jsonstate.write(review_path, out)
    if quiet:
        return out
    counts: dict[str, int] = {}
    for d in out.values():
        counts[d["decision"]] = counts.get(d["decision"], 0) + 1
    print(f"review: {counts}")
    for key, d in out.items():
        if d["decision"] in ("changes_requested", "rejected"):
            print(f"  {key}: {d['comment'][:120]}")
        if d["edited"]:
            print(f"  {key} edited: {', '.join(d['edited'])}")
    return out

"""The item window's Music list (#396 step 5): each item's music spans for the page, Save
(the fixes set by hand, through clippa/actions.py, then `clippa retake` cuts it again) and
Original (the stream's own audio for a span, as a short m4a the page plays)."""
from __future__ import annotations

import re
import subprocess
import uuid
from pathlib import Path

from .. import actions, jsonstate, music
from ..config import stream_dir
from ..errors import ClipperError
from .data import media_url, row_json
from .review import checked_ref, start_retake
from .state import LOCK, WHO

STREAM = re.compile(r"[\w.-]+")
LISTEN_PAD_S = 1.0       # Original plays this far either side of the span
LISTEN_MAX_S = 300.0     # and no more than this of it


def item_music(sdir: Path, described: dict) -> dict[str, list[dict]]:
    """{item key: its Music list rows} (music.item_rows) for a stream's described items; {}
    without a music.json."""
    path = music.music_json(sdir)
    if not path.exists():
        return {}
    spans = (jsonstate.read_or(path, {}) or {}).get("spans") or []
    if not spans:
        return {}
    out, seg_files = {}, None
    for key, r in described.items():
        f = r.get("file")
        side = jsonstate.read_or(Path(f).with_suffix(".json"), {}) if f else {}
        side = side if isinstance(side, dict) else {}
        if side.get("parts"):   # a compilation: through its segments' files
            if seg_files is None:
                seg_files = {s["id"]: s["file"] for s in
                             (jsonstate.read_or(sdir / "segments.json", {}) or {}).get("segments", [])}
            parts = [jsonstate.read_or((sdir / "segments" / seg_files.get(i, "")).with_suffix(".json"), {}) or {}
                     if seg_files.get(i) else {} for i in side.get("segments") or []]
            rows = music.comp_rows(spans, side, parts)
        else:
            rows = music.item_rows(spans, side)
        if rows:
            out[key] = rows
    return out


def studio_url(youtube_url: str) -> str:
    """Studio's copyright page for an uploaded video (its claims, and Erase song)."""
    m = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/)([\w-]{11})", youtube_url or "")
    return f"https://studio.youtube.com/video/{m.group(1)}/copyright" if m else ""


def music_save(cfg: dict, body: dict) -> dict:
    """POST /api/music: {ref, fixes: {span id: fix}}."""
    ref = checked_ref(body.get("ref", ""))
    fixes = body.get("fixes")
    if not isinstance(fixes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in fixes.items()):
        raise ClipperError("fixes must be {span id: fix}")
    with LOCK:
        item = actions.resolve(cfg, ref)
        res = actions.set_music(cfg, item, fixes, WHO)
        row = actions.describe(cfg, item.stream_dir)[item.key]
    note = res["note"]
    if res["changes"] and not start_retake(cfg):
        note += " (a retake run is going; this one is next)"
    out = row_json(item.stream_dir, row)
    out["music"] = item_music(item.stream_dir, {item.key: row}).get(item.key, [])
    return {"row": out, "note": note, "changes": res["changes"]}


def music_original(cfg: dict, stream: str, sid: str) -> dict:
    """GET /api/music/original: the stream's own audio for one span (padded a little), made
    once into music/listen/ and served from there: {"url"}."""
    if not STREAM.fullmatch(stream or "") or ".." in stream or not STREAM.fullmatch(sid or ""):
        raise ClipperError("not a stream and span")
    sdir = stream_dir(cfg, stream)
    spans = (jsonstate.read_or(music.music_json(sdir), {}) or {}).get("spans") or []
    s = next((x for x in spans if isinstance(x, dict) and music._sid(x) == sid), None)
    if not s:
        raise ClipperError(f"{stream} has no music span {sid}")
    a = max(0.0, s["start_s"] - LISTEN_PAD_S)
    dur = min(s["end_s"] + LISTEN_PAD_S - a, LISTEN_MAX_S)
    out = music.stem_dir(sdir) / "listen" / f"{sid}_{a:.1f}_{dur:.1f}.m4a"
    if not out.exists():
        from ..media import source_file
        from ..modal_music import GAPS

        src = source_file(sdir)   # a pruned source says so
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f"{out.stem}.{uuid.uuid4().hex[:8]}.tmp.m4a")   # two plays at once
        try:
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{a:.3f}",
                            "-protocol_whitelist", "file", "-i", str(src), "-vn", *GAPS, "-t", f"{dur:.3f}",
                            "-ac", "2", "-c:a", "aac", "-b:a", "128k", str(tmp)],
                           check=True, capture_output=True, timeout=120)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            tmp.unlink(missing_ok=True)
            raise ClipperError(f"couldn't read {sid} from {src.name}: "
                               f"{(getattr(e, 'stderr', b'') or b'').decode(errors='replace').strip()[-200:]}") from None
        tmp.replace(out)
    return {"url": media_url(sdir, out), "start_s": a}

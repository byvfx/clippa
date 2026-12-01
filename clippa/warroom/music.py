"""The war room's music (#396 step 5). The item window's Music list: each item's music spans
for the page, Save (the fixes set by hand, or Cleared / This is a song, through
clippa/actions.py, then `clippa retake` cuts it again) and Original (the stream's own audio for
a span, as a short m4a the page plays). The Settings page's Music tile (clippa/music_tile.py)."""
from __future__ import annotations

import math
import re
import subprocess
import uuid

from .. import actions, jsonstate, music, music_tile
from ..config import stream_dir
from ..errors import ClipperError
from .data import media_url, row_json
from .review import checked_ref, start_retake
from .state import LOCK, WHO

STREAM = re.compile(r"[\w.-]+")
LISTEN_PAD_S = 1.0       # Original plays this far either side of the span
LISTEN_MAX_S = 300.0     # and no more than this of it


item_music = music.item_music   # the rows: actions.describe reads them for the cards too


def studio_url(youtube_url: str) -> str:
    """Studio's copyright page for an uploaded video (its claims, and Erase song)."""
    m = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/)([\w-]{11})", youtube_url or "")
    return f"https://studio.youtube.com/video/{m.group(1)}/copyright" if m else ""


def music_save(cfg: dict, body: dict) -> dict:
    """POST /api/music: {ref, fixes: {span id: fix, or "cleared" / "song"}, songs: {span id:
    {title, artist}} for This is a song}."""
    ref = checked_ref(body.get("ref", ""))
    fixes, songs = body.get("fixes"), body.get("songs") or {}
    if not isinstance(fixes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in fixes.items()):
        raise ClipperError("fixes must be {span id: fix}")
    if not isinstance(songs, dict) or not all(
            isinstance(v, dict) and all(isinstance(v.get(f, ""), str) and len(v.get(f, "")) <= 200
                                        for f in ("title", "artist")) for v in songs.values()):
        raise ClipperError("songs must be {span id: {title, artist}}")
    with LOCK:
        item = actions.resolve(cfg, ref)
        res = actions.set_music(cfg, item, fixes, WHO, songs)
        row = actions.describe(cfg, item.stream_dir)[item.key]
    note = res["note"]
    if res["changes"] and not start_retake(cfg):
        note += " (a retake run is going; this one is next)"
    return {"row": row_json(item.stream_dir, row), "note": note, "changes": res["changes"]}


# ---------- the Settings page's Music tile ----------

SAMPLE_S = 10.0   # what the tile plays of an erased stretch


def music_settings_get(cfg: dict) -> dict:
    """GET /api/music/settings (music_tile.view)."""
    return music_tile.view(cfg)


def music_settings_save(cfg: dict, body: dict) -> dict:
    """POST /api/music/settings: {show, values: {key: value, or null for clipper.toml's}};
    or {show, unallow: [name]} to take one off the tile's allow list."""
    show = body.get("show", "")
    if not isinstance(show, str):
        raise ClipperError("show must be a show's key, or \"\" for every show")
    with LOCK:
        if "unallow" in body:
            names = body["unallow"]
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise ClipperError("unallow must be a list of names")
            music_tile.allow(cfg, show, remove=names, who=WHO)
            return music_tile.view(cfg)
        return music_tile.save(cfg, show, body.get("values"), WHO)


def music_sample(cfg: dict) -> dict:
    """GET /api/music/sample: a stretch a cut erased, newest stream first, to hear what erase
    does: {stream, id, song, item, fixed (the cut's file, at the stretch)}; {} for none yet.
    The page gets Original from /api/music/original."""
    def mtime(d) -> float:
        try:
            return music.music_json(d).stat().st_mtime
        except OSError:   # none, or being replaced
            return 0.0

    dirs = sorted((d for d in actions.review_dirs(cfg) if mtime(d)), key=mtime, reverse=True)
    for sdir in dirs[:6]:
        for r in actions.describe(cfg, sdir, links=False).values():
            f = r.get("file")
            for m in r.get("music") or []:
                if m.get("applied") != "erase" or m.get("pending") or m["until"] - m["at"] < 3 or not f or not f.exists():
                    continue
                a = max(0.0, m["at"] - 1)
                b = min(m["until"] + 1, a + SAMPLE_S)
                return {"stream": sdir.name, "id": m["id"], "song": m.get("song") or "music",
                        "src_at": round(m["src_at"] + (a - m["at"]), 3),
                        "item": r.get("short") or "", "fixed": f"{media_url(sdir, f)}#t={a:.1f},{b:.1f}",
                        "length_s": round(b - a, 1)}
    return {}


def music_original(cfg: dict, stream: str, sid: str, at: str = "") -> dict:
    """GET /api/music/original: the stream's own audio for one span (padded a little), made
    once into music/listen/ and served from there: {"url"}. at: start there instead (stream
    seconds inside the span: where an item that starts in it has it)."""
    if not STREAM.fullmatch(stream or "") or ".." in stream or not STREAM.fullmatch(sid or ""):
        raise ClipperError("not a stream and span")
    sdir = stream_dir(cfg, stream)
    spans = (jsonstate.read_or(music.music_json(sdir), {}) or {}).get("spans") or []
    s = next((x for x in spans if isinstance(x, dict) and music._sid(x) == sid), None)
    if not s:
        raise ClipperError(f"{stream} has no music span {sid}")
    try:
        t = float(at) if at else s["start_s"]
    except ValueError:
        t = s["start_s"]
    if not math.isfinite(t):
        t = s["start_s"]
    t = min(max(t, s["start_s"]), s["end_s"])   # never outside the span
    a = max(0.0, t - LISTEN_PAD_S)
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

"""Low-res copies of previews for phones: made on demand, pre-warmed for what is in review.
A Short also gets a poster, a still of its low-res copy (captions burned in), for its card (#325)."""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from .. import atomic, media
from ..errors import ClipperError
from .data import CACHE, CACHE_LOCK, all_rows

log = logging.getLogger("clippa.warroom")

LOWRES: dict = {"queue": [], "busy": "", "error": ""}

LOWRES_COND = threading.Condition()

POSTERS: set[str] = set()   # queued sources that also want a poster (Shorts)

POSTER_AT_S = 2.5   # into the Short: past the first frame, usually on a caption

def lowres_path(src: Path) -> Path:
    return src.parent / "lowres" / f"{src.stem}.mp4"

def lowres_ready(src: Path) -> bool:
    try:
        return lowres_path(src).stat().st_mtime >= src.stat().st_mtime
    except OSError:
        return False

def poster_path(src: Path) -> Path:
    return src.parent / "lowres" / f"{src.stem}.jpg"

def poster_ready(src: Path) -> bool:
    try:
        return poster_path(src).stat().st_mtime >= src.stat().st_mtime
    except OSError:
        return False

def lowres_want(src: Path, urgent: bool = False, poster: bool = False) -> int:
    """Queue a low-res copy of src (and, with poster, its still); returns how many are ahead
    of it. Someone waiting on the page (urgent) goes before the prewarm backlog."""
    key = str(src)
    with LOWRES_COND:
        if poster:
            POSTERS.add(key)
        if LOWRES["busy"] == key:
            return 0
        if key in LOWRES["queue"] and urgent:
            LOWRES["queue"].remove(key)
        if key not in LOWRES["queue"]:
            LOWRES["queue"].insert(0, key) if urgent else LOWRES["queue"].append(key)
            LOWRES_COND.notify()
        return LOWRES["queue"].index(key) + bool(LOWRES["busy"])

def render_lowres(src: Path, height: int) -> Path:
    dst = lowres_path(src)
    dst.parent.mkdir(exist_ok=True)
    before = src.stat().st_mtime_ns
    short_side = f"scale='if(gt(iw,ih),-2,{height})':'if(gt(iw,ih),{height},-2)'"  # Shorts too
    with atomic.replacing(dst, ".mp4") as tmp:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-protocol_whitelist", "file", "-i", str(src), "-vf", short_side,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-maxrate", "700k",
               "-bufsize", "1400k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ac", "2",
               "-movflags", "+faststart", str(tmp)]
        if os.name == "nt":  # stay out of the way of the pipeline's own encodes
            media.run(cmd, f"make the low-res copy of {src.name}",
                      creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            media.run(["nice", "-n", "10", *cmd], f"make the low-res copy of {src.name}", tool="ffmpeg")
        if src.stat().st_mtime_ns != before:   # re-cut while it encoded: this copy is of the old cut
            raise ClipperError(f"{src.name} changed while its low-res copy was made; it is made again")
    return dst

def render_poster(src: Path) -> Path:
    """A still of src's low-res copy (made first) at POSTER_AT_S, or its first frame when
    it is shorter than that."""
    dst = poster_path(src)
    with atomic.replacing(dst, ".jpg") as tmp:
        for at in (POSTER_AT_S, 0):   # past the end, ffmpeg writes nothing and fails: then from 0
            tmp.unlink(missing_ok=True)
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-protocol_whitelist", "file",
                   "-ss", str(at), "-i", str(lowres_path(src)), "-frames:v", "1", "-q:v", "5", str(tmp)]
            if at:
                subprocess.run(cmd, check=False, capture_output=True)
            else:
                media.run(cmd, f"make a poster of {src.name}")
            if tmp.is_file() and tmp.stat().st_size:
                return dst
        raise ClipperError(f"{src.name}: no frame for a poster")

def forget_rows(cfg: dict, src: Path) -> None:
    """Drop src's stream from the rows cache, so its card gets the new poster on the next
    refresh: a file under lowres/ doesn't change the stream folder's signature."""
    try:
        stream = src.relative_to(cfg["paths"]["streams"]).parts[0]
    except (ValueError, IndexError):
        return
    with CACHE_LOCK:
        CACHE.pop((stream, "rows"), None)

def _lowres_worker(cfg: dict) -> None:
    while True:
        with LOWRES_COND:
            while not LOWRES["queue"]:
                LOWRES_COND.wait()
            key = LOWRES["queue"].pop(0)
            LOWRES["busy"] = key
        src = Path(key)
        with LOWRES_COND:
            poster = key in POSTERS
            POSTERS.discard(key)
        try:
            if src.is_file() and not lowres_ready(src):
                render_lowres(src, cfg["warroom"]["lowres_height"])
            if poster and src.is_file() and not poster_ready(src):
                render_poster(src)
                forget_rows(cfg, src)
        except Exception as e:  # noqa: BLE001
            LOWRES["error"] = f"{src.name}: {type(e).__name__}: {e}"
            log.warning(f"low-res {LOWRES['error']}")
        finally:
            with LOWRES_COND:
                LOWRES["busy"] = ""

def _lowres_prewarm(cfg: dict) -> None:
    """Every few minutes, queue copies for items waiting for review, newest stream first, and
    a poster for each such Short."""
    root = cfg["paths"]["streams"]
    while True:
        try:
            for r in reversed(all_rows(cfg)):
                if r["decision"] in ("pending", "changes_requested") and r["video_url"]:
                    src = root / unquote(urlparse(r["video_url"]).path[len("/media/"):])
                    poster = r["kind"] == "short" and not poster_ready(src)
                    if poster or not lowres_ready(src):
                        lowres_want(src, poster=poster)
        except Exception as e:  # noqa: BLE001
            log.warning(f"low-res prewarm: {type(e).__name__}: {e}")
        time.sleep(300)

def lowres_status(cfg: dict, url: str) -> dict:
    """Where the low-res copy of a /media/ video is, or how soon it will be."""
    root = cfg["paths"]["streams"].resolve()
    src = (root / unquote(urlparse(url).path.removeprefix("/media/"))).resolve()
    if root not in src.parents or src.suffix.lower() != ".mp4" or not src.is_file():
        raise ClipperError("no such video")
    if lowres_ready(src):
        lo = lowres_path(src)
        return {"ready": True, "url": "/media/" + quote(lo.relative_to(root).as_posix()),
                "mb": round(lo.stat().st_size / 1e6, 1)}
    return {"ready": False, "ahead": lowres_want(src, urgent=True),
            "full_mb": round(src.stat().st_size / 1e6), "error": LOWRES["error"]}

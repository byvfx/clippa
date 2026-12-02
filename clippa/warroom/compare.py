"""#327: a retake beside the cut before it (GET /api/compare?ref=). The before side is what
retake.keep_before kept when the retake ran (its preview, cover, cut, length, title and cover
words). For a revision made before that, its preview is fetched from Kitsu once, into the same
folder: Kitsu keeps every revision. The after side is the item as it is now. Only reads."""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path

from .. import actions, jsonstate, retake, review
from ..config import for_stream
from ..errors import ClipperError
from ..timefmt import length
from .data import media_url
from .review import checked_ref

log = logging.getLogger("clippa.warroom")
KITSU_S = 60   # each Kitsu connect and wait for data, fetching an older revision


def last_retake(sdir: Path, key: str) -> dict:
    """The item's newest applied retake in retakes.json ({} if none)."""
    hs = jsonstate.read_or(sdir / "retakes.json", {}).get(key) or []
    done = [h for h in hs if isinstance(h, dict) and h.get("result") == "applied"]
    return done[-1] if done else {}


def kitsu_before(cfg: dict, sdir: Path, key: str, st: dict, rev: int) -> tuple[Path, int] | None:
    """The revision before rev as a local file: one already kept, else its preview movie
    downloaded from Kitsu once (BEFORE_DIR/<key>.r<N>.mp4; the newest Kitsu has before rev).
    None when Kitsu has none."""
    folder = sdir / retake.BEFORE_DIR
    kept = folder / f"{key}.r{rev - 1}.mp4"
    if kept.is_file():
        return kept, rev - 1
    if not st.get("task_id"):
        return None
    with review.kitsu_deadline(KITSU_S):   # a stalled Kitsu fails the request, not holds it
        gazu = review.connect(for_stream(cfg, sdir)["review"])
        files = [f for f in gazu.files.get_all_preview_files_for_task(st["task_id"])
                 if isinstance(f.get("revision"), int) and f["revision"] < rev and f.get("extension") == "mp4"]
        if not files:
            return None
        f = max(files, key=lambda f: (f["revision"], f.get("created_at") or ""))
        dst = folder / f"{key}.r{f['revision']}.mp4"
        folder.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.name}.{uuid.uuid4().hex[:8]}.tmp")   # two pages at once: one file each
        try:
            gazu.files.download_preview_movie(f, str(tmp))
            tmp.replace(dst)
        finally:
            tmp.unlink(missing_ok=True)
    return dst, f["revision"]


def _stamp(p: Path) -> tuple[int, int] | None:
    try:
        s = p.stat()
    except OSError:
        return None
    return s.st_mtime_ns, s.st_size


def _url(sdir: Path, p: Path) -> str:
    st = _stamp(p)
    return media_url(sdir, p) + f"?v={st[0] // 1_000_000}" if st else ""


def changes(before: dict, after: dict) -> list[str]:
    """What the retake changed, in words: the in and out points, the length, the title, the
    cover, a Short's layout."""
    out = []
    a, b = before.get("window"), after.get("window")
    if a and b:
        for i, (end, verb) in enumerate((("Starts", "later"), ("Ends", "later"))):
            d = round(b[i] - a[i], 1)
            if abs(d) >= 0.1:
                out.append(f"{end} {abs(d):.1f} s {verb if d > 0 else 'earlier'}")
    x, y = before.get("duration_s"), after.get("duration_s")
    if isinstance(x, (int, float)) and isinstance(y, (int, float)) and abs(x - y) >= 0.5:
        out.append(f"Length {length(x)} → {length(y)}")
    for k, label in (("title", "Title"), ("thumb_text", "Cover words"), ("layout", "Layout")):
        if before.get(k) is not None and after.get(k) is not None and before[k] != after[k]:
            out.append(f"{label}: “{before[k]}” → “{after[k]}”")
    if after.get("cover_changed"):
        out.append("New cover")
    return out


def compare_get(cfg: dict, ref: str) -> dict:
    """{before, after, changes, note, summary, applied, at} for the item's newest retake: each
    side's video (and cover) url, revision, cut, length and title."""
    item = actions.resolve(cfg, checked_ref(ref))
    sdir, key, st = item.stream_dir, item.key, item.state
    row = actions.describe(cfg, sdir, links=False)[key]   # files only: no Kitsu unless a revision is missing
    rev = row.get("revision")
    h = last_retake(sdir, key)
    if h.get("revision") not in (None, rev):   # a later revision came from something else (a re-cut)
        h = {}
    was = h.get("before") or {}
    before = {"revision": was.get("revision"), "window": was.get("window"), "duration_s": was.get("duration_s"),
              "title": was.get("title"), "thumb_text": was.get("thumb_text"), "layout": was.get("layout"),
              "video_url": _url(sdir, sdir / was["preview"]) if was.get("preview") else "",
              "cover_url": _url(sdir, sdir / was["cover"]) if was.get("cover") else ""}
    if not before["video_url"] and isinstance(rev, int) and rev > 1:
        try:
            got = kitsu_before(cfg, sdir, key, st, rev)
        except Exception as e:  # Kitsu down (gazu, requests): the page says so; the details (paths,
            # Kitsu's reply) go to the log only, as Handler.fail keeps them out of answers
            log.warning(f"compare {item.ref}: no revision {rev - 1} from Kitsu: {type(e).__name__}: {e}")
            raise ClipperError("the earlier revision isn't kept here, and Kitsu didn't give it "
                               f"({type(e).__name__}; details in the serve log)") from e
        if got:
            before.update(video_url=_url(sdir, got[0]), revision=got[1])
            if got[1] != was.get("revision"):   # an older retake's state doesn't describe this one
                before.update(window=None, duration_s=None, title=None, thumb_text=None, layout=None)
    if not before["video_url"]:
        raise ClipperError("nothing to compare: no earlier revision of this item")
    file = sdir / st["file"].replace("\\", "/")
    prev = sdir / "review" / f"{key}.mp4"
    fs, ps = _stamp(file), _stamp(prev)
    now = prev if ps and (not fs or ps[0] >= fs[0]) else file   # a preview not made again yet: the file
    try:
        win = retake.window(sdir, st)
    except (KeyError, StopIteration, TypeError, IndexError, OSError):
        win = None
    cover = file.with_suffix(".jpg")
    kept = sdir / was["cover"] if was.get("cover") else None
    after = {"revision": rev, "window": [round(win[0], 3), round(win[1], 3)] if win else None,
             "duration_s": row.get("duration_s"), "title": row.get("title") or "",
             "thumb_text": row.get("thumb_text") or "",
             "layout": ((jsonstate.read_or(sdir / "shorts.json", {}).get(retake.short_key(st)) or {}).get("layout", "")
                        if st["kind"] == "short" else None),
             "video_url": _url(sdir, now), "cover_url": _url(sdir, cover),
             "cover_changed": bool(kept and _stamp(cover) and not _same(kept, cover))}
    return {"ref": item.ref, "kind": st["kind"], "before": before, "after": after,
            "changes": changes(before, after), "note": h.get("comment", ""), "summary": h.get("summary", ""),
            "applied": h.get("applied") or [], "at": h.get("at", "")}


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b) or _stamp(a) == _stamp(b)
    except OSError:
        return False

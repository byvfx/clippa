"""YouTube claims on the channel's uploads (#396 step 2): `clippa claims import <file>` keeps
them, `clippa claims todo` lists the uploads still claimed, worst first.

The YouTube Data API can't see claims. Studio can, signed in, so the claims come in as a file:
Studio's claim data read by a browser task (`[music] claims_from = "studio_pane"`, wiki
YouTube-channel#claims) or written by hand (`"file"`). A file is a snapshot of the videos it
names: a claim on record that a video no longer has was released (Erase song, a trim, a
dispute won) and is marked so, and a video the file doesn't name is left as it was.

The file is a JSON list, one entry per video (the shape the Studio task writes):

    [{"video_id": "MQNnbvpC3Ys", "claims": [{"type": "AUDIO", "title": "Free Bird (Edit)",
      "artist": "Lynyrd Skynyrd", "label": "Geffen*", "start": 2625, "dur": 42,
      "policy": "MONETIZE"}], "err": null}]

or a CSV with a header row: video_id, type, title, artist, label, start, dur, policy (one row
per claim; start and dur in seconds or M:SS; a row with no type says the video has none).

`claims.json` in [paths] claims keeps them by video id, each claim with when it was first and
last seen and, once gone, released_at. Times are the video's own (its start, its length), as
Studio gives them. Step 4 maps them to stream time to learn the songs.
"""
from __future__ import annotations

import csv
import math
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import jsonstate
from .errors import ClipperError
from .timefmt import clock, now_iso

STUDIO = "https://studio.youtube.com/video/{}/copyright"
TYPES = {"AUDIO": "music", "AUDIOVISUAL": "clip", "VISUAL": "clip"}  # Studio's match types
POLICIES = ("MOSTLY_GLOBAL_BLOCK", "BLOCK", "MONETIZE", "TRACK")      # Studio's, worst first
DELETED = "VIDEO_STATUS_DELETED"   # Studio's status for a video that is gone, not just unread (a 404)
CSV_FIELDS = ("video_id", "type", "title", "artist", "label", "start", "dur", "policy")


def folder(cfg: dict) -> Path:
    return Path(cfg["paths"]["claims"])


def store_path(cfg: dict) -> Path:
    return folder(cfg) / "claims.json"


def kind(claim: dict) -> str:
    """music (a song or its composition) or clip (film, TV, a video)."""
    return TYPES.get(str(claim.get("type", "")).upper(), "clip")


def claim_id(claim: dict) -> str:
    """The same claim across reads: Studio's match type, what was matched, and where it starts
    (its length can grow when Studio finds more of it)."""
    return "|".join([str(claim.get("type", "")).upper(), claim.get("title", "") or "",
                     claim.get("artist", "") or "", claim.get("label", "") or "",
                     str(int(float(claim.get("start") or 0)))])


def _secs(value, what: str) -> float:
    """Seconds, or M:SS / H:MM:SS as Studio shows times."""
    text = str(value if value is not None else "").strip()
    if not text:
        return 0.0
    try:
        parts = [float(x) for x in text.split(":")]
    except ValueError:
        raise ClipperError(f"{what}: not a time: {text!r} (seconds, M:SS or H:MM:SS)") from None
    if len(parts) > 3 or any(p < 0 or not math.isfinite(p) for p in parts):   # nan, inf

        raise ClipperError(f"{what}: not a time: {text!r} (seconds, M:SS or H:MM:SS)")
    return float(sum(p * 60 ** i for i, p in enumerate(reversed(parts))))


def is_block(policy: str) -> bool:
    """Blocked somewhere. By the word, so a kind of block Studio names later still counts as one."""
    return "BLOCK" in policy


def _policy_rank(policy: str) -> int:
    """Blocks first; an unknown block ranks as a BLOCK, any other unknown policy after the known ones."""
    if policy in POLICIES:
        return POLICIES.index(policy)
    return POLICIES.index("BLOCK") if is_block(policy) else len(POLICIES)


def _claim(raw: dict, what: str) -> dict:
    for k in ("start", "dur"):
        # A claim always has a place: a blank one read as 0 would release the real claim
        # (its id holds the start) and file a new one at 0:00.
        if not str(raw.get(k) if raw.get(k) is not None else "").strip():
            raise ClipperError(f"{what}: a claim needs a start and a dur (seconds, M:SS or H:MM:SS)")
    policy = str(raw.get("policy") or "").strip().upper()
    return {"type": str(raw.get("type") or "").strip().upper(), "title": (raw.get("title") or "").strip(),
            "artist": (raw.get("artist") or "").strip(), "label": (raw.get("label") or "").strip(),
            "start": _secs(raw.get("start"), what), "dur": _secs(raw.get("dur"), what),
            "policy": policy}


def read_file(path: Path) -> list[dict]:
    """A claims file as [{video_id, claims: [...], err, (key, stream, kind, title)}]."""
    if not path.is_file():
        raise ClipperError(f"no claims file at {path}")
    if path.suffix.lower() == ".csv":
        return _read_csv(path)
    try:
        data = jsonstate.load(path)
    except ValueError as e:   # not JSON (or not UTF-8): one line naming the file, not a traceback
        raise ClipperError(f"{path.name}: not a JSON file ({e})") from None
    if isinstance(data, dict):
        data = data.get("videos")
    if not isinstance(data, list):
        raise ClipperError(f"{path.name}: expected a list of videos, each {{video_id, claims}}")
    videos: dict[str, dict] = {}   # one per video: a video named twice is one snapshot, not two
    for i, v in enumerate(data):
        if not isinstance(v, dict) or not v.get("video_id"):
            raise ClipperError(f"{path.name}: entry {i + 1} has no video_id")
        vid = str(v["video_id"]).strip()
        if not vid:
            raise ClipperError(f"{path.name}: entry {i + 1} has no video_id")
        err = v.get("err") or None
        prev = videos.setdefault(vid, {"video_id": vid, "claims": [], "err": err})
        if err:
            # Unread: its claims, key and title (whatever Studio's page said instead) are not
            # part of the snapshot, so they aren't even parsed. A video named twice is unread
            # only when no entry for it was read.
            continue
        # A read entry's claims must be a list ([] = none): a missing or malformed one read as
        # empty would release every claim on record for the video.
        raw = v.get("claims")
        if not isinstance(raw, list) or not all(isinstance(c, dict) for c in raw):
            raise ClipperError(f"{path.name}: {vid}'s claims should be a list of {{type, title, start, ...}}")
        prev["claims"] += [_claim(c, f"{path.name} {vid}") for c in raw]
        prev["err"] = None
        prev.update({k: v[k] for k in ("key", "stream", "kind", "title") if v.get(k)})
    return list(videos.values())


def _read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = [h.strip().lower() for h in next(reader, [])]
        rows = [(reader.line_num, len(r), dict(zip(header, (x.strip() for x in r), strict=False)))
                for r in reader if any(x.strip() for x in r)]   # line_num: a quoted newline counts
    if missing := [k for k in CSV_FIELDS if k not in header]:
        # A file that names a video speaks for its claims: a header that hides them would release them all.
        raise ClipperError(f"{path.name}: the header needs {', '.join(CSV_FIELDS)} (missing {', '.join(missing)})")
    videos: dict[str, dict] = {}
    for n, width, row in rows:
        vid = (row.get("video_id") or "").strip()
        if not vid:
            raise ClipperError(f"{path.name} line {n}: no video_id")
        if width < len(header):   # a short row reads as "no claims", which would release them all
            raise ClipperError(f"{path.name} line {n}: {width} fields, the header has {len(header)}")
        v = videos.setdefault(vid, {"video_id": vid, "claims": [], "err": None})
        if (row.get("type") or "").strip():
            v["claims"].append(_claim(row, f"{path.name} line {n}"))
    return list(videos.values())


def _schedule_index(cfg: dict) -> dict[str, dict]:
    sched = jsonstate.read(Path(cfg["paths"]["schedule"]), {}) or {}
    return {e["video_id"]: e for e in sched.get("entries", []) if e.get("video_id")}


def merge(store: dict, videos: list[dict], index: dict[str, dict], at: str) -> dict:
    """Fold one file's videos into the store (in place). Returns what changed:
    {videos, claims, new: [(video_id, claim)], released: [(video_id, claim)], unknown: [ids],
    errors: [(video_id, err)]}."""
    baseline = not store.get("imports")   # the first import: what it finds was there already
    known = store.setdefault("videos", {})
    res: dict = {"videos": 0, "claims": 0, "new": [], "released": [], "unknown": [], "errors": []}
    for v in videos:
        vid = v["video_id"]
        rec = known.setdefault(vid, {"claims": []})
        e = index.get(vid, {})
        for k in ("key", "stream", "kind", "title"):   # an unread entry's own (a 404 page's) don't count
            if e.get(k) or (v.get(k) and not v["err"]):
                rec[k] = e.get(k) or v[k]
        if not rec.get("key"):
            res["unknown"].append(vid)
        res["videos"] += 1
        if v["err"]:  # Studio couldn't read it (a 404: deleted or private): its claims stand
            if rec.get("err") != DELETED:   # for good: Studio later says "not found" of the same video
                rec["err"], rec["err_at"] = str(v["err"]), at
            res["errors"].append((vid, str(v["err"])))
            continue
        rec.pop("err", None)
        rec.pop("err_at", None)
        rec["checked_at"] = at
        old = {claim_id(c): c for c in rec["claims"]}
        incoming: dict[str, dict] = {}   # one per id: Studio can list the same match twice
        for c in v["claims"]:
            cid = claim_id(c)
            if cid in incoming:   # the longer match, and the worst policy of the two (a block stays a block)
                c = {**max(incoming[cid], c, key=lambda x: x["dur"]),
                     "policy": min(incoming[cid]["policy"], c["policy"], key=_policy_rank)}
            incoming[cid] = c
        seen = set()
        for cid, c in incoming.items():
            seen.add(cid)
            res["claims"] += 1
            if cid in old:
                o = old[cid]
                was_released = o.pop("released_at", None)
                o.update({**c, "last_seen": at})
                if was_released:  # back again (a re-claim after a dispute, a reinstated edit)
                    o["back_at"] = at
                    res["new"].append((vid, o))
            else:
                rec["claims"].append(new := {**c, "first_seen": at, "last_seen": at, **({"baseline": True} if baseline else {})})
                res["new"].append((vid, new))
        for cid, c in old.items():
            if cid not in seen and not c.get("released_at"):
                c["released_at"] = at
                res["released"].append((vid, c))
    return res


def import_file(cfg: dict, path: Path) -> dict:
    """Read a claims file into claims.json, and keep a copy of it beside the store."""
    videos = read_file(path)
    dest = folder(cfg)
    dest.mkdir(parents=True, exist_ok=True)
    index = _schedule_index(cfg)
    with jsonstate.update(store_path(cfg), {}) as store:
        at = now_iso()   # under the lock: imports are stamped in the order they're applied
        res = merge(store, videos, index, at)
        store.setdefault("imports", []).append({
            "file": path.name, "at": at, "videos": res["videos"], "claims": res["claims"],
            "new": len(res["new"]), "released": len(res["released"])})
        if path.resolve().parent != dest.resolve():
            # Also under the lock, so two imports can't both find the same name free.
            stamp = at[:19].replace(":", "")   # 2026-11-30T073026: two files of one name a day both kept
            copy, n = dest / f"{Path(path.name).stem}_{stamp}{path.suffix}", 1
            while copy.exists():   # two of one name in the same second: keep both
                n += 1
                copy = dest / f"{Path(path.name).stem}_{stamp}_{n}{path.suffix}"
            shutil.copy2(path, copy)
    return res


def import_report(res: dict) -> str:
    lines = [f"{res['videos']} videos read, {res['claims']} claims: "
             f"{len(res['new'])} new, {len(res['released'])} released"]
    for vid, c in res["new"]:
        lines.append(f"  new: {vid} {describe(c)}")
    for vid, c in res["released"]:
        lines.append(f"  released: {vid} {describe(c)}")
    if res["errors"]:
        lines.append(f"  Studio couldn't read {len(res['errors'])}: "
                     + ", ".join(f"{v} ({e})" for v, e in res["errors"]))
    if res["unknown"]:
        lines.append(f"  not in schedule.json (not one of Clippa's uploads?): {', '.join(res['unknown'])}")
    return "\n".join(lines)


def describe(c: dict) -> str:
    """`0:42–1:24 "Free Bird (Edit)", Lynyrd Skynyrd (music, MONETIZE)`."""
    what = f'"{c["title"]}"' if c.get("title") else "unnamed (composition or publisher)"
    who = f", {c['artist']}" if c.get("artist") else ""
    return (f"{clock(c['start'])}–{clock(c['start'] + c['dur'])} {what}{who} "
            f"({kind(c)}, {c.get('policy') or '?'})")


def todo(cfg: dict, which: str = "", store: dict | None = None) -> list[dict]:
    """Uploads still claimed: blocked first, then by claims, then by video. A deleted video isn't
    listed (nothing left to fix), though its record stays. which: music | clip; store: claims.json
    already read (the digest reads it once for both its lists)."""
    store = _store(cfg) if store is None else store
    out = []
    for vid, rec in (store.get("videos") or {}).items():
        if rec.get("err") == DELETED:
            continue
        live = [c for c in rec.get("claims", []) if not c.get("released_at")
                and (not which or kind(c) == which)]
        if not live:
            continue
        live.sort(key=lambda c: c["start"])
        out.append({"video_id": vid, "key": rec.get("key"), "kind": rec.get("kind"),
                    "title": rec.get("title", ""), "claims": live,
                    "blocked": any(is_block(c.get("policy") or "") for c in live),
                    "studio": STUDIO.format(vid), "checked_at": rec.get("checked_at")})
    out.sort(key=lambda r: (not r["blocked"], -len(r["claims"]), r["key"] or r["video_id"]))
    return out


def todo_report(rows: list[dict], show: int | None = None, which: str = "") -> str:
    """The to-do list as text; show: list only the first this many (the count is of all);
    which: the kind the rows were limited to, if any."""
    if not rows:
        if which:
            return f"No upload has a {which} claim still on record."
        return "No upload has a claim on record (clippa claims import <file> reads them)."
    blocked = sum(r["blocked"] for r in rows)
    lines = [f"{len(rows)} uploads claimed" + (f", {blocked} blocked somewhere" if blocked else "")]
    for r in rows[:show]:
        lines.append(f"{'BLOCKED ' if r['blocked'] else ''}{r['key'] or r['video_id']}: {r['title'][:80]}")
        lines += [f"  {describe(c)}" for c in r["claims"]]
        lines.append(f"  {r['studio']}")
    if show is not None and len(rows) > show:
        lines.append(f"+{len(rows) - show} more: clippa claims todo")
    return "\n".join(lines)


def last_import(cfg: dict) -> str | None:
    """When the last file was imported (ISO), or None."""
    imports = _store(cfg).get("imports") or []
    return imports[-1]["at"] if imports else None


def new_since(cfg: dict, since: datetime, store: dict | None = None) -> list[tuple[dict, dict]]:
    """(video record, claim) first seen, or back after a release, at or after since: the
    digest's new claims. The first import is the baseline: what it finds was there already."""
    store = _store(cfg) if store is None else store
    out = []
    for vid, rec in (store.get("videos") or {}).items():
        if rec.get("err") == DELETED:   # todo() leaves it out too
            continue
        for c in rec.get("claims", []):
            if c.get("released_at"):   # gone again already: not news, and not in "still claimed"
                continue
            when = c.get("back_at") or (None if c.get("baseline") else c.get("first_seen"))
            if when and datetime.fromisoformat(when) >= since:
                out.append(({**rec, "video_id": vid}, c))
    return out


def _store(cfg: dict) -> dict:
    """claims.json; {} before the first import. A broken one raises: worth knowing about."""
    return jsonstate.read(store_path(cfg), {}) or {}


def digest_lines(cfg: dict, now: datetime, show: int = 5) -> list[str]:
    """New claims in the last day, and how many uploads are still claimed."""
    if cfg["music"]["claims_from"] == "off":
        return []
    store = _store(cfg)   # one read: an import landing between two would make the lists disagree
    new = new_since(cfg, now.astimezone(UTC) - timedelta(days=1), store)
    rows = todo(cfg, store=store)
    if not new and not rows:
        return []
    lines = []
    if new:
        lines.append(f"New claims on uploads: {len(new)}")
        # An upload Clippa doesn't know (not in schedule.json) by its Studio page, so it can be found.
        lines += [f"  {rec.get('key') or STUDIO.format(rec['video_id'])}: {describe(c)}" for rec, c in new[:show]]
        if len(new) > show:
            lines.append(f"  +{len(new) - show} more")
    blocked = sum(r["blocked"] for r in rows)
    lines.append(f"Uploads still claimed: {len(rows)}" + (f" ({blocked} blocked)" if blocked else "")
                 + ": clippa claims todo")
    return lines

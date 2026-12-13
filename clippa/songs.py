"""The song library (#396 step 4): music Clippa knows, so the music check can say which song a
stretch is, and `[music] strip = "identified"` strips only those.

Each reference is a stretch of audio (kept as `<id>.flac`, mono 22.05 kHz) with what it is:

    refs.json: {"version": 1, "refs": [{"id": "r0001", "title": "Free Bird (Edit)",
      "artist": "Lynyrd Skynyrd", "label": "Geffen*", "kind": "music", "dur": 42.0,
      "origin": "claim" | "hand", "from": {...}, "added_at"}]}

in `[paths] music_refs`, shared by every show. Two ways in:

- `clippa songs learn`: each music claim on record (claims.json, `clippa claims import`) is read
  from the uploaded video's own file at the claim's times (Studio gives them in the video's
  time, so nothing has to be mapped). Learned once per claim, released ones too: a song once
  claimed is still a song.
- `clippa songs add <file or stream> --at 1:02:03-1:02:45 --title ... --artist ...`: by hand
  (the war room's "This is a song" later).

Matching is clippa/fingerprint.py's landmarks, on the CPU: a song is found again under talk
and in another stream, but only the part of it that a reference holds (a claim covers 20-60 s
of a song; more claims, more of it).
"""
from __future__ import annotations

import hashlib
import subprocess
import uuid
from pathlib import Path

import numpy as np

from . import fingerprint as fp
from . import jsonstate
from .errors import ClipperError
from .timefmt import clock, now_iso

CLIP_SR = 22050
PLACEHOLDERS = {"composition"}   # what Studio puts for the title of a publisher's claim: no title


def folder(cfg: dict) -> Path:
    return Path(cfg["paths"]["music_refs"])


def store_path(cfg: dict) -> Path:
    return folder(cfg) / "refs.json"


def refs(cfg: dict) -> list[dict]:
    return (jsonstate.read(store_path(cfg), {}) or {}).get("refs") or []


def name(ref: dict) -> str:
    """`"Free Bird (Edit)", Lynyrd Skynyrd`, or what's known of an unnamed one (a publisher's
    claim: `an unnamed song (r0006)`, by its reference, so two are never taken for one song)."""
    if ref.get("title"):
        return f'"{ref["title"]}"' + (f", {ref['artist']}" if ref.get("artist") else "")
    key = ref.get("ref") or ref.get("id")  # the reference first: one label can claim several songs
    return f"an unnamed song ({', '.join(x for x in (ref.get('label'), key) if x) or '?'})"


def _print_path(cfg: dict, ref: dict) -> Path:
    return folder(cfg) / f"{ref['id']}.fp{fp.VERSION}.npy"


def _clip(src: Path, start: float, dur: float, dest: Path) -> None:
    tmp = dest.with_name(dest.name + ".tmp.flac")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, start):.3f}",
                    "-protocol_whitelist", "file", "-i", str(src), "-vn", "-t", f"{dur:.3f}",
                    "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(CLIP_SR),
                    "-c:a", "flac", str(tmp)], check=True, capture_output=True)
    tmp.replace(dest)


def prints_of(cfg: dict, ref: dict) -> np.ndarray | None:
    """A reference's prints, made from its clip when this VERSION has none cached. None when
    the clip is gone."""
    # The clip first: a reference is in the library while its clip is (music.match_runs names
    # the library the same way), whatever prints are left.
    clip = folder(cfg) / f"{ref['id']}.flac"
    if not clip.exists():
        return None
    p = _print_path(cfg, ref)
    if p.exists():
        return np.load(p)
    pr = fp.prints(fp.decode(clip))
    tmp = p.with_name(f"{p.stem}.{uuid.uuid4().hex[:12]}.tmp.npy")   # one per writer: two streams may make it at once
    np.save(tmp, pr)
    tmp.replace(p)
    return pr


def add(cfg: dict, src: Path, start: float, dur: float, *, title: str = "", artist: str = "",
        label: str = "", origin: str = "hand", source: dict | None = None) -> dict:
    """Keep [start, start + dur) of src as a reference; returns it."""
    if dur < 3:
        raise ClipperError(f"a reference needs at least 3 s of music, not {dur:.1f} s")
    if not src.is_file():
        raise ClipperError(f"no file at {src}")
    d = folder(cfg)
    d.mkdir(parents=True, exist_ok=True)
    # The slow part (reading src, perhaps over the share) under a name of its own, outside
    # refs.json's lock: only taking an id and filing it is done under it.
    tmp = d / f"new-{uuid.uuid4().hex[:12]}"
    clip, npy = tmp.with_suffix(".flac"), tmp.with_suffix(".npy")
    try:
        try:
            _clip(src, start, dur, clip)
        except subprocess.CalledProcessError:
            raise ClipperError(f"ffmpeg couldn't read {src.name} at {clock(start)}") from None
        pr = fp.prints(fp.decode(clip))
        if len(pr) < 20:
            raise ClipperError(f"{src.name} {clock(start)}: too little to fingerprint (silence?)")
        np.save(npy, pr)
        with jsonstate.update(store_path(cfg), {}) as store:
            rs = store.setdefault("refs", [])
            store.setdefault("version", 1)
            # a claim another `songs learn` filed while this one read the file: not twice
            cid = (source or {}).get("claim")
            if cid and (twin := next((r for r in rs if isinstance(r.get("from"), dict)
                                      and r["from"].get("claim") == cid), None)):
                raise ClipperError(f"that claim is already learned as {twin['id']}")
            # Ids are never used twice, a removed one's included: a stream's cached matches name
            # the library by its ids (stamp).
            n = max([store.get("next", 1),
                     *(int(r["id"][1:]) + 1 for r in rs if r.get("id", "")[1:].isdigit())])
            store["next"] = n + 1
            ref = {"id": f"r{n:04d}", "title": title, "artist": artist, "label": label, "kind": "music",
                   "dur": round(dur, 2), "origin": origin, "from": source or {"file": str(src), "start": start},
                   "added_at": now_iso(), "prints": len(pr)}
            clip.replace(d / f"{ref['id']}.flac")
            npy.replace(_print_path(cfg, ref))
            rs.append(ref)
    finally:
        clip.unlink(missing_ok=True)
        npy.unlink(missing_ok=True)
    return ref


def remove(cfg: dict, ref_id: str) -> dict:
    with jsonstate.update(store_path(cfg), {}) as store:
        rs = store.get("refs") or []
        hit = [r for r in rs if r["id"] == ref_id]
        if not hit:
            raise ClipperError(f"no reference {ref_id} in {store_path(cfg)}")
        store["refs"] = [r for r in rs if r["id"] != ref_id]
    for p in folder(cfg).glob(f"{ref_id}.*"):
        p.unlink(missing_ok=True)
    return hit[0]


# ---------- learning from claims ----------

def learn(cfg: dict, dry_run: bool = False) -> dict:
    """A reference for each music claim on record not learned yet, read from the uploaded file.
    Returns {"added": [ref], "skipped": [(video_id, claim, why)], "known": n}."""
    from . import claims
    from .schedule import stream_file, video

    store = jsonstate.read(claims.store_path(cfg), {}) or {}
    sched = jsonstate.read(Path(cfg["paths"]["schedule"]), {}) or {}
    entries = {e["video_id"]: e for e in sched.get("entries", []) if e.get("video_id")}
    have = {r["from"].get("claim") for r in refs(cfg) if isinstance(r.get("from"), dict)}
    res: dict = {"added": [], "skipped": [], "known": 0}
    for vid, rec in (store.get("videos") or {}).items():
        for c in rec.get("claims", []):
            if claims.kind(c) != "music":
                continue
            cid = f"{vid}|{claims.claim_id(c)}"
            if cid in have:
                res["known"] += 1
                continue
            e = entries.get(vid)
            if not e or not e.get("file"):
                res["skipped"].append((vid, c, "not one of Clippa's uploads (not in schedule.json)"))
                continue
            # An old entry holds another machine's absolute path: schedule resolves it here.
            f, path = stream_file(e), video(cfg, e)
            if not path.is_file():
                res["skipped"].append((vid, c, f"its file is gone ({f})"))
                continue
            if c["dur"] < 3:
                res["skipped"].append((vid, c, "under 3 s"))
                continue
            if dry_run:
                res["added"].append({"title": "" if c.get("title", "").strip().lower() in PLACEHOLDERS
                                     else c.get("title", ""), "artist": c.get("artist", ""),
                                     "label": c.get("label", ""), "dur": c["dur"], "from": {"key": rec.get("key")}})
                continue
            try:
                title = c.get("title", "")
                ref = add(cfg, path, c["start"], c["dur"], artist=c.get("artist", ""),
                          title="" if title.strip().lower() in PLACEHOLDERS else title,
                          label=c.get("label", ""), origin="claim",
                          source={"claim": cid, "video_id": vid, "key": rec.get("key"), "file": f,
                                  "start": c["start"], "dur": c["dur"]})
            except ClipperError as e:
                res["skipped"].append((vid, c, str(e)))
                continue
            res["added"].append(ref)
            have.add(cid)
    return res


def learn_report(res: dict, dry_run: bool = False) -> str:
    verb = "would learn" if dry_run else "learned"
    lines = [f"{verb} {len(res['added'])} songs from claims ({res['known']} known already, "
             f"{len(res['skipped'])} skipped)"]
    lines += [f"  {r.get('id', '+')} {name(r)}, {r['dur']:.0f} s from {r['from'].get('key') or '?'}"
              for r in res["added"]]
    lines += [f"  skipped {vid} {c.get('title') or 'unnamed'}: {why}" for vid, c, why in res["skipped"]]
    return "\n".join(lines)


def list_report(rs: list[dict]) -> str:
    if not rs:
        return "The song library is empty: clippa songs learn (from claims) or clippa songs add."
    by: dict[str, list[dict]] = {}
    for r in rs:
        by.setdefault(name(r), []).append(r)
    total = sum(r["dur"] for r in rs)
    lines = [f"{len(by)} songs, {len(rs)} references, {total / 60:.1f} min"]
    for n, group in sorted(by.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"  {n}: {', '.join(r['id'] for r in group)} ({sum(r['dur'] for r in group):.0f} s"
                     + (", from claims" if all(r.get("origin") == "claim" for r in group) else "") + ")")
    return "\n".join(lines)


# ---------- matching ----------

def stamp(rs: list[dict]) -> str:
    """Which library a match was made with: its references (by id and when each was added)
    and the fingerprint VERSION."""
    key = "|".join(f"{r['id']}@{r.get('added_at', '')}" for r in rs) + f"|v{fp.VERSION}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


class Library:
    """The references and their prints, loaded once for a stream's spans."""

    def __init__(self, cfg: dict):
        self.refs: list[dict] = []
        prints = []
        for r in refs(cfg):
            pr = prints_of(cfg, r)
            if pr is None:
                print(f"song library: {r['id']}'s clip is missing, left out", flush=True)
                continue
            self.refs.append(r)
            prints.append(pr)
        self.index = fp.Index(prints)
        self.stamp = stamp(self.refs)

    def __len__(self) -> int:
        return len(self.refs)

    def identify(self, x: np.ndarray, min_score: int) -> dict | None:
        """The best match for audio x (mono, fp.SR), as music.json's span "match", or None.
        at: the stretch of x that matched (seconds into it). A stretch can hold more than one
        song (a break's playlist): the others are under "also", best first, one per song."""
        ms = self.index.match(fp.prints(x), min_score)
        if not ms:
            return None
        out, seen = [], {}
        for m in ms:
            r = self.refs[m.ref]
            hit = {"ref": r["id"], "title": r.get("title", ""), "artist": r.get("artist", ""),
                   "label": r.get("label", ""), "claimed": r.get("origin") == "claim", "score": m.score,
                   "at": [m.start_s, m.end_s]}
            if (song := name(hit)) not in seen:
                seen[song] = hit
                out.append(hit)
            elif hit["claimed"]:   # the same song added by hand may score higher: a claim on it still counts
                seen[song]["claimed"] = True
        return {**out[0], **({"also": out[1:]} if len(out) > 1 else {})}


def songs_in(match: dict | None) -> list[dict]:
    """Every song a match names: the best and those under "also"."""
    return [match, *(match.get("also") or [])] if match else []


def allowed(match: dict | None, allow: list) -> bool:
    """Whether [music] allow clears this match: by reference id, title, or "title - artist"
    (case and spacing aside)."""
    if not match or not allow:
        return False
    if match.get("also"):   # a stretch of several songs is cleared only if every one is
        return all(allowed({k: v for k, v in m.items() if k != "also"}, allow) for m in songs_in(match))

    def norm(s: str) -> str:
        return " ".join(str(s).lower().replace("—", "-").replace("–", "-").split())

    names = {norm(match["ref"]), norm(match.get("title", ""))}
    if match.get("artist"):
        names.add(norm(f"{match.get('title', '')} - {match['artist']}"))
    return any(norm(a) in names for a in allow if str(a).strip())

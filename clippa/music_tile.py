"""The war room's say over music (#396 step 5): the Settings page's Music tile, which sets each
show's [music] defaults in [paths] music_settings (config.MUSIC_TILE layers it over
clipper.toml, which the war room never writes), and the Music list's Cleared and This is a song,
which teach the song library (clippa/songs.py) from a stretch of a stream.

    music_settings.json: {"version": 1, "shows": {"": {"strip": "all", ...}, "kino": {...,
      "allow": ["r0007"], "_who": "war room", "_at": "..."}}}

"" is every show's. Keys starting with "_" are notes, not settings.
"""
from __future__ import annotations

from pathlib import Path

from . import jsonstate
from .config import MUSIC_TILE, base, for_show, for_stream, music_settings, tile_value
from .errors import ClipperError
from .timefmt import clock, now_iso

SONG_MAX_S = 60.0   # a reference keeps this much of the stretch, from its start


def _path(cfg: dict) -> Path:
    p = base(cfg)["paths"].get("music_settings")
    if not p:
        raise ClipperError("[paths] music_settings is unset: the Music tile has nowhere to keep its settings")
    return Path(p)


def _show(cfg: dict, show: str) -> str:
    root = base(cfg)
    if show and show not in root["shows"]:
        raise ClipperError(f"no show {show!r} (shows: {', '.join(root['shows']) or 'none'})")
    return show


def view(cfg: dict) -> dict:
    """GET /api/music/settings: each show's [music] defaults as they resolve, which of them the
    tile set, and the allow list with each song's name."""
    from .songs import name, refs

    root = base(cfg)
    _, ms = music_settings(root)
    names = {r["id"]: name(r) for r in refs(root)}
    shows = []
    for key in ["", *root["shows"]]:
        c = for_show(root, key)
        own = ms.get(key, {})
        shows.append({
            "key": key, "name": (c["meta"]["show_name"] or key) if key else "Every show",
            "values": {k: c["music"][k] for k in MUSIC_TILE if k != "allow"},
            "set": {k: v for k, v in own.items() if k != "allow"},
            "allow": [{"name": a, "song": names.get(a, ""), "tile": a in own.get("allow", [])}
                      for a in c["music"]["allow"]],
            "library": bool(c["music"]["library"]),   # Replace needs this show's own
        })
    mc = root["music"]
    return {"shows": shows, "choices": {k: list(v) for k, v in MUSIC_TILE.items() if v},
            "detector": mc["detector"], "library": bool(mc["library"]), "separator": mc["separator"],
            "file": _path(root).name}


def save(cfg: dict, show: str, values: dict, who: str) -> dict:
    """Set (a value) or clear (None: back to clipper.toml's) the tile's keys for one show ("" =
    every show). allow isn't set here: Cleared adds to it, remove() takes from it."""
    show = _show(cfg, show)
    if not isinstance(values, dict) or not values:
        raise ClipperError("no music settings to save")
    bad = sorted(f"{k}={v!r}" for k, v in values.items()
                 if k == "allow" or (v is not None and not tile_value(k, v)))
    if bad:
        raise ClipperError(f"not a Music tile setting: {', '.join(bad)}")
    _path(cfg).parent.mkdir(parents=True, exist_ok=True)   # the lock goes beside it
    with jsonstate.update(_path(cfg), {}) as data:
        data.setdefault("version", 1)
        own = data.setdefault("shows", {}).setdefault(show, {})
        for k, v in values.items():
            if v is None:
                own.pop(k, None)
            else:
                own[k] = v
        own.update(_who=who, _at=now_iso())
    return view(cfg)


def allow(cfg: dict, show: str, add: list[str] = (), remove: list[str] = (), who: str = "") -> list[str]:
    """Add to / take from the tile's own [music] allow for a show; returns that list. One from
    clipper.toml can't be taken out here."""
    show = _show(cfg, show)
    _path(cfg).parent.mkdir(parents=True, exist_ok=True)   # the lock goes beside it
    with jsonstate.update(_path(cfg), {}) as data:
        data.setdefault("version", 1)
        own = data.setdefault("shows", {}).setdefault(show, {})
        cur = [a for a in own.get("allow", []) if a not in remove]
        cur += [a for a in add if a not in cur]
        own["allow"] = cur
        own.update(_who=who or "war room", _at=now_iso())
    return cur


# ---------- the Music list: Cleared, This is a song ----------

def _add_refs(cfg: dict, sdir: Path, spans: dict, marks: dict, who: str, found: dict, cleared: list) -> None:
    """mark()'s library part: a reference per stretch the library doesn't know yet (into found,
    as it's made), and what Cleared clears (into cleared)."""
    from . import songs
    from .media import source_file

    for sid, m in marks.items():
        s, title, artist = spans[sid], str(m.get("title") or "").strip(), str(m.get("artist") or "").strip()
        if s.get("match") and m["as"] == "cleared" and not title:
            cleared += [x["ref"] for x in songs.songs_in(s["match"])]   # known: every song the stretch holds
            continue
        a = s["start_s"]
        ref = songs.add(cfg, source_file(sdir), a, min(s["end_s"] - a, SONG_MAX_S), title=title, artist=artist,
                        label="" if title else f"{sdir.name} {clock(a)}", origin="hand",
                        source={"stream": sdir.name, "span": sid, "start": a, "who": who})
        found[sid] = {"ref": ref["id"], "title": title, "artist": artist, "label": ref["label"],
                      "claimed": False, "score": None, "by": who}
        if m["as"] == "cleared":
            cleared.append(ref["id"])


def mark(cfg: dict, sdir: Path, marks: dict, who: str) -> list[dict]:
    """{span id: {"as": "cleared" | "song", "title", "artist"}} from the Music list. A song gets a
    reference in the library (its stretch, up to SONG_MAX_S, from the stream's source) unless it
    is one already; a cleared one goes on its show's allow too and is kept. Each span's fix is
    then decided again (a hand span keeps its own, but Cleared keeps it), and it becomes a hand
    span, so a rerun keeps what was taught. Returns the changes in set_fixes' shape, for the
    retake."""
    from . import music, songs

    spans = {music._sid(s): s for s in (jsonstate.read(music.music_json(sdir), {}) or {}).get("spans") or []}
    gone = sorted(k for k in marks if k not in spans)
    if gone:
        raise ClipperError(f"{sdir.name}: no music span {', '.join(gone)} any more: reload and try again")
    bad = sorted(k for k, m in marks.items() if not isinstance(m, dict) or m.get("as") not in ("cleared", "song"))
    if bad:
        raise ClipperError(f"not Cleared or This is a song: {', '.join(bad)}")
    show = for_stream(cfg, sdir)["show"]["key"]
    found: dict[str, dict] = {}   # span id: its new match
    cleared: list[str] = []
    try:
        _add_refs(cfg, sdir, spans, marks, who, found, cleared)
    except Exception:
        for f in found.values():   # none half-made: a Save again would add them twice
            songs.remove(cfg, f["ref"])
        raise
    out = []
    with jsonstate.update(music.music_json(sdir), {}) as data:
        # A rescan while the references were made may have moved or replaced a span: what was
        # marked is no longer there, so nothing is kept (nothing is written when this raises).
        now = {music._sid(s): s for s in data.get("spans") or []}
        moved = sorted(k for k in marks if k not in now or (now[k].get("start_s"), now[k].get("end_s"))
                       != (spans[k].get("start_s"), spans[k].get("end_s")))
        if moved:
            for f in found.values():
                songs.remove(cfg, f["ref"])
            raise ClipperError(f"{sdir.name}: music span {', '.join(moved)} changed while saving "
                               f"(a music rerun): reload and try again")
        if cleared:
            allow(cfg, show, add=cleared, who=who)
        mc = for_stream(cfg, sdir)["music"]   # with the new allow
        for s in data.get("spans") or []:
            sid = music._sid(s)
            if sid not in marks:
                continue
            if sid in found:
                s["match"] = found[sid]
                kind = "under talk" if (s.get("music") or {}).get("under_talk") else "only"
                s["label"] = f"{music.song_name(found[sid])} {kind}"
            was = s.get("fix")
            if marks[sid]["as"] == "cleared":
                s.update(fix="keep", why=f"keep: cleared by {who} ([music] allow)")
            elif s.get("state") != "hand" and s.get("music"):
                fix, why = music.decide(s, mc)
                s.update(fix=fix, why=f"{why}; a song, said by {who}")
            # Set by hand from now on: a rerun (the retake's own, for a new erase) keeps the taught
            # match and its fix even when the matcher is off or misses it.
            s.update(id=sid, state="hand", who=who, review=False)
            if s["fix"] != was:
                out.append({"id": sid, "start_s": s["start_s"], "end_s": s["end_s"],
                            "label": s.get("label") or "music", "was": was, "fix": s["fix"]})
    return out

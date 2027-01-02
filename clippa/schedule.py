"""Release scheduling: approved items -> publish slots -> schedule.json (+ Kitsu).

What gets scheduled, across every stream with review decisions:
    clip         approved shot (Pass B pick)
    short        approved vertical Short of a pick (`clippa shorts`)
    segment      approved topic segment
    compilation  a topic compilation whose segments are all approved
A pre-show (clippa/preshow.py) is a segment too; with [preshow] publish = "asap" it is
placed at the moment of this run as soon as it is approved, outside the slots and spacing
rules, and moves along with each rerun until `clippa upload` publishes it.
Held items (Kitsu "Hold") are skipped. "Publish at" in Kitsu ("2026-10-20 15:00", or a
date for that day's first slot) pins an item; everything else fills the [schedule]
slots: clip/short/segment/compilation days and times, at most max_per_day releases,
min_gap_minutes apart, never before kick_first_hours after the stream ended.

stream_budget caps how many of each kind one stream releases (scaled by its length against
budget_hours): the best go, Shorts by score and segments and compilations by mean chat
heat over their span; pinned, pre-show and uploaded items count first. stale_days drops
whatever hasn't gone out that many days after its first allowed slot, so releases stay
current instead of piling into a backlog. With backfill (#483), slots still free after that
go to such leftovers (over budget or stale) that scored well: a quiet week's empty slots
release the best of what didn't make it.

With mix_shows, the shows take turns for each kind's slots (each show keeps its own
order), so one show's backlog can't hold back another's.

Slots already assigned in the future stay put, so reruns only fill gaps; --reshuffle
re-places the automatic ones that aren't uploaded yet. The result is
schedule.json (the upload step reads it) and each item's Kitsu "Scheduled" column.
An entry's `file` is relative to [paths] streams (<stream>/<folder>/<name>.mp4), so the
same schedule.json works on every machine that sees the streams; read it with video().
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import jsonstate
from .states import ENTITY, RELEASE_KIND, split_key

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
# Unscheduled reasons for items that won't go out at all (not just waiting for a slot).
DROPPED = ("stale", "over the stream's")
BACKFILL_WAIT = "waiting for a backfill slot"   # actions.schedule_dropped's note
BACKFILL_KEYS = ("backfill", "backfill_min_short", "backfill_min_segment", "backfill_max_age_days")


def stream_file(e: dict) -> str:
    """An entry's `file` as stored now: <stream>/<folder>/<name> with forward slashes. Entries
    from before 2026-11-05 hold this machine's absolute path (a Windows UNC path on the
    laptop); those are cut down to the part from the stream's folder on."""
    f = str(e["file"]).replace("\\", "/")
    parts = [x for x in f.split("/") if x]
    if e.get("stream") in parts:
        return "/".join(parts[len(parts) - 1 - parts[::-1].index(e["stream"]):])
    return f


def video(cfg: dict, e: dict) -> Path:
    """A schedule entry's video file on this machine."""
    f = stream_file(e)
    return Path(f) if f.startswith("/") or Path(f).is_absolute() else cfg["paths"]["streams"] / f


def truthy(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes", "on")


def parse_when(text: str, tz: ZoneInfo, first_time: str) -> datetime | None:
    text = (text or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d":
            dt = datetime.combine(dt.date(), time.fromisoformat(first_time))
        return dt.replace(tzinfo=tz)
    return None


def budget_for(ssc: dict, hours: float) -> dict[str, int]:
    """A stream's per-kind release budget, scaled by its length (at least 1 of each kind it
    has any of; 0 stays 0: none of that kind goes unless pinned)."""
    scale = hours / ssc["budget_hours"]
    return {k: max(1, round(n * scale)) if n else 0 for k, n in (ssc["stream_budget"] or {}).items()}


def segment_heat(sdir: Path, segments: list[dict]) -> dict[str, float]:
    """Mean chat heat (signals.parquet) over each segment's span, by segment id."""
    import numpy as np
    import pyarrow.parquet as pq

    path = sdir / "signals.parquet"
    if not path.exists():
        return {}
    heat = np.nan_to_num(pq.read_table(path, columns=["heat"]).column("heat").to_numpy(), nan=0.0)
    return {s["id"]: float(heat[int(s["start_s"]):int(s["end_s"])].mean())
            for s in segments if int(s["end_s"]) > int(s["start_s"])}


def segment_rank(seg_data: dict, heat: dict[str, float]) -> tuple[dict[str, float], bool]:
    """What a stream's segments are ranked by, by id, and whether it's the model score (#258 C).
    When a segment score covered the stream's cut segments (every one has a score, or the
    score run's ids are exactly the cut ones and the model passed over a few), each is its score
    plus half its heat percentile in the stream, so heat only breaks ties between equal scores;
    a segment the model passed over gets the stream's median score. Otherwise chat heat alone,
    as before: one ranking never mixes the two."""
    cut = [s for s in seg_data.get("segments", []) if s.get("cut")]
    scored = [s["score"] for s in cut if "score" in s]
    covered = len(scored) == len(cut) or (seg_data.get("score") or {}).get("ids") == sorted(s["id"] for s in cut)
    if not cut or not scored or not covered:
        return heat, False
    from .lift import median, ranks

    mid = median(scored)
    order = ranks([heat.get(s["id"], 0.0) for s in cut])
    n = len(cut)
    return {s["id"]: s.get("score", mid) + 0.5 * ((r - 1) / (n - 1) if n > 1 else 0.5)
            for s, r in zip(cut, order, strict=True)}, True


def stream_end(meta: dict) -> datetime:
    """When a recorded stream ended on the wall clock: the recorder's ended_at, else
    started_at + duration_s (the joined media, short of the wall time by any gap)."""
    ended = (meta.get("recording") or {}).get("ended_at")
    if ended:
        return datetime.fromisoformat(ended)
    return datetime.fromisoformat(meta["started_at"]) + timedelta(seconds=meta["duration_s"])


def release_window(cfg: dict, sdir: Path, meta: dict) -> tuple[datetime, datetime | None]:
    """When a stream's items may go out (kick_first_hours after it ended) and when they go
    stale (stale_days after that; None: never). A pre-show is already public on the show's
    own channel, and a story (#84) is other people's videos: no Kick-first wait, and with
    publish = "asap" they never go stale."""
    from .config import for_stream

    scfg = for_stream(cfg, sdir)  # a stream's config.toml may change these
    ssc = scfg["schedule"]
    started = datetime.fromisoformat(meta["started_at"])
    kind = meta.get("kind")
    earliest = (started if kind in ("preshow", "story")
                else stream_end(meta) + timedelta(hours=ssc["kick_first_hours"]))
    asap = kind in ("preshow", "story") and scfg[kind]["publish"] == "asap"
    return earliest, (earliest + timedelta(days=ssc["stale_days"])
                      if ssc["stale_days"] and not asap else None)


OLD_SOUND = "a part is on YouTube with the old sound (approve it again in Kitsu to upload it as it is)"


def music_hold(cfg: dict, e: dict) -> str:
    """Why a scheduled entry mustn't upload now for its music, or "": a music fix saved and not
    cut yet, or a known song left in ([music] block_upload). Checked again just before the
    upload (#396): a plan made earlier, or kept when a replan failed, may predate either."""
    from .config import for_stream
    from .music import held_songs
    from .retake import music_held, old_sound

    sdir = cfg["paths"]["streams"] / e["stream"]
    key = split_key(e["key"])[1]
    if key in music_held(sdir):
        return OLD_SOUND if key in old_sound(sdir) else "a music fix not cut yet"
    return held_songs(sdir, for_stream(cfg, sdir)["music"], {key: video(cfg, e)}).get(key, "")


def candidates(cfg: dict, streams_dir: Path, sc: dict, tz: ZoneInfo) -> tuple[list[dict], list[dict]]:
    """Approved, un-held items from every stream, plus why the others were left out."""
    from .config import for_stream, show_of_channel, stream_channel

    items, skipped = [], []
    # Up already: fixed in Studio, never held for its music (keep_uploaded would note it each plan)
    up = {e.get("key") for e in (jsonstate.read_or(Path(cfg["paths"]["schedule"]), {}) or {}).get("entries") or []
          if isinstance(e, dict) and e.get("status") == "uploaded"}
    for review_path in sorted(streams_dir.glob("*/review.json")):
        sdir = review_path.parent
        show = show_of_channel(cfg, stream_channel(sdir))
        review = jsonstate.load(review_path)
        state = jsonstate.load(sdir / "review_state.json")
        meta = jsonstate.load(sdir / "meta.json")
        started = datetime.fromisoformat(meta["started_at"])
        ssc = for_stream(cfg, sdir)["schedule"]  # a stream's config.toml may change these
        earliest, expires = release_window(cfg, sdir, meta)
        stream_kind = meta.get("kind")
        asap = stream_kind in ("preshow", "story") and for_stream(cfg, sdir)[stream_kind]["publish"] == "asap"
        priority = bool(ssc["priority"])
        budget = budget_for(ssc, meta["duration_s"] / 3600)
        seg_data = jsonstate.load(sdir / "segments.json")
        # Only read for streams that are still current and have a budget to rank against.
        ranked = bool({"segment", "compilation"} & budget.keys()) and (not expires or expires > datetime.now(tz))
        heat = segment_heat(sdir, seg_data.get("segments", [])) if ranked else {}
        # The model score where the stream has one (#258 C), else the heat; never the Kitsu
        # Score column for a segment, which only shows the score.
        rank, by_score = segment_rank(seg_data, heat) if ranked else ({}, False)
        model = {s["id"]: s["score"] for s in seg_data.get("segments", []) if s.get("score") is not None}
        comps_of = compilations_of(sdir.name, seg_data)
        approved_segments = set()
        from .music import held_songs
        from .retake import music_held, old_sound

        held = music_held(sdir)   # #396: a music fix saved in the war room, not cut yet
        stale = old_sound(sdir)   # ...or one that couldn't cut a compilation again
        mc = for_stream(cfg, sdir)["music"]
        lead = timedelta(minutes=for_stream(cfg, sdir)["youtube"]["min_lead_minutes"])
        # #396 step 6: a known song left in, not cleared ([music] block_upload)
        songs = held_songs(sdir, mc, {key: sdir / r["file"].replace("\\", "/") for key, r in review.items()
                                      if r["decision"] == "approved" and f"{sdir.name}/{key}" not in up})
        for key, r in review.items():
            kind = RELEASE_KIND[r["kind"]]
            fields = r.get("fields", {})
            # a hand-typed Score that isn't a number ("N/A") counts as none, not a failed plan
            score = rank.get(r["id"], 0) if kind == "segment" else (number(fields.get("Score")) or 0)
            item = {"key": f"{sdir.name}/{key}", "stream": sdir.name, "show": show, "kind": kind,
                    "id": r["id"], "file": f"{sdir.name}/" + r["file"].replace("\\", "/"),
                    "title": fields.get("YouTube title") or key,
                    "score": float(score), "stream_start": started,
                    "earliest": earliest, "lead": lead, "entity": (ENTITY[r["kind"]], state[key]["entity_id"]),
                    "override_text": fields.get("Publish at") or "", "asap": asap,
                    "priority": priority, "budget": budget.get(kind), "expires": expires,
                    # backfill's floor: the segment's own model score, a Short's Kitsu Score
                    "backfill_score": number(model.get(r["id"]) if kind == "segment"
                                             else fields.get("Score")),
                    "compilations": comps_of.get(r["id"], []) if kind == "segment" else []}
            if r["decision"] != "approved":
                skipped.append({"key": item["key"], "reason": r["decision"]})
            elif truthy(fields.get("Hold")):
                skipped.append({"key": item["key"], "reason": "hold"})
            elif key in held:
                skipped.append({"key": item["key"], "reason": OLD_SOUND if key in stale else "a music fix not cut yet"})
            elif key in songs:
                skipped.append({"key": item["key"], "reason": songs[key]})
            else:
                items.append(item)
                if kind == "segment":
                    approved_segments.add(r["id"])
        def seg_keys(comp: dict, sdir: Path = sdir, review: dict = review) -> list[str]:
            return [f"{sdir.name}/{k}" for k, r in review.items()
                    if r["kind"] == "segment" and r["id"] in comp["segments"]]
        own_items = "compilations" in for_stream(cfg, sdir)["review"]["include"]
        comps = seg_data.get("compilations", [])
        for comp in drop_unreviewed(comps, sdir, review.keys() | up, skipped) if own_items else comps:
            key = f"{sdir.name}/comp-{comp['file'].removesuffix('.mp4')}"
            comp_rank = [rank[s] for s in comp["segments"] if s in rank]
            # its best segment's score; with heat alone, as before, their mean
            comp_score = (max(comp_rank) if by_score else sum(comp_rank) / len(comp_rank)) if comp_rank else 0
            if split_key(key)[1] in review:
                # Published as its own Kitsu item: its decision was used above; it still
                # waits for its segments' slots.
                in_review = {r["id"] for r in review.values() if r["kind"] == "segment"}
                for it in items:
                    if it["key"] == key:
                        it["segment_keys"] = seg_keys(comp)
                        # a segment gone from review: it can never go (backfill, #483)
                        it["segments_gone"] = any(s not in in_review for s in comp["segments"])
                        it["score"] = it["score"] or comp_score
                continue
            missing = [s for s in comp["segments"] if s not in approved_segments]
            video = sdir / "compilations" / comp["file"]
            if missing or not video.exists():
                skipped.append({"key": key, "reason": f"segments not approved: {missing}"
                                if missing else "not cut"})
                continue
            if key not in up and (song := held_songs(sdir, mc, {key: video}).get(key)):
                skipped.append({"key": key, "reason": song})
                continue
            items.append({"key": key, "stream": sdir.name, "show": show, "kind": "compilation",
                          "id": comp["topic"], "file": f"{sdir.name}/compilations/{comp['file']}",
                          "title": comp["title"], "score": comp_score, "stream_start": started,
                          "earliest": earliest, "lead": lead, "entity": None, "override_text": "",
                          "segment_keys": seg_keys(comp), "priority": priority,
                          "budget": budget.get("compilation"), "expires": expires})
        drop_unsplit(items, skipped, sdir.name)
    return items, skipped


def drop_unreviewed(comps: list[dict], sdir: Path, known: set[str], skipped: list[dict]) -> list[dict]:
    """The compilations without those `clippa review publish` left out (#566, a budget of 0): nobody
    decided on one, so its segments' approval doesn't release it. One missing from review for another
    reason (its preview was too big for Kitsu) still goes with its segments.
    known: the keys in review, and those already on YouTube."""
    from .review import LEFT_OUT

    left = jsonstate.read(sdir / LEFT_OUT, {})
    out = []
    for comp in comps:
        key = f"comp-{comp['file'].removesuffix('.mp4')}"
        if key not in left or key in known or f"{sdir.name}/{key}" in known:
            out.append(comp)
        else:
            skipped.append({"key": f"{sdir.name}/{key}", "reason": "not sent to review: "
                            f"clippa review publish {sdir.name} --only compilations"})
    return out


def drop_unsplit(items: list[dict], skipped: list[dict], stream: str) -> None:
    """A compilation published to review but gone from segments.json (a re-split) has no
    segments to wait for: left out rather than guessed at (after_segments needs them)."""
    for it in [it for it in items if it["stream"] == stream and it["kind"] == "compilation"
               and "segment_keys" not in it]:
        items.remove(it)
        skipped.append({"key": it["key"], "reason": "gone from segments.json"})


def compilations_of(stream: str, seg_data: dict) -> dict[str, list[str]]:
    """Segment id -> the keys of the compilations that hold it, whatever their decision."""
    out: dict[str, list[str]] = {}
    for comp in seg_data.get("compilations", []):
        for sid in comp["segments"]:
            out.setdefault(sid, []).append(f"{stream}/comp-{comp['file'].removesuffix('.mp4')}")
    return out


def yields(entry: dict) -> bool:
    """A backfilled entry not uploaded yet: its slot is open to anything current (a pin, a
    newly approved item), and it moves on the next replan."""
    return entry.get("source") == "backfill" and entry.get("status") != "uploaded"


def schedule_config(cfg: dict) -> dict:
    """[schedule] as this cfg has it, but the backfill keys always from the base config: one
    queue, so a show pinned with --show doesn't change what fills it."""
    from .config import base

    root = base(cfg)["schedule"]
    return {**cfg["schedule"], **{k: root[k] for k in BACKFILL_KEYS}}


def number(v) -> float | None:
    """A score as a number; None for none (missing, empty or not a number)."""
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def slots(sc: dict, tz: ZoneInfo, start: date) -> list[tuple[datetime, str]]:
    out = []
    for i in range(sc["horizon_days"]):
        day = start + timedelta(days=i)
        name = DAYS[day.weekday()]
        for kind in ("clip", "short", "segment", "compilation"):
            if name in sc[f"{kind}_days"]:
                out += [(datetime.combine(day, time.fromisoformat(t), tz), kind)
                        for t in sc[f"{kind}_times"]]
    return sorted(out)


def fits(when: datetime, taken: list[datetime], sc: dict) -> bool:
    same_day = sum(1 for t in taken if t.date() == when.date())
    gap = timedelta(minutes=sc["min_gap_minutes"])
    return same_day < sc["max_per_day"] and all(abs(t - when) >= gap for t in taken)


def next_free(kind: str, taken: list[datetime], sc: dict, tz: ZoneInfo,
              after: datetime) -> datetime | None:
    """The first open `kind` slot after `after` (within horizon_days of it) that the daily cap
    and min_gap_minutes allow, given the times already taken; None if there is none. The war
    room's "next open slot" button pins an item there."""
    for when, k in slots(sc, tz, after.astimezone(tz).date()):
        if k == kind and when > after and when not in taken and fits(when, taken, sc):
            return when
    return None


def take_turns(items: list[dict]) -> list[dict]:
    """One queue per show, merged so the shows alternate (each keeps its own order)."""
    by_show: dict[str, list[dict]] = {}
    for it in items:
        by_show.setdefault(it["show"], []).append(it)
    queues = list(by_show.values())
    return [q[i] for i in range(max(map(len, queues), default=0)) for q in queues if i < len(q)]


def run(cfg: dict, sync_first: bool = True, write_kitsu: bool = True, dry_run: bool = False,
        reshuffle: bool = False, kitsu_all: bool = False) -> dict:
    """reshuffle: place every automatic, not-yet-uploaded entry afresh instead of keeping
    its slot (pinned, pre-show and uploaded entries stay). kitsu_all: read every item's
    Scheduled column in Kitsu, not only the ones whose slot changed (push_to_kitsu)."""
    from .config import base

    sc = schedule_config(cfg)
    tz = ZoneInfo(sc["timezone"])
    streams_dir: Path = cfg["paths"]["streams"]
    out_path: Path = cfg["paths"]["schedule"]
    now = datetime.now(tz)
    start = first_day(sc, now)

    if sync_first and dry_run:  # a sync writes review.json and can post Kitsu comments
        print("dry run: decisions as last synced (review.json), Kitsu not read")
    elif sync_first:
        from . import review
        for state in sorted(streams_dir.glob("*/review_state.json")):
            review.sync(state.parent, cfg)

    # Locked from reading the decisions and the old plan to writing the new one, so an upload
    # recorded meanwhile can't be planned back to "scheduled" (and uploaded twice), nor an
    # overlapping replan with older decisions write a hold back out.
    with jsonstate.locked(out_path):
        items, skipped = candidates(cfg, streams_dir, sc, tz)
        old, platforms = previous(out_path)
        placed, skipped = plan(items, skipped, old, platforms, sc, tz, now, start, reshuffle,
                               lead=timedelta(minutes=base(cfg)["youtube"]["min_lead_minutes"]))
        entries = sorted(placed.values(), key=lambda e: e["publish_at"])
        result = {"timezone": sc["timezone"], "generated_at": now.isoformat(timespec="seconds"),
                  "entries": entries, "unscheduled": skipped}
        if not dry_run:
            jsonstate.write(out_path, result)
    if not dry_run and write_kitsu:
        push_to_kitsu(cfg, items, placed, tz, every=kitsu_all)

    print(f"{len(entries)} scheduled, {len(skipped)} not scheduled -> {out_path}"
          + (" (dry run)" if dry_run else ""))
    for e in entries:
        print(f"  {entry_line(e, tz)}")
    return result


def first_day(sc: dict, now: datetime) -> date:
    """The first day new automatic slots are filled from: [schedule] start, or tomorrow. A
    start that has passed counts from today, or the horizon would stay where it began."""
    if sc["start"]:
        return max(date.fromisoformat(sc["start"]), now.date())
    return now.date() + timedelta(days=1)


def with_pins(cfg: dict, pins: dict[str, str]) -> tuple[dict, list]:
    """What a replan would do with these items pinned ({key: Publish at text}), from the
    decisions as last synced: (entries by key, the ones left out). Writes nothing."""
    from .config import base

    sc = schedule_config(cfg)
    tz = ZoneInfo(sc["timezone"])
    now = datetime.now(tz)
    items, skipped = candidates(cfg, cfg["paths"]["streams"], sc, tz)
    for it in items:
        if it["key"] in pins:
            it["override_text"] = pins[it["key"]]
    old, platforms = previous(cfg["paths"]["schedule"])
    return plan(items, skipped, old, platforms, sc, tz, now, first_day(sc, now), False,
                lead=timedelta(minutes=base(cfg)["youtube"]["min_lead_minutes"]))


def previous(out_path: Path) -> tuple[dict, dict]:
    """The last plan's entries by key, and other platforms' records by key."""
    old, platforms = {}, {}
    if out_path.exists():
        prev_sched = jsonstate.load(out_path)
        old = {e["key"]: {**e, "file": stream_file(e)} for e in prev_sched["entries"]}
        # Other platforms' records (clippa rumble), kept while an item is unscheduled too.
        platforms = {e["key"]: e["platforms"] for e in prev_sched["entries"]
                     + prev_sched.get("unscheduled", []) if e.get("platforms")}
    return old, platforms


class Placed:
    """The plan so far: entries by key, and the times taken (for the spacing rules)."""

    def __init__(self, old: dict, platforms: dict):
        self.old, self.platforms = old, platforms
        self.taken: list[datetime] = []
        self.entries: dict[str, dict] = {}

    def __contains__(self, key: str) -> bool:
        return key in self.entries

    def unplace(self, key: str) -> None:
        self.taken.remove(datetime.fromisoformat(self.entries.pop(key)["publish_at"]))

    def place(self, it: dict, when: datetime, source: str) -> None:
        when = when.replace(second=0, microsecond=0)
        self.taken.append(when)
        prev = self.old.get(it["key"], {})
        self.entries[it["key"]] = {
            "key": it["key"], "stream": it["stream"], "kind": it["kind"],
            "id": it["id"], "title": it["title"], "file": it["file"],
            "publish_at": when.isoformat(), "source": source,
            "status": prev.get("status", "scheduled"),
            # the last upload failure (youtube.upload_one) until one works
            **{k: prev[k] for k in ("last_error", "last_error_at") if k in prev},
            **({"platforms": self.platforms[it["key"]]} if it["key"] in self.platforms else {})}


def plan(items: list[dict], skipped: list[dict], old: dict, platforms: dict, sc: dict,
         tz: ZoneInfo, now: datetime, start: date, reshuffle: bool,
         lead: timedelta = timedelta(0)) -> tuple[dict, list]:
    """Place items into slots: (entries by key, the ones left out). lead: no new slot sooner
    than this ([youtube] min_lead_minutes: `clippa upload` would call it missed), unless the item
    has its own show's ("lead")."""
    p = Placed(old, platforms)
    keep_uploaded(p, items)
    place_pinned(p, items, skipped, sc, tz, now, lead)
    place_asap(p, items, now)
    over_budget(p, items, skipped)
    jump = keep_earlier(p, items, skipped, sc, tz, now, reshuffle, lead)
    queue = queues(p, items, skipped, sc, tz, now)
    # Freed slots can be today's: refill from today then, or they stay empty. With
    # stale_days, today's open slots count too: windows are short. A [schedule] start still
    # ahead is kept: nothing automatic goes before it.
    later_start = bool(sc["start"]) and start > now.date()
    all_slots = slots(sc, tz, min(start, now.date()) if (jump or sc["stale_days"]) and not later_start
                      else start)
    horizon_end = all_slots[-1][0] if all_slots else now
    released = release_compilations(p, items, queue)
    reserved = released
    while True:   # again when a slot turns out not to be the compilation's any more: others can have it
        fill(p, queue, all_slots, ("clip", "short", "segment"), sc, now, lead, reserved)
        waiting = {it["key"] for it in queue["segment"]} - let_go_of(p, items, queue, now, horizon_end)
        still = {k: (t, segs) for k, (t, segs) in reserved.items()
                 if can_return(p, t, segs, sc) and not waiting & set(segs)}
        if len(still) == len(reserved):
            break
        reserved = still
    after_segments(p, items, queue, skipped, now, horizon_end, released)
    give_back(p, queue, released, sc)
    fill(p, queue, all_slots, ("compilation",), sc, now, lead)
    for kind, rest in queue.items():
        skipped += [{"key": it["key"], "reason":
                     f"stale: no free {kind} slot by {it['expires'].astimezone(tz):%m-%d %H:%M}"
                     if it.get("expires")
                     else f"no free {kind} slot in {sc['horizon_days']} days"} for it in rest]
    if sc["backfill"]:
        skipped = backfill(p, items, skipped, all_slots, sc, now, lead, reshuffle)
    # an uploaded item now held or rejected keeps its entry (keep_uploaded): not both rows
    skipped = [s for s in skipped if s["key"] not in p]
    keep_platforms(p, platforms, skipped)
    return p.entries, skipped


def current(it: dict, when: datetime) -> bool:
    """Not past its stale_days cutoff at that time. An item you pinned (Publish at) is never
    stale: an explicit time is a decision, even once it has passed and takes the next slot."""
    return bool(it.get("override_text")) or not it.get("expires") or when <= it["expires"]


def keep_uploaded(p: Placed, items: list[dict]) -> None:
    """0. Already on YouTube: fixed there, so kept exactly as recorded (with its video id),
    even if it has since been held or rejected; that needs a hand in YouTube Studio."""
    eligible = {it["key"] for it in items}
    for key, prev in p.old.items():
        if prev.get("status") == "uploaded":
            p.taken.append(datetime.fromisoformat(prev["publish_at"]))
            p.entries[key] = dict(prev)
            if key not in eligible:
                p.entries[key]["note"] = "uploaded, but no longer approved or now on hold: check YouTube Studio"
                print(f"  note: {key} is uploaded but no longer approved/held")


def place_pinned(p: Placed, items: list[dict], skipped: list[dict], sc: dict, tz: ZoneInfo,
                 now: datetime, lead: timedelta = timedelta(0)) -> None:
    """1. Pinned by you in Kitsu. A Publish at that doesn't parse marks the item bad. A pin
    before the item may go out (kick_first_hours) moves to that time."""
    for it in items:
        if it["key"] in p:
            continue
        first = (sc[f"{it['kind']}_times"] or ["12:00"])[0]   # a date alone: that kind's first time
        when = parse_when(it["override_text"], tz, first)
        if it["override_text"] and not when:
            skipped.append({"key": it["key"], "reason": f"bad Publish at {it['override_text']!r}"})
            it["bad"] = True
        elif when and when <= now:  # #77 M7: a pin that has passed would sit there forever
            print(f"  note: {it['key']} was pinned for {when:%a %m-%d %H:%M}, which has passed: "
                  "it takes the next free slot (clear or change Publish at in Kitsu)")
        elif when:
            if when < it["earliest"]:
                print(f"  note: {it['key']} pinned at {when:%a %m-%d %H:%M}, before it may go out: "
                      f"moved to {it['earliest'].astimezone(tz):%a %m-%d %H:%M}")
                when = it["earliest"].astimezone(tz)
            if when < soonest(it, now, lead):
                print(f"  note: {it['key']} pinned at {when:%a %m-%d %H:%M}, inside the upload "
                      "lead time: the upload may call it missed")
            if not fits(when, p.taken, sc):
                print(f"  note: {it['key']} pinned at {when:%a %m-%d %H:%M} breaks the spacing rules")
            p.place(it, when, "pinned")


def place_asap(p: Placed, items: list[dict], now: datetime) -> None:
    """1b. Pre-shows: out as soon as they are approved (the next upload publishes them)."""
    for it in items:
        if it["key"] not in p and it.get("asap") and not it.get("bad"):
            p.place(it, max(now, it["earliest"]), "asap")


def over_budget(p: Placed, items: list[dict], skipped: list[dict]) -> None:
    """1c. Each stream's budget per kind: the best go; what's placed already counts first, and
    so does a pin that has passed (it takes the next free slot even at budget 0).
    The rest are marked "over"."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in items:
        if it.get("budget") is not None and not it.get("bad"):
            groups.setdefault((it["stream"], it["kind"]), []).append(it)
    for (_, kind), group in groups.items():
        # a backfilled one doesn't count: it went in a slot nothing current wanted
        kept = [it for it in group if (it["key"] in p and p.entries[it["key"]]["source"] != "backfill")
                or it["override_text"]]
        room = group[0]["budget"] - len(kept)
        rest = sorted((it for it in group if it not in kept and it["key"] not in p),
                      key=lambda it: (-it["score"], it["key"]))
        for it in rest[max(room, 0):]:
            it["over"] = True
            skipped.append({"key": it["key"],
                            "reason": f"over the stream's {kind} budget ({group[0]['budget']})"})


def keep_earlier(p: Placed, items: list[dict], skipped: list[dict], sc: dict, tz: ZoneInfo,
                 now: datetime, reshuffle: bool, lead: timedelta = timedelta(0)) -> set[str]:
    """2. Keep earlier assignments that are still ahead of us (or already uploaded) and
    current. A newly approved priority item frees the automatic slots of other streams'
    items of its kind. Returns those kinds. Not kept: a slot a pin placed earlier now takes
    (or that breaks the spacing rules with what's placed), a cleared pin's time (it was
    yours, not a slot), and a compilation one of whose segments was rejected since."""
    jump = {it["kind"] for it in items if it["priority"] and it["key"] not in p.old}
    rejected = {s["key"] for s in skipped if s["reason"] == "rejected"}
    for it in items:
        prev = p.old.get(it["key"])
        if it["key"] in p or it.get("bad") or it.get("over") or not prev or (prev["source"] in ("auto", "backfill") and (
                reshuffle or (it["kind"] in jump and not it["priority"]))):
            continue
        if prev["source"] == "pinned" and not it["override_text"]:
            continue   # the pin was cleared: take a slot like anything else
        if any(k in rejected for k in it.get("segment_keys", [])):
            continue   # after_segments blocks it, as a fresh plan would
        when = datetime.fromisoformat(prev["publish_at"]).astimezone(tz)
        if when in p.taken or not fits(when, p.taken, sc):
            continue
        if prev["source"] in ("auto", "backfill") and when <= soonest(it, now, lead):
            continue   # the upload calls it missed, as one a longer lead set since has overtaken
        if when > now and when >= it["earliest"] and current(it, when):
            p.place(it, when, prev["source"] if prev["source"] not in ("pinned", "backfill") else "auto")
    return jump


def queues(p: Placed, items: list[dict], skipped: list[dict], sc: dict, tz: ZoneInfo,
           now: datetime) -> dict[str, list[dict]]:
    """3. What still needs a slot, per kind, in the order it gets one: priority items
    first, then [schedule] clip_order, the shows taking turns with mix_shows."""
    def order(it: dict):
        if it["kind"] in ("clip", "short") and sc["clip_order"] == "score":
            return (-it["score"], it["stream_start"], it["key"])
        return (it["stream_start"], it["key"])
    queue = {}
    for k in ("clip", "short", "segment", "compilation"):
        waiting = [it for it in items if it["kind"] == k and it["key"] not in p
                   and not it.get("bad") and not it.get("over")]
        # Out of date already: leave them out of the queues, or the shows' turns skew
        # toward whichever show has fewer of them.
        for it in [it for it in waiting if not current(it, now)]:
            waiting.remove(it)
            skipped.append({"key": it["key"],
                            "reason": f"stale: not out by {it['expires'].astimezone(tz):%m-%d %H:%M}"})
        parts = [sorted((it for it in waiting if it["priority"] == pr), key=order) for pr in (True, False)]
        queue[k] = [it for q in parts for it in (take_turns(q) if sc["mix_shows"] else q)]
    return queue


def after(now: datetime, wait: timedelta) -> datetime:
    """That much real time from now, in UTC. Python adds to a local time on the wall clock: an hour out
    when the clocks change in between."""
    return now.astimezone(UTC) + wait


def upload_window(cfg: dict, scfg: dict, now: datetime) -> tuple[datetime, datetime]:
    """(missed up to, due up to) for a slot of a stream with config scfg: its own [youtube]
    min_lead_minutes, and the channel's upload_ahead_hours before that. Counted from the lead, every
    show has as long to upload in, a day's full cap (max_per_24h) included, however long its lead."""
    from .config import base

    missed = after(now, timedelta(minutes=scfg["youtube"]["min_lead_minutes"]))
    return missed, missed + timedelta(hours=base(cfg)["youtube"]["upload_ahead_hours"])


def upload_order(e: dict, scfg: dict) -> tuple[bool, datetime]:
    """The order entries go up in: pre-shows (asap) first, then the one missed soonest (its slot less its
    own stream's min_lead_minutes). scfg: that stream's config."""
    return (e.get("source") != "asap",
            datetime.fromisoformat(e["publish_at"]) - timedelta(minutes=scfg["youtube"]["min_lead_minutes"]))


def soonest(it: dict, now: datetime, lead: timedelta) -> datetime:
    """A new slot for this item has to be later than this: its own show's lead, as the upload checks
    it. Never the longest of every show's: that held the others back until they were stale."""
    return after(now, it.get("lead", lead))


def fill(p: Placed, queue: dict[str, list[dict]], all_slots: list[tuple[datetime, str]],
         kinds: tuple[str, ...], sc: dict, now: datetime, lead: timedelta = timedelta(0),
         reserved: dict[str, tuple[datetime, list[str]]] | None = None) -> None:
    """Open slots of these kinds, in time order, each to the first queued item allowed
    and still current then. reserved (release_compilations): times only those segments may take, while
    the compilation can still have them back."""
    def allowed(it: dict, when: datetime) -> bool:
        kept = [t for t, segments in (reserved or {}).values()
                if it["key"] not in segments and can_return(p, t, segments, sc)]
        return not kept or (when not in kept and fits(when, p.taken + kept, sc))

    for when, kind in all_slots:
        if kind not in kinds or when <= now or not queue[kind] or when in p.taken or not fits(when, p.taken, sc):
            continue
        pick = next((it for it in queue[kind]
                     if it["earliest"] <= when and soonest(it, now, lead) < when and current(it, when)
                     and allowed(it, when)), None)
        if pick:
            queue[kind].remove(pick)
            p.place(pick, when, "auto")


def release_compilations(p: Placed, items: list[dict], queue: dict[str, list[dict]]
                         ) -> dict[str, tuple[datetime, list[str]]]:
    """Automatic compilations that kept their slot from the last plan, with a segment that now goes out
    at or after it or needs a slot again: out of the plan and first in line. Returns the slots they had,
    with their segments. Before the segments are placed: a compilation must not take the day its own
    segment needs; fill keeps the slot from everything else until give_back."""
    needs_slot = {it["key"] for it in queue["segment"]}
    released = {}
    for it in items:
        e = p.entries.get(it["key"])
        if it["kind"] != "compilation" or not e or e["source"] != "auto" or e["status"] == "uploaded":
            continue
        when = datetime.fromisoformat(e["publish_at"])
        if any(k in needs_slot or (k in p and datetime.fromisoformat(p.entries[k]["publish_at"]) >= when)
               for k in it["segment_keys"]):
            p.unplace(it["key"])
            queue["compilation"].insert(len(released), it)
            released[it["key"]] = (when, it["segment_keys"])
    return released


def can_return(p: Placed, when: datetime, segments: list[str], sc: dict) -> bool:
    """Whether a released compilation could go back to its slot, as the plan stands."""
    return (when not in p.taken and fits(when, p.taken, sc)
            and all(datetime.fromisoformat(p.entries[k]["publish_at"]) < when for k in segments if k in p))


def give_back(p: Placed, queue: dict[str, list[dict]], released: dict[str, tuple[datetime, list[str]]],
              sc: dict) -> None:
    """A released compilation gets its slot back if its segments (after_segments) and the spacing rules
    still allow it; the others stay in line for a new one."""
    for it in [it for it in queue["compilation"] if it["key"] in released]:
        when, segments = released[it["key"]]
        if can_return(p, when, segments, sc):
            queue["compilation"].remove(it)
            p.place(it, when, "auto")


def let_go_of(p: Placed, items: list[dict], queue: dict[str, list[dict]], now: datetime | None,
              horizon_end: datetime | None) -> set[str]:
    """The segments a compilation goes out without: over budget, stale already (queues() left it out),
    or still queued with no slot and going stale within the slots looked at."""
    queued = {it["key"] for it in queue["segment"]}
    return {it["key"] for it in items if it.get("over")} | {
        it["key"] for it in items
        if it["kind"] == "segment" and it.get("expires") and it["key"] not in p
        and ((now is not None and not current(it, now))
             or (it["key"] in queued and (horizon_end is None or it["expires"] <= horizon_end)))}


def after_segments(p: Placed, items: list[dict], queue: dict[str, list[dict]],
                   skipped: list[dict], now: datetime | None = None,
                   horizon_end: datetime | None = None, released: Collection[str] = ()) -> None:
    """Compilations go out only after every one of their segments has, except segments that
    won't go at all (let_go_of): the compilation is where those get seen. One that may still get
    a slot on a later run is waited for. A released
    one (release_compilations) doesn't wait for a segment that's held or pending: it had its slot
    without it."""
    queued = {it["key"] for it in queue["segment"]}
    let_go = let_go_of(p, items, queue, now, horizon_end)
    for it in list(queue["compilation"]):
        keys = it["segment_keys"]
        if any(k not in p and k not in let_go and (k in queued or it["key"] not in released) for k in keys):
            queue["compilation"].remove(it)
            skipped.append({"key": it["key"], "reason": "a segment has no slot yet"})
            continue
        last = max((datetime.fromisoformat(p.entries[k]["publish_at"]) for k in keys if k in p),
                   default=None)
        if last:
            it["earliest"] = max(it["earliest"], last + timedelta(minutes=1))


def leftover(it: dict, now: datetime) -> bool:
    """Won't go out on its own: stale, or over budget in a stream that never goes stale
    (stale_days = 0: at once). Over budget while its stream's window is open waits for it
    to close."""
    expires = it.get("expires")
    if expires:
        return now > expires and not it.get("override_text")
    return bool(it.get("over"))


def backfill(p: Placed, items: list[dict], skipped: list[dict], all_slots: list[tuple[datetime, str]],
             sc: dict, now: datetime, lead: timedelta, reshuffle: bool) -> list[dict]:
    """4. Slots still free after everything current go to leftovers that scored well (#483):
    Shorts and clips at backfill_min_short or more by Kitsu Score, segments at
    backfill_min_segment or more by their model score (none: left out), from streams no
    older than backfill_max_age_days (0: any age). Best score first, then the newest stream;
    shows take turns with mix_shows. A slot given on an earlier run is kept while it is
    still ahead and the item still qualifies. A segment in a compilation that has a slot, had
    one on the last plan, or may still get one (approved, current, none of its segments
    rejected or gone from review) stays out: the compilation goes on without it. The keys are global ([schedule] only).
    Returns skipped without the ones placed; one still waiting gets "backfill": "no free slot"."""
    floor = {"clip": sc["backfill_min_short"], "short": sc["backfill_min_short"],
             "segment": sc["backfill_min_segment"]}
    oldest = now - timedelta(days=sc["backfill_max_age_days"]) if sc["backfill_max_age_days"] else None
    # A compilation that has or had a slot (it may be up, or only lose it for a run), or may
    # still get one, goes on without the segments it let go: they stay out, or they'd go out
    # twice. One with a segment rejected or gone from review is blocked for good: it holds none.
    known = {it["key"] for it in items} | {s["key"] for s in skipped}
    gone = {s["key"] for s in skipped if s["reason"] == "rejected"}
    live = {it["key"] for it in items if it["kind"] == "compilation" and not it.get("bad")
            and not it.get("over") and current(it, now) and not it.get("segments_gone")
            and not any(k in gone or k not in known for k in it.get("segment_keys", []))}

    def slotted(key: str) -> bool:
        return key in p or key in p.old or key in live
    in_comp = {k for it in items if it["kind"] == "compilation" and slotted(it["key"])
               for k in it.get("segment_keys", [])}
    pool = [it for it in items
            if it["kind"] in floor and it["key"] not in p and it["key"] not in in_comp
            and not any(slotted(c) for c in it.get("compilations", []))
            and not it.get("bad") and leftover(it, now)
            and it.get("backfill_score") is not None and it["backfill_score"] >= floor[it["kind"]]
            and (oldest is None or it["stream_start"] >= oldest)]
    for it in list(pool):
        prev = p.old.get(it["key"])
        if prev and prev["source"] == "backfill" and not reshuffle:
            when = datetime.fromisoformat(prev["publish_at"])
            if when > soonest(it, now, lead) and when >= it["earliest"] and when not in p.taken and fits(when, p.taken, sc):
                p.place(it, when, "backfill")
                pool.remove(it)
    pool.sort(key=lambda it: (-it["backfill_score"], -it["stream_start"].timestamp(), it["key"]))
    queue = {k: [it for it in pool if it["kind"] == k] for k in floor}
    if sc["mix_shows"]:
        queue = {k: take_turns(q) for k, q in queue.items()}
    for when, kind in all_slots:
        if not queue.get(kind) or when <= now or when in p.taken or not fits(when, p.taken, sc):
            continue
        pick = next((it for it in queue[kind] if it["earliest"] <= when and soonest(it, now, lead) < when), None)  # Kick first
        if pick:
            queue[kind].remove(pick)
            p.place(pick, when, "backfill")
    left = {it["key"] for q in queue.values() for it in q}
    out = []
    for s in skipped:
        if s["key"] in p:
            continue
        out.append({**s, "backfill": "no free slot"} if s["key"] in left else s)
    return out


def keep_platforms(p: Placed, platforms: dict, skipped: list[dict]) -> None:
    """Other platforms' records stay on an item that lost its slot (or left review)."""
    for key, plats in platforms.items():
        if key in p:
            continue
        hit = next((s for s in skipped if s["key"] == key), None)
        if not hit:
            skipped.append(hit := {"key": key, "reason": "no longer in review"})
        hit["platforms"] = plats
        up = [name for name, r in plats.items() if r.get("status") == "uploaded"]
        if up:
            print(f"  note: {key} is on {', '.join(up)} but no longer scheduled ({hit['reason']})")


def upcoming(cfg: dict, days: int = 7) -> list[dict]:
    """schedule.json entries releasing in the next `days` days (no replanning)."""
    path: Path = cfg["paths"]["schedule"]
    if not path.exists():
        return []
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    now = datetime.now(tz)
    entries = jsonstate.load(path)["entries"]
    return [e for e in entries
            if now <= datetime.fromisoformat(e["publish_at"]) <= now + timedelta(days=days)]


def entry_line(e: dict, tz: ZoneInfo) -> str:
    t = datetime.fromisoformat(e["publish_at"]).astimezone(tz)
    up = " (uploaded)" if e.get("status") == "uploaded" else ""
    return f"{t:%a %m-%d %H:%M}  {e['kind']:<11} {e['source']:<6} {e['title'][:70]}{up}"


def show(cfg: dict, days: int = 7) -> list[dict]:
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    entries = upcoming(cfg, days)
    print(f"{len(entries)} releases in the next {days} days ({cfg['paths']['schedule']})")
    for e in entries:
        print(f"  {entry_line(e, tz)}")
    return entries


def needs_push(value: str, seen: str | None, last: dict | None, eid: str) -> bool:
    """Whether an item's Scheduled column has to be read and maybe written. seen: the
    column as the last sync read it into review.json (None: never read); last: what an
    earlier push wrote there ({"entity_id", "value", "over": seen at that time})."""
    known = seen  # what the column shows, as far as we know
    if last and last.get("entity_id") == eid and last.get("over") == seen:
        known = last.get("value")  # we wrote it after that sync, and none has run since
    return known is None or known != value


def forget_synced(memo_path: Path, seen: dict[str, str]) -> dict:
    """schedule_kitsu.json without the entries a sync has since read back (the column showed
    what the push wrote): the memo has done its job. Kept, a blank typed in Kitsu later would
    look like the blank from before that push and never be put right (needs_push)."""
    memo = jsonstate.read(memo_path, {})
    synced = [k for k, m in memo.items() if k in seen and seen[k] == (m or {}).get("value")]
    if synced:
        with jsonstate.update(memo_path, {}) as m:
            for k in synced:
                if (m.get(k) or {}).get("value") == seen[k]:
                    del m[k]
        for k in synced:
            del memo[k]
    return memo


def push_to_kitsu(cfg: dict, items: list[dict], placed: dict, tz: ZoneInfo,
                  every: bool = False) -> None:
    """Write each item's slot to its Kitsu "Scheduled" column (blank when unscheduled).
    Only the slots that changed: what the column shows is known from the last sync
    (review.json) or, when a push wrote it after that sync, from schedule_kitsu.json
    (beside schedule.json); an item whose column already shows its slot needs no Kitsu
    call. A value someone typed into the column is put right once a sync has read it.
    every: read every item's column from Kitsu and write the ones that differ."""
    from . import review
    from .config import base, for_stream

    by_entity = {it["entity"]: it for it in items if it["entity"]}
    # Also clear entities that were scheduled before but are no longer eligible.
    streams_dir: Path = cfg["paths"]["streams"]
    seen: dict[str, str] = {}  # item key -> Scheduled as the last sync read it
    for state_path in streams_dir.glob("*/review_state.json"):
        sname = state_path.parent.name
        for key, st in jsonstate.load(state_path).items():
            ent = (ENTITY[st["kind"]], st["entity_id"])
            by_entity.setdefault(ent, {"key": f"{sname}/{key}", "entity": ent})
        for key, r in jsonstate.read(state_path.with_name("review.json"), {}).items():
            if "Scheduled" in (r.get("fields") or {}):
                seen[f"{sname}/{key}"] = r["fields"]["Scheduled"] or ""
    memo_path = cfg["paths"]["schedule"].with_name("schedule_kitsu.json")
    memo = forget_synced(memo_path, seen)
    todo = []
    for (etype, eid), it in by_entity.items():
        e = placed.get(it["key"])
        value = (f"{datetime.fromisoformat(e['publish_at']).astimezone(tz):%Y-%m-%d %H:%M}"
                 if e else "")
        if every or needs_push(value, seen.get(it["key"]), memo.get(it["key"]), eid):
            todo.append((etype, eid, it["key"], value))
    if not todo:
        return
    gazu = review.connect(base(cfg)["review"])
    # Column ids differ per Kitsu production, and each show has its own production.
    fmaps: dict[str, dict] = {}

    def fmap_of(stream: str) -> dict:
        name = review.project_name(for_stream(cfg, streams_dir / stream))
        if name not in fmaps:
            fmaps[name] = review.column_fields(gazu, gazu.project.get_project_by_name(name))
        return fmaps[name]

    done: dict[str, dict] = {}  # what the column now shows, for the next run
    wrote = 0
    try:
        for etype, eid, key, value in todo:
            field = fmap_of(split_key(key)[0]).get((etype, "Scheduled"))
            if not field:
                continue
            if (review.entity_data(gazu, etype, eid).get(field) or "") != value:
                review.write_data(gazu, etype, eid, {field: value})
                wrote += 1
            done[key] = {"entity_id": eid, "value": value, "over": seen.get(key)}
    finally:
        if done:  # kept even when a call failed part way, so those aren't read again
            keys = {it["key"] for it in by_entity.values()}
            with jsonstate.update(memo_path, {}) as m:
                m.update(done)
                for k in [k for k in m if k not in keys]:  # no longer in review
                    del m[k]
        print(f"Kitsu Scheduled: {wrote} written, {len(done)} read, "
              f"{len(by_entity) - len(todo)} unchanged since the last sync or push")

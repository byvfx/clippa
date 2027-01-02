"""`clippa story plan|cut` (#84, phase 2): a story's moments -> one video, through review.

Usage:
    clippa [--show <key>] story plan <slug> [--force]   the edit -> streams/story-<slug>/story.json
    clippa story cut <slug> [--force] [--no-review]     the video, meta, thumbs, the Kitsu card

`plan` ([story] edit_model, Sonnet; ~$0.03) reads the dossier's summary, timeline, conflicts and
angles and the moments (phase 1), and writes the edit: title, topic, summary, description, and
the moments in the order things happened with a chapter title each. With the v2 prompt
([story] edit_prompt_version) it also writes the narration for someone who knows nothing of
the story: `tldr`, the short version read first; a `lead_in` per part, read before its clip
(the date, what you're about to see, who is talking); and `close`, where it stands. Code bounds each part around its quote (receipts'
clip_bounds: [story] lead_s / tail_s / max_clip_s, snapped to sentence edges), drops a part
that repeats an earlier part's words (a re-upload, a stream playing the video), merges two
that overlap in one video, and stops the edit at [story] max_minutes: the parts left out stay
in story.json with `use: false` and a note. The story is a stream of its own,
paths.streams/story-<slug>/: meta.json says kind "story" and the show's Kick channel, so
config.for_stream finds the show (`--show`, else [story] show, else the only one).

story.json is the edit, by hand: set a part's `use`, reorder parts, trim `start` / `end`
(seconds in its source video), rewrite a `chapter`, the `channel` on its lower third, the
title or the description. `plan` again keeps the old one as story.<time>.json.

`cut` takes each used part from its source (our own streams from their source video on the
share; YouTube, Kick VODs and Odysee by section with yt-dlp, cached in work/ by item and
range, so a trim downloads again), re-encodes it to 1920x1080 30 fps with the channel and date
on a lower third and the corner bug, bleeps it from its item's words (receipts' renderer and
[receipts] settings), and joins them into segments/s00_<slug>.mp4: one segment, with a
chapter per part in its sidecar, and the parts' words on the video's own timeline in
words.jsonl for the captions. With [story] narrate, each narration line is a card (receipts'
still: the header, the line, the bug) read by the story's narrator ([story] voice_id through
ElevenLabs, each read cached in vo/ by its words and voice; no voice: silent cards that stay up
long enough to read at [story] read_wpm); its words go into words.jsonl spread over the read. Then meta (the sidecar's chapters, [story] credit and a source
line per part), thumbs and the Kitsu card, as a pre-show's. Approved, it goes out as soon as
possible ([story] publish = "asap"). A part is rendered again when its bounds or its lower
third change, meta when the edit's text, chapters or video change, and the cover whenever the
video does; each is marked done (story_state.json) only once it ran (--force redoes them all).
A source struck in dossier.json keeps its moments out of the plan.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import atomic, jsonstate, kick, media, ytdl
from .archive import item_dir, load_catalog, subject_dir
from .errors import ClipperError
from .story import PLATFORMS

PREFIX = "story-"
PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "topic", "summary", "description", "figures", "parts"],
    "properties": {
        "title": {"type": "string"}, "topic": {"type": "string"}, "summary": {"type": "string"},
        "description": {"type": "string"}, "figures": {"type": "array", "items": {"type": "string"}},
        "parts": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["moment", "chapter", "why"],
            "properties": {"moment": {"type": "string"}, "chapter": {"type": "string"}, "why": {"type": "string"}}}},
    },
}
# v2 and on (narrated): the short version first, a lead_in read before each part, a close at the end
NARRATED_SCHEMA = copy.deepcopy(PLAN_SCHEMA)
NARRATED_SCHEMA["required"] += ["tldr", "close"]
NARRATED_SCHEMA["properties"].update(tldr={"type": "string"}, close={"type": "string"})
NARRATED_SCHEMA["properties"]["parts"]["items"]["required"].append("lead_in")
NARRATED_SCHEMA["properties"]["parts"]["items"]["properties"]["lead_in"] = {"type": "string"}
REPEAT = 0.7     # a part whose quote shares this much of an earlier part's words repeats it
CHAPTER_MIN_S = 10  # YouTube's shortest chapter


def stream_dir(cfg: dict, slug: str) -> Path:
    return Path(cfg["paths"]["streams"]) / f"{PREFIX}{slug}"


def is_story(sdir: Path) -> bool:
    return sdir.name.startswith(PREFIX)


def pick_show(cfg: dict, before: str = "") -> str:
    """--show, else the show the story was planned under before, else [story] show, else the only one."""
    key = cfg["show"]["key"] or before or cfg["story"]["show"]
    if not key and len(cfg["shows"]) == 1:
        key = next(iter(cfg["shows"]))
    if not key:
        raise ClipperError(f"which show does the story go out under? clippa --show <key> story plan ..., "
                           f"or [story] show ({', '.join(cfg['shows'])})")
    if key not in cfg["shows"]:
        raise ClipperError(f"no [shows.{key}]; shows: {', '.join(cfg['shows'])}")
    return key


# ---------- plan ----------

def words_of(text: str) -> set[str]:
    from .receipts import tokens

    return set(tokens(text))


def repeats(quote: str, kept: list[dict]) -> dict | None:
    """The kept part whose quote this one mostly repeats (the same words in another video)."""
    q = words_of(quote)
    for p in kept:
        k = words_of(p["quote"])
        if len(q) >= 6 and len(k) >= 6 and len(q & k) / min(len(q), len(k)) >= REPEAT:
            return p
    return None


def shape(parts: list[dict], max_s: float) -> list[dict]:
    """Code's pass over the model's order: a repeat or a part past max_s gets use = false and a
    note; a part overlapping the one before it in the same video is merged into it."""
    kept: list[dict] = []
    total = 0.0
    for p in parts:
        prev = kept[-1] if kept else None
        overlap = bool(prev) and (prev["subject"], prev["item"]) == (p["subject"], p["item"]) \
            and p["start"] < prev["end"] and prev["start"] < p["end"]
        merged = (max(prev["end"], p["end"]) - min(prev["start"], p["start"])) if overlap else 0.0
        if overlap and total - (prev["end"] - prev["start"]) + merged > max_s:
            p.update(use=False, note="past [story] max_minutes")
        elif overlap:
            total -= prev["end"] - prev["start"]
            prev["start"], prev["end"] = min(prev["start"], p["start"]), max(prev["end"], p["end"])
            prev["moments"] += p["moments"]
            prev["quote"] += " ... " + p["quote"]
            total += prev["end"] - prev["start"]
            p.update(use=False, note=f"merged into {prev['id']}")
        elif rep := repeats(p["quote"], kept):
            p.update(use=False, note=f"repeats {rep['id']} ({rep['channel']})")
        elif total + p["end"] - p["start"] > max_s:
            p.update(use=False, note="past [story] max_minutes")
        else:
            kept.append(p)
            total += p["end"] - p["start"]
    return parts


def plan(cfg: dict, slug: str, force: bool = False, claude=None) -> dict:
    from . import story
    from .config import for_show
    from .llm import Budget, Claude, preflight
    from .prompts import Prompts
    from .receipts import clip_bounds

    sdir = stream_dir(cfg, slug)
    if (sdir / "story.json").exists() and not force:
        data = jsonstate.load(sdir / "story.json")
        print(f"{sdir / 'story.json'} (already planned; --force plans again)")
        print_plan(data)
        return data
    b, d = story.load_brief(cfg, slug), story.story_dir(cfg, slug)
    key = pick_show(cfg, (jsonstate.read(sdir / "meta.json", {}) or {}).get("show", ""))
    shc = for_show(cfg, key)
    sc = shc["story"]
    moments = (jsonstate.read(d / "moments.json", {}) or {}).get("moments", [])
    if not moments:
        raise ClipperError(f"story {slug}: no moments yet (clippa story run {slug})")
    dj = jsonstate.read(d / "dossier.json", {}) or {}
    dossier = dj.get("dossier") or {}
    cats: dict[str, dict] = {}

    def item_of(m: dict) -> dict:
        if m["subject"] not in cats:
            cats[m["subject"]] = load_catalog(subject_dir(cfg, m["subject"]))
        return cats[m["subject"]].get(m["item"]) or {"id": m["item"]}

    # a source struck in dossier.json is out of the edit too: its moments aren't offered
    # (and one struck before, no longer listed: dossier.json's own `struck` list keeps it)
    listed = {x["key"]: bool(x.get("struck")) for x in dj.get("sources", []) if x.get("key")}
    struck = {k for k, v in listed.items() if v} | {k for k in dj.get("struck", []) if k not in listed}
    kept = [m for m in moments if item_of(m).get("key") not in struck]
    if len(kept) < len(moments):
        print(f"  {len(moments) - len(kept)} moments left out: their source is struck in dossier.json")
    # ... and so is a timeline or conflict line that only struck sources and their moments back
    gone = ({x["id"] for x in dj.get("sources", []) if x.get("struck") and x.get("id")}
            | {m["id"] for m in moments} - {m["id"] for m in kept})

    def backed(x: dict) -> bool:
        return not x.get("cites") or any(c not in gone for c in x["cites"])

    moments = kept
    if not moments:
        raise ClipperError(f"story {slug}: every moment's source is struck in dossier.json")
    if claude is None:
        claude = Claude(cfg)
        preflight(claude, sc["edit_model"])
    prompts = Prompts(shc)   # the show's own house style, however the show was picked
    narrated = prompts.version_of("story_edit") != "v1"
    show_name = shc["meta"]["show_name"] or key
    ms = "\n".join(f"{m['id']} | {m['role']}, {m['fit']} | {m['date'] or 'undated'} | {m['channel'] or '?'}"
                   f"{f' (our show, {show_name})' if m['ours'] else ''} | {m['title']}\n    \"{m['quote']}\"\n"
                   f"    {m['why']}" for m in moments)
    angles = "\n".join(f"- {a['angle']} ({', '.join(a['moments'])})" for a in dossier.get("angles", []))
    # the narration may only say what the dossier shows: its dated timeline and the two sides
    timeline = "\n".join(f"- {x['date'] or 'undated'} [{x['status']}] {x['what']}"
                         for x in dossier.get("timeline", []) if backed(x))
    conflicts = "\n".join(f"- {x['what']}" for x in dossier.get("conflicts", []) if backed(x))
    told = (f"Timeline:\n{timeline or '(none)'}\n\nConflicts:\n{conflicts or '(none)'}\n\n") if narrated else ""
    user = (f"Story: {b['brief']}\nShow: {show_name}\n\nSummary: {dossier.get('summary') or '(no dossier)'}\n\n"
            f"{told}Angles:\n{angles or '(none)'}\n\n<moments>\n{ms}\n</moments>")
    budget = Budget(sc["budget_usd"], claude, spent_before=claude.cost)
    out = story.ask(cfg, claude, budget, sc["edit_model"], sc["edit_effort"],
                    prompts.get("story_edit", max_minutes=f"{sc['max_minutes']:g}",
                                part_s=f"{(sc['lead_s'] + sc['tail_s'] + 15):.0f}-{sc['max_clip_s']}"),
                    user, NARRATED_SCHEMA if narrated else PLAN_SCHEMA, 3000 if narrated else 2000)
    if out is None:
        raise ClipperError("the edit model declined to plan one")
    by_id, parts = {m["id"]: m for m in moments}, []
    for x in out["parts"]:
        m = by_id.get(x["moment"])
        if not m:
            print(f"  skip {x['moment']}: not a moment id")
            continue
        it = item_of(m)
        idir = part_dir(cfg, {"id": m["id"], "ours": m["ours"],   # a stream's dir may be another machine's
                              "dir": str(item_dir(subject_dir(cfg, m["subject"]), it))})
        a, z, found = clip_bounds(idir, m["t"], m["quote"], sc)
        parts.append({"id": f"P{len(parts) + 1:02d}", "use": True, "moments": [m["id"]], "chapter": x["chapter"],
                      "subject": m["subject"], "item": m["item"], "dir": stored_dir(cfg, idir, m["ours"]), "source": m["source"],
                      "url": it.get("m3u8") or m["url"], "page": m["page"] or m["url"], "ours": m["ours"],
                      # a Kick VOD with no address stored: what `fetch` asks Kick for it by
                      **({} if it.get("m3u8") else {k: it[k] for k in ("channel_id", "started_at") if it.get(k)}),
                      "channel": label(shc, m), "date": m["date"], "title": m["title"], "role": m["role"],
                      "start": a, "end": z, "found": found, "quote": m["quote"],
                      "lead_in": x.get("lead_in", "").strip(), "why": x["why"], "note": ""})
    shape(parts, sc["max_minutes"] * 60)
    if not any(p["use"] for p in parts):
        raise ClipperError("the edit has no parts (the model's picks weren't moments)")
    data = {"slug": slug, "brief": b["brief"], "show": key, "title": out["title"].strip(),
            "topic": out["topic"].strip(), "summary": out["summary"].strip(),
            "description": out["description"].strip(), "figures": out["figures"],
            "tldr": out.get("tldr", "").strip(), "close": out.get("close", "").strip(), "parts": parts,
            "model": sc["edit_model"], "prompt_version": prompts.version_of("story_edit"),
            "planned_at": datetime.now(UTC).isoformat(timespec="seconds"), "usd": round(claude.cost, 4)}
    sdir.mkdir(parents=True, exist_ok=True)
    if (sdir / "story.json").exists():
        atomic.replace(sdir / "story.json", sdir / f"story.{datetime.now():%Y%m%d-%H%M%S}.json")
    jsonstate.write(sdir / "story.json", data)
    write_meta(sdir, shc, key, data)
    print_plan(data)
    print(f"{sdir / 'story.json'}; ${claude.cost:.3f}. Edit it, then: clippa story cut {slug}")
    return data


def _root(cfg: dict, ours: bool) -> tuple[str, Path]:
    key = "streams" if ours else "archive"
    return key, Path(cfg["paths"][key])


def moved_dir(stored: str, root: Path, depth: int) -> Path | None:
    """#544: a folder stored as `stored` (relative to root, or absolute on any machine, a
    Windows one included) as it is here, or None. An absolute path that isn't here is looked
    for under root: by what follows root's own name in it (`archive`, `streams`), else by
    its last `depth` parts (a story's archive item is <subject>/<item>, a stream <id>)."""
    s = str(stored)
    if not s:
        return None
    windows = "\\" in s or re.match(r"^[A-Za-z]:", s) is not None
    pure = PureWindowsPath(s) if windows else PurePosixPath(s)
    if not pure.root and not pure.drive:   # relative; a rooted \data\... (a NAS path on Windows) is looked for below
        d = root.joinpath(*pure.parts)
        return d if d.is_dir() else None
    if Path(s).is_dir():
        return Path(s)
    parts = [x for x in pure.parts if x not in (pure.anchor, "/", "\\")]
    tries = []
    if root.name in parts:
        tries.append(parts[len(parts) - parts[::-1].index(root.name):])
    tries.append(parts[-depth:])
    for tail in tries:
        if tail and (root.joinpath(*tail)).is_dir():
            return root.joinpath(*tail)
    return None


def part_dir(cfg: dict, p: dict) -> Path:
    """Where a story part's transcript (and, for one of our streams, its source) is on this
    machine (#544): `dir` is relative to [paths] streams for our own stream, else to [paths]
    archive; a story made before that keeps an absolute path, maybe another machine's."""
    key, root = _root(cfg, bool(p.get("ours")))
    d = moved_dir(p.get("dir") or "", root, 1 if p.get("ours") else 2)
    if d is None:
        raise ClipperError(f"{p.get('id') or 'a part'}: its folder {p.get('dir')!r} isn't here, "
                           f"nor under {root} ([paths] {key})")
    return d


def stored_dir(cfg: dict, d: Path, ours: bool) -> str:
    """A part's folder as story.json keeps it (#544): relative to its root, so a story made on
    one machine cuts on another; absolute when it lies outside the root."""
    root = _root(cfg, ours)[1]
    for a, b in ((d, root), (d.resolve(), root.resolve())):
        try:
            return a.relative_to(b).as_posix()
        except ValueError:
            continue
    return str(d)


def label(shc: dict, m: dict) -> str:
    """The lower third's channel: our own show by its name, not its Kick slug; "?" for a
    site's name (`cut` fills it in from yt-dlp)."""
    if m["ours"]:
        from .config import for_show, show_of_channel

        key = show_of_channel(shc, m["channel"])
        if key:
            return for_show(shc, key)["meta"]["show_name"] or m["channel"]
    return "?" if (m["channel"] or "").lower() in PLATFORMS else m["channel"]


def write_meta(sdir: Path, shc: dict, key: str, data: dict, **extra) -> dict:
    """meta.json: a stream of its own, kind "story", on the show's Kick channel. started_at is
    the first cut's (it dates the Kitsu episode and opens the schedule)."""
    old = jsonstate.read(sdir / "meta.json", {}) or {}
    meta = {"stream_id": sdir.name, "kind": "story", "source": "story", "story": data["slug"], "show": key,
            "channel": shc["show"]["channel"], "title": data["title"], "url": "",
            "started_at": old.get("started_at") or datetime.now(UTC).isoformat(timespec="seconds"),
            "duration_s": old.get("duration_s") or 0.0, "sources": old.get("sources", []), **extra}
    jsonstate.write(sdir / "meta.json", meta)
    return meta


def print_plan(data: dict) -> None:
    from .timefmt import clock

    used = [p for p in data["parts"] if p["use"]]
    total = sum(p["end"] - p["start"] for p in used)
    print(f"{data['title']}  ({len(used)} parts, {clock(total)} of clips)")
    if data.get("tldr"):
        print(f"  short version: {data['tldr']}")
    for p in data["parts"]:
        mark = " " if p["use"] else "-"
        print(f" {mark}{p['id']} {'+'.join(p['moments'])} {p['date'] or 'undated'} {p['channel']}: "
              f"{clock(p['start'])}-{clock(p['end'])} ({p['end'] - p['start']:.0f} s) {p['chapter']}"
              + ("" if p["found"] else " [quote not found: the window]")
              + (f"  [{p['note']}]" if p["note"] else ""))
        if p.get("lead_in"):
            print(f"      narrator: {p['lead_in']}")
        print(f"      \"{p['quote'][:110]}\"")
    if data.get("close"):
        print(f"  close: {data['close']}")


# ---------- cut ----------

def load_plan(cfg: dict, slug: str) -> tuple[Path, dict]:
    sdir = stream_dir(cfg, slug)
    data = jsonstate.read(sdir / "story.json", None)
    if not data:
        raise ClipperError(f"story {slug}: no edit yet (clippa story plan {slug})")
    return sdir, data


def fetch(cfg: dict, p: dict, dst: Path) -> str:
    """A part's section of a video we don't have, by yt-dlp, start to end. Returns the
    uploader yt-dlp saw ("" when it didn't say), kept beside the section."""
    seen = dst.with_name(dst.name.removesuffix(".src.mp4") + ".channel.txt")
    if dst.exists():
        return channel_seen(seen)
    fmt = {"youtube": cfg["receipts"]["format"], "kick": cfg["story"]["kick_format"],
           "odysee": cfg["story"]["odysee_format"]}.get(p["source"])
    if not fmt:
        raise ClipperError(f"{p['id']}: can't download from {p['source']} ({p['url']})")
    args = ["--download-sections", f"*{p['start']:.2f}-{p['end']:.2f}", "--force-keyframes-at-cuts",
            "-f", fmt, "--merge-output-format", "mp4", "--no-playlist",
            "--print-to-file", "%(channel,uploader|)s", str(seen)]
    if p["source"] == "kick":
        args += ["--referer", "https://kick.com/", "--hls-use-mpegts"]
    url = p["url"]
    if p["source"] == "odysee" and url.startswith("lbry://"):
        url = p["page"]
    if p.get("channel_id"):  # yt-dlp can't read a Kick VOD page
        url = kick.vod_address(p["id"], p["channel_id"], p["started_at"], cfg)
    retry = ytdl.AGE + ytdl.BOT if cfg["story"]["youtube_bot_retry"] else ytdl.AGE
    with ytdl.saving(dst) as tmp:
        res, _ = ytdl.run_retrying(cfg, *args, "-o", str(tmp), url, retry_on=retry)
        if res.returncode or not tmp.exists():
            raise ClipperError(f"{p['id']} yt-dlp: {ytdl.last_error(res)}")
    return channel_seen(seen)


def channel_seen(seen: Path) -> str:
    """The last line: --print-to-file adds one for each try."""
    return (seen.read_text(encoding="utf-8").strip().splitlines() or [""])[-1] if seen.exists() else ""


def part_words(cfg: dict, p: dict, at: float, seg0: int) -> tuple[list[dict], int]:
    """The part's words moved onto the video's timeline (at = where it starts there), each
    transcript segment renumbered after seg0 so lines never run across two parts."""
    lines = (part_dir(cfg, p) / "words.jsonl").read_text(encoding="utf-8").splitlines()
    out, segs = [], {}
    for w in map(json.loads, lines):
        if w["start"] < p["start"] or w["end"] > p["end"]:
            continue
        n = segs.setdefault(w.get("seg"), seg0 + len(segs))
        out.append({"word": w["word"], "start": round(w["start"] - p["start"] + at, 3),
                    "end": round(w["end"] - p["start"] + at, 3), "score": w.get("score"), "speaker": None,
                    "seg": n})
    return out, seg0 + len(segs)


def chapters_of(parts: list[dict], starts: list[float], total: float) -> list[dict]:
    """A chapter per part, the first at 0, none shorter than YouTube's 10 s (the last one
    included: a short last part folds into the one before); fewer than three is none at all."""
    out: list[dict] = []
    for p, t in zip(parts, starts):
        if out and t - out[-1]["t"] < CHAPTER_MIN_S:
            continue
        out.append({"t": round(t, 1), "title": p["chapter"]})
    if len(out) > 1 and total - out[-1]["t"] < CHAPTER_MIN_S:
        out.pop()
    return out if len(out) >= 3 else []


def source_link(p: dict) -> str:
    """Where the part is in its source: YouTube at the second (our pre-shows too); our own Kick
    streams have no VOD to link, so their channel."""
    from .archive_index import link

    url = p["page"] or p["url"]
    if "youtube.com/watch" in url:
        return link(url, "youtube", p["start"])
    return url if p["ours"] else link(url, p["source"], p["start"])


def source_line(p: dict, t: float) -> dict:
    return {"t": round(t, 1), "channel": p["channel"], "date": p["date"] or "", "title": p["title"],
            "link": source_link(p)}


def loud(lufs: float) -> list:
    """The loudness entry of a cut's signature and of its parts' file names: a cut made before
    [story] lufs existed has none, so it is rendered again at the story's loudness."""
    return ["lufs", lufs]


def bleep_mark(bleeper) -> list:
    """What the parts are bleeped with, for the cut's signature and the parts' file names (with
    loud()): bleeping turned on, off or given other words renders the parts again. Nothing
    while it is off, so cuts made before this was kept are kept."""
    return ["bleep", bleeper.mode, bleeper.rx.pattern] if bleeper.on else []


def signature(data: dict, used: list[dict], seq: list[dict] | None = None, nc: dict | None = None,
              timing: list | None = None, lufs: list | None = None) -> list:
    sig = [[p["item"], p["start"], p["end"], p["channel"], p["date"], p["title"]] for p in used]
    cards = [[x["card"], x["header"], x.get("title", ""), x["text"]] for x in seq or [] if "card" in x]
    if cards:  # the narration: its words, where the cards sit, the voice reading them, how long they stay up
        sig.append(["narration", [x.get("card") or x["part"]["id"] for x in seq or []], cards,
                    nc and [nc["voice_id"], nc["tts_model"], nc["tts_settings"]], timing])
    if lufs:
        sig.append(lufs)
    return sig


# ---------- narration ----------

def narrator(cfg: dict) -> dict | None:
    """[narrate]'s key, tts_model and format with the story's own voice and voice_settings;
    None without a [story] voice_id (the cards are silent)."""
    from . import narrate

    sc = cfg["story"]
    if not sc["voice_id"]:
        return None
    return {**narrate.settings(cfg), "voice_id": sc["voice_id"], "tts_settings": sc["tts_settings"]}


def sequence(data: dict, used: list[dict], narrate: bool) -> list[dict]:
    """The video in order: the short version, each part after its lead-in card, where it
    stands; the clips alone when narration is off or the edit has none (a v1 plan)."""
    if not narrate:
        return [{"part": p} for p in used]
    out = []
    if data.get("tldr"):
        out.append({"card": "tldr", "header": "THE SHORT VERSION", "title": data["title"], "text": data["tldr"],
                    "chapter": "The short version"})
    for p in used:
        if p.get("lead_in"):
            out.append({"card": f"{p['id']}_lead", "header": p["chapter"].upper(), "text": p["lead_in"],
                        "chapter": p["chapter"]})
        out.append({"part": p})
    if data.get("close"):
        out.append({"card": "close", "header": "WHERE IT STANDS", "text": data["close"],
                    "chapter": "Where it stands"})
    return out


def card_lines(fonts: tuple[Path, Path], c: dict) -> list[tuple]:
    """A card's lines for receipts.still, (font, size, color, y, text): the header, the title on
    the short version, the narration, wrapped and the whole block centred on the frame."""
    import textwrap

    from .receipts import H

    big, small = fonts
    blocks = [(big, 64, "0xFFD400", c["header"], 40)]
    if c.get("title"):
        blocks.append((big, 80, "white", c["title"], 36))
    blocks.append((small, 46, "0xEEEEEE", c["text"], 62))
    wrapped = [(f, size, color, textwrap.wrap(text, width) or [""]) for f, size, color, text, width in blocks]
    gap, spacing = 44, 14
    y = (H - sum(len(ls) * (size + spacing) - spacing for _, size, _, ls in wrapped) - gap * (len(wrapped) - 1)) // 2
    out = []
    for f, size, color, ls in wrapped:
        out.append((f, size, color, max(y, 40), "\n".join(ls)))
        y += len(ls) * (size + spacing) - spacing + gap
    return out


def reading_s(c: dict, wpm: float) -> float:
    """How long a silent card stays up: its words at wpm, and a second to look up."""
    return len(f"{c.get('title', '')} {c['text']}".split()) * 60 / wpm + 1.0


def read_words(text: str, at: float, dur: float, seg0: int) -> tuple[list[dict], int]:
    """A read's words on the video's timeline for the captions, spread over the read by their
    letters (the read comes without word timings), a caption segment per sentence."""
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]
    ws = [(w, n) for n, s in enumerate(sentences) for w in s.split()]
    letters = sum(len(w) + 1 for w, _ in ws) or 1
    out, t = [], at
    for w, n in ws:
        d = dur * (len(w) + 1) / letters
        out.append({"word": w, "start": round(t, 3), "end": round(t + d, 3), "score": None, "speaker": None,
                    "seg": seg0 + n})
        t += d
    return out, seg0 + len(sentences)


def part_file(work: Path, p: dict, lufs: list | None = None) -> Path:
    """A part's render, named by its bounds, its lower third's text and (loud()) its loudness: a changed channel, date, title or loudness renders
    it again, and a part rendered at another loudness is never joined into this cut."""
    h = hashlib.sha1(json.dumps([p["channel"], p["date"], p["title"], *(lufs or [])]).encode()).hexdigest()[:8]
    return work / f"{p['id']}_{p['item']}_{p['start']:.2f}-{p['end']:.2f}_{h}.mp4"


def retire(sdir: Path, keep: str) -> None:
    """An older s00 (a story planned before under another name) leaves segments/ and its
    draft: meta, thumbs and review read every sidecar there."""
    for d in (sdir / "segments", sdir / "metadata" / "segments"):
        for f in d.glob("s00_*"):
            if f.stem.split(".")[0] != keep and not atomic.is_temp(f.name):
                f.unlink()


def cut(cfg: dict, slug: str, force: bool = False, review: bool = True) -> Path:  # noqa: C901
    from . import meta as meta_stage
    from . import notify as discord_notify
    from . import thumbs
    from .bleep import Bleeper
    from .config import for_show, for_stream
    from .cut import write_sidecar
    from .narrate import read
    from .receipts import clip, first_font, join, still
    from .segments import slug as file_slug
    from .timefmt import clock

    sdir, data = load_plan(cfg, slug)
    if bad := check_parts(data):
        raise ClipperError(f"story.json: {'; '.join(bad)}")
    cfg = for_stream(cfg, sdir)
    sc = cfg["story"]
    cfg = {**cfg, "receipts": {**cfg["receipts"], "lufs": sc["lufs"]}}   # receipts' renderer, the story's loudness
    rc = cfg["receipts"]
    used = [p for p in data["parts"] if p["use"]]
    if not used:
        raise ClipperError(f"story {slug}: no part has use = true in story.json")
    seq = sequence(data, used, sc["narrate"])
    bleeper = Bleeper(cfg["bleep"])
    # a read can't be bleeped the way a clip is: a narration line with a listed word is rewritten by hand
    if bleeper.on and (bad := [x["card"] for x in seq if "card" in x and bleeper.mask(x["text"]) != x["text"]]):
        raise ClipperError(f"story.json: the narration of {', '.join(bad)} has a word [bleep] lists; "
                           "rewrite it (tldr, the part's lead_in or close) and cut again")
    nc = narrator(cfg) if any("card" in x for x in seq) else None
    timing = [rc["card_s"], rc["vo_pad_s"], sc["read_wpm"], bleeper.rx and bleeper.rx.pattern]   # and what cards mask
    lufs = loud(sc["lufs"]) + bleep_mark(bleeper)   # #17: in the parts' names and the signature
    sig = signature(data, used, seq, nc, timing, lufs)
    work = sdir / "work"
    work.mkdir(parents=True, exist_ok=True)
    (sdir / "segments").mkdir(exist_ok=True)
    final = sdir / "segments" / f"s00_{file_slug(slug)}.mp4"   # one name, whatever the topic
    retire(sdir, final.stem)
    old = jsonstate.read(final.with_suffix(".json"), {}) or {}
    # every piece still on disk too: a part renamed by hand (its id is in its file's name, not
    # the signature) has no render under its new name, so the cut is made again
    pieces = [work / f"{x['card']}.mp4" if "card" in x else part_file(work, x["part"], lufs) for x in seq]
    same = final.exists() and old.get("signature") == sig and not force and all(f.exists() for f in pieces)
    bleeps = jsonstate.read(work / "bleeps.json", {}) or {}   # by part render, kept or new
    if same:
        print(f"{final.name}: the edit is unchanged, video kept (--force re-cuts)")
    else:
        fonts = (first_font(rc["fonts"]), first_font(rc["text_fonts"]))
        bug = rc["bug"] or cfg["scoring"]["channel_name"]
        rendered = []
        for x in seq:
            if "card" in x:  # narration: read by the story's narrator (cached by its words), or silent
                print(f"{x['card']}: {x['text'][:80]}", flush=True)
                vo = read(nc, x["text"], sdir / "vo") if nc else None
                dst = work / f"{x['card']}.mp4"
                shown = {**x, "header": bleeper.mask(x["header"]), "title": bleeper.mask(x.get("title", ""))}
                still(card_lines(fonts, shown), rc, bug, dst, vo,
                      min_s=0.0 if vo else reading_s(x, sc["read_wpm"]), extra=":text_align=C")
                rendered.append(dst)
                continue
            p = x["part"]
            print(f"{p['id']} {p['date'] or 'undated'} {p['channel']} {clock(p['start'])}-{clock(p['end'])}",
                  flush=True)
            src = work / f"{p['item']}_{p['start']:.2f}-{p['end']:.2f}.src.mp4"
            if not p["ours"]:
                seen = fetch(cfg, p, src)
                if seen and p["channel"].lower() in PLATFORMS | {"?"}:  # the search's "YouTube"
                    print(f"  channel: {p['channel']} -> {seen} (kept in story.json)")
                    for q in data["parts"]:
                        if q["item"] == p["item"] and q["channel"].lower() in PLATFORMS | {"?"}:
                            q["channel"] = seen
                    jsonstate.write(sdir / "story.json", data)
            dst = part_file(work, p, lufs)
            if force or not dst.exists():
                pdir = part_dir(cfg, p)
                # rendered beside it and moved into place whole: a failed encode leaves no
                # partial part that the next cut would take as rendered (#9)
                with atomic.replacing(dst, ".mp4") as tmp:
                    if p["ours"]:  # our own stream: its source video on the share, read from start
                        bleeps[dst.name] = clip(cfg, pdir, p, media.source_file(pdir), fonts,
                                                bug, bleeper, tmp, label="", seek=True)
                    else:
                        bleeps[dst.name] = clip(cfg, pdir, p, src, fonts, bug, bleeper, tmp, label="")
                jsonstate.write(work / "bleeps.json", bleeps)
            rendered.append(dst)
        with atomic.replacing(final, ".mp4") as joined:   # #9: the old video stays until the new one is whole
            join(rendered, joined)
        sig = signature(data, used, seq, nc, timing, lufs)   # with the channels yt-dlp filled in, so the next cut matches
    # where each piece starts in the video, from the rendered pieces' own lengths; a chapter
    # starts at each card, and at each part not set up by a card of its own
    starts, marks, words, seg0, t = [], [], [], 0, 0.0
    for n, x in enumerate(seq):
        f = work / f"{x['card']}.mp4" if "card" in x else part_file(work, x["part"], lufs)
        dur = media.duration(f)
        if "card" in x:
            marks.append((x, t))
            if nc:   # over the read itself (cached, not paid again), not the card's pad or card_s floor
                w, seg0 = read_words(x["text"], t, min(media.duration(read(nc, x["text"], sdir / "vo")), dur), seg0)
                words += w
        else:
            p = x["part"]
            starts.append(t)
            if not (n and seq[n - 1].get("card") == f"{p['id']}_lead"):
                marks.append((p, t))
            w, seg0 = part_words(cfg, p, t, seg0)
            words += w
        t += dur
    (sdir / "words.jsonl").write_text("".join(json.dumps(w) + "\n" for w in words), encoding="utf-8")
    seg = {"id": "s00", "kind": "commentary", "story": True, "title": data["title"], "topic": data["topic"],
           "summary": data["summary"], "description": data["description"], "figures": data["figures"],
           "source_share": "most", "standalone": True, "start_s": 0.0, "end_s": round(t, 3),
           "duration_s": round(t, 1), "file": final.name, "cut": True, "skip_reasons": [],
           "chapters": chapters_of([m for m, _ in marks], [at for _, at in marks], t),
           "bleeps": sum(bleeps.get(part_file(work, p, lufs).name, 0) for p in used),
           "signature": sig}
    write_sidecar(final, seg)
    jsonstate.write(sdir / "segments.json", {"stream_id": sdir.name, "story": slug, "gaps": [],
                                             "segments": [{k: v for k, v in seg.items() if k != "signature"}],
                                             "compilations": []})
    write_meta(sdir, for_show(cfg, data["show"]), data["show"], data, duration_s=round(t, 1),
               sources=[source_line(p, at) for p, at in zip(used, starts)])
    cards = sum("card" in x for x in seq)
    print(f"{final} ({clock(t)}, {len(used)} parts"
          + (f", {cards} narration cards{'' if nc else ' (silent: no [story] voice_id)'}" if cards else "")
          + f", {seg['bleeps']} bleeped)")
    if not review:
        print(f"--no-review: meta, thumbs and Kitsu not run (clippa story cut {slug} again to do them)")
        decided = {k: r.get("decision") for k, r in (jsonstate.read_or(sdir / "review.json", {}) or {}).items()
                   if r.get("decision") not in (None, "pending")}
        if decided:   # Kitsu (the record) still has its decision on the cut before this one
            print(f"warning: {slug} is in review ({', '.join(f'{k} {d}' for k, d in decided.items())}), "
                  f"and that decision was made on the earlier cut: an approval would schedule this "
                  f"one unseen. Run clippa story cut {slug} without --no-review to send it for review")
        return final
    # each stage is marked done for this edit only once it has run, so --no-review or a failure
    # leaves it to do next time; thumbs are picked again whenever the video changed
    video = seg["signature"]
    text = [video, *(seg[k] for k in ("title", "description", "summary", "figures", "chapters"))]
    done = jsonstate.read(sdir / "story_state.json", {}) or {}
    meta_stage.run(sdir, cfg, missing=not force and done.get("meta") == text)
    done["meta"] = text
    jsonstate.write(sdir / "story_state.json", done)
    fresh = not force and done.get("thumbs") == video
    thumbs.run(sdir, cfg, force=not fresh, missing=fresh)
    done["thumbs"] = video
    jsonstate.write(sdir / "story_state.json", done)
    discord_notify.publish_and_post(sdir, cfg, only=["segments"])
    return final


# ---------- a retake's trim (#306) ----------

def pieces(cfg: dict, sdir: Path, data: dict) -> list[dict]:
    """The cut video in order, as it was rendered: each card or part with where it starts and
    ends in the video (t0, t1), from the rendered files' lengths (as cut's chapters are)."""
    from .bleep import Bleeper
    from .config import for_stream

    scfg = for_stream(cfg, sdir)
    sc = scfg["story"]
    work, lufs = sdir / "work", loud(sc["lufs"]) + bleep_mark(Bleeper(scfg["bleep"]))
    out, t = [], 0.0
    for x in sequence(data, [p for p in data["parts"] if p["use"]], sc["narrate"]):
        f = work / f"{x['card']}.mp4" if "card" in x else part_file(work, x["part"], lufs)
        if not f.exists():
            raise ClipperError(f"story {sdir.name}: {f.name} isn't rendered; cut the story first")
        dur = media.duration(f)
        out.append({**x, "t0": t, "t1": t + dur})
        t += dur
    return out


def _drop(data: dict, x: dict) -> str:
    """Leave a card or a part out of the edit; what that is, in words."""
    if "part" in x:
        p = next(q for q in data["parts"] if q["id"] == x["part"]["id"])
        p["use"] = False
        return f"{p['id']} ({p['chapter']}) left out"
    if x["card"] in ("tldr", "close"):
        data[x["card"]] = ""
        return {"tldr": "The short version card", "close": "The where-it-stands card"}[x["card"]] + " left out"
    p = next(q for q in data["parts"] if f"{q['id']}_lead" == x["card"])
    p["lead_in"] = ""
    return f"{p['id']}'s lead-in card left out"


def trim_edit(cfg: dict, sdir: Path, a: float, b: float, parts: list[dict] | None = None) -> tuple[dict, list[str]]:
    """story.json for the story's video trimmed to a-b (seconds into it), and the changes in
    words: what falls outside is left out, the part an end lands in starts or ends there (in its
    own video), and a card an end lands in stays whole. parts (#545): edits of single parts,
    {part, start_s, end_s, leave_out}, their times on the video's clock inside that part.
    Not written: apply_trim does."""
    return trim_plan(cfg, sdir, a, b, parts)[:2]


def trim_plan(cfg: dict, sdir: Path, a: float, b: float, parts: list[dict] | None = None,
              info: dict | None = None) -> tuple[dict, list[str], tuple[float, float]]:
    """trim_edit, and the video's length (seconds) now and after the edit. Each part's line is
    written from where it ends up (Grok on #546): a trim and a part edit can both move one end.
    info, when given, gets (Grok on #546) "window": where the cut really starts and ends on the
    old video's clock (a card an end lands in is kept, so the end is the card's), "start" and
    "end": the seconds the video loses at each end, and "moves": what the part edits do beyond
    the trim (each part's start and end moves, and the length of each part they leave out)."""
    old = jsonstate.read(sdir / "story.json", {}) or {}
    data = copy.deepcopy(old)
    if not data.get("parts"):
        raise ClipperError(f"{sdir.name}: no story.json")
    seq = pieces(cfg, sdir, old)   # the edit as it is: its parts stay unchanged while data's move
    by_id = {q["id"]: q for q in data["parts"]}
    notes, why = {}, {}   # a card's words by its place; why a part was left out
    for i, x in enumerate(seq):
        if x["t1"] <= a + 0.05 or x["t0"] >= b - 0.05:
            if "part" in x:
                by_id[x["part"]["id"]]["use"] = False
            else:
                notes[i] = [_drop(data, x)]
        elif "part" in x:
            p, start = by_id[x["part"]["id"]], x["part"]["start"]
            if a > x["t0"] + 0.3:
                p["start"] = round(start + a - x["t0"], 2)
            if b < x["t1"] - 0.3:
                p["end"] = round(start + b - x["t0"], 2)
            if (a > x["t0"] + 0.3 or b < x["t1"] - 0.3) and p["end"] - p["start"] < 3:
                p["use"], why[p["id"]] = False, ": too little of it is left"
        elif b < x["t1"] - 0.3 and x["card"] not in ("tldr", "close"):   # Grok on #546: a lead-in
            pid = x["card"].removesuffix("_lead")   # is only shown with its part, which starts after the end
            notes[i] = [f"The end lands in {pid}'s lead-in card, which goes with {pid}"]
        elif a > x["t0"] + 0.3 or b < x["t1"] - 0.3:
            notes[i] = [f"The {'start' if a > x['t0'] + 0.3 else 'end'} lands in a card ({x['card']}): it stays whole"]
    mid = copy.deepcopy(data["parts"])   # after the trim, before the part edits
    extra = _part_edits(data, seq, parts or [], why)
    if info is not None:
        info.update(_ends(seq, data), moves=_moves(mid, data["parts"]))
    words = []
    for i, x in enumerate(seq):
        words += _part_words(x["part"], by_id[x["part"]["id"]], why) if "part" in x else notes.get(i, [])
    words += extra
    if not any(p["use"] for p in data["parts"]):
        raise ClipperError("the trim would leave no part of the story")
    return data, words, (seq[-1]["t1"] if seq else 0.0, _length(data, seq))


def _ends(seq: list[dict], data: dict) -> dict:
    """Where the edited video starts and ends on the old one's clock (Grok on #546), from the
    edit as it ends up, the part edits too: its first and last kept piece, a part from where its
    own start or end now is, a card whole (a lead-in goes with its part)."""
    by_id = {q["id"]: q for q in data["parts"]}

    def kept(x: dict) -> bool:
        if "part" in x:
            return by_id[x["part"]["id"]]["use"]
        if x["card"] in ("tldr", "close"):
            return bool(data.get(x["card"]))
        p = next(q for q in data["parts"] if f"{q['id']}_lead" == x["card"])
        return p["use"] and bool(p.get("lead_in"))
    keep = [x for x in seq if kept(x)]
    if not keep:
        return {"window": (0.0, 0.0), "start": 0.0, "end": 0.0}
    first, last = keep[0], keep[-1]
    s = first["t0"] + (by_id[first["part"]["id"]]["start"] - first["part"]["start"] if "part" in first else 0.0)
    e = last["t1"] - (last["part"]["end"] - by_id[last["part"]["id"]]["end"] if "part" in last else 0.0)
    return {"window": (round(s, 3), round(e, 3)), "start": s - seq[0]["t0"], "end": seq[-1]["t1"] - e}


def _moves(mid: list[dict], parts: list[dict]) -> dict:
    """What the part edits did after the trim: seconds each part's start and end moved, and
    the length of each part they left out."""
    out = {"start": [], "end": [], "dropped": []}
    for w, q in zip(mid, parts, strict=True):
        if w["use"] and not q["use"]:
            out["dropped"].append(w["end"] - w["start"])
        elif q["use"]:
            out["start"].append(q["start"] - w["start"])
            out["end"].append(w["end"] - q["end"])
    return {k: [round(v, 2) for v in vs if v >= 0.3] for k, vs in out.items()}


def _part_words(was: dict, p: dict, why: dict) -> list[str]:
    """A part's change in words, from where it was and where it ends up."""
    if was["use"] and not p["use"]:
        return [f"{p['id']} ({p['chapter']}) left out{why.get(p['id'], '')}"]
    out = []
    if p["start"] - was["start"] >= 0.05:
        out.append(f"{p['id']} starts {p['start'] - was['start']:.1f} s later in its video")
    if was["end"] - p["end"] >= 0.05:
        out.append(f"{p['id']} ends {was['end'] - p['end']:.1f} s earlier in its video")
    return out


def _part_edits(data: dict, seq: list[dict], edits: list[dict], why: dict) -> list[str]:
    """#545: a part shortened at either end, or left out (its lead-in card with it), by the
    plan's story_parts, set in data; the times are on the video's clock, inside that part.
    Its words are the part's own (_part_words); these are only what couldn't be done."""
    words = []
    for e in edits:
        x = next((y for y in seq if "part" in y and y["part"]["id"] == e.get("part")), None)
        if x is None:
            words.append(f"No part {e.get('part')} in the story: nothing changed for it")
            continue
        p = next(q for q in data["parts"] if q["id"] == x["part"]["id"])
        if not p["use"]:
            continue   # the trim left it out already
        if e.get("leave_out"):   # its lead-in named only when the video has one (Grok on #546)
            card = any(y.get("card") == f"{p['id']}_lead" for y in seq)
            p["use"], why[p["id"]] = False, ", with its lead-in card" if card else ""
            continue
        start, moved = x["part"]["start"], False
        s, t = e.get("start_s"), e.get("end_s")
        for which, v, ok in (("start", s, s is not None and x["t0"] + 0.3 < s < x["t1"]),
                             ("end", t, t is not None and x["t0"] < t < x["t1"] - 0.3)):
            if v is None:
                continue
            if ok:
                cut = start + v - x["t0"]
                p[which], moved = round(max(p["start"], cut) if which == "start" else min(p["end"], cut), 2), True
            else:   # each end said on its own (Grok on #546): one that moved doesn't hide one that can't
                where = ("within 0.3 s of where it " + ("starts" if which == "start" else "ends") + " now"
                         if x["t0"] <= v <= x["t1"] else "not inside it")
                words.append(f"{p['id']}: the new {which} asked for, {v:.1f} s, is {where} "
                             f"({x['t0']:.1f}-{x['t1']:.1f} s in the video), so its {which} stays")
        if moved and p["end"] - p["start"] < 3:
            p["use"], why[p["id"]] = False, ": too little of it is left"
    return words


def _length(data: dict, seq: list[dict]) -> float:
    """The video's length after an edit: each piece it keeps, a part shortened by what its
    start and end moved (cards whole); a lead-in card goes with its part."""
    total = 0.0
    by_id = {q["id"]: q for q in data["parts"]}
    for x in seq:
        if "part" in x:
            p, was = by_id[x["part"]["id"]], x["part"]
            if p["use"]:
                total += (x["t1"] - x["t0"]) - (p["start"] - was["start"]) - (was["end"] - p["end"])
        elif x["card"] in ("tldr", "close"):
            total += (x["t1"] - x["t0"]) if data.get(x["card"]) else 0.0
        else:
            p = next(q for q in data["parts"] if f"{q['id']}_lead" == x["card"])
            total += (x["t1"] - x["t0"]) if p["use"] and p.get("lead_in") else 0.0
    return total


def apply_trim(cfg: dict, sdir: Path, data: dict) -> None:
    """Write the trimmed edit (the old one kept as story.<time>.json, as plan does) and cut the
    story again, without the review steps (the retake sends it for review)."""
    old = sdir / "story.json"
    if old.exists():
        atomic.replace(old, sdir / f"story.{datetime.now(UTC):%Y%m%d-%H%M%S}.json")
    jsonstate.write(sdir / "story.json", data)
    cut(cfg, sdir.name.removeprefix(PREFIX), review=False)


def check_parts(data: dict) -> list[str]:
    """What's wrong with a hand-edited story.json (cut refuses it)."""
    bad, seen = [], set()
    for p in data.get("parts", []):
        if not re.fullmatch(r"P\d+", str(p.get("id", ""))) or p["id"] in seen:
            bad.append(f"part id {p.get('id')!r} (P01, P02 ..., each once)")
        elif p["use"] and not 0 <= p["start"] < p["end"]:
            bad.append(f"{p['id']}: start {p['start']} / end {p['end']}")
        seen.add(p.get("id"))
    return bad

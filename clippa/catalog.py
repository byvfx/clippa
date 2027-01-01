"""The command catalog (#158): everything a chat window may ask Clippa to do, each with a risk tag.

    read    answers at once: the schedule, items, retakes, health, costs
    write   a review decision through actions.decide (who "Clippa chat", so Kitsu stays the
            record), after a tap on a confirm card; the tap checks the item again first.
            A retitle of a video that's up renames it on YouTube too: the one YouTube write
            here, and its card says so
    spend   a `clippa` command that costs money, run in the background after a tap; the
            card shows its estimate (llm.estimate and the ledger) before anything is spent

The writes and the story spend are built from cli.py's own parsers (`clippa review <verb>`,
`clippa story new`): their help is the tool's description and their arguments its inputs,
through an allowlist (CLI_TOOLS) that names the arguments a chat may fill. The reads, the slot
and the cover redo are wrapped by hand. Never in it, by design and by test: uploads and
publishing (serve's timer does those), config and code, deploys, `clippa services`, the
recorder (FORBIDDEN).

A tool's `prepare(cfg, args)` turns a request into a Plan: an answer (a read), a card (a write
or a spend, waiting for the tap), or a question (which of these items?). `apply(cfg, card)`
does a write card's action; a spend card's argv is run by the chat (clippa/chat.py).
"""
from __future__ import annotations

import argparse
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import actions, costs, jsonstate, llm
from .config import base, for_stream
from .errors import ClipperError

READ, WRITE, SPEND = "read", "write", "spend"
RISKS = (READ, WRITE, SPEND)
WHO = "Clippa chat"

# `clippa <first word>` commands no chat may ever run or reach (tests/test_catalog.py checks).
FORBIDDEN = ("upload", "schedule", "config", "setup", "services", "record", "serve", "bot", "worker",
             "warroom", "doctor", "codereview", "cookies", "streams", "backup", "completion", "alert",
             "tiktok", "x", "rumble")
FORBIDDEN_VERBS = ("publish", "invite", "auto", "sync")  # `clippa review <verb>` a chat never runs

# Fields a card snapshots when it is made; a tap refuses when any of them changed meanwhile.
SNAPSHOT = ("decision", "hold", "publish_at", "title", "thumb_text", "uploaded", "revision")


@dataclass
class Plan:
    """What a request comes to. kind: "answer" (text), "card" (a write or spend waiting for a
    tap), "ask" (text plus options: items it could mean)."""
    kind: str
    text: str = ""
    tool: str = ""
    risk: str = READ
    args: dict = field(default_factory=dict)
    ref: str = ""                 # the item a write card acts on
    snapshot: dict = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)   # the card's details
    estimate: str = ""            # a spend card: what it will cost
    argv: list[str] = field(default_factory=list)    # a spend card: the Clippa command
    options: list[dict] = field(default_factory=list)  # "ask": [{ref, title, where}]

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", [], {})}


@dataclass(frozen=True)
class Tool:
    name: str
    risk: str
    description: str
    schema: dict
    prepare: Callable[[dict, dict], Plan]

    def spec(self) -> dict:
        """The tool as the model sees it."""
        return {"name": self.name, "description": f"[{self.risk}] {self.description}",
                "input_schema": self.schema}


# ---------- argparse -> a tool's input schema ----------

def _subparser(parser: argparse.ArgumentParser, argv: tuple[str, ...]) -> tuple[argparse.ArgumentParser, str]:
    """The parser for `clippa <argv...>` and its help line."""
    p, help_ = parser, ""
    for word in argv:
        sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
        help_ = next((c.help for c in sub._choices_actions if c.dest == word), "") or ""
        p = sub.choices[word]
    return p, help_


def schema_from_parser(argv: tuple[str, ...], params: dict[str, tuple[str, bool, str]]) -> tuple[dict, str]:
    """(input schema, description) for `clippa <argv>`, its arguments limited to `params`:
    {argparse dest: (input name, required, a description in place of the help, or "")}."""
    from .cli import build_parser

    p, help_ = _subparser(build_parser(), argv)
    props, required = {}, []
    for a in p._actions:
        if a.dest not in params:
            continue
        name, req, desc = params[a.dest]
        if isinstance(a, argparse._StoreTrueAction):
            prop: dict = {"type": "boolean"}
        elif isinstance(a, argparse._AppendAction) or a.nargs == "+":
            prop = {"type": "array", "items": {"type": "string"}}
        elif a.type is int:
            prop = {"type": "integer"}
        elif a.type is float:
            prop = {"type": "number"}
        else:
            prop = {"type": "string"}
        if a.choices:
            prop["enum"] = list(a.choices)
        text = desc or (a.help if a.help != argparse.SUPPRESS else "") or ""
        if text:
            prop["description"] = text.replace("%%", "%")
        props[name] = prop
        if req:
            required.append(name)
    missing = set(n for n, *_ in params.values()) - set(props)
    if missing:  # a renamed CLI argument must not silently drop a tool's input
        raise ClipperError(f"clippa {' '.join(argv)} has no arguments for {sorted(missing)}")
    return {"type": "object", "properties": props, "required": required}, help_


# ---------- items ----------

ITEM = {"type": "string", "description": "the item: its name (kick-131151926/s02, s02, c03) or "
                                         "words from its title, with the stream if you know it"}


def _rows(cfg: dict, stream: str | None = None) -> list[dict]:
    """Every published item's row (the war room's cache), or one stream's alone: a replan
    invalidates that cache, and rebuilding it reads every stream over the share."""
    if stream:
        return list(actions.describe(cfg, cfg["paths"]["streams"] / stream, links=False).values())
    from .warroom.data import all_rows

    return all_rows(cfg)


WORD = re.compile(r"[a-z0-9]+")
STOP = {"the", "a", "an", "of", "from", "on", "in", "to", "and", "for", "at", "with", "one",
        "segment", "short", "clip", "item", "video", "stream", "about", "that", "this"}


def match_rows(rows: list[dict], text: str, limit: int | None = 6) -> list[dict]:
    """Rows whose name, title, topic or hook hold the most of the text's words; only the best
    score, at least half the words."""
    words = [w for w in WORD.findall(text.lower()) if w not in STOP]
    if not words:
        return []
    scored = []
    for r in rows:
        hay = " ".join(str(r.get(k) or "") for k in ("ref", "title", "topic", "hook", "stream")).lower()
        hay_words = set(WORD.findall(hay))
        score = sum(1 for w in words if w in hay_words or (len(w) > 3 and w in hay))
        if score * 2 >= len(words):
            scored.append((score, r))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    return [r for s, r in scored if s == best][:limit]


REF_LIKE = re.compile(r"(?:[\w.-]+/)?(?:[a-z]{1,4}\d+[\w.-]*|comp-[\w.-]+)", re.IGNORECASE)
STREAM_LIKE = re.compile(r"[a-z]+-[\w-]+", re.IGNORECASE)   # kick-131151926, yt-<id>, story-<slug>
STREAM_ID = r"(?:kick-\d+|yt-[\w-]+|story-[\w-]+)"           # the ids a chat can name a stream by


DAY = re.compile(r"(\d{1,2})[-/](\d{1,2})")
SHOW_STOP = STOP | {"show", "news", "live", "casino", "channel", "podcast", "stream", "streams"}


@dataclass(frozen=True)
class ShowNames:
    """How people name each show: naming words (its key, its channels, the words of its name that
    aren't generic) and the rest of its name, which may follow one ("casino" in "Kino Casino")."""
    naming: dict[str, frozenset[str]] = field(default_factory=dict)
    rest: dict[str, frozenset[str]] = field(default_factory=dict)

    def show_of(self, word: str) -> str | None:
        return next((k for k, ws in self.naming.items() if word in ws), None)

    def end(self, low: list[str], at: int) -> int:
        """The index after the show's name that starts at low[at] ("kino casino" is two words)."""
        show, i = self.show_of(low[at]), at + 1
        while show and i < len(low) and (low[i] in self.naming[show] or low[i] in self.rest.get(show, ())):
            i += 1
        return i


def show_names(cfg: dict) -> ShowNames:
    naming, rest = {}, {}
    for key, show in (cfg.get("shows") or {}).items():
        name = ((show.get("overrides") or {}).get("meta") or {}).get("show_name") or ""
        words = set(WORD.findall(name.lower()))
        naming[key] = frozenset({key.lower(), *(c.lower() for c in show.get("channels") or []),
                                 *(w for w in words if len(w) > 2 and w not in SHOW_STOP)})
        rest[key] = frozenset(words - naming[key])
    return ShowNames(naming, rest)


PREP = ("from", "on", "in", "of")
REL_DAYS = {"today": 0, "tonight": 0, "yesterday": 1}   # and "last night"


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)   # an old meta.json without an offset is UTC


def stream_named(cfg: dict, text: str, whole: bool = False) -> tuple[str | None, str]:
    """A stream named the way people say it: a show (by a word of its name) with a month-day right
    after its name ("kino 11-14", "kino casino 11-14"), the show alone (its latest stream in
    review), or "from 11-14", "from yesterday", "from last night". (stream id, the text without
    those words); (None, text) when it names none. A show or a from-day that fits no stream in
    review, or several, raises: never a quiet fall back to every stream. A month-day elsewhere
    ("anniversary of 9/11") is a title's. whole: the text is only a stream's name ("kino 11-14",
    "last night"), so a day needs no from."""
    from .config import show_of_channel, stream_channel

    words = (text or "").split()
    low = [w.lower().strip(".,;:!?()'\"") for w in words]
    names = show_names(cfg)
    show_at = next((i for i, w in enumerate(low) if names.show_of(w)), None)
    show = names.show_of(low[show_at]) if show_at is not None else None
    name_end = names.end(low, show_at) if show_at is not None else -1
    tz = ZoneInfo(base(cfg)["schedule"]["timezone"])
    today = datetime.now(tz).date()
    used = set(range(show_at, name_end)) if show else set()
    day = None
    for i, w in enumerate(low):
        if not (whole or i == name_end or (i > 0 and low[i - 1] == "from")):
            continue
        rel = REL_DAYS.get(w)
        if w == "last" and low[i + 1:i + 2] == ["night"]:
            rel, used = 1, used | {i + 1}
        if (m := DAY.fullmatch(w)) or rel is not None:
            d = today - timedelta(days=rel or 0)
            day, used = ((int(m.group(1)), int(m.group(2))) if m else (d.month, d.day)), used | {i}
            break
    if show is None and day is None:
        return None, text
    rows = []
    for d in actions.review_dirs(cfg):
        if show and show_of_channel(cfg, stream_channel(d)) != show:
            continue
        try:
            at = _aware(datetime.fromisoformat(jsonstate.read(d / "meta.json", {}).get("started_at") or ""))
        except ValueError:
            at = None
        rows.append((at, d.name))
    what = " ".join(x for x in (show or "", f"{day[0]:02d}-{day[1]:02d}" if day else "") if x)
    if day:   # the local day first; the UTC day only when no stream has it locally
        on = lambda r, zone: r[0] and (r[0].astimezone(zone).month, r[0].astimezone(zone).day) == day
        rows = [r for r in rows if on(r, tz)] or [r for r in rows if on(r, UTC)]
        if len(rows) > 1:
            fits = ", ".join(f"{sid} ({at.astimezone(tz):%m-%d %H:%M})" for at, sid in sorted(rows))
            raise ClipperError(f"{len(rows)} streams fit {what!r}: {fits}; name it by its id")
    if not rows:
        before = low[max(0, (show_at or 0) - 2):show_at or 0]
        if not (whole or day or set(before) & set(PREP)):
            return None, text   # a show's word in a title ("the kino recap"), its show not in review
        raise ClipperError(f"no stream in review fits {what!r}")
    left = " ".join(w for i, w in enumerate(words) if i not in used)
    return max(rows, key=lambda r: (r[0] or datetime.min.replace(tzinfo=UTC), r[1]))[1], left


def stream_span(words: list[str], shows: ShowNames) -> int:
    """How many of `words` name a stream after from/on/in/of, as stream_named reads it: "from kino
    casino 11-14", "on the kino one", "from last night", "from kick-1"; 0 for any other word, so
    "on friday" stays a pin time and "from memory" a note."""
    low = [w.lower().strip(".,;:!?()'\"") for w in words]
    if not low or low[0] not in PREP:
        return 0
    i = 1 + (low[1:2] == ["the"])
    if i >= len(low):
        return 0
    if re.fullmatch(STREAM_ID, low[i]):   # not any hyphenated word: "from co-host" stays a note
        return i + 1
    if low[0] == "from" and low[i] == "last" and low[i + 1:i + 2] == ["night"]:
        i += 2
    elif low[0] == "from" and (low[i] in REL_DAYS or DAY.fullmatch(low[i])):
        i += 1
    elif shows.show_of(low[i]):
        i = shows.end(low, i)
        i += i < len(low) and bool(DAY.fullmatch(low[i]))
    else:
        return 0
    return i + (i < len(low) and low[i] in ("one", "stream", "show"))


def find_item(cfg: dict, text: str, keep: Callable[[dict], bool] | None = None
              ) -> tuple[actions.Item | None, list[dict]]:
    """(the item, []) when the text names one; (None, rows it could mean) otherwise, [] for none.
    An item name in it first (s02, c03_t01, kick-131151926/s02, with a stream id beside it or
    not; actions.resolve), else the words of titles, within the stream it names if any.
    keep: of several rows it could mean, only those it holds for, taken before the list is cut
    to six (#527: "undo retake v06" means a v06 with a retake to undo); one left is the item."""
    def kept(rows: list[dict]) -> tuple[actions.Item | None, list[dict]]:
        rows = [r for r in rows if keep is None or keep(r)]
        return (actions.resolve(cfg, rows[0]["ref"]), []) if keep and len(rows) == 1 else (None, rows[:6])

    words = [w.strip(".,;:!?()'\"") for w in (text or "").split()]
    streams = cfg["paths"]["streams"]
    stream = next((w for w in words if STREAM_LIKE.fullmatch(w) and not REF_LIKE.fullmatch(w)
                   and (streams / w / "review_state.json").exists()), None)
    if not stream:   # "s02 from kino 11-14", "the blade one on kino"
        stream, rest = stream_named(cfg, " ".join(words))
        if stream:
            words = [w for w in rest.split() if w.lower() not in (*PREP, "the")]
    if not stream and any(re.fullmatch(STREAM_ID, w, re.IGNORECASE) for w in words):
        return None, []   # names a stream that isn't there: not the same name in another stream
    ref = next((w for w in words if w != stream and REF_LIKE.fullmatch(w) and ".." not in w), "")
    if ref:
        try:
            return actions.resolve(cfg, ref, None if "/" in ref else stream), []
        except ClipperError as e:
            if "matches" in str(e):
                key = ref.split("/")[-1]
                within = ref.split("/")[0] if "/" in ref else stream
                return kept([r for r in _rows(cfg, within) if r["key"].startswith(key)])
            if len(words) == 1:
                return None, []
    found = match_rows(_rows(cfg, stream), " ".join(w for w in words if w != stream), limit=None)
    if len(found) == 1:
        return actions.resolve(cfg, found[0]["ref"]), []
    return kept(found)


def _by_retakes(cfg: dict, test: Callable[[list[dict]], object]) -> Callable[[dict], bool]:
    """A find_item keep that tests a row's retakes.json list, each stream's file read once: a
    title search can match hundreds of rows over the share (#527)."""
    read: dict[str, dict] = {}

    def keep(r: dict) -> bool:
        if r["stream"] not in read:
            read[r["stream"]] = jsonstate.read_or(cfg["paths"]["streams"] / r["stream"] / "retakes.json", {}) or {}
        return bool(test(read[r["stream"]].get(r["key"]) or []))
    return keep


def _which(cfg: dict, text: str, rows: list[dict], verb: str, none: str = "") -> Plan:
    if not rows:
        return Plan("answer", text=none or f"I can't find an item that matches {text!r}.")
    return Plan("ask", text=f"Which one do you want to {verb}?",
                options=[{"ref": r["ref"], "title": r["title"], "where": stream_label(cfg, r["stream"])}
                         for r in rows])


def _row(cfg: dict, item: actions.Item) -> dict:
    return actions.describe(cfg, item.stream_dir, links=False)[item.key]


def snapshot(row: dict) -> dict:
    return {k: row.get(k) for k in SNAPSHOT}


def item_line(row: dict) -> str:
    return f"{row['short']} ({row['kind']}): {row['title']}"


def stream_label(cfg: dict, stream: str) -> str:
    """A stream the way people say it: its show's name and its local month-day ("Kino Casino
    11-14"); the id when its show or date is unknown."""
    from .config import show_of_channel, stream_channel

    sdir = cfg["paths"]["streams"] / stream
    show = show_of_channel(cfg, stream_channel(sdir))
    name = (((cfg.get("shows") or {}).get(show) or {}).get("overrides") or {}).get("meta", {}).get("show_name") or show
    try:
        at = datetime.fromisoformat(jsonstate.read(sdir / "meta.json", {}).get("started_at") or "")
    except ValueError:
        return stream
    return f"{name} {at.astimezone(ZoneInfo(base(cfg)['schedule']['timezone'])):%m-%d}" if name else stream


def short_line(cfg: dict, row: dict, label: bool = True, kind: bool = True) -> str:
    """An item for a list: "comp-dsp (compilation): its title · Kino Casino 11-14"."""
    word = f" ({KIND_WORD.get(row['kind'], (row['kind'],))[0]})" if kind else ""
    return (f"{row['key'].split('_')[0]}{word}: {row['title']}"
            + (f" · {stream_label(cfg, row['stream'])}" if label else ""))


def when_text(iso: str, tz: ZoneInfo) -> str:
    try:
        return f"{datetime.fromisoformat(iso).astimezone(tz):%a %m-%d %H:%M}"
    except (TypeError, ValueError):
        return iso


# ---------- writes: `clippa review <verb>`, through actions.decide ----------

# tool name -> (review verb, {argparse dest: (input, required, description)}, what decide gets)
CLI_WRITES: dict[str, tuple[str, dict]] = {
    "approve": ("approve", {"text": ("note", False, "an optional comment for Kitsu")}),
    "reject": ("reject", {"text": ("reason", True, "")}),
    "retake": ("changes", {"text": ("note", True, "what to change; the retake planner acts on it")}),
    "reopen": ("reopen", {}),
    "hold": ("hold", {"off": ("release", False, "true: release the hold instead")}),
    "pin": ("pin", {"text": ("when", False, "YYYY-MM-DD HH:MM in the schedule's time zone, or "
                                           "YYYY-MM-DD for that day's first slot"),
                    "clear": ("unpin", False, "true: take the pin off instead (when can be empty)")}),
    "retitle": ("retitle", {"text": ("title", True, "")}),
    "cover_text": ("thumbtext", {"text": ("text", True, "")}),
}

VERB_WORD = {"approve": "approve", "reject": "reject", "changes": "send back for a retake",
             "reopen": "reopen", "hold": "hold", "pin": "pin", "retitle": "retitle",
             "thumbtext": "change the cover words of"}


class _No(Exception):
    """A request that comes to an answer, not a card (already approved, a time that passed)."""


def _approve(cfg, row, args, tz, lines):
    if row["decision"] == "approved":
        raise _No(f"{row['short']} is already approved.")
    note = (args.get("note") or "").strip()
    if note:
        lines.append(f"note: {note}")
    return f"Approve {row['short']}?", note, None


def _reject(cfg, row, args, tz, lines, verb="reject"):
    text = (args.get("reason") or args.get("note") or "").strip()
    if not text:
        raise _No("Say why: " + ("the reason becomes a scoring example." if verb == "reject"
                                  else "what should change?"))
    lines.append(f"note: {text}")
    what = f"Reject {row['short']}?" if verb == "reject" else f"Send {row['short']} back for a retake?"
    return what, text, None


def _changes(cfg, row, args, tz, lines):
    return _reject(cfg, row, args, tz, lines, verb="changes")


def _reopen(cfg, row, args, tz, lines):
    return f"Reopen {row['short']} for review?", "", None


def _hold(cfg, row, args, tz, lines):
    on = not args.get("release")
    if row["hold"] == on:
        raise _No(f"{row['short']} is {'already held' if on else 'not held'}.")
    return f"{'Hold' if on else 'Release'} {row['short']}?", "", on


def _pin(cfg, row, args, tz, lines):
    from .schedule import parse_when

    if args.get("unpin"):
        if not row["publish_at"]:
            raise _No(f"{row['short']} isn't pinned.")
        return f"Unpin {row['short']} (pinned {row['publish_at']})?", "", None
    text = " ".join(str(args.get("when") or "").split())
    if not text:
        raise _No("Pin it when? (YYYY-MM-DD HH:MM)")
    at = parse_when(text, tz, "00:00")
    if not at:
        raise _No(f"I can't read {text!r} as a time: try YYYY-MM-DD HH:MM.")
    if at.date() < datetime.now(tz).date() or (":" in text and at < datetime.now(tz)):
        raise _No(f"{at:%a %m-%d %H:%M} has passed.")
    if row["decision"] != "approved":
        lines.append("not approved yet: the pin waits for the approval")
    return f"Pin {row['short']} for {at:%a %m-%d}" + (f" {at:%H:%M}?" if ":" in text else "'s first slot?"), text, None


def _retitle(cfg, row, args, tz, lines):
    from . import youtube

    text = actions.check_title(args.get("title") or "")
    live = youtube.on_youtube(cfg, row["ref"]) if row["uploaded"] else None
    if live and live.get("gone_at"):
        raise _No(f"{row['short']} was deleted from YouTube ({live.get('url')}).")
    if text == row["title"] and not live:
        raise _No(f"{row['short']} is called that already.")
    # one that's up may still differ on YouTube (renamed in Studio): the tap sets it there
    lines += [f"now: {row['title']}" + (" (in Kitsu; the same on YouTube unless Studio changed it)"
                                        if text == row["title"] else ""), f"new: {text}"]
    lines += [f"⚠ {i['msg']}" for i in actions.style_issues(cfg, {"title": text})]
    if not live:
        return f"Retitle {row['short']}?", text, None
    if youtube.spare(cfg) < youtube.RETITLE_UNITS:
        raise _No("No spare YouTube quota left today (it's kept for uploads): ask again tomorrow.")
    shown = youtube.live_title(cfg, text)
    lines += [*([f"YouTube shows: {shown}"] if shown != text else []),
              f"it's up: {live.get('url')}. The tap renames it on YouTube, for everyone"]
    return f"Rename {row['short']} on YouTube?", text, True


def _thumbtext(cfg, row, args, tz, lines):
    from .thumbs import check_text

    text = check_text(cfg, " ".join((args.get("text") or "").split()))
    return f"Change {row['short']}'s cover words to {text!r}?", text, None


ASK = {"approve": _approve, "reject": _reject, "changes": _changes, "reopen": _reopen, "hold": _hold,
       "pin": _pin, "retitle": _retitle, "thumbtext": _thumbtext}
ON_YOUTUBE = ("pin", "reopen", "reject", "changes", "hold")   # pointless once it's up


def _write_prepare(name: str, verb: str) -> Callable[[dict, dict], Plan]:
    def prepare(cfg: dict, args: dict) -> Plan:
        item, rows = find_item(cfg, args.get("item", ""))
        if not item:
            return _which(cfg, args.get("item", ""), rows, VERB_WORD[verb])
        row = _row(cfg, item)
        scfg = for_stream(cfg, item.stream_dir)
        tz = ZoneInfo(scfg["schedule"]["timezone"])
        if row["uploaded"] and verb in ON_YOUTUBE:
            return Plan("answer", text=f"{row['short']} is already on YouTube: change it in Studio.")
        lines = [item_line(row)]
        try:
            what, text, on = ASK[verb](scfg, row, args, tz, lines)
        except _No as e:
            return Plan("answer", text=str(e))
        if row["scheduled"]:
            lines.append(f"scheduled {when_text(row['scheduled'], tz)}")
        args = {"verb": verb, "text": text, "on": on}
        if verb == "retitle":   # its "on": the video is up, and the tap renames it on YouTube
            args.update(on=None, youtube=bool(on))
        return Plan("card", text=what, tool=name, risk=WRITE, ref=item.ref, snapshot=snapshot(row),
                    lines=lines, args=args)
    return prepare


def recheck(cfg: dict, card: dict) -> tuple[actions.Item, dict, str]:
    """(item, its row as Kitsu has it now, "" or why the card is stale): a tap reads the item
    again before acting (it may have been approved from Discord meanwhile)."""
    item = actions.resolve(cfg, card["ref"])
    row = actions.refresh(cfg, item)   # one Kitsu read of this item
    now = snapshot(row)
    changed = [k for k in SNAPSHOT if k in card.get("snapshot", {}) and card["snapshot"][k] != now[k]]
    if not changed:
        return item, row, ""
    what = {"decision": f"it is {row['decision'].replace('_', ' ')} now",
            "hold": "its hold changed", "publish_at": "its pin changed", "title": "its title changed",
            "thumb_text": "its cover words changed", "uploaded": "it went up to YouTube",
            "revision": "a retake made a new cut"}
    return item, row, f"{row['short']} changed since I asked ({', '.join(what[k] for k in changed)}): nothing done."


def apply(cfg: dict, card: dict) -> tuple[str, bool]:
    """Do a write card's action (re-checked first); its outcome in a line."""
    from . import youtube
    from .warroom.review import _before, remember, start_retake
    from .warroom.state import LOCK

    if card["tool"] == "slot":
        return _slot_apply(cfg, card)
    if card["tool"] == "bulk":
        return _bulk_apply(cfg, card)
    if card["tool"] == "undo":
        return _undo_apply(cfg, card)
    if card["tool"] in ("retake_plan", "retake_undo"):
        return _retake_apply(cfg, card)
    a = card["args"]
    with LOCK:
        item, _, stale = recheck(cfg, card)
        if stale:
            return stale, False
        if a.get("youtube") and (youtube.on_youtube(cfg, item.ref) or {}).get("gone_at"):
            # deleted in Studio since the card (serve's backfill marks it): not "renamed on YouTube"
            return f"{item.short} was deleted from YouTube since I asked: nothing done.", False
        before = _before(cfg, item)
        row = actions.decide(cfg, item, a["verb"], WHO, text=a.get("text") or "", on=a.get("on"))
        # a retitle is the war room's "edit" of the title column, so its undo puts the old title back
        # (and renames a video that's up back on YouTube: edit_meta). Remembered before the replan,
        # so a schedule error after the decision stands doesn't lose its undo.
        action, values = ("edit", {"YouTube title": a["text"]}) if a["verb"] == "retitle" else (a["verb"], {})
        remember(cfg, action, f"{a['verb']} {item.short} (chat)",
                 [{"ref": item.ref, "before": before, "values": values}])
        row, note = actions.replan(cfg, item, a["verb"], row)
    if a["verb"] == "changes" and cfg["retake"]["auto"]:
        note = "the retake is on its way" if start_retake(cfg) else "a retake run is going; this one is next"
    # #499: the bot's and the war room's words (actions.DONE_WORDS), from what was asked
    done = actions.done_word(a["verb"], {"hold": a.get("on"), "publish_at": a.get("text")})
    if a["verb"] == "pin" and a.get("text"):
        done += f" for {a['text']}"
    if a["verb"] == "retitle" and a.get("youtube"):
        done = "Renamed on YouTube"
    return f"{done}: {item_line(row)}" + (f"; {note}" if note else "") + ".", True


# ---------- the next open slot (the war room's Slot, one item) ----------

def _slot_prepare(cfg: dict, args: dict) -> Plan:
    from .warroom.review import slot_plan, slot_print

    item, rows = find_item(cfg, args.get("item", ""))
    if not item:
        return _which(cfg, args.get("item", ""), rows, "slot")
    out = slot_plan(cfg, [item.ref])
    if not out["plan"]:
        why = out["refused"][0]["why"] if out["refused"] else "no open slot"
        return Plan("answer", text=f"{item.short} can't be slotted: {why}.")
    p = out["plan"][0]
    lines = [f"{p['title']}"] + [f"bumps {b['ref'].split('/')[-1]} ({b['title'][:50]})" for b in out["bumped"]]
    if p["let_go"]:
        lines.append(f"the scheduler had let it go: {p['let_go']}")
    return Plan("card", text=f"Pin {item.short} to the next open {p['kind']} slot, {p['text']}?",
                tool="slot", risk=WRITE, ref=item.ref, snapshot=snapshot(_row(cfg, item)), lines=lines,
                args={"verb": "pin", "text": p["text"], "print": slot_print(out)})


def _slot_apply(cfg: dict, card: dict) -> tuple[str, bool]:
    from .warroom.review import do_slot

    item, _, stale = recheck(cfg, card)
    if stale:
        return stale, False
    out = do_slot(cfg, {"refs": [item.ref], "print": card["args"]["print"]}, who=WHO, tag="(chat)")
    if out.get("changed"):
        p = out["plan"][0]["text"] if out["plan"] else "none"
        return f"The schedule moved since I asked (the next slot is {p} now): nothing done. Ask again.", False
    if out["failed"]:
        raise ClipperError(f"couldn't pin {item.short}: {out['failed'][0]['error']}")
    return f"Pinned {item.short} for {card['args']['text']}.", True


# ---------- several items at once: one card, one tap (the war room's bulk actions) ----------

BULK_MAX = 25            # items on one card; more and the ask has to be narrower
KINDS = ("compilation", "segment", "short", "pick")
KIND_WORD = {"compilation": ("compilation", "compilations"), "segment": ("segment", "segments"),
             "short": ("Short", "Shorts"), "pick": ("clip", "clips")}
# verb -> (what decide gets, on, which rows it fits, the card's word, the reply's word)
BULK_VERBS: dict[str, tuple[str, bool | None, Callable[[dict], bool], str, str]] = {
    "approve": ("approve", None, lambda r: r["decision"] in actions.OPEN, "Approve", "Approved"),
    "reject": ("reject", None, lambda r: r["decision"] in actions.OPEN, "Reject", "Rejected"),
    "hold": ("hold", True, lambda r: not r["hold"], "Hold", "Held"),
    "release": ("hold", False, lambda r: r["hold"], "Release", "Released"),
    "reopen": ("reopen", None, lambda r: r["decision"] in ("approved", "rejected"), "Reopen", "Reopened"),
}
NOT_FIT = {"approve": "already decided", "reject": "already decided", "hold": "already held",
           "release": "that aren't held", "reopen": "still waiting on you"}


def _bulk_rows(cfg: dict, args: dict) -> tuple[list[dict], list[tuple[str, list[str]]], str, str]:
    """(rows the ask names, [(a name it couldn't pin down, the streams it is in)], what it asked
    for in words, the stream id it named or "")."""
    names = names_of(args)
    stream = " ".join(str(args.get("stream") or "").split())
    if stream and not (cfg["paths"]["streams"] / stream / "review_state.json").exists():
        named, _ = stream_named(cfg, stream, whole=True)   # "kino 11-14", "last night"; raises if not in review
        if not named:
            raise ClipperError(f"I can't tell which stream {stream!r} is: try a show and its "
                               "month-day, like kino 11-14")
        stream = named
    if names:
        rows, unclear = [], []
        for name in names:
            item, maybe = find_item(cfg, f"{name} {stream}".strip())
            if item:
                rows.append(_row(cfg, item))
            else:
                where = sorted({stream_label(cfg, r["stream"]) for r in maybe})
                unclear.append((name, where))
        return rows, unclear, "those", stream
    kind = str(args.get("kind") or "").strip().lower()   # a model may send "comps" or "Shorts"
    kind = next((k for k, w in KIND_WORD.items() if kind in (k, *(x.lower() for x in w))),
                {"comp": "compilation", "comps": "compilation"}.get(kind, kind))
    if kind and kind not in KINDS:
        raise ClipperError(f"no kind {kind!r}: one of {', '.join(KINDS)}")
    rows = _rows(cfg, stream or None)
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    query = " ".join(str(args.get("query") or "").split())
    if query:
        rows = match_rows(rows, query, limit=10_000)
    what = " ".join(x for x in (f"{query!r}" if query else "", KIND_WORD.get(kind, ("", "items"))[1],
                                f"from {stream}" if stream else "") if x)
    return rows, [], what, stream


def names_of(args: dict) -> list[str]:
    """The items a bulk ask names: a list, or one string as a model may send it ("s01, s02")."""
    return [n for x in _strings(args.get("items")) for n in re.split(r"\s*(?:,|&|\band\b)\s*", x) if n]


def _bulk_prepare(cfg: dict, args: dict) -> Plan:
    verb = str(args.get("verb") or "")
    if verb not in BULK_VERBS:
        return Plan("answer", text=f"I can do {', '.join(BULK_VERBS)} to several items at once.")
    if not (names_of(args) or any(args.get(k) for k in ("kind", "stream", "query"))):   # items [""] names none
        return Plan("answer", text=f"{BULK_VERBS[verb][3]} which ones? Name them, a kind (all comps) or a stream.")
    reason = " ".join(str(args.get("reason") or "").split())
    if verb == "reject" and not reason:
        return Plan("answer", text="Say why: the reason becomes a scoring example.")
    rows, unclear, what, where = _bulk_rows(cfg, args)
    missing = [n for n, places in unclear if not places]
    if missing:
        return Plan("answer", text=f"I can't find {' or '.join(missing)}"
                                   + (f" in {stream_label(cfg, where)}" if where else "") + ".")
    if unclear:
        where = "; ".join(f"{n} is in {', '.join(w)}" for n, w in unclear)
        first = unclear[0][1][-1].split()   # "Kino Casino 11-14" -> "kino 11-14"
        return Plan("answer", text=f"Which stream? {where}. Say it like \"{args.get('verb')} "
                                   f"{' and '.join(names_of(args)[:4])} from {first[0].lower()} {first[-1]}\".")
    rows = [r for r in rows if not r["uploaded"]]
    if args.get("pending"):   # "hold all pending": the decided ones aren't part of the ask
        rows = [r for r in rows if r["decision"] in actions.OPEN]
    fit = BULK_VERBS[verb][2]
    todo, skip = [r for r in rows if fit(r)], [r for r in rows if not fit(r)]
    if not todo:
        if not rows:
            return Plan("answer", text=f"I can't find any {what} that aren't on YouTube already.")
        n = len(skip)
        names = f" ({', '.join(short_line(cfg, r).split(' (')[0] for r in skip)})" if n <= 3 else ""
        text = (f"none of the {n} is held" if verb == "release" and n > 1 else "it isn't held" if verb == "release"
                else f"{'that one is' if n == 1 else f'all {n} are'} {NOT_FIT[verb]}")
        return Plan("answer", text=f"Nothing to do: {text}{names}.")
    if len(todo) > BULK_MAX:
        return Plan("answer", text=f"That's {len(todo)} items; I do at most {BULK_MAX} on one card. "
                                   "Narrow it: a stream, a kind or words from the titles.")
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    many, one_kind = len({r["stream"] for r in todo}) > 1, len({r["kind"] for r in todo}) == 1
    lines = [short_line(cfg, r, many, not one_kind)
             + (f" (scheduled {when_text(r['scheduled'], tz)})" if r["scheduled"] else "") for r in todo]
    if not many:
        lines.insert(0, f"from {stream_label(cfg, todo[0]['stream'])}")
    if skip:
        lines.append(f"leaving {len(skip)} {NOT_FIT[verb]}")
    if reason:
        lines.append(f"reason: {reason}")
    n = len(todo)
    kinds = {r["kind"] for r in todo}
    noun = KIND_WORD.get(kinds.pop(), ("item", "items")) if len(kinds) == 1 else ("item", "items")
    head = f"{BULK_VERBS[verb][3]} {n} {noun[n > 1]}?"
    return Plan("card", text=head, tool="bulk", risk=WRITE, lines=lines,
                snapshot={r["ref"]: snapshot(r) for r in todo},
                args={"verb": verb, "text": reason, "refs": [r["ref"] for r in todo]})


def _names(cfg: dict, refs: list[str]) -> str:
    """comp-dsp, s01: short names, with the stream's label where two share a name."""
    keys = [r.split("/")[-1].split("_")[0] for r in refs]
    return ", ".join(k + (f" ({stream_label(cfg, r.split('/')[0])})" if keys.count(k) > 1 else "")
                     for k, r in zip(keys, refs, strict=True))


def _bulk_apply(cfg: dict, card: dict) -> tuple[str, bool]:
    """Each item re-checked, then decided as the war room's bulk action does; one undo entry."""
    from . import schedule
    from .warroom.review import _before, remember
    from .warroom.state import LOCK

    a = card["args"]
    action, on, _, _, done_word = BULK_VERBS[a["verb"]]
    done, changed, failed = [], [], []
    with LOCK:
        for ref in a["refs"]:
            try:
                item, _, stale = recheck(cfg, {"ref": ref, "snapshot": card["snapshot"].get(ref, {})})
                if stale:
                    changed.append(item.ref)
                    continue
                before = _before(cfg, item)
                actions.decide(cfg, item, action, WHO, text=a.get("text") or "", on=on)
                done.append({"ref": item.ref, "before": before})
            except Exception as e:  # noqa: BLE001 - one item's Kitsu error: report it, do the rest
                failed.append(f"{ref.split('/')[-1]} ({str(e)[:80]})")
        if done:   # before the replan: a schedule error mustn't lose the undo of what was decided
            remember(cfg, action, f"{a['verb']} {len(done)} items (chat)",
                     [{k: x[k] for k in ("ref", "before")} for x in done])
        note = ""
        if done and cfg["discord"]["replan"] and action in actions.REPLANS:
            schedule.run(cfg, sync_first=False)
            note = "replanned"
    parts = []
    if done:
        parts.append(f"{done_word} {len(done)}: {_names(cfg, [x['ref'] for x in done])}")
    if changed:
        parts.append(f"left {_names(cfg, changed)}: changed since I asked")
    if failed:
        parts.append(f"couldn't do {len(failed)}: {'; '.join(failed)}")
    if note:
        parts.append(note)
    return ("; ".join(parts) or "Nothing done.") + ".", bool(done)


# ---------- undo: the war room's Undo, its last action ----------

def _undo_prepare(cfg: dict, args: dict) -> Plan:
    from .warroom.review import recent_actions

    last = next((a for a in recent_actions(cfg) if not a["undone"]), None)
    if not last:
        return Plan("answer", text="Nothing to undo.")
    tz = ZoneInfo(cfg["schedule"]["timezone"])
    lines = [f"done {when_text(last['at'], tz)}"]
    if last["uploaded"]:
        lines.append(f"{last['uploaded']} already on YouTube: those stay as they are there")
    lines += retakes_stay(last.get("retakes") or {})
    return Plan("card", text=f"Undo \"{last['label']}\"?", tool="undo", risk=WRITE, lines=lines,
                args={"id": last["id"]})


def retakes_stay(r: dict) -> list[str]:
    """#528: undoing a retake note doesn't undo the retake it led to; the card says so, and how."""
    out = [f"this sends {s} back to how it was reviewed; its retake stays (made, or on its way). To put "
           f"the old cut back once it's made, say 'undo retake {s}'" for s in r.get("made") or []]
    out += [f"its retake plan for {s} stays waiting; to drop it, say 'cancel plan {s}'" for s in r.get("planned") or []]
    return out[:3] + ([f"and {len(out) - 3} more retakes stay"] if len(out) > 3 else [])


def _undo_apply(cfg: dict, card: dict) -> tuple[str, bool]:
    from .warroom.review import do_undo, recent_actions

    last = next((a for a in recent_actions(cfg) if not a["undone"]), None)
    if not last or last["id"] != card["args"]["id"]:
        return "Something else was done or undone since I asked: nothing done. Ask again.", False
    out = do_undo(cfg, last["id"])
    text = f"Undone: {last['label']}"
    if out["failed"]:
        text += f"; {len(out['failed'])} couldn't be: {out['failed'][0]['error'][:80]}"
    return text + (f"; {out['note']}" if out.get("note") else "") + ".", bool(out["undone"])


# ---------- spends: `clippa <command>` in the background ----------

def _story_estimate(cfg: dict) -> str:
    """What a story has cost before (the ledger, model spend per story-* stream), and the caps."""
    per: dict[str, float] = {}
    last: dict[str, str] = {}   # each story's latest ledger time: the last ten are the newest, not the dearest
    for r in costs.read(cfg["paths"]["costs"]) if cfg["paths"].get("costs") else []:
        if str(r.get("stream", "")).startswith("story-") and isinstance(r.get("usd"), int | float):
            per[r["stream"]] = per.get(r["stream"], 0.0) + r["usd"]
            last[r["stream"]] = max(last.get(r["stream"], ""), str(r.get("ts") or ""))
    caps = cfg["story"]["budget_usd"] + cfg["swarm"]["budget_usd"]
    seen = [per[s] for s in sorted(per, key=lambda s: last[s])[-10:]]
    typical = (f"~${sum(seen) / len(seen):.2f} in models (the last {len(seen)} stories)" if seen
               else "models ~$0.20-0.60")
    return f"{typical}, at most ${caps:.2f} ([story] and [swarm] budgets), plus Modal for the transcripts"


def _archive_fixup_prepare(cfg: dict, args: dict) -> Plan:
    """#446, agent-first: the repair of an archive item whose timeline check refused its source, as a
    card. No model or Modal cost, but disk time on the NAS: a card says how big the copy is, and
    nothing is offered while a show is live (the command itself refuses then too)."""
    from . import archive, services

    subject, item = str(args.get("subject") or "").strip(), str(args.get("item") or "").strip()
    if not subject or not item:
        return Plan("answer", text="Which item? Its subject and id, as its error names them.")
    if "/" in subject + item or "\\" in subject + item or ".." in subject + item:
        return Plan("answer", text=f"{subject!r} / {item!r} isn't an archive item.")
    it = archive.load_catalog(archive.subject_dir(cfg, subject)).get(item)
    if it is None:
        return Plan("answer", text=f"{subject} has no archive item {item!r} to repair.")
    if it.get("dir"):
        return Plan("answer", text=f"{item} is one of our streams: {archive._stream_fixup(it)} repairs it.")
    rec = services.recorder(cfg)
    if rec.get("error") or rec["live"]:
        why = f"{', '.join(rec['live'])} is live" if rec["live"] else "I can't tell whether a show is live"
        return Plan("answer", text=f"{why}; a repair rewrites a whole source on the NAS, so it waits "
                                   f"until the show is over.")
    try:  # read-only: item_source tidies the folder, which a preview must not do
        kept, src = archive.set_aside(archive.subject_dir(cfg, subject) / item)
        gb = src.stat().st_size / 1e9 if src is not None and kept is None else 0.0
    except OSError as e:
        return Plan("answer", text=f"{item}: its folder can't be read ({e.strerror or 'the share refused it'}).")
    if kept is not None:
        idir = archive.subject_dir(cfg, subject) / item
        return Plan("answer", text=f"{item} reads its kept {kept.name}, which can't be remuxed: "
                                   f"{archive.kept_advice(idir, kept)}.")
    if src is None:
        return Plan("answer", text=f"{item} has nothing set aside to repair.")
    lines = [f"{subject} / {item}: {src.name} remuxed with fresh timestamps",
             f"reads its {gb:.1f} GB three times and writes it once, on the NAS",
             "kept as it was if the remux comes out shorter, smaller or still jumping back",
             f"then `clippa archive transcribe {subject}` finishes it (Modal, as usual)"]
    return Plan("card", text=f"Repair {item}'s source?", tool="archive_fixup", risk=SPEND, lines=lines,
                estimate="no model or Modal cost; NAS disk time only",
                argv=["archive", "fixup", "--", subject, item], args={"subject": subject, "item": item})


def _strings(v) -> list[str]:
    """A list input as the model may send it: a list, one string, or nothing."""
    items = v if isinstance(v, list) else [v] if v else []
    return [t for t in (" ".join(str(x).split()) for x in items) if t]


def _story_prepare(cfg: dict, args: dict) -> Plan:
    brief = " ".join(str(args.get("brief") or "").split())
    if len(brief) < 8:
        return Plan("answer", text="What's the story? A sentence: who, what happened.")
    argv, lines = ["story", "new"], [f"brief: {brief}"]   # --opt=value and "--": no value reads as an option
    if args.get("days"):
        try:
            days = int(args["days"])
        except (TypeError, ValueError):
            return Plan("answer", text=f"How many days back? ({args['days']!r} isn't a number.)")
        argv.append(f"--days={days}")
        lines.append(f"the last {days} days")
    for p in _strings(args.get("people")):
        argv.append(f"--person={p}")
        lines.append(f"person: {p}")
    for u in _strings(args.get("urls")):
        if not re.match(r"https?://", u):
            return Plan("answer", text=f"{u!r} isn't a link.")
        argv.append(f"--url={u}")
        lines.append(f"video: {u}")
    argv += ["--", brief]
    lines.append("then `story plan` and `story cut --no-review` are yours (it never goes to review)")
    return Plan("card", text="Start a story?", tool="story", risk=SPEND, lines=lines,
                estimate=_story_estimate(cfg), argv=argv, args={"brief": brief})


def _cover_prepare(cfg: dict, args: dict) -> Plan:
    from .meta import load_assets
    from .thumbs.stage import FRAME_TOKENS, cover_prompts

    item, rows = find_item(cfg, args.get("item", ""))
    if not item:
        return _which(cfg, args.get("item", ""), rows, "make a new cover for")
    scfg = for_stream(cfg, item.stream_dir)
    file = item.state["file"].replace("\\", "/")
    asset = next((a for a in load_assets(item.stream_dir)
                  if a["video"].relative_to(item.stream_dir).as_posix() == file), None)
    if not asset:
        return Plan("answer", text=f"{item.short} has no cut video to pick a cover from.")
    thumbnail = scfg["thumbnail"]
    model = thumbnail["model"]
    if not model:
        return Plan("answer", text="[thumbnail] model is off: no cover picks.")
    _, system = cover_prompts(scfg, thumbnail, thumbnail["style"])
    frames = (thumbnail["clip_frames"] if asset["kind"] == "clip"
              else thumbnail["even_frames"] + thumbnail["heat_frames"])
    if thumbnail["style"] == "enquirer":   # thumbs adds face frames of the people seen most
        frames += thumbnail["face_people"] * thumbnail["face_frames"]
    one = llm.estimate(scfg, model, llm.tokens(system) + 300 + frames * (FRAME_TOKENS + 20), 200)
    check = llm.estimate(scfg, model, 20, 16)   # thumbs' key check before the pick
    row = _row(cfg, item)
    lines = [item_line(row), f"up to {frames} frames to {model}"]
    if row["uploaded"]:
        lines.append("already on YouTube: the new cover goes to Kitsu, Studio keeps the old one")
    return Plan("card", text=f"Pick a new cover for {item.short}?", tool="cover_redo", risk=SPEND,
                ref=item.ref, snapshot=snapshot(row), lines=lines,
                estimate=(f"~${one + check:.3f} for one {model} pick; up to ~${2 * one + check:.3f} "
                          "if the first is unusable and it asks once more"),
                args={"file": file, "asset": asset["id"]},
                argv=["thumbs", item.stream_dir.name, "--items", asset["id"], "--force"])


def precheck(cfg: dict, card: dict) -> str:
    """Before a spend card's job starts: "" to go ahead, or why not. A card about an item reads
    it again (decision, texts, upload) and checks its cut is the one the card was made for; a
    story has no item."""
    if not card.get("ref"):
        return ""
    item, _, stale = recheck(cfg, card)
    if stale:
        return stale
    want = (card.get("args") or {}).get("file")
    if want and item.state.get("file", "").replace("\\", "/") != want:
        return f"{item.short} was cut again since I asked: nothing spent. Ask again."
    return ""


# ---------- reads ----------

def _tz(cfg: dict) -> ZoneInfo:
    return ZoneInfo(cfg["schedule"]["timezone"])


def day_of(text: str, today: date) -> tuple[date, int] | None:
    """(first day, how many days) for "today", "tomorrow", "week", a weekday or YYYY-MM-DD."""
    t = (text or "today").strip().lower()
    if t in ("", "today", "now"):
        return today, 1
    if t == "tomorrow":
        return today + timedelta(days=1), 1
    if t in ("week", "this week", "next 7 days"):
        return today, 7
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for i, d in enumerate(days):
        if t in (d, d[:3]):
            return today + timedelta(days=(i - today.weekday()) % 7), 1
    try:
        return date.fromisoformat(t), 1
    except ValueError:
        return None


def _schedule(cfg: dict, args: dict) -> Plan:
    tz = _tz(cfg)
    now = datetime.now(tz)
    span = day_of(str(args.get("day") or "today"), now.date())
    if not span:
        return Plan("answer", text="Which day? today, tomorrow, a weekday, week or YYYY-MM-DD.")
    first, n = span
    entries = (jsonstate.read_or(cfg["paths"]["schedule"], {}) or {}).get("entries", [])
    rows = sorted((e for e in entries
                   if first <= datetime.fromisoformat(e["publish_at"]).astimezone(tz).date() < first + timedelta(days=n)),
                  key=lambda e: e["publish_at"])
    label = ("today" if (first, n) == (now.date(), 1) else "tomorrow" if n == 1 and first == now.date() + timedelta(days=1)
             else f"{first:%a %m-%d}" if n == 1 else f"{first:%m-%d} to {first + timedelta(days=n - 1):%m-%d}")
    if not rows:
        return Plan("answer", text=f"Nothing goes out {label}.")
    out = []
    for e in rows:
        t = datetime.fromisoformat(e["publish_at"]).astimezone(tz)
        state = " ✓ up" if e.get("status") == "uploaded" else " (pinned)" if e.get("source") == "pinned" else ""
        out.append(f"{t:%a %H:%M} {e['kind']}: {e['title'][:80]}{state}")
    return Plan("answer", text=f"{len(rows)} going out {label}:\n" + "\n".join(out))


def _unslotted(cfg: dict, args: dict) -> Plan:
    data = jsonstate.read_or(cfg["paths"]["schedule"], {}) or {}
    rows = [u for u in data.get("unscheduled", []) if u["reason"] not in ("rejected", "not approved", "pending")]
    if not rows:
        return Plan("answer", text="Every approved item has a slot.")
    by: dict[str, list[str]] = {}
    for u in rows:
        from .schedule import BACKFILL_WAIT

        label = u["reason"].split(":")[0] + (f", {BACKFILL_WAIT}" if u.get("backfill") else "")
        by.setdefault(label, []).append(u["key"])
    lines = [f"{reason}: {len(keys)} ({', '.join(k.split('/')[-1].split('_')[0] for k in keys[:6])}"
             + (", ..." if len(keys) > 6 else "") + ")" for reason, keys in sorted(by.items(), key=lambda x: -len(x[1]))]
    return Plan("answer", text=f"{len(rows)} approved items without a slot:\n" + "\n".join(lines))


ITEMS_SHOWN = 4   # per stream, in "what's waiting"


def _items(cfg: dict, args: dict) -> Plan:
    query = " ".join(str(args.get("query") or "").split())
    if query:
        rows = match_rows(_rows(cfg), query, limit=8)
        if not rows:
            return Plan("answer", text=f"No item matches {query!r}.")
        return Plan("answer", text="\n".join(f"{item_line(r)} [{actions.decision_text(r)}]" for r in rows))
    s = actions.status(cfg, links=False)
    rows = [r for r in s["streams"] if r["open"] or r["held"]]
    if not rows:
        return Plan("answer", text="Nothing is waiting on you.")
    waiting: dict[str, list[dict]] = {}
    for r in _rows(cfg):
        if r["decision"] in actions.OPEN:
            waiting.setdefault(r["stream"], []).append(r)
    lines = []
    for r in reversed(rows):   # the newest stream first
        c = r["counts"]
        parts = [f"{c[k]} {k.replace('_', ' ')}" for k in actions.OPEN if c.get(k)]
        if r["held"]:
            parts.append(f"{r['held']} held")
        lines.append(f"{stream_label(cfg, r['stream'])}: {', '.join(parts)}")
        mine = waiting.get(r["stream"], [])
        lines += [f"  {short_line(cfg, x, label=False)}" for x in mine[:ITEMS_SHOWN]]
        if len(mine) > ITEMS_SHOWN:
            lines.append(f"  and {len(mine) - ITEMS_SHOWN} more")
    return Plan("answer", text="Waiting on you:\n" + "\n".join(lines))


def _item(cfg: dict, args: dict) -> Plan:
    item, rows = find_item(cfg, args.get("item", ""))
    if not item:
        return _which(cfg, args.get("item", ""), rows, "see")
    r = _row(cfg, item)
    tz = _tz(cfg)
    lines = [item_line(r), f"{actions.decision_text(r)}"]
    if r["scheduled"]:
        lines.append(f"{'uploaded' if r['uploaded'] else 'scheduled'} {when_text(r['scheduled'], tz)}")
    elif r.get("dropped"):
        lines.append(f"not going out: {r['dropped']}")
    if r["comment"]:
        lines.append(f"note: {r['comment'][:200]}")
    if r["checks"]:
        lines.append("checks: " + "; ".join(r["checks"][:3]))
    if r["kitsu_url"]:
        lines.append(r["kitsu_url"])
    return Plan("answer", text="\n".join(lines))


def _retakes(cfg: dict, args: dict) -> Plan:
    from .retake import pending, review_dirs, waiting

    running = (cfg["paths"]["streams"] / ".retake.lock").exists()
    rows = pending(cfg)
    head = "A retake run is going. " if running else ""
    # #306: plans waiting for a yes, each in its words
    plans = [(d, k, h) for d in review_dirs(cfg)
             for k in (jsonstate.read_or(d / "retakes.json", {}) or {}) if (h := waiting(d, k))]
    text = []
    if plans:
        text.append(f"{len(plans)} retake plans waiting for a yes (apply, change or cancel):\n" + "\n".join(
            f"{d.name}/{k.split('_')[0]}: {(h.get('plan') or {}).get('summary') or h.get('comment', '')[:100]}"
            + "".join(f"\n  - {w}" for w in (h.get("words") or [])[:6]) for d, k, h in plans[:10]))
    if rows:
        text.append(f"{len(rows)} retake notes waiting:\n" + "\n".join(
            f"{d.name}/{k.split('_')[0]}: {r.get('comment', '')[:100]}" for d, k, r in rows[:10]))
    return Plan("answer", text=head + ("\n\n".join(text) if text else "No retake notes or plans waiting."))


# ---------- #306: a retake plan's answer, and Undo of a retake ----------

RETAKE_VERBS = {"apply": "Apply", "change": "Change", "cancel": "Cancel"}


def _retake_plan_prepare(cfg: dict, args: dict) -> Plan:
    from .retake import has_edits, waiting

    said = args.get("item", "")
    item, rows = find_item(cfg, said, keep=_by_retakes(cfg, lambda hs: any(h.get("result") == "proposed" for h in hs)))
    if not item:
        return _which(cfg, said, rows, "answer the retake plan of",
                      none=f"No item matching {said!r} has a retake plan waiting for an answer.")
    verb, text = args.get("answer", ""), " ".join(str(args.get("text") or "").split())
    if verb not in RETAKE_VERBS:
        return Plan("answer", text="Apply, change or cancel the plan?")
    h = waiting(item.stream_dir, item.key)
    if not h:
        return Plan("answer", text=f"{item.short} has no retake plan waiting for an answer.")
    p = h.get("plan") or {}
    if verb == "apply" and not has_edits(p):
        return Plan("answer", text=f"{item.short}'s plan changes nothing yet: "
                                   + (f"it asks: {p['question']}" if p.get("question") else "say what it should do instead."))
    if verb == "change" and not text:
        return Plan("answer", text="What should it do instead?")
    lines = [p.get("summary") or h.get("comment", ""), *(h.get("words") or [])]
    if verb == "change":
        lines.append(f"instead: {text} (it plans again: a model call, about $0.02)")
    what = {"apply": f"Apply the retake plan for {item.short}? It goes back for review once it's made.",
            "change": f"Ask for a new retake plan for {item.short}?",
            "cancel": f"Cancel the retake plan for {item.short}? Nothing changes."}[verb]
    return Plan("card", text=what, tool="retake_plan", risk=WRITE, ref=item.ref, lines=[x for x in lines if x],
                args={"answer": verb, "text": text, "plan": h["comment_id"], "round": len(h.get("talk") or [])})


def _last_retaken(cfg: dict) -> actions.Item | None:
    """The item whose undoable retake was made last, of those still in review and not on YouTube."""
    from .retake import undoable_newest_first

    for sdir, key, _ in undoable_newest_first(cfg["paths"]["streams"]):
        try:
            item = actions.resolve(cfg, f"{sdir.name}/{key}")
            if not _row(cfg, item)["uploaded"]:
                return item
        except (ClipperError, KeyError):   # gone from review since: the next one
            continue
    return None


def _retake_undo_prepare(cfg: dict, args: dict) -> Plan:
    from .retake import last_undoable, undo_plan, undoable

    if not (args.get("item") or "").strip():   # "undo the retake" (#528): the last one made
        item = _last_retaken(cfg)
        if not item:
            return Plan("answer", text="No retake to undo: only an item's last one, while it isn't on YouTube.")
    else:
        has_one = _by_retakes(cfg, last_undoable)
        item, rows = find_item(cfg, args["item"], keep=lambda r: not r.get("uploaded") and has_one(r))
        if not item:
            return _which(cfg, args["item"], rows, "undo the retake of",
                          none=f"No item matching {args['item']!r} has a retake to undo "
                               "(only an item's last one, while it isn't on YouTube).")
    h = undoable(item.stream_dir, item.key)
    if not h:
        return Plan("answer", text=f"{item.short} has no retake to undo (only its last one, once it's made).")
    if _row(cfg, item)["uploaded"]:
        return Plan("answer", text=f"{item.short} is on YouTube already: its cut can't change there.")
    _, words = undo_plan(item.stream_dir, item.state, h)
    return Plan("card", text=f"Undo {item.short}'s last retake? It goes back for review as a new revision.",
                tool="retake_undo", risk=WRITE, ref=item.ref,
                lines=[f"the retake: {h.get('summary') or h.get('comment', '')[:120]}", *words],
                args={"undo": h["comment_id"]})


def _retake_apply(cfg: dict, card: dict) -> tuple[str, bool]:
    """A retake plan's answer or an Undo, re-checked: the plan (or the retake) the card showed
    is still the one waiting (or the last)."""
    from .retake import undoable, waiting
    from .warroom.review import start_retake
    from .warroom.state import LOCK

    item, a = actions.resolve(cfg, card["ref"]), card["args"]
    with LOCK:
        if card["tool"] == "retake_undo":
            h = undoable(item.stream_dir, item.key)
            if not h or h["comment_id"] != a["undo"]:
                return f"{item.short}'s retakes changed since I asked: nothing done. Ask again.", False
            actions.retake_undo(cfg, item, WHO)
            done = f"Undoing {item.short}'s last retake"
        else:
            h = waiting(item.stream_dir, item.key)
            if not h or h["comment_id"] != a["plan"] or len(h.get("talk") or []) != a["round"]:
                return f"{item.short}'s retake plan changed since I asked: nothing done. Ask again.", False
            actions.retake_answer(cfg, item, a["answer"], WHO, a.get("text") or "")
            done = {"apply": f"Applied the retake plan for {item.short}",
                    "change": f"Asked for a new retake plan for {item.short}",
                    "cancel": f"Cancelled the retake plan for {item.short}; nothing changed"}[a["answer"]]
    if card["tool"] == "retake_undo" or a["answer"] != "cancel":
        done += "; Clippa is on it" if start_retake(cfg) else "; a retake run is going, this one is next"
    return done + ".", True


def _health(cfg: dict, args: dict) -> Plan:
    return Plan("answer", text="\n".join(f"{b['name']}: {b['state']}" + (f", {b['note']}" if b["note"] else "")
                                         for b in buddies(cfg)))


def _claims(cfg: dict, args: dict) -> Plan:
    from . import claims

    which = args.get("kind") if args.get("kind") in ("music", "clip") else ""
    return Plan("answer", text=claims.todo_report(claims.todo(cfg, which), show=10, which=which))


def _costs(cfg: dict, args: dict) -> Plan:
    period = "month" if str(args.get("period") or "").lower().startswith("m") else "today"
    if period == "month":
        rep = costs.report(cfg)
        top = ", ".join(f"{k} ${v:.2f}" for k, v in list(rep["by_stage"].items())[:5])
        return Plan("answer", text=f"{rep['month']}: ${rep['net_usd']:.2f} so far" + (f" ({top})" if top else ""))
    by = spend_today(cfg)
    if not by:
        return Plan("answer", text="Nothing spent today (UTC).")
    total = sum(by.values())
    top = ", ".join(f"{k} ${v:.2f}" for k, v in sorted(by.items(), key=lambda x: -x[1])[:6])
    return Plan("answer", text=f"Today (UTC): ${total:.2f} ({top})")


def spend_today(cfg: dict, stage: str | None = None) -> dict[str, float]:
    """Today's (UTC) spend by stage from the ledgers; stage: only that one."""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    out: dict[str, float] = {}
    for r in costs.entries(cfg):
        if str(r.get("ts", "")).startswith(today) and (stage is None or r.get("stage") == stage):
            k = r.get("stage") or "other"
            out[k] = out.get(k, 0.0) + float(r.get("usd") or 0)
    return out


def buddies(cfg: dict) -> list[dict]:
    """The buddy list: serve, the bot, the worker and the recorder from their heartbeats.
    state: online, idle, away (the recorder while a show is live), offline, or unknown."""
    from . import daemon, services, worker

    out = []
    for name, label in (("serve", "serve"), ("bot", "bot")):
        hb = daemon.heartbeat(cfg, name)
        jobs = sorted(j for j, st in (hb["data"].get("jobs") or {}).items() if st.get("running"))
        if hb.get("error"):
            out.append({"name": label, "state": "unknown", "note": "heartbeat unreadable"})
        elif not hb["up"]:
            note = "no heartbeat" if hb["age_s"] is None else f"last seen {hb['age_s'] / 60:.0f} min ago"
            out.append({"name": label, "state": "offline", "note": note})
        else:
            out.append({"name": label, "state": "online" if jobs else "idle",
                        "note": f"running {', '.join(jobs)}" if jobs else ""})
    busy = [r for r in worker.stream_rows(cfg, 1) if r["run"] == "running"]
    out.append({"name": "worker", "state": "online" if busy else "idle",
                "note": f"on {', '.join(r['stream'] for r in busy[:2])}" if busy else ""})
    rec = services.recorder(cfg)
    if rec.get("error"):
        out.append({"name": "recorder", "state": "unknown", "note": "heartbeat unreadable"})
    elif not rec["up"]:
        out.append({"name": "recorder", "state": "offline",
                    "note": "no heartbeat" if rec["age_s"] is None else f"last seen {rec['age_s'] / 60:.0f} min ago"})
    elif rec["live"]:
        out.append({"name": "recorder", "state": "away", "note": f"{', '.join(rec['live'])} is live"})
    else:
        out.append({"name": "recorder", "state": "idle", "note": "nothing live"})
    return out


# ---------- the catalog ----------

def _obj(props: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


def _write_tool(name: str) -> Tool:
    verb, params = CLI_WRITES[name]
    schema, help_ = schema_from_parser(("review", verb), {"item": ("item", True, ITEM["description"]), **params})
    return Tool(name, WRITE, help_, schema, _write_prepare(name, verb))


def build() -> dict[str, Tool]:
    story_schema, story_help = schema_from_parser(("story", "new"), {
        "brief": ("brief", True, ""), "days": ("days", False, ""),
        "person": ("people", False, "people the brief doesn't name"),
        "url": ("urls", False, "videos to transcribe whatever triage says")})
    tools = [
        Tool("releases", READ, "what goes out (or went out) on a day, from schedule.json",
             _obj({"day": {"type": "string", "description": "today, tomorrow, a weekday, week, or YYYY-MM-DD"}}),
             _schedule),
        Tool("unslotted", READ, "approved items without a release slot, and why", _obj({}), _unslotted),
        Tool("items", READ, "what is waiting on a decision; with query, items whose title or name match",
             _obj({"query": {"type": "string"}}), _items),
        Tool("item", READ, "one item: its decision, slot, notes, checks and Kitsu link",
             _obj({"item": ITEM}, ("item",)), _item),
        Tool("retakes", READ, "retake plans waiting for a yes, retake notes not acted on yet, and whether a "
             "retake run is going", _obj({}), _retakes),
        Tool("health", READ, "serve, the bot, the worker and the recorder, from their heartbeats", _obj({}), _health),
        Tool("costs", READ, "what was spent today (UTC) or this month, by stage",
             _obj({"period": {"type": "string", "enum": ["today", "month"]}}), _costs),
        Tool("claims", READ, "uploads still claimed on YouTube (songs, film or TV), blocked first: each claim's "
             "time in the video and its Studio link, from the last claims import",
             _obj({"kind": {"type": "string", "enum": ["music", "clip"]}}), _claims),
        *(_write_tool(n) for n in CLI_WRITES),
        Tool("bulk", WRITE, "approve, reject, hold, release or reopen several items on one card: named "
             "items, or every item of a kind, from a stream, or matching words (only those it fits)",
             _obj({"verb": {"type": "string", "enum": list(BULK_VERBS)},
                   "items": {"type": "array", "items": {"type": "string"},
                             "description": "item names (s02, c03, comp-dsp), when they named them"},
                   "kind": {"type": "string", "enum": list(KINDS),
                            "description": "comps/compilations, segments, Shorts, clips (pick)"},
                   "stream": {"type": "string", "description": "a stream id, kick-131151926"},
                   "query": {"type": "string", "description": "words from the titles"},
                   "reason": {"type": "string", "description": "reject only: why"}}, ("verb",)),
             _bulk_prepare),
        Tool("undo", WRITE, "undo the last review action made here or in the war room (an approve, "
             "reject, hold, pin, retake note...), as the war room's Undo does. Not a retake's cut, title "
             "or cover: undoing a retake is retake_undo", _obj({}), _undo_prepare),
        Tool("retake_plan", WRITE, "answer an item's retake plan waiting for a yes: apply it, change it (say "
             "what it should do instead: it plans again) or cancel it",
             _obj({"item": ITEM, "answer": {"type": "string", "enum": list(RETAKE_VERBS)},
                   "text": {"type": "string", "description": "change only: what it should do instead"}},
                  ("item", "answer")), _retake_plan_prepare),
        Tool("retake_undo", WRITE, "undo an item's last retake: its cut, title, cover and so on as they were, "
             "sent for review as a new revision. Use it whenever an undo mentions a retake. "
             "Leave item out only when they named none: then it's the last retake made", _obj({"item": ITEM}), _retake_undo_prepare),
        Tool("slot", WRITE, "pin an approved item to the next open release slot of its kind",
             _obj({"item": ITEM}, ("item",)), _slot_prepare),
        Tool("story", SPEND, story_help, story_schema, _story_prepare),
        Tool("archive_fixup", SPEND, "repair an archive item whose source's timeline jumps back (its "
             "error names the subject and item): remux it so the next archive transcribe finishes it",
             _obj({"subject": {"type": "string", "description": "the archive subject"},
                   "item": {"type": "string", "description": "the item's id"}}, ("subject", "item")),
             _archive_fixup_prepare),
        Tool("cover_redo", SPEND, "pick a new cover for an item (a vision call, maybe a second), attached in Kitsu",
             _obj({"item": ITEM}, ("item",)), _cover_prepare),
    ]
    return {t.name: t for t in tools}


_CATALOG: dict[str, Tool] | None = None


def catalog() -> dict[str, Tool]:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = build()
    return _CATALOG


def prepare(cfg: dict, name: str, args: dict) -> Plan:
    """The one way into a tool: an unknown name is refused, never guessed at."""
    tool = catalog().get(name)
    if tool is None:
        raise ClipperError(f"{name!r} isn't something I can do from here")
    if not isinstance(args, dict):
        raise ClipperError("bad arguments")
    plan = tool.prepare(cfg, args)
    if plan.kind == "card" and tool.risk == READ:   # a read never waits for a tap, nor acts
        raise ClipperError(f"{name} is a read")
    plan.tool, plan.risk = plan.tool or name, tool.risk if plan.kind == "card" else plan.risk
    return plan

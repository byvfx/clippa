"""Per-item review actions for the CLI and Discord (`clippa review <verb>`, `clippa bot`).

Kitsu stays the record of every decision. Each action writes the item's task status
(with a comment) or one of its custom columns, then refreshes that item in review.json
the way `clippa review sync` would, so `clippa schedule` treats it like an edit made
in Kitsu:
    approve   status approved; refused while a retake plan waits on the item (#534)
    reject    status rejected; the reason is the comment (kept for scoring examples)
    changes   status retake; the comment says what to change
    reopen    status wfa (waiting for approval), to undo any of the above
    hold      Hold column on or off (schedule skips held items)
    pin       Publish at column: "2026-10-20 15:00", a date (that day's first slot), or
              empty to unpin
    retitle   YouTube title column
    description, hashtags, tags, playlist
              YouTube description / Hashtags / Tags (comma-separated) / Playlist columns;
              checked against YouTube's limits, never emptied (an empty column falls
              back to the generated metadata)
    thumbtext Thumbnail text column (2-4 words); the sync re-renders the .jpg
    resplit   a comment only: the segment is over [segments] split_over_s. No model call.
    retake_answer  apply, change or cancel the retake plan waiting on an item (#306): the
              plan lives in retakes.json; `clippa retake` makes or re-plans it
    retake_undo  put back what an item's last applied retake changed (#306): a new revision
Column changes also leave a "[clippa] ..." comment on the task, so Kitsu shows who
changed what. A person's title change on a video that's up renames it on YouTube first
(edit_meta's rename_live, youtube.retitle): the CLI, the bot, the war room (its edits, find
and replace, undo) and the chat. A retake's planned title does only once a person applies
the plan (#306), never when [retake] confirm is off.

Items are named <stream>/<key>, e.g. kick-131151926/c03_t01. The key's first part (c03,
s02) or any unique prefix works too, with the stream left out when only one stream has
that item.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import jsonstate, review, review_check
from .config import base, for_stream, show_args, stream_dir
from .errors import ClipperError
from .schedule import truthy
from .states import Decision
from .timefmt import length

OPEN = ("pending", "changes_requested")  # decisions still waiting on you


class PartlyDone(ClipperError):
    """Part of the action went through (a video renamed on YouTube) before the rest failed: the
    message says what did happen, so it isn't shown as "Nothing changed"."""


@dataclass
class Item:
    stream_dir: Path
    key: str
    state: dict  # its review_state.json entry

    @property
    def ref(self) -> str:
        return f"{self.stream_dir.name}/{self.key}"

    @property
    def short(self) -> str:
        """Stream plus the key's first part (c03, s02); unique within a stream."""
        return f"{self.stream_dir.name}/{self.key.split('_')[0]}"


def review_dirs(cfg: dict) -> list[Path]:
    """Streams published to Kitsu, oldest first."""
    return sorted(p.parent for p in cfg["paths"]["streams"].glob("*/review_state.json"))


def resolve(cfg: dict, ref: str, stream: str | None = None) -> Item:
    if "/" in ref:
        stream, ref = ref.rsplit("/", 1)
    dirs = [stream_dir(cfg, stream)] if stream else review_dirs(cfg)
    hits = []
    for d in dirs:
        state = jsonstate.read(d / "review_state.json", {})
        keys = ([k for k in state if k == ref] or [k for k in state if k.split("_")[0] == ref]
                or [k for k in state if k.startswith(ref)])
        hits += [Item(d, k, state[k]) for k in keys]
    if not hits:
        raise ClipperError(f"no review item {ref!r}" + (f" in {stream}" if stream else ""))
    if len(hits) > 1:
        raise ClipperError(f"{ref!r} matches {len(hits)} items: "
                         + ", ".join(h.ref for h in hits[:8]) + "; give more of the name")
    return hits[0]


# ---------- writing to Kitsu ----------

def _comment(gazu, item: Item, status_short: str | None, text: str) -> dict:
    """The comment, as Kitsu made it."""
    status = gazu.task.get_task_status_by_short_name(status_short) if status_short else None
    # read the task last: a column-only note keeps the status Kitsu has right now (Kitsu wants
    # one on every comment), not one read a call earlier that a reviewer may have changed since
    task = gazu.task.get_task(item.state["task_id"])
    return gazu.task.add_comment(task, status or {"id": task["task_status_id"]}, text)


def _set_columns(gazu, cfg: dict, item: Item, values: dict[str, str]) -> None:
    cfg = for_stream(cfg, item.stream_dir)
    proj = gazu.project.get_project_by_name(review.project_name(cfg))
    fmap = review.column_fields(gazu, proj)
    review.set_columns(gazu, fmap, review.ENTITY[item.state["kind"]], item.state["entity_id"], values,
                       strict=True)


def _status(cfg: dict, item: Item, short: str, text: str) -> None:
    cfg = for_stream(cfg, item.stream_dir)
    _comment(review.connect(cfg["review"]), item, short, text)


def _columns(cfg: dict, item: Item, values: dict[str, str], note: str) -> None:
    cfg = for_stream(cfg, item.stream_dir)
    gazu = review.connect(cfg["review"])
    _set_columns(gazu, cfg, item, values)
    _comment(gazu, item, None, f"{review.NOTE_PREFIX} {note}")


def _by(who: str) -> str:
    return f" ({who})" if who else ""


def _touched(item: Item, what: str, who: str) -> None:
    """A person acted on it: review_auto leaves it to a person from now on (an automatic
    approval, who "auto", doesn't count). Never fails the action itself."""
    from . import review_auto

    try:
        review_auto.touch(item.stream_dir, item.key, what, who)
    except (OSError, ValueError) as e:   # a lock timeout, a broken auto.json
        print(f"{item.ref}: couldn't note the action for auto-approval: {e}", file=sys.stderr)


def plan_waiting(item: Item) -> bool:
    """A retake plan waits on the item for Apply, Change it (or Answer) or Cancel (#306)."""
    from . import retake

    return retake.waiting(item.stream_dir, item.key) is not None


def approve(cfg: dict, item: Item, comment: str = "", who: str = "", sync: bool = True) -> dict:
    """sync=False: the decision only, no re-read of the item ({} back); review_auto syncs
    after it lets go of auto.json's lock. Refused while a retake plan waits on the item (#534):
    approving would pass it over, and the plan would still wait."""
    if plan_waiting(item):
        raise ClipperError(f"{item.ref}: a retake plan is waiting on it; apply or cancel the plan first")
    _touched(item, "approve", who)
    _status(cfg, item, "approved", comment or f"Approved{_by(who)}")
    return refresh(cfg, item) if sync else {}


def reject(cfg: dict, item: Item, reason: str, who: str = "") -> dict:
    if not reason.strip():
        raise ClipperError("reject needs a reason (it becomes a scoring example)")
    _touched(item, "reject", who)
    _status(cfg, item, "rejected", reason.strip())
    return refresh(cfg, item)


def changes(cfg: dict, item: Item, what: str, who: str = "") -> dict:
    if not what.strip():
        raise ClipperError("say what to change")
    _touched(item, "changes", who)
    _status(cfg, item, "retake", what.strip())
    return refresh(cfg, item)


def reopen(cfg: dict, item: Item, who: str = "") -> dict:
    _touched(item, "reopen", who)
    _status(cfg, item, "wfa", f"Reopened for review{_by(who)}")
    return refresh(cfg, item)


def restore(cfg: dict, item: Item, status_short: str, who: str = "") -> dict:
    """Put the task back to an earlier status (the war room's undo). The comment is a
    Clippa note, so the decision's reason stays the earlier comment (a retake isn't
    planned again, a reject keeps its scoring example)."""
    # back to approved (or done): a reject, send-back or reopen taken back, which review_auto
    # stops counting against an automatic approval; noted once Kitsu has it, since it clears
    back = review.DECISIONS.get(status_short) == Decision.APPROVED
    _touched(item, "undo back" if back else "undo", who)   # a person's from now on, before Kitsu
    _status(cfg, item, status_short, f"{review.NOTE_PREFIX} Undo: back to {status_short}{_by(who)}")
    if back:
        _touched(item, "undo to approved", who)
    return refresh(cfg, item)


def hold(cfg: dict, item: Item, on: bool = True, who: str = "") -> dict:
    # a person's from now on before Kitsu sees the release (Copilot on #520: else approve_due could
    # approve it in between); the hold taken back only once Kitsu has it, since that clears
    _touched(item, "hold" if on else "release", who)
    _columns(cfg, item, {"Hold": "true" if on else "false"},
             f"Hold {'on' if on else 'off'}{_by(who)}")
    if not on:
        _touched(item, "unhold", who)
    return refresh(cfg, item)


def pin(cfg: dict, item: Item, when: str, who: str = "") -> dict:
    cfg = for_stream(cfg, item.stream_dir)
    from .schedule import parse_when

    when = (when or "").strip()
    sc = cfg["schedule"]
    if when and not parse_when(when, ZoneInfo(sc["timezone"]), "00:00"):
        raise ClipperError(f"Publish at must be YYYY-MM-DD HH:MM or YYYY-MM-DD, not {when!r}")
    _touched(item, "pin", who)
    _columns(cfg, item, {"Publish at": when},
             (f"Publish at {when}" if when else "Unpinned") + _by(who))
    return refresh(cfg, item)


def check_title(title: str) -> str:
    title = " ".join((title or "").split())
    if not title:
        raise ClipperError("title is empty")
    if len(title) > 100:
        raise ClipperError(f"YouTube titles are at most 100 characters ({len(title)} given)")
    return title


TAG_BUDGET = 480  # what clippa/youtube.py keeps of YouTube's ~500-character tag limit


def _no_empty(name: str, value: str) -> str:
    if not value:  # publish refills an empty column, and upload falls back to the draft
        raise ClipperError(f"{name} is empty; an empty column falls back to the generated one")
    return value


def _yt_bytes(text: str) -> int:
    """Size as uploaded: clippa/youtube.py swaps < and > for 3-byte look-alikes."""
    return len(text.replace("<", "‹").replace(">", "›").encode("utf-8"))


def check_description(text: str) -> str:
    text = "\n".join(line.rstrip() for line in (text or "").strip().splitlines())
    size = _yt_bytes(text)
    if size > 5000:
        raise ClipperError(f"YouTube descriptions are at most 5000 bytes ({size} given)")
    return _no_empty("description", text)


def check_hashtags(text: str) -> str:
    return _no_empty("hashtags", review.hashtag_line(text))


def check_tags(text: str) -> str:
    tags = [" ".join(t.split()) for t in (text or "").split(",")]
    tags = [t for t in tags if t]
    long = [t for t in tags if len(t) > 100]
    if long:
        raise ClipperError(f"a tag is at most 100 characters: {long[0][:40]!r}…")
    total = sum(len(t) + 1 for t in tags)
    if total > TAG_BUDGET:
        raise ClipperError(f"tags come to {total} characters; YouTube allows about 500 and "
                         f"upload keeps the first {TAG_BUDGET}, so drop some")
    return _no_empty("tags", ", ".join(tags))


def check_playlist(text: str) -> str:
    return _no_empty("playlist", " ".join((text or "").split()))


STYLE_FIELDS = {"title": "title", "description": "description", "hashtags": "hashtags",
                "tags": "tags", "thumb_text": "thumbnail words"}


def style_issues(cfg: dict, values: dict[str, str]) -> list[dict]:
    """Warnings for viewer-facing text (#19), shown in the war room while editing and as a
    badge on cards. Never raises. values: title / description / hashtags / tags / thumb_text;
    cfg: the item's show config (its title prefix)."""
    from .bleep import Bleeper

    out: list[dict] = []
    bleeper = Bleeper({**cfg["bleep"], "mode": "bleep"})
    for field, text in values.items():
        text = text or ""
        name = STYLE_FIELDS.get(field, field)
        m = re.search(r"\bhosts?\b", text, re.IGNORECASE)
        if m:
            out.append({"field": field, "msg": f'{name} says "{m.group(0)}": name Andy and PPP '
                                                 "(or the show) instead"})
        bad = sorted({bleeper.mask(w) for w in re.findall(r"[\w'@$*-]+", text) if bleeper.hit(w)})
        if bad:
            out.append({"field": field, "msg": f"{name} has {', '.join(bad)} unmasked "
                                                 "(upload masks it; better fixed here)"})
    title = " ".join((values.get("title") or "").split())
    if title:
        full = review.full_title(cfg, title)
        if len(full) > 100:
            out.append({"field": "title", "msg": f"{len(full)} characters with the show prefix; "
                                                 "YouTube cuts titles at 100"})
    desc = (values.get("description") or "").strip()
    tags_line = review.hashtag_line(values.get("hashtags") or "")
    if desc and _yt_bytes(f"{desc}\n\n{tags_line}") > 5000:
        out.append({"field": "description", "msg": f"{_yt_bytes(desc)} bytes plus hashtags; "
                                                   "YouTube allows 5000"})
    tags = [t.strip() for t in (values.get("tags") or "").split(",") if t.strip()]
    if sum(len(t) + 1 for t in tags) > TAG_BUDGET:
        out.append({"field": "tags", "msg": f"tags come to {sum(len(t) + 1 for t in tags)} "
                                            f"characters; upload keeps the first {TAG_BUDGET}"})
    return out


# Kitsu column: (check, what the "[clippa] ..." note calls it)
META = {"YouTube title": (check_title, "Retitled"),
        "YouTube description": (check_description, "Description"),
        "Hashtags": (check_hashtags, "Hashtags"),
        "Tags": (check_tags, "Tags"),
        "Playlist": (check_playlist, "Playlist")}


def edit_meta(cfg: dict, item: Item, values: dict[str, str], who: str = "",
              rename_live: bool = False) -> dict:
    """Write some of the META columns (checked and normalized) in one Kitsu update.
    rename_live (a person's edit): a new title for a video that's up renames it on YouTube
    first, so a failed rename (no spare quota) changes nothing and the column never names a
    title YouTube doesn't have. Off for what no one looks at first (a retake's plan). The
    other columns of a video that's up stay Kitsu-only."""
    from . import youtube

    cfg = for_stream(cfg, item.stream_dir)
    values = {name: META[name][0](v) for name, v in values.items()}
    if not values:
        raise ClipperError("nothing to change")
    if "YouTube description" in values or "Hashtags" in values:
        row = describe(cfg, item.stream_dir)[item.key]
        desc = values.get("YouTube description", row["description"])
        tags_line = values.get("Hashtags", row["hashtags"])
        size = _yt_bytes(f"{desc}\n\n{tags_line}")
        if size > 5000:  # upload adds the hashtag line to the description
            raise ClipperError(f"description plus hashtag line is {size} bytes; "
                             "YouTube allows 5000")
    notes = []
    for name, v in values.items():
        label = META[name][1]
        notes.append(f"{label} edited" if "\n" in v or len(v) > 120 else f"{label}: {v}")
    live = youtube.on_youtube(cfg, item.ref) if rename_live and "YouTube title" in values else None
    if live and not live.get("gone_at"):   # deleted in Studio since: the column only
        live = youtube.retitle(cfg, item.ref, values["YouTube title"])
        notes.append("renamed on YouTube")
    else:
        live = None
    _touched(item, "edit", who)
    try:
        _columns(cfg, item, values, "; ".join(notes) + _by(who))
    except Exception as e:
        if live:   # re-raised as one line that says what did happen: the public part
            raise PartlyDone(f"renamed on YouTube ({live.get('url')}), but Kitsu's columns didn't change: {e}") from e
        raise
    return refresh(cfg, item)


def thumbtext(cfg: dict, item: Item, text: str, who: str = "") -> dict:
    """The refresh's sync sees the new column value and re-renders the thumbnail."""
    cfg = for_stream(cfg, item.stream_dir)
    from .thumbs import check_text, video_key

    text = check_text(cfg, " ".join(text.split()))
    thumbs = jsonstate.read(item.stream_dir / "thumbnails.json", {})
    if video_key(item.stream_dir / item.state["file"].replace("\\", "/")) not in thumbs:
        raise ClipperError(f"{item.ref} has no thumbnail yet; run clippa thumbs first")
    _touched(item, "thumbnail text", who)
    _columns(cfg, item, {review.THUMB_COL: text}, f"Thumbnail text: {text}{_by(who)}")
    return refresh(cfg, item)


def resplit(cfg: dict, item: Item, who: str = "") -> dict:
    """The Re-split button on a review card. A Kitsu comment, and the item waits for a person.
    It does not run `clippa segments` (that is a model call)."""
    cfg = for_stream(cfg, item.stream_dir)
    row = describe(cfg, item.stream_dir)[item.key]
    if not row.get("resplit"):
        raise ClipperError(f"{row['short']} is not over [segments] split_over_s")
    from .notify import over_phrase

    _touched(item, "re-split", who)
    sid = f"{item.key.split('_', 1)[0]}:kitsu"  # apart from a notice's ask, which wrote no comment
    if _asked_resplit(item.stream_dir, sid, who) is None:
        # one Kitsu comment per segment until `clippa segments` runs again, however many presses
        how = over_phrase(row.get("resplit_limit_s") or 0)
        try:
            _comment(review.connect(cfg["review"]), item, None,
                     f"{review.NOTE_PREFIX} Flagged for re-split. Over [segments] split_over_s ({how}).{_by(who)}")
        except Exception:
            _forget_resplit(item.stream_dir, sid)  # not in Kitsu: the next press tries again
            raise
    return refresh(cfg, item)


def retake_answer(cfg: dict, item: Item, verb: str, who: str = "", text: str = "", tag: str = "") -> dict:
    """apply / change (text: what to do instead) / cancel the item's waiting retake plan; tag:
    the plan it was given on (retake.plan_tag), refused if another waits now. Returns the
    retakes.json entry; the caller starts `clippa retake` for apply and change."""
    from . import retake

    _touched(item, f"retake {verb}", who)
    return retake.answer(for_stream(cfg, item.stream_dir), item.stream_dir, item.key, verb, who, text, tag)


def retake_undo(cfg: dict, item: Item, who: str = "") -> dict:
    """Put the item's last applied retake back (#306): its entry, for `clippa retake` to make."""
    from . import retake

    _touched(item, "retake undo", who)
    return retake.undo(for_stream(cfg, item.stream_dir), item.stream_dir, item.key, who)


def set_music(cfg: dict, item: Item, fixes: dict, who: str = "", songs: dict | None = None) -> dict:
    """The war room's Music list (#396 step 5): fixes chosen by hand for the item's music spans
    ({span id: fix}) go into music.json as hand spans, and a music retake is queued: every
    video over those stretches that isn't up yet is cut again (no model) and goes back for
    review. A span set to "cleared" or "song" (This is a song; songs: {span id: {title,
    artist}}) teaches the song library instead (music_tile.mark) and gets its fix from that.
    Returns {"changes": [...], "note": ...}; the caller starts `clippa retake`."""
    from . import music, music_tile, retake

    cfg = for_stream(cfg, item.stream_dir)
    mc = cfg["music"]
    if mc["detector"] == "off":
        raise ClipperError("the music check is off for this show ([music] detector = \"off\")")
    if "replace" in (fixes or {}).values() and not mc["library"]:
        raise ClipperError("replace needs a folder of cleared music ([music] library); erase keeps the voices")
    rows = describe(cfg, item.stream_dir)
    if rows[item.key].get("uploaded"):
        raise ClipperError(f"{item.short} is on YouTube already: fix its music in Studio (Erase song), "
                           "which keeps its link and views")
    if not isinstance(fixes, dict) or not fixes:
        raise ClipperError("no music fixes to set")
    marks = {k: {**((songs or {}).get(k) or {}), "as": "cleared" if v == "cleared" else "song"}
             for k, v in fixes.items() if v in ("cleared", "song")}
    plain = {k: v for k, v in fixes.items() if k not in marks}
    # Keep, I listened: a keep someone heard and leaves in (the review check stops warning)
    heard = {k for k, v in plain.items() if v == "heard"}
    plain = {k: "keep" if k in heard else v for k, v in plain.items()}
    bad = sorted(f"{k}={v!r}" for k, v in plain.items() if v not in music.FIXES)
    if bad:
        raise ClipperError(f"not a music fix: {', '.join(bad)} (one of {', '.join(music.FIXES)})")
    if plain and marks:   # a span gone since the page loaded refuses before the library is taught
        have = {music._sid(s) for s in (jsonstate.read(music.music_json(item.stream_dir), {}) or {}).get("spans") or []
                if isinstance(s, dict)}
        gone = sorted(k for k in plain if k not in have)
        if gone:
            raise ClipperError(f"{item.stream_dir.name}: no music span {', '.join(gone)} any more "
                               "(the check ran again since the page loaded): reload and try again")
    # The library first: it can fail (a stretch too quiet to fingerprint, the source gone), and
    # then nothing is saved; set_fixes after it only refuses what was checked above.
    taught_changes = music_tile.mark(cfg, item.stream_dir, marks, who or "war room") if marks else []
    changes = music.set_fixes(item.stream_dir, plain, who or "war room", heard) if plain else []
    # A span sent on the fix it has already was saved before and not cut again (that retake
    # failed): it's cut again, unless a queued retake has it.
    have = {c["id"] for c in changes} | {c.get("id") for _, _, h in retake.queued(cfg, item.stream_dir.name)
                                         for c in (h.get("plan") or {}).get("music") or []}
    spans = {music._sid(s): s for s in (jsonstate.read_or(music.music_json(item.stream_dir), {}) or {}).get("spans") or []}
    changes += [{"id": k, "start_s": spans[k]["start_s"], "end_s": spans[k]["end_s"],
                 "label": spans[k].get("label") or "music", "was": spans[k]["fix"], "fix": spans[k]["fix"]}
                for k in plain if k not in have and k in spans and k not in heard]
    taught = ""
    if marks:
        changes += taught_changes
        n_c, n_s = sum(m["as"] == "cleared" for m in marks.values()), sum(m["as"] == "song" for m in marks.values())
        taught = "; ".join(p for p in (f"{n_c} cleared (left in, in every video)" if n_c else "",
                                       f"{n_s} added to the song library" if n_s else "") if p)
    # The review check's music findings, now: a Cleared song is cleared in every video of the
    # stream, and a hand keep or Cleared may need no re-cut (a re-cut item is checked again anyway).
    review_check.refresh_music(item.stream_dir, cfg, list(rows))
    if heard:
        taught = "; ".join(p for p in (taught, f"{len(heard)} kept, listened to") if p)
    if not changes:
        return {"changes": [], "note": f"Saved: {taught}. Nothing to cut again." if taught else "Nothing changed."}
    line = music.change_line(changes)
    _touched(item, "music", who)
    held = [k for k in retake.music_hits(item.stream_dir, changes) if not rows.get(k, {}).get("uploaded")]
    retake.queue_music(item.stream_dir, item.key, changes, line, who or "war room", [item.key, *held])
    return {"changes": changes, "note": f"Saved: {(taught + '; ') if taught else ''}{line}. Cutting again (no model "
                                         "calls); it comes back for review, and nothing it changes is uploaded before."}


def _forget_resplit(sdir: Path, sid: str) -> None:
    with jsonstate.update(sdir / "resplit_asks.json", {}) as data:
        data.pop(sid, None)


def _asked_resplit(sdir: Path, sid: str, who: str) -> dict | None:
    """Record a Re-split press in resplit_asks.json. The earlier ask when this segment was
    already flagged since segments.json last changed (a repeat press), else None. A rerun of
    `clippa segments` rewrites segments.json, so a press after it counts as new."""
    seg = sdir / "segments.json"
    since = datetime.fromtimestamp(seg.stat().st_mtime, UTC) if seg.exists() else None
    with jsonstate.update(sdir / "resplit_asks.json", {}) as data:
        old = data.get(sid)
        try:
            again = bool(old) and (since is None or datetime.fromisoformat(old["at"]) >= since)
        except (KeyError, TypeError, ValueError):  # a broken entry: this press counts
            again = False
        if again:
            return old
        # to the microsecond, as the mtime it is compared with: a press within a second after
        # `clippa segments` rewrote the file would otherwise count as one from before it
        data[sid] = {"at": datetime.now(UTC).isoformat(), "who": who}

    return None


def ask_resplit(cfg: dict, ref: str, who: str = "") -> str:
    """The Re-split button on a segment that is not in review. Records the ask (a repeat press
    says it was already flagged) and says the next command. No model call, and no Kitsu write
    (there is no task yet)."""
    from .notify import cut_label, over_phrase

    stream, _, sid = ref.partition("/")
    if not stream or not sid:
        raise ClipperError(f"{ref!r} needs a stream and a segment id")
    sdir = stream_dir(cfg, stream)
    try:
        from .segments import _split_limit

        limit = _split_limit(for_stream(cfg, sdir)["segments"])
    except (KeyError, TypeError):
        limit = 0.0
    old = _asked_resplit(sdir, sid, who)
    how = over_phrase(limit) if limit else "the limit"
    flagged = (f"Already flagged for re-split{_by(old.get('who', ''))}" if old
               else "Flagged for re-split")
    return (f"{cut_label(sid)} is over {how}. {flagged}. It is not in review. "
            f"`clippa segments {sdir.name} --force` splits it again.")


def refresh(cfg: dict, item: Item) -> dict:
    """Re-read this one item from Kitsu into review.json; returns its card data."""
    cfg = for_stream(cfg, item.stream_dir)
    review.sync(item.stream_dir, cfg, keys=[item.key], quiet=True)
    return describe(cfg, item.stream_dir)[item.key]


# ---------- one entry point for the bot and the war room ----------

ACTIONS = ("approve", "reject", "changes", "reopen", "hold", "pin", "edit", "thumbtext", "resplit")
REPLANS = ("approve", "reject", "changes", "reopen", "hold", "pin")  # these move the schedule

# #499: what each surface (the bot, the war room, Clippa chat) says once an action is done, one
# word per meaning (wiki Reviewing#the-same-words-on-each-surface). "release" and "unpin" are
# hold and pin turned off.
DONE_WORDS = {"approve": "Approved", "reject": "Rejected", "changes": "Sent back for a retake",
              "reopen": "Reopened", "hold": "Held", "release": "Released", "pin": "Pinned",
              "unpin": "Unpinned", "retitle": "Retitled", "thumbtext": "New thumbnail text",
              "edit": "Saved", "resplit": "Flagged for a re-split"}


def done_word(action: str, row: dict | None = None) -> str:
    """DONE_WORDS for `action`; a hold or a pin reads the row after it (`hold`, `publish_at`)
    to say whether it went on or off."""
    row = row or {}
    if action == "hold" and not row.get("hold"):
        action = "release"
    if action == "pin" and not row.get("publish_at"):
        action = "unpin"
    return DONE_WORDS.get(action, "Done")


# The review verbs that change one YouTube column, and the column each one edits. The CLI's
# `clippa review <verb>`, the bot's forms and the war room all go through decide().
EDITS = {"retitle": "YouTube title", "description": "YouTube description", "hashtags": "Hashtags",
         "tags": "Tags", "playlist": "Playlist"}


def decide(cfg: dict, item: Item, action: str, who: str, text: str = "", on: bool | None = None,
           values: dict[str, str] | None = None) -> dict:
    """One review action on one item; returns its card data. text: the note, reason, pin,
    thumbnail text or (for an EDITS verb) the column's new value; on: hold or release (None
    flips it); values: {Kitsu column: new value} for "edit"."""
    if action == "hold":
        return hold(cfg, item, (not refresh(cfg, item)["hold"]) if on is None else on, who)
    if action in EDITS:   # a person's: a new title renames a video that's up
        return edit_meta(cfg, item, {EDITS[action]: text}, who, rename_live=True)
    fn = {"approve": lambda: approve(cfg, item, text, who),
          "reject": lambda: reject(cfg, item, text, who),
          "changes": lambda: changes(cfg, item, text, who),
          "reopen": lambda: reopen(cfg, item, who),
          "pin": lambda: pin(cfg, item, text, who),
          "edit": lambda: edit_meta(cfg, item, values or {}, who, rename_live=True),
          "thumbtext": lambda: thumbtext(cfg, item, text, who),
          "resplit": lambda: resplit(cfg, item, who)}.get(action)
    if not fn:
        raise ClipperError(f"unknown action {action!r}")
    return fn()


def replan(cfg: dict, item: Item, action: str, row: dict, via=None) -> tuple[dict, str]:
    """After an action that moves the schedule ([discord] replan on): `clippa schedule`
    without a Kitsu sync, then the item's card data again and a note on where it landed.
    via(cfg): how to run it. The bot passes serve.replan (`clippa serve` owns schedule.json);
    a serve that isn't up leaves a note instead of failing the decision."""
    from . import schedule

    if not (cfg["discord"]["replan"] and action in REPLANS):
        return row, ""
    if via is None:
        schedule.run(cfg, sync_first=False)
    else:
        try:
            via(cfg)
        except ClipperError as e:
            return row, f"not replanned ({e}); the next hourly run will"
    row = describe(cfg, item.stream_dir)[item.key]
    if row["scheduled"]:
        return row, f"scheduled {row['scheduled'][:16].replace('T', ' ')}"
    if row["decision"] == "approved":
        if row["hold"]:
            return row, "held, not scheduled"
        return row, f"not going out: {row['dropped']}" if row.get("dropped") else "no free slot yet"
    return row, ""


def clipper_cmd(cfg: dict) -> list[str]:
    """The command line for a background `clippa` run with this config."""
    cmd = [sys.executable, "-m", "clippa.cli"]
    if base(cfg).get("_file"):
        cmd += ["--config", str(base(cfg)["_file"])]
    return cmd + show_args(cfg)   # a --show pin carries over, as cut's and the worker's do


# ---------- reading ----------

def schedule_entries(cfg: dict) -> dict[str, dict]:
    data = jsonstate.read(cfg["paths"]["schedule"], {}) or {}
    return {e["key"]: e for e in data.get("entries", [])}


def schedule_dropped(cfg: dict) -> dict[str, str]:
    """Approved items the scheduler let go (stale, over the stream's budget): key -> reason.
    One that backfill (#483) would still take says so: it goes once a slot frees."""
    from .schedule import BACKFILL_WAIT, DROPPED

    data = jsonstate.read(cfg["paths"]["schedule"], {}) or {}
    return {u["key"]: u["reason"] + (f"; {BACKFILL_WAIT}" if u.get("backfill") else "")
            for u in data.get("unscheduled", []) if u["reason"].startswith(DROPPED)}


def _segment_flags(cfg: dict, sdir: Path) -> tuple[float, set[str]]:
    """([segments] split_over_s, segment ids flagged for a re-split). 0 means the flag is off."""
    from .segments import _split_limit

    limit = _split_limit(cfg.get("segments") or {})
    flagged: set[str] = set()
    if limit:
        data = jsonstate.read_or(sdir / "segments.json", {}) or {}
        for s in data.get("segments") or []:
            if s.get("resplit") and s.get("id"):
                flagged.add(s["id"])
    return limit, flagged


def other_voices(seconds, limit: float) -> str:
    """A Short's other voices as a card shows them, only when over the limit:
    "22 s of other voices (limit 5 s)"."""
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return ""
    return f"{s:.0f} s of other voices (limit {limit:g} s)" if s > limit else ""


def is_held(fields: dict) -> bool:
    """The Hold column as Kitsu stores it (a checkbox: true, or text a person typed), read the
    way the scheduler reads it."""
    return truthy(fields.get("Hold") or "")


def describe(cfg: dict, sdir: Path, gazu=None, links: bool = True) -> dict[str, dict]:
    """Everything a card or list row shows, per item, from local files (review.json is
    as of the last sync). Kitsu is only asked for links older publishes didn't save, and not
    even that with links=False (`clippa status`: files only)."""
    cfg = for_stream(cfg, sdir)
    state = review.ensure_links(sdir, cfg, gazu) if links else jsonstate.load(sdir / "review_state.json")
    decisions = jsonstate.read(sdir / "review.json", {})
    sched = schedule_entries(cfg)
    dropped = schedule_dropped(cfg)
    try:
        outputs = {it["key"]: it for it in review.items(sdir, cfg["review"]["include"], cfg)}
    except FileNotFoundError:
        outputs = {}
    meta = jsonstate.read(sdir / "meta.json", {})
    checks = review_check.load(sdir)
    from . import review_auto

    autos = (review_auto.verdicts(cfg, sdir, state=state, decisions=decisions, checks=checks)
             if cfg["review"]["auto_approve"] else {})
    limit, flagged = _segment_flags(cfg, sdir)
    from . import retake as retake_mod
    from .notify import is_resplit

    ls = review.Listing()
    retakes = jsonstate.read_or(sdir / "retakes.json", {}) or {}
    out = {}
    for key, st in state.items():
        r = decisions.get(key, {})
        fields = r.get("fields") or {}
        proposed = st.get("fields", {})
        it = outputs.get(key, {})
        entry = sched.get(f"{sdir.name}/{key}")
        jpg = (sdir / st["file"].replace("\\", "/")).with_suffix(".jpg")
        v = autos.get(key)
        flag = is_resplit(st["kind"], key, it.get("duration_s"), limit, flagged)
        out[key] = {
            "ref": f"{sdir.name}/{key}", "short": f"{sdir.name}/{key.split('_')[0]}",
            "stream": sdir.name, "date": meta.get("started_at", "")[:10],
            "key": key, "kind": st["kind"],
            "title": fields.get("YouTube title") or proposed.get("YouTube title") or key,
            "hook": fields.get("Hook") or proposed.get("Hook") or "",
            "category": fields.get("Category") or proposed.get("Category") or "",
            "score": fields.get("Score") or proposed.get("Score") or "",
            "found_by": fields.get("Found by") or proposed.get("Found by") or "",
            "topic": fields.get("Topic") or proposed.get("Topic") or "",
            # #324: why it was picked, one line on the card (Pass B's reason; a segment's score_why)
            "why": it.get("why") or "",
            "duration_s": it.get("duration_s"),
            "decision": r.get("decision", "pending"), "status": r.get("status", "wfa"),
            "comment": r.get("comment", ""),
            "hold": is_held(fields),
            "other_voices": other_voices(fields.get("Other voices") or proposed.get("Other voices"),
                                         cfg["scoring"]["max_source_audio_s"]),
            "publish_at": fields.get("Publish at") or "",
            "scheduled": entry["publish_at"] if entry else "",
            "uploaded": bool(entry and entry.get("status") == "uploaded"),
            "dropped": "" if entry else dropped.get(f"{sdir.name}/{key}", ""),
            "youtube_url": fields.get("YouTube URL") or "",
            "kitsu_url": st.get("kitsu_url", ""), "episode_url": st.get("episode_url", ""),
            "thumb_text": fields.get(review.THUMB_COL) or proposed.get(review.THUMB_COL) or "",
            **{k: fields.get(n) or proposed.get(n) or "" for k, n in
               (("description", "YouTube description"), ("hashtags", "Hashtags"),
                ("tags", "Tags"), ("playlist", "Playlist"))},
            "thumbnail": jpg if ls.exists(jpg) else None,
            "thumb_mtime": ls.mtime(jpg),
            "file": sdir / st["file"].replace("\\", "/"), "preview": sdir / "review" / f"{key}.mp4",
            "revision": st.get("revision"), "synced_at": r.get("updated_at"),
            "checks": [f["text"] for f in review_check.findings_of(checks, key)],
            # #259 B: "approves itself Sat 14:30 unless you act", "waits for you: held"...
            # auto_state / auto_at let the card use a Discord <t:UNIX:R> countdown.
            "auto": review_auto.note(v, cfg["schedule"]["timezone"]),
            "auto_state": v.state if v else "",
            "auto_at": v.at.isoformat(timespec="seconds") if v and v.at else "",
            "resplit": flag,
            "resplit_limit_s": limit if flag else 0,
            # #306: a reject whose reason reads like a fix: "make it a retake instead?"
            "retake_offer": r.get("decision") == "rejected" and not (entry and entry.get("status") == "uploaded")
            and retake_mod.reads_like_a_fix(r.get("comment", "")),
            # #306: its last retake can be undone (the card's Undo retake button)
            "retake_undo": bool(retake_mod.last_undoable(retakes.get(key) or [])),
        }
    from . import music

    music_of = music.item_music(sdir, out)   # #396: each item's music stretches, and a line for its card
    for k, r in out.items():
        r["music"] = music_of.get(k, [])
        r["music_line"] = music.summary(r["music"])
    return out


def list_items(cfg: dict, stream: str | None = None, everything: bool = False,
               sync: bool = True) -> list[dict]:
    """Items still waiting on a decision (or all of them), oldest stream first."""
    dirs = [stream_dir(cfg, stream)] if stream else review_dirs(cfg)
    rows = []
    for d in dirs:
        if sync:
            review.sync(d, cfg, quiet=True)
        rows += [r for r in describe(cfg, d).values() if everything or r["decision"] in OPEN]
    return rows


def stale_at(cfg: dict, sdir: Path, meta: dict) -> datetime | None:
    """When a stream's approved items stop being scheduled (schedule.release_window, with the
    stream's own show and config.toml); None: never, or when its meta can't say."""
    from .schedule import release_window

    try:
        return release_window(cfg, sdir, {**meta, "duration_s": meta.get("duration_s") or 0})[1]
    except (ClipperError, KeyError, TypeError, ValueError):   # a broken config.toml too
        return None


def hold_waiting(fields: dict, stale: datetime | None, now: datetime) -> bool:
    """A held item that could still go out once released: pinned (Publish at, which the
    scheduler never lets go stale), or its stream not stale yet."""
    return is_held(fields) and (bool(fields.get("Publish at")) or stale is None or now <= stale)


def stream_counts(cfg: dict, sdir: Path, links: bool = False, now: datetime | None = None) -> dict:
    """One stream's decision counts from review_state.json and review.json alone: three small
    reads, where describe() opens every item's sidecar (1,913 reads over SMB for 41 streams made
    `clippa status` take a minute, #199). links=True asks Kitsu for links older publishes lack."""
    state = review.ensure_links(sdir, cfg) if links else jsonstate.load(sdir / "review_state.json")
    decisions = jsonstate.read(sdir / "review.json", {})
    meta = jsonstate.read(sdir / "meta.json", {})
    flagged_keys = review_check.flagged_keys(sdir)
    stale = stale_at(cfg, sdir, meta)
    now = now or datetime.now(ZoneInfo("UTC"))
    counts: dict[str, int] = {}
    held = waiting = flagged = 0
    for key in state:
        r = decisions.get(key, {})
        counts[r.get("decision", "pending")] = counts.get(r.get("decision", "pending"), 0) + 1
        flagged += key in flagged_keys and r.get("decision", "pending") in OPEN
        # only an approved item waits on its hold: a rejected one that arrived held is done with
        if r.get("decision") == "approved":
            fields = r.get("fields") or {}
            held += is_held(fields)
            waiting += hold_waiting(fields, stale, now)
    first = next(iter(state.values()), {})
    return {"stream": sdir.name, "date": meta.get("started_at", "")[:10], "title": meta.get("title", ""),
            "counts": counts, "held": held, "held_waiting": waiting, "flagged": flagged,
            "open": sum(counts.get(k, 0) for k in OPEN), "episode_url": first.get("episode_url", "")}


def status(cfg: dict, sync: bool = False, links: bool = True, now: datetime | None = None) -> dict:
    """Per stream: decision counts; plus what schedule.json has coming up. links=False never
    asks Kitsu, not even for an old item's missing link."""
    streams = []
    for d in review_dirs(cfg):
        if sync:
            review.sync(d, cfg, quiet=True)
        streams.append(stream_counts(cfg, d, links=links, now=now))
    data = jsonstate.read(cfg["paths"]["schedule"], {}) or {}
    tz = ZoneInfo(base(cfg)["schedule"]["timezone"])
    now = (now or datetime.now(UTC)).astimezone(tz)   # a caller's now (a test) for the schedule too
    upcoming = [e for e in data.get("entries", [])
                if now <= datetime.fromisoformat(e["publish_at"]) <= now + timedelta(days=7)]
    return {"streams": streams, "generated_at": data.get("generated_at"),
            "next_7_days": len(upcoming),
            "uploaded": sum(e.get("status") == "uploaded" for e in data.get("entries", [])),
            "next": upcoming[0] if upcoming else None}


# ---------- text for the CLI (and Discord's lists) ----------

def decision_text(r: dict) -> str:
    out = r["decision"].replace("_", " ")
    if r["hold"]:
        out += ", held"
    if r["publish_at"]:
        out += f", pinned {r['publish_at']}"
    return out


def row_line(r: dict) -> str:
    extra = f" | hook: {r['hook']}" if r["hook"] else ""
    return (f"{r['short']:<22} {r['kind']:<7} {length(r['duration_s']):>7}  "
            f"[{decision_text(r)}] {r['title']}{extra}")


def print_rows(rows: list[dict]) -> None:
    if not rows:
        print("nothing waiting for review")
    for r in rows:
        print(row_line(r))
        if r["comment"]:
            print(f"{'':24}note: {r['comment'][:150]}")
        if r["scheduled"]:
            print(f"{'':24}scheduled {r['scheduled']}")
        print(f"{'':24}{r['kitsu_url']}")
        print(f"{'':24}{r['preview'] if r['preview'].exists() else r['file']}")


def status_lines(s: dict) -> list[str]:
    lines = []
    for st in s["streams"]:
        c = st["counts"]
        parts = [f"{c.get(k, 0)} {k.replace('_', ' ')}" for k in
                 ("pending", "changes_requested", "approved", "rejected") if c.get(k)]
        held = f", {st['held']} held" if st["held"] else ""
        lines.append(f"{st['stream']} ({st['date']}): {', '.join(parts) or 'empty'}{held}")
    nxt = s["next"]
    lines.append(f"schedule: {s['next_7_days']} releases in the next 7 days, "
                 f"{s['uploaded']} uploaded"
                 + (f"; next {nxt['publish_at'][:16].replace('T', ' ')} {nxt['title']}"
                    if nxt else ""))
    return lines

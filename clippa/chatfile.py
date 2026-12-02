"""A chat log you already have, as an imported video's chat.jsonl (#434): `clippa fetch <file> --chat <log>`.

Read: TwitchDownloader's JSON (`.json` or `.json.gz`), chat-downloader's JSON or JSON lines,
yt-dlp's YouTube `live_chat.json`, and a `chat.jsonl` in clippa's own rows (another stream's, a
recorder's). Each becomes the rows the fetchers write (id, ts, user, type, content, t: twitch.py,
ytvod.py), so signals, scoring and the weekly read it as any VOD's chat.

A message's time is its offset into the video where the log has one (TwitchDownloader,
chat-downloader's replays, yt-dlp); a log with clock times only (a live capture, a Kick row) is
placed by meta.json's started_at, so it lines up only when that is the stream's real start.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import secrets
import zlib
from datetime import datetime
from pathlib import Path

from . import jsonstate
from .errors import ClipperError
from .timefmt import age_s

FORMATS = ("TwitchDownloader JSON (.json or .json.gz), chat-downloader JSON or JSON lines, "
           "yt-dlp's live_chat.json, clippa's chat.jsonl")


def _text(path: Path) -> str:
    try:
        raw = path.read_bytes()
        if raw[:2] == b"\x1f\x8b":  # TwitchDownloader's compressed output
            raw = gzip.decompress(raw)
        return raw.decode("utf-8-sig")
    except (OSError, EOFError, zlib.error) as e:  # (BadGzipFile is an OSError)
        raise ClipperError(f"{path.name}: couldn't read that chat log ({getattr(e, 'strerror', None) or e})") from None
    except UnicodeDecodeError:
        raise ClipperError(f"{path.name}: not a text chat log ({FORMATS})") from None


def _d(x) -> dict:
    """x if it is an object, else empty: a malformed log's odd value is a missing one, not a traceback."""
    return x if isinstance(x, dict) else {}


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _row(i: int, mid, offset, ts, user, content, kind: str = "message") -> dict | None:
    """One message in the common shape: an offset into the video (t) or a clock time (ts); None for
    one with no text or no usable time."""
    t, ts = _num(offset), _num(ts)
    if content is None or (t is None and ts is None):
        return None
    return {"id": str(mid if mid not in (None, "") else i), "t": t, "ts": ts,
            "user": user if isinstance(user, str) else None,
            "type": kind if isinstance(kind, str) and kind else "message", "content": str(content)}


def _twitch_downloader(doc: dict) -> tuple[list[dict], float]:
    """(the messages, the trim). A trimmed download keeps offsets into the whole VOD and its start in
    video.start, so that much comes off each one to match the trimmed video."""
    trim = _num(_d(doc.get("video")).get("start")) or 0.0
    out = []
    for i, c in enumerate(doc.get("comments") or []):
        if not isinstance(c, dict):
            continue
        who, msg = _d(c.get("commenter")), _d(c.get("message"))
        body = msg.get("body")
        if not isinstance(body, str):  # an older export keeps only the fragments
            frags = msg.get("fragments")
            body = "".join(str(_d(f).get("text") or "") for f in (frags if isinstance(frags, list) else [])) or None
        offset = _num(c.get("content_offset_seconds"))
        out.append(_row(i, c.get("_id"), None if offset is None else offset - trim, None,
                        who.get("name") or who.get("display_name"), body))
    return out, trim


def _chat_downloader(item: dict, i: int) -> dict | None:
    """chat-downloader: time_in_seconds on a replay, timestamp (microseconds) always."""
    if item.get("message_type") not in (None, "text_message", "paid_message"):
        return None  # membership, ban and other system rows: not the audience talking
    ts = _num(item.get("timestamp"))
    return _row(i, item.get("message_id"), item.get("time_in_seconds"),
                None if ts is None else ts / 1e6, _d(item.get("author")).get("name"), item.get("message"))


def _clippa(item: dict, i: int) -> dict | None:
    """A chat.jsonl row of clippa's own: t when it has one, else ts (a Kick or recorder row)."""
    return _row(i, item.get("id"), item.get("t"), item.get("ts"), item.get("user"), item.get("content"),
                item.get("type") or "message")


def parse(path: Path) -> tuple[list[dict], str]:
    """(the messages, which format it was). Raises ClipperError on a file of none of FORMATS or
    one with no messages."""
    text = _text(path)
    rows: list[dict | None] = []
    fmt = ""
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("comments"), list):
        rows, trim = _twitch_downloader(doc)
        fmt = "TwitchDownloader" + (f", trimmed: offsets from {trim:.0f} s into the VOD" if trim else "")
    elif isinstance(doc, list) and any(isinstance(x, dict) and "message" in x for x in doc):
        fmt = "chat-downloader"
        rows = [_chat_downloader(x, i) for i, x in enumerate(doc) if isinstance(x, dict)]
    else:  # one JSON object a line
        items = []
        for line in text.splitlines():
            try:
                x = json.loads(line)
            except ValueError:
                continue
            if isinstance(x, dict):
                items.append(x)
        if any("replayChatItemAction" in x for x in items):
            from .ytvod import chat_rows
            fmt = "yt-dlp live_chat"
            try:  # offsets, so t0 0
                found = chat_rows([json.dumps(x) for x in items if isinstance(x.get("replayChatItemAction"), dict)],
                                  0.0)
            except (KeyError, TypeError, AttributeError, ValueError):
                raise ClipperError(f"{path.name}: a live_chat.json clippa can't read") from None
            rows = [_row(i, r["id"], r["t"], None, r["user"], r["content"]) for i, r in enumerate(found)]
        elif any("content" in x and ("t" in x or "ts" in x) for x in items):
            fmt, rows = "clippa chat.jsonl", [_clippa(x, i) for i, x in enumerate(items)]
        elif any("message" in x and ("time_in_seconds" in x or "timestamp" in x) for x in items):
            fmt, rows = "chat-downloader", [_chat_downloader(x, i) for i, x in enumerate(items)]
    if not fmt:
        raise ClipperError(f"{path.name}: not a chat log clippa reads ({FORMATS})")
    msgs = [r for r in rows if r]
    if not msgs:
        raise ClipperError(f"{path.name}: a {fmt} file with no chat messages in it")
    return msgs, fmt


def rows_for(msgs: list[dict], meta: dict) -> tuple[list[dict], bool]:
    """(the chat.jsonl rows inside the video, sorted by time; whether any message was placed by
    clock time and so leans on started_at). The rest are left out: nothing reads them."""
    t0 = datetime.fromisoformat(meta["started_at"]).timestamp()
    length = float(meta.get("duration_s") or 0)
    out, by_clock = [], False
    for m in msgs:
        t = m["t"]
        if t is None:
            t, by_clock = m["ts"] - t0, True
        if 0 <= t < length:
            out.append({"id": m["id"], "ts": t0 + t, "user": m["user"], "type": m["type"],
                        "content": m["content"], "t": round(t, 3)})
    out.sort(key=lambda r: (r["t"], r["id"]))
    return out, by_clock


def add(cfg: dict, stream_dir: Path, path: Path, meta: dict, msgs: list[dict] | None = None) -> Path:
    """Write the log at `path` as stream_dir/chat.jsonl. A stream that has a chat.jsonl already keeps
    it: the same log again is a no-op, another one is refused (remove chat.jsonl to replace it).
    Done under the lock a worker takes the stream with (Copilot on #479): never while a run holds
    it, and two imports at once can't both find no chat and the second replace the first's."""
    sid = stream_dir.name
    if msgs is None:
        msgs, _ = parse(path)
    run_lock = stream_dir / ".run.lock"
    with jsonstate.locked(run_lock):
        if run_lock.exists():
            run = jsonstate.read_or(stream_dir / "run.json", {})
            if age_s(run.get("heartbeat")) <= cfg["worker"]["stale_minutes"] * 60:
                raise ClipperError(f"{sid}: being run now ({run.get('worker') or 'a worker'}); add the chat "
                                   f"once that run is done")
        return _add(stream_dir, path, meta, msgs)


def _add(stream_dir: Path, path: Path, meta: dict, msgs: list[dict]) -> Path:
    sid = stream_dir.name
    rows, by_clock = rows_for(msgs, meta)
    if not rows:
        hint = (" Its times are clock times, placed by meta.json's started_at: set that to when the "
                "stream began, then fetch again with --chat" if by_clock else
                " Is it this video's chat?")
        raise ClipperError(f"{sid}: none of the {len(msgs)} chat messages in {path.name} falls inside the "
                           f"video ({float(meta.get('duration_s') or 0) / 3600:.2f} h).{hint}")
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    out = stream_dir / "chat.jsonl"
    if out.exists():
        if out.read_text(encoding="utf-8") == body:
            print(f"{sid}: that chat is in already")
            return out
        raise ClipperError(f"{sid}: has a chat already; remove {sid}/chat.jsonl to put {path.name} in its place")
    tmp = out.with_name(f"chat.{os.getpid()}-{secrets.token_hex(3)}.tmp")  # each fetch its own
    try:
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(out)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise ClipperError(f"{sid}: couldn't write chat.jsonl ({e.strerror or e})") from None
    left = len(msgs) - len(rows)
    print(f"{sid}: {len(rows)} chat messages from {path.name}"
          + (f" ({left} outside the video, left out)" if left else ""))
    if by_clock and meta.get("started_from") != "given":
        print(f"  its times are clock times, placed by meta.json's started_at ({meta['started_at'][:16]}), which "
              f"wasn't given with --started: if the chat is out of step, set started_at to when the stream "
              f"began, remove chat.jsonl and fetch again with --chat")
    if (stream_dir / "windows.json").exists():  # signals ran without it
        print(f"  signals ran without a chat: `clippa run {sid} --from signals` uses it (scoring again "
              f"costs money)")
    return out

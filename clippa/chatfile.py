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
from datetime import datetime
from pathlib import Path

from .errors import ClipperError

FORMATS = ("TwitchDownloader JSON (.json or .json.gz), chat-downloader JSON or JSON lines, "
           "yt-dlp's live_chat.json, clippa's chat.jsonl")


def _text(path: Path) -> str:
    try:
        raw = path.read_bytes()
        if raw[:2] == b"\x1f\x8b":  # TwitchDownloader's compressed output
            raw = gzip.decompress(raw)
        return raw.decode("utf-8-sig")
    except (OSError, EOFError, gzip.BadGzipFile) as e:
        raise ClipperError(f"{path.name}: couldn't read that chat log ({getattr(e, 'strerror', None) or e})") from None
    except UnicodeDecodeError:
        raise ClipperError(f"{path.name}: not a text chat log ({FORMATS})") from None


def _row(i: int, mid, offset, ts, user, content, kind: str = "message") -> dict | None:
    """One message in the common shape: an offset into the video (t) or a clock time (ts)."""
    if content is None or (offset is None and ts is None):
        return None
    try:
        return {"id": str(mid if mid not in (None, "") else i), "t": None if offset is None else float(offset),
                "ts": None if ts is None else float(ts), "user": user, "type": kind or "message",
                "content": str(content)}
    except (TypeError, ValueError):
        return None


def _twitch_downloader(doc: dict) -> list[dict]:
    out = []
    for i, c in enumerate(doc.get("comments") or []):
        if not isinstance(c, dict):
            continue
        who, msg = c.get("commenter") or {}, c.get("message") or {}
        body = msg.get("body")
        if body is None:  # an older export keeps only the fragments
            body = "".join(f.get("text") or "" for f in msg.get("fragments") or [] if isinstance(f, dict)) or None
        out.append(_row(i, c.get("_id"), c.get("content_offset_seconds"), None,
                        who.get("name") or who.get("display_name"), body))
    return out


def _chat_downloader(item: dict, i: int) -> dict | None:
    """chat-downloader: time_in_seconds on a replay, timestamp (microseconds) always."""
    if item.get("message_type") not in (None, "text_message", "paid_message"):
        return None  # membership, ban and other system rows: not the audience talking
    ts = item.get("timestamp")
    return _row(i, item.get("message_id"), item.get("time_in_seconds"),
                None if ts is None else ts / 1e6, (item.get("author") or {}).get("name"), item.get("message"))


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
        fmt, rows = "TwitchDownloader", _twitch_downloader(doc)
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


def rows_for(msgs: list[dict], meta: dict) -> tuple[list[dict], int, bool]:
    """(chat.jsonl rows sorted by time, how many fall inside the video, whether any were placed by
    clock time and so lean on started_at)."""
    t0 = datetime.fromisoformat(meta["started_at"]).timestamp()
    length = float(meta.get("duration_s") or 0)
    out, inside, by_clock = [], 0, False
    for m in msgs:
        t = m["t"]
        if t is None:
            t, by_clock = m["ts"] - t0, True
        inside += 0 <= t < length
        out.append({"id": m["id"], "ts": t0 + t, "user": m["user"], "type": m["type"],
                    "content": m["content"], "t": round(t, 3)})
    out.sort(key=lambda r: (r["t"], r["id"]))
    return out, inside, by_clock


def add(stream_dir: Path, path: Path, meta: dict, msgs: list[dict] | None = None) -> Path:
    """Write the log at `path` as stream_dir/chat.jsonl. A stream that has a chat.jsonl already keeps
    it: the same log again is a no-op, another one is refused (remove chat.jsonl to replace it)."""
    sid = stream_dir.name
    if msgs is None:
        msgs, _ = parse(path)
    rows, inside, by_clock = rows_for(msgs, meta)
    if not inside:
        hint = (" Its times are clock times, placed by meta.json's started_at: set that to when the "
                "stream began, then fetch again with --chat" if by_clock else
                " Is it this video's chat?")
        raise ClipperError(f"{sid}: none of the {len(rows)} chat messages in {path.name} falls inside the "
                           f"video ({float(meta.get('duration_s') or 0) / 3600:.2f} h).{hint}")
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    out = stream_dir / "chat.jsonl"
    if out.exists():
        if out.read_text(encoding="utf-8") == body:
            print(f"{sid}: that chat is in already")
            return out
        raise ClipperError(f"{sid}: has a chat already; remove {sid}/chat.jsonl to put {path.name} in its place")
    tmp = out.with_name("chat.import.tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(out)
    print(f"{sid}: {len(rows)} chat messages from {path.name}"
          + (f" ({len(rows) - inside} outside the video, left out)" if inside < len(rows) else ""))
    if by_clock and meta.get("started_from") != "given":
        print(f"  its times are clock times, placed by meta.json's started_at ({meta['started_at'][:16]}), which "
              f"wasn't given with --started: if the chat is out of step, set started_at to when the stream "
              f"began, remove chat.jsonl and fetch again with --chat")
    if (stream_dir / "windows.json").exists():  # signals ran without it
        print(f"  signals ran without a chat: `clippa run {sid} --from signals` uses it (scoring again "
              f"costs money)")
    return out

"""A video already on disk as a stream (#434): `clippa fetch <path>`.

`clippa fetch D:/vods/show.mkv` leaves streams/local-<name>-<hash>/ with source.<ext> (a copy by
default; --link hardlinks it, --move moves it) and meta.json; a chat only with --chat (chatfile.py). Then `clippa run
<id>` as for any fetched VOD, or `fetch ... --run` (it shows the cost first). Several files, or
a folder (its videos, not its subfolders), each become a stream of their own. The show is `clippa --show <key> fetch ...` (written to meta.json as
that show's first channel, so every later command finds it); without it the base config applies.

The id is the file name's slug plus a short hash of the file's size and its first and last MiB:
quick on a share where reading a whole 10 GB file is not. A second import of the same file, under
any name, finds the stream it made before (meta.json's fingerprint) and does nothing, or puts the
video back when that stream's is gone (deleted, pruned). meta.json is written last, so a stream
folder without one is an import that didn't finish: fetching the file again finishes it, and after
a --move that stopped there, so does fetching the folder's own source.<ext>.
"""
from __future__ import annotations

import errno
import filecmp
import hashlib
import os
import re
import secrets
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, jsonstate, media
from .errors import ClipperError

PREFIX = "local-"
# What ffmpeg reads and the source.* glob keeps (media.source_file skips .part and .ytdl)
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".m4v", ".ts", ".webm", ".flv", ".avi", ".mpg", ".mpeg", ".wmv")
_EDGE = 1 << 20  # the fingerprint reads this much from each end


def is_path(arg: str) -> bool:
    """A fetch argument that names something on this machine rather than a url: a path that
    exists. A url (anything with "://", a `file:` url included) is never one."""
    if "://" in arg or arg.lower().startswith("file:"):
        return False
    try:
        return Path(arg).exists()
    except (OSError, ValueError):  # a name the system can't take (a url-ish string on Windows)
        return False


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s[:40].strip("-") or "video"


def fingerprint(path: Path) -> str:
    """sha1 of the file's size and its first and last MiB (all of it up to 2 MiB), as hex."""
    n = path.stat().st_size
    h = hashlib.sha1(str(n).encode())
    with open(path, "rb") as f:
        if n <= 2 * _EDGE:
            h.update(f.read())
        else:
            h.update(f.read(_EDGE))
            f.seek(n - _EDGE)
            h.update(f.read(_EDGE))
    return h.hexdigest()


STARTED_FROM = {  # meta.json "started_from": where started_at came from, as the import says it
    "given": "--started",
    "creation_time": "the video's creation date, which may be when it was saved, not streamed",
    "mtime": "the file's modified date, which may be when it was copied, not streamed",
}


def started_at(path: Path, given: str = "", tz: str = "") -> tuple[str, str]:
    """(ISO start time, where it came from: a STARTED_FROM key): `given` (a date or a datetime, in
    `tz`, the show's [schedule] timezone, unless it says otherwise), the container's
    creation_time, or the file's mtime."""
    if given:
        try:
            t = datetime.fromisoformat(given)
        except ValueError:
            raise ClipperError(f"--started {given!r}: an ISO date or time, e.g. 2026-11-24 or "
                               f"2026-11-24T20:00") from None
        if not t.tzinfo:  # the show's own clock, not this machine's (a NAS container runs in UTC)
            t = t.replace(tzinfo=ZoneInfo(tz)) if tz else t.astimezone()
        return t.isoformat(), "given"
    tag = media.creation_time(path)
    if tag:
        try:
            t = datetime.fromisoformat(tag.replace("Z", "+00:00"))
            if t.year > 1970:  # a muxer that writes 0 for "unknown"
                return (t if t.tzinfo else t.replace(tzinfo=UTC)).isoformat(), "creation_time"
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(), "mtime"


def find(streams: Path, fp: str) -> Path | None:
    """The stream an earlier import of this file made, by its fingerprint."""
    for m in sorted(streams.glob(f"{PREFIX}*/meta.json")):
        if _meta_fp(m.parent) == fp:  # one unreadable meta.json doesn't hide the others
            return m.parent
    return None


def _meta_fp(d: Path) -> str | None:
    """The fingerprint in d's meta.json: None with no meta.json, "unreadable" for one that can't be
    read or isn't a JSON object (Grok on #466: `null` or `[]` once crashed every import), and
    "none" for one without a fingerprint (not an import's, so never taken over)."""
    try:
        meta = jsonstate.read(d / "meta.json")
    except (OSError, ValueError):
        return "unreadable"
    if meta is None and not (d / "meta.json").exists():
        return None
    return (meta.get("fingerprint") or "none") if isinstance(meta, dict) else "unreadable"


def _place(src: Path, dest: Path, how: str, label: str) -> None:
    """src at dest, never half a file there: a stopped import's own source.* is taken as whole
    (fetching it finishes the import). A move on one drive is a single rename; across drives, and
    for a copy or a hardlink, the file goes through dest.part, and a move removes the original only
    once dest is whole, so a stopped one leaves the original and a .part the next fetch removes.
    Each fetch has a .part of its own (Copilot on #466): two fetches of one file at once never
    truncate or remove each other's copy, and the last whole one to be renamed in wins."""
    _drop_stale_parts(dest, label)
    part = dest.with_name(f"{dest.name}.{os.getpid()}-{secrets.token_hex(3)}.part")
    media.drop_output_link(dest, label)  # a link there would send the copy where it points
    try:
        if how == "move":
            try:
                os.replace(src, dest)
                return
            except OSError as e:
                if e.errno != errno.EXDEV:  # another drive: copied below, then the original removed
                    raise
        if how == "link":
            part.unlink(missing_ok=True)
            os.link(src, part)
        else:
            print(f"{label}: copying {src.stat().st_size / 1e9:.1f} GB", flush=True)
            shutil.copyfile(src, part)
        os.replace(part, dest)
        if how == "move":
            src.unlink()
    except OSError as e:
        part.unlink(missing_ok=True)
        hint = ("; a hardlink needs the file on the same drive as the streams folder, drop --link to copy"
                if how == "link" else "")
        raise ClipperError(f"{label}: couldn't {how} the video into the stream folder "
                           f"({e.strerror or e}){hint}") from None


STALE_PART_S = 15 * 60  # a copy in progress writes to its .part all the time


def _drop_stale_parts(dest: Path, label: str) -> None:
    """Remove the .part a stopped fetch left (untouched for STALE_PART_S; a fetch still copying
    keeps its own fresh), so a killed copy of a 10 GB file doesn't stay in the folder for good."""
    for p in dest.parent.glob("source*.part"):
        try:
            if media.link_or_raise(p, label) or time.time() - p.stat().st_mtime > STALE_PART_S:
                p.unlink(missing_ok=True)
        except (OSError, ClipperError):  # gone already, or the share won't say: the next fetch tries
            continue


def _channel(cfg: dict) -> str:
    """The channel meta.json gets: the pinned show's first (`clippa --show <key>`), so for_stream
    finds that show from it later, or "local" for the base config. A show with no channel of its
    own is refused: for_show would hand back the base [kick] channel, which may be another show's."""
    if not cfg.get("_pinned"):
        return "local"
    key = cfg["show"]["key"]
    channels = config.base(cfg)["shows"][key]["channels"]
    if not channels:
        raise ClipperError(f"[shows.{key}] has no channels; add one so its streams can be found as that "
                           f"show's (it needn't be a real Kick channel)")
    return channels[0]


def fetch(cfg: dict, path: str, how: str = "copy", title: str = "", started: str = "",
          chat: tuple[Path, list[dict]] | None = None) -> Path:
    """Import one video file; returns its stream folder. how: copy, link or move. chat: (a chat log,
    its messages, from chatfile.parse) for the stream's chat.jsonl; a new import's goes in before
    meta.json, so the worker (take_local) never takes the stream without it (Copilot on #479)."""
    src = Path(path)
    if src.is_dir():
        raise ClipperError(f"{src.name}: a folder; fetch_all() takes folders")
    if how == "move" and media.link_or_raise(src, src.name, "the file"):
        # a rename moves the link itself, whose (relative) target then resolves from the stream folder
        raise ClipperError(f"{src.name}: a link; --move would move the link, not the video. Drop "
                           f"--move to copy it, or move the file it points to")
    ext = src.suffix.lower()
    if ext not in VIDEO_EXTS:
        raise ClipperError(f"{src.name}: not a video file clippa takes ({', '.join(VIDEO_EXTS)})")
    streams = Path(cfg["paths"]["streams"])
    resume = _unfinished(streams, src)  # this is a stopped import's own source: finish that one
    channel = _channel(cfg)
    media.size(src)  # a video stream, or ClipperError: Shorts, faces and covers need one
    duration = media.duration(src)
    fp = fingerprint(src)
    old = None if resume else find(streams, fp)
    if old and _has_source(old):
        media.refuse_link_stream(cfg, old)  # Copilot on #466: a link in the folder's place is no stream of ours
        print(f"{old.name}: already imported; `clippa run {old.name}` runs it")
        _add_chat(cfg, old, chat)
        return old
    d = resume or old or _new_folder(streams, src, fp)
    sid = d.name
    media.refuse_link_stream(cfg, d)  # before mkdir takes a link for a folder and writes go through it
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"source{ext}"
    # before the copy: a copy's mtime is now
    start, start_from = started_at(src, started, cfg["schedule"]["timezone"])
    if old:  # a link left as its source, under any extension, would still be the one source_file finds
        for p in sorted(d.glob("source.*")):
            media.drop_output_link(p, sid)
    if not resume:
        # A copy that finished before meta.json was written is kept if it is this file's bytes
        if not (dest.exists() and not media.link_or_raise(dest, sid) and fingerprint(dest) == fp):
            _place(src, dest, how, sid)
        elif how == "move":  # (src is outside the streams folder: never the stream's own source)
            # The fingerprint reads only the edges: before the original goes, all of its bytes.
            # Another video there is a stopped import's only copy, so neither is touched.
            if not filecmp.cmp(src, dest, shallow=False):
                raise ClipperError(f"{sid}: that stream's video is another file (same name, same "
                                   f"short hash); rename this file and fetch it again")
            try:
                src.unlink()
            except OSError as e:  # a file open in a player (Grok on #466): one line, and meta.json waits
                raise ClipperError(f"{sid}: the video is in the stream folder, but --move couldn't remove "
                                   f"the original ({e.strerror or e}); close what has it open and fetch "
                                   f"it again, or drop --move") from None
    if old:  # its video was gone (deleted, or pruned): back now, and its meta.json stays as it was
        print(f"{sid}: video restored; `clippa run {sid}` runs it")
        _add_chat(cfg, d, chat)
        return d
    meta = {
        "stream_id": sid,
        "platform": "local",
        "channel": channel,
        "title": title or (sid if resume else src.stem),  # a resumed import's own name is gone
        "started_at": start,
        "started_from": start_from,
        "duration_s": round(duration, 3),
        "source": "" if resume else src.name,  # the name only: meta.json reaches messages and the war room
        "fingerprint": fp,
    }
    _add_chat(cfg, d, chat, meta)
    jsonstate.write(d / "meta.json", meta)
    print(f"{sid}: {meta['title']} ({duration / 3600:.2f} h); `clippa run {sid}` runs it")
    if start_from != "given":  # the date goes in titles' credits and the schedule: say where it's from
        print(f"  streamed {start[:10]}? That's {STARTED_FROM[start_from]}; if it's wrong, set "
              f"started_at in {sid}/meta.json before `clippa run` (or import with --started)")
    return d


def _add_chat(cfg: dict, d: Path, chat: tuple[Path, list[dict]] | None, meta: dict | None = None) -> None:
    """The chat log, if one was given, as d's chat.jsonl. meta: a new import's, not written yet; when
    the chat can't go in, it is written anyway (the video is in) and the error goes on."""
    if not chat:
        return
    from . import chatfile
    if meta is None:
        chatfile.add(cfg, d, chat[0], jsonstate.load(d / "meta.json"), chat[1])
        return
    try:
        chatfile.add(cfg, d, chat[0], meta, chat[1])
    except ClipperError:
        jsonstate.write(d / "meta.json", meta)
        raise


def videos(paths: list[str]) -> tuple[list[Path], list[str]]:
    """The files `clippa fetch <path>...` imports: each file as given, and every video file
    directly in each folder (not its subfolders), by name; each file once. And the folders that
    gave none (empty, or unlistable), said and passed over so the rest still go in; a lone one raises."""
    out: list[Path] = []
    failed: list[str] = []
    for p in map(Path, paths):
        if not p.is_dir():
            out.append(p)
            continue
        try:
            try:
                found = sorted(f for f in p.iterdir() if f.suffix.lower() in VIDEO_EXTS
                               and not f.name.startswith(".") and f.is_file())
            except OSError as e:
                raise ClipperError(f"{p.name}: couldn't list that folder ({e.strerror or e})") from None
            if not found:
                raise ClipperError(f"{p.name}: no video files in that folder ({', '.join(VIDEO_EXTS)})")
        except ClipperError as e:
            if len(paths) == 1:
                raise
            print(f"{p.name}: not imported: {e}")
            failed.append(p.name)
            continue
        out += found
    seen: set[Path] = set()
    unique = []
    listed: dict[Path, tuple[set[str], dict[str, list[str]]]] = {}
    for f in out:
        key = _real_case(f.resolve(), listed)  # a.mkv and A.MKV are one file on a Mac too
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique, failed


def fetch_all(cfg: dict, paths: list[str], how: str = "copy", title: str = "",
              started: str = "", chat: tuple[Path, list[dict]] | None = None) -> tuple[list[Path], list[str]]:
    """Import every file `paths` names (videos()): (their stream folders, the names of the files
    and folders that failed). One failure is reported and the rest still imported; a single
    file's raises."""
    files, failed = videos(paths)
    if len(files) > 1 and (title or started):
        raise ClipperError("--title and --started are for one file; fetch the others on their own")
    done = []
    for f in files:
        try:
            d = fetch(cfg, str(f), how, title, started, chat)
        except (ClipperError, OSError) as e:  # a locked or unreadable file: the others still go in
            if len(files) == 1 and not failed:
                if isinstance(e, OSError):
                    raise ClipperError(f"{f.name}: couldn't read it ({e.strerror or e})") from None
                raise
            print(f"{f.name}: not imported: {e.strerror or e if isinstance(e, OSError) else e}")
            failed.append(f.name)
            continue
        if d not in done:  # two names for one file (a hardlink): one stream
            done.append(d)
    return done, failed


def _has_source(d: Path) -> bool:
    """The stream's video is there, as a file of its own: a link in its place is no source (the
    import puts the video back, dropping the link first, since ffmpeg would write through it)."""
    try:
        return not media.link_or_raise(media.source_file(d), d.name)
    except ClipperError:
        return False


def _real_case(p: Path, listed: dict[Path, tuple[set[str], dict[str, list[str]]]] | None = None) -> Path:
    """An absolute `p` with each name as its folder spells it, where a name typed in another case
    matches one there (a file system that ignores case): Windows' resolve() gives the real case,
    macOS's keeps the typed one. A name with no single match is kept as typed. `listed` keeps each
    folder read, as its names and their lowercase index, for many paths in one call."""
    listed = {} if listed is None else listed
    out = Path(p.anchor)
    for part in p.parts[1:]:
        if out not in listed:
            try:
                names = {e.name for e in os.scandir(out)}
            except OSError:
                names = set()
            lower: dict[str, list[str]] = {}
            for n in names:
                lower.setdefault(n.lower(), []).append(n)
            listed[out] = names, lower
        names, lower = listed[out]
        same = lower.get(part.lower(), [])
        out = out / (part if part in names or len(same) != 1 else same[0])
    return out


def _unfinished(streams: Path, src: Path) -> Path | None:
    """The stream folder when `src` is a stopped import's own `source.*` (a local stream with no
    meta.json yet: a --move killed between the rename and meta.json), so fetching it finishes that
    import. Anything else inside the streams folder is refused: importing it would make a second
    stream of a video that is already one."""
    try:
        real, root = src.resolve(), streams.resolve()
    except (OSError, RuntimeError):  # a share that won't resolve: it can't be compared, so not refused
        return None
    listed: dict[Path, tuple[set[str], dict[str, list[str]]]] = {}
    real, root = _real_case(real, listed), _real_case(root, listed)  # as on Windows, on a Mac too
    if not real.is_relative_to(root):
        return None
    d = real.parent  # as the import wrote it, however the path was typed (Source.MKV, Local-...)
    if (real.stem.lower() == "source" and d.name.startswith(PREFIX) and d.parent == root
            and not (d / "meta.json").exists()):
        return streams / d.name  # the folder's own name under the streams path as configured
    raise ClipperError(f"{src.name}: already in the streams folder; `clippa run <stream>` runs a stream")


def _new_folder(streams: Path, src: Path, fp: str) -> Path:
    """streams/local-<slug>-<6 hex> for a file no stream has yet, refused when it is another
    file's stream (find() didn't match it, so the same short id is someone else's), finished or
    not: a --move stopped before meta.json leaves that file's only copy as the folder's source.*
    (Grok on #466), which this import must not replace."""
    d = streams / f"{PREFIX}{slug(src.stem)}-{fp[:6]}"
    if media.link_or_raise(d, d.name, "the stream folder"):
        return d  # nothing read through it: fetch's refuse_link_stream says why it is refused
    if _meta_fp(d) or any(_not_this_file(p, fp, d.name) for p in d.glob("source.*")
                          if p.suffix not in (".part", ".ytdl")):
        raise ClipperError(f"{d.name}: that stream is another file's (same name, same short hash); "
                           f"rename this file and fetch it again")
    return d


def _not_this_file(p: Path, fp: str, label: str) -> bool:
    """p (an unfinished import's source.*) holds other bytes than the file fingerprinted fp. A link
    is nobody's only copy (the import drops it); one that can't be read is one line, not a guess."""
    if media.link_or_raise(p, label):
        return False
    try:
        return fingerprint(p) != fp
    except OSError as e:
        raise ClipperError(f"{label}: couldn't read the {p.name} an earlier import left "
                           f"({e.strerror or e}); fix its permissions or remove it") from None

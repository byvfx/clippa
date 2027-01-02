"""Facts about media files, from ffprobe, a stream's source video, and the links no tool here may
write through."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import atomic, wiki
from .errors import ClipperError, exit_code


class ToolMissing(ClipperError):
    """The tool isn't installed: nothing it is asked for will work, so a caller that carries on past
    one file it couldn't read must not carry on past this."""


def run(cmd: list, what: str, tool: str = "", **kw) -> subprocess.CompletedProcess:
    """subprocess.run for a tool that must work (ffmpeg, ffprobe, `modal deploy`). Its failure is
    one line, "ffmpeg couldn't <what> (exit 1)": the raw CalledProcessError is a traceback with the
    whole command line in it, the share's paths too, in the log, the DM and the war room. The tool's
    own stderr goes to the log as it is. To do something else on a failure, catch ClipperError."""
    tool = tool or Path(cmd[0]).stem
    try:
        return subprocess.run(cmd, check=True, **kw)
    except subprocess.CalledProcessError as e:
        if e.stderr:   # captured, so not in the log yet
            print(e.stderr if isinstance(e.stderr, str) else e.stderr.decode("utf-8", "replace"),
                  end="", file=sys.stderr, flush=True)
        raise ClipperError(f"{tool} couldn't {what} (exit {exit_code(e.returncode)})") from None
    except FileNotFoundError:
        raise ToolMissing(f"{tool} not found: put it on PATH (" + wiki.page("Install") + ")") from None


def is_link(p: Path) -> bool:
    """A symlink, or on Windows a junction: `is_symlink()` is false for the latter and making one
    needs no privilege, so both are a link we did not write. A hard link is a regular file and is
    not detectable this way (it is only another name for the same bytes, so a guard can't refuse
    it); the timeline and duration checks are what catch a wrong file that got in as one."""
    return p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p))


def link_or_raise(p: Path, label: str, what: str = "") -> bool:
    """`is_link` for a guard that must have an answer before it reads or writes at `p` (#449): on
    Python 3.12 `is_symlink` and `isjunction` re-raise a stat the share refuses (EACCES, a stale
    handle), which would be a traceback out of a stage. That is one line naming `label` (the stream)
    and the system's reason, never a path: a guard that guessed would act through a name nobody
    could read. `what` names the thing in the message where its file name wouldn't (a stream
    folder's name is the label already)."""
    try:
        return is_link(p)
    except OSError as e:
        raise ClipperError(f"{label}: couldn't tell whether {what or p.name} is a link "
                           f"({e.strerror or 'the system refused it'})") from None


def refuse_link_stream(cfg: dict, d: Path) -> None:
    """#444: a fetch names the folder to write into, and `mkdir(exist_ok=True)` takes a link (a
    symlink, or on Windows a junction) as a folder: a download, a copy or a remux would all happen
    where it points. A link at that name, or a folder that resolves out of the streams tree, is
    refused before anything writes into it. The message names the folder only: it is logged, said
    in a chat and stored in run.json, so it carries no path and no url."""
    try:
        inside = d.resolve().is_relative_to(Path(cfg["paths"]["streams"]).resolve())
    except (OSError, RuntimeError):  # a share that won't resolve, or a link loop: nothing says it is ours
        inside = False
    if link_or_raise(d, d.name, "the stream folder") or not inside:
        raise ClipperError(f"{d.name}: that stream folder is a link or outside the streams folder; "
                           f"refusing to fetch into it")


def remove_link(p: Path) -> None:
    """Remove a link without touching what it names. A junction, and on Windows a symlink to a
    folder, are directories to `unlink`, which refuses them there: `rmdir` drops the link alone and
    the target keeps its contents. Any other link (a file, or a folder symlink on a platform whose
    `rmdir` won't take one) goes with `unlink`. An OSError goes to the caller, whose one line
    names the stream and the system's reason."""
    if hasattr(os.path, "isjunction") and os.path.isjunction(p):
        p.rmdir()
    elif os.name == "nt" and p.is_symlink() and p.is_dir():
        p.rmdir()
    else:
        p.unlink()


def drop_output_link(p: Path, label: str) -> None:
    """A link where ffmpeg is about to write with `-y`: ffmpeg follows it and would truncate what
    it names, so the link goes first (the link alone, never what it names). One that can't be
    removed is a one-line error naming the stream (label) and the system's reason, with no path.
    Inputs get the other half (#447): `-protocol_whitelist file` before each `-i` of a local file,
    so a file that is really a playlist can't send ffmpeg to an url (tests/test_ffmpeg_whitelist).
    A share that won't say whether the name is a link is one line too (link_or_raise, #449)."""
    if not link_or_raise(p, label):
        return
    try:
        remove_link(p)
    except OSError as e:
        raise ClipperError(f"{label}: couldn't drop the linked {p.name} "
                           f"({e.strerror or 'the system refused it'})") from None


def _probe(path: Path, entries: str, stream: str | None = None) -> str:
    # -protocol_whitelist file: every path here is a local file, so one that is really an HLS
    # playlist can't send ffprobe to a url. `-f` isn't needed: ffprobe still reads the file.
    args = ["ffprobe", "-v", "error", "-protocol_whitelist", "file"] + (
        ["-select_streams", stream] if stream else [])
    try:
        out = subprocess.run(args + ["-show_entries", entries, "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise ClipperError("ffprobe not found: install ffmpeg and put it on PATH ("
                           + wiki.page("Install") + ")") from None
    return out.stdout.strip() if out.returncode == 0 else ""


def try_duration(path: Path, video: bool = False) -> float | None:
    """Length in seconds, or None if ffprobe can't tell. video: the first video stream's
    length rather than the container's (a download with a longer audio track). Only the first CSV
    field is read: an ffprobe that appends a stream's side data as another field does not turn
    the length into no length."""
    out = _probe(path, "stream=duration" if video else "format=duration", "v:0" if video else None)
    try:
        return float(out.splitlines()[0].split(",")[0])
    except (IndexError, ValueError):
        return None


def creation_time(path: Path) -> str:
    """The container's creation_time tag ("" when it has none), as ffprobe prints it."""
    out = _probe(path, "format_tags=creation_time").splitlines()
    return out[0].split(",")[0].strip() if out else ""


def duration(path: Path) -> float:
    """Length in seconds; ClipperError if ffprobe can't tell."""
    d = try_duration(path)
    if d is None:
        raise ClipperError(f"ffprobe found no duration in {path}")
    return d


def size(path: Path) -> tuple[int, int]:
    """Width and height of the first video stream."""
    out = _probe(path, "stream=width,height", "v:0")
    try:
        w, h = out.split(",")[:2]
        return int(w), int(h)
    except ValueError:
        raise ClipperError(f"ffprobe found no video size in {path}") from None


def source_file(stream_dir: Path) -> Path:
    """The stream's source.* video, skipping downloads still in progress (a source.ts beside
    its source.ts.ytdl is one) and a Kick download's skip tally (source.ts.skipped)."""
    for p in sorted(stream_dir.glob("source.*")):
        if (not atomic.is_temp(p.name) and p.suffix not in (".part", ".ytdl", ".skipped") and "Frag" not in p.name
                and not p.with_name(p.name + ".ytdl").exists()):
            return p
    from .streams import pruned_note

    raise ClipperError(f"no source video in {stream_dir}{pruned_note(stream_dir)}")

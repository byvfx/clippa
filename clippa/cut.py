"""Cut clips out of the stream source with ffmpeg.

  segments      topic segments from segments.json (cut=true, or --items) -> segments/
  compilations  one long video per topic with >= compile_min_segments segments,
                joined in stream order, with YouTube chapters -> compilations/
  picks         Pass B picks from candidates.json, horizontal cut -> clips/

Segments copy the video (lossless, instant), and the audio too when it is AAC stereo with
nothing to bleep or fix; any other audio is encoded to AAC stereo (copy_audio_args), so every
segment of a stream can be joined with the others. A copy can only start on a keyframe
(Kick VODs: every ~4 s), so the start is moved back to the keyframe at or before it;
otherwise the video track starts late and players that ignore the offset play the
audio seconds behind. The audio starts at that same keyframe (#564). Picks are short and must
start on a word, so they re-encode (clip_codec) with frame-accurate seeking.

Segments run [cut] parallel at once. With [cut] backend = "nas" the whole command runs on
the NAS instead (on_nas), in a one-off container of the recorder image, next to the source.
"""

from __future__ import annotations

import bisect
import io
import json
import os
import shlex
import subprocess
import tarfile
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

from . import atomic, audioedit, jsonstate, media, music, wiki
from .config import for_stream, show_args
from .errors import ClipperError
from .media import source_file
from .segments import slug
from .states import numbered_picks
from .timefmt import hms


def keyframes(stream_dir: Path, src: Path) -> list[float]:
    """Video keyframe times in seconds from the start of the file (what -ss uses)."""
    cache = stream_dir / "keyframes.json"
    if cache.exists():
        return jsonstate.load(cache)
    probe = lambda args: media.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", *args, str(src)],
        f"read {src.name}'s keyframes", capture_output=True, text=True
    ).stdout
    start = float(probe(["-show_entries", "format=start_time", "-of", "csv=p=0"]).strip())
    out = probe(["-select_streams", "v:0", "-skip_frame", "nokey",
                 "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0"])
    kf = sorted(round(float(t) - start, 3) for t, *flags in
                (line.split(",") for line in out.splitlines() if line)
                if "K" in "".join(flags) and t != "N/A")
    jsonstate.write(cache, kf, indent=None)
    return kf


SEEK_BACK_S = 3 / 23   # how far ffmpeg backs an input seek off when the video has B-frames
AAC = ["-c:a", "aac", "-b:a", "192k"]
# The sample rates ffmpeg's AAC encoder takes; it refuses any other (192 kHz FLAC, 50 kHz PCM).
AAC_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def encode_args(codec: str, crf: int) -> list[str]:
    if codec == "copy":
        return ["-c", "copy"]
    if codec == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", str(crf), *AAC]
    if codec == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(crf), *AAC]
    if codec == "h264_vaapi":
        return ["-vaapi_device", "/dev/dri/renderD128", "-vf", "format=nv12,hwupload",
                "-c:v", "h264_vaapi", "-qp", str(crf), *AAC]
    return ["-c:v", codec, "-crf", str(crf), "-preset", "veryfast", *AAC]


class Format(NamedTuple):
    """What files must share for a join that copies them (the concat demuxer plays every file
    with the first one's codec settings)."""
    video: str
    audio: str
    rate: int
    channels: int

    def __str__(self) -> str:
        return f"{self.video}, {self.audio} {self.rate} Hz {self.channels} ch"


def media_format(path: Path) -> Format:
    """The format of the file's first video and first audio stream. Its audio is "aac" only for
    AAC-LC, which is what an encode gives: HE-AAC has the same codec name, rate and channels and
    is another bitstream, so it reads "aac (HE-AAC)" and is neither copied nor joined as plain AAC."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
         "stream=codec_type,codec_name,profile,sample_rate,channels", "-of", "json", str(path)],
        check=False, capture_output=True, text=True)
    if out.returncode:
        why = (out.stderr.strip().splitlines() or ["no reason given"])[-1].rsplit(": ", 1)[-1]   # without the path
        raise ClipperError(f"{path.name}: ffprobe couldn't read it: {why}")
    first = {}
    for s in json.loads(out.stdout)["streams"]:
        first.setdefault(s.get("codec_type"), s)
    for kind in ("video", "audio"):
        if kind not in first:
            raise ClipperError(f"{path.name}: no {kind} track; a cut needs video and sound")
    video, audio = first["video"], first["audio"]
    name = audio["codec_name"]
    if name == "aac" and audio.get("profile") != "LC":
        name = f"aac ({audio.get('profile') or 'unknown profile'})"
    return Format(video["codec_name"], name, int(audio["sample_rate"]), audio["channels"])


def cut_format(source: Format) -> Format:
    """What every cut of this source that copies the video comes out as (#560), with audio edits
    or without, so cut_compilations can join them: the source's own audio when that is AAC-LC
    stereo, else AAC stereo at its rate."""
    if source.audio == "aac" and source.channels == 2:
        return source
    return source._replace(audio="aac", rate=source.rate if source.rate in AAC_RATES else 48000, channels=2)


def copy_audio_args(source: Format, edited: bool) -> list[str]:
    """The audio arguments that give cut_format(source). The rate and channels are spelled out
    because an edit's filter graph can come out in others."""
    want = cut_format(source)
    if want == source and not edited:
        return ["-c:a", "copy"]
    return [*AAC, "-ar", str(want.rate), "-ac", "2"]


def ffmpeg_cut(src: Path, dst: Path, start: float, end: float, codec: str, crf: int,
               keyframe: float | None = None, bleep: tuple | None = None, fixes=None,
               video_seek: float | None = None) -> int:
    """keyframe: for re-encodes, seek the input to this keyframe (at or before start) and
    trim to `start` after decoding. Seeking a .ts straight to `start` can land past a
    keyframe, and the video then starts seconds after the audio.
    video_seek: for a codec copy, the seek that lands the video on its keyframe at `start`. The
    video is then an input of its own, and the audio is seeked to `start` exactly (#564): with one
    seek for both, encoded audio starts at the seek point, 0.15 s into the video on an .mkv.
    bleep: (Bleeper, words) to cover listed words in the audio. fixes: the music check's
    fixes (music.Fixes) to apply. A codec copy copies the video; what it does with the audio is
    copy_audio_args. Returns the number of bleeped spans."""
    seek = start if keyframe is None else keyframe + 0.005
    trim = [] if keyframe is None else ["-ss", f"{start - seek:.3f}"]
    maps, spans, stems = ["-map", "0:v:0", "-map", "0:a:0"], [], []
    script = atomic.beside(dst, ".txt")   # its own, and so its .cmd: another cut of dst has other edits
    edits, tone = [], None
    # Filters see time from the seek point, before the output trim.
    if bleep and bleep[0].on:
        bleeper, words = bleep
        spans = bleeper.intervals(words, start, end, seek)
        edits, tone = bleeper.edits(spans), bleeper.tone
    if fixes:
        edits += fixes.edits(start, end, seek)
    codecs = (["-c:v", "copy", *copy_audio_args(media_format(src), bool(edits))] if codec == "copy"
              else encode_args(codec, crf))
    if edits:
        audioedit.filter_script(edits, end - seek, script, tone)
        stems = [a for f in audioedit.stem_inputs(edits) for a in ("-protocol_whitelist", "file", "-i", f)]
        # inline, not -/filter_complex <file>: the NAS image's ffmpeg 5.1 lacks that (the
        # graph is one line; the stretches are in its .cmd file)
        maps = ["-filter_complex", script.read_text(encoding="utf-8"), "-map", "0:v:0", "-map", "[aout]"]
    video = []
    if video_seek is not None:   # last, so the graph's inputs (0:a, then the stems) keep their numbers
        video = ["-itsoffset", f"{video_seek - seek:.3f}", "-ss", f"{video_seek:.3f}",
                 "-protocol_whitelist", "file", "-i", str(src)]
        maps[maps.index("0:v:0")] = f"{1 + stems.count('-i')}:v:0"
        if "-filter_complex" not in maps:
            codecs += ["-copypriorss:a", "0"]   # copied audio: nothing from before `start` either
    try:
        with atomic.replacing(dst, ".mp4") as tmp:
            media.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *(["-ss", f"{seek:.3f}"] if seek else []),
                 "-protocol_whitelist", "file", "-i", str(src), *stems, *video, *trim, "-t", f"{end - start:.3f}",
                 *maps, *codecs, "-avoid_negative_ts", "make_zero",
                 "-movflags", "+faststart", str(tmp)], f"cut {dst.name}",
            )
    finally:
        atomic.drop(script)
        atomic.drop(script.with_suffix(".cmd"))
    return len(spans)


def make_bleep(stream_dir: Path, cfg: dict) -> tuple | None:
    from .bleep import Bleeper
    from .transcript import load_words

    b = Bleeper(cfg["bleep"])
    return (b, load_words(stream_dir)) if b.on else None


def keyframe_before(stream_dir: Path, src: Path, t: float) -> float:
    kf = keyframes(stream_dir, src)
    return kf[max(0, bisect.bisect_right(kf, t + 1e-3) - 1)]


def stream_entry(path: Path, entry: str) -> dict[str, float]:
    out = media.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
         "-show_entries", f"stream=codec_type,{entry}", "-of", "csv=p=0", str(path)],
        f"read {path.name}", capture_output=True, text=True).stdout
    return {kind: float(t) for kind, t in (l.split(",") for l in out.splitlines() if l)}


def stream_offsets(path: Path) -> dict[str, float]:
    return stream_entry(path, "start_time")


def stream_durations(path: Path) -> dict[str, float]:
    return stream_entry(path, "duration")


def sound_start(k: float) -> float:
    """Where in the stream the sound of a copy cut from keyframe k starts: at k, but near the start
    of the stream at 0 (copy_cut says why). A fix in between is in the file too."""
    return k if k > SEEK_BACK_S else 0.0


def copy_cut(stream_dir: Path, src: Path, dst: Path, start: float, end: float,
             bleep: tuple | None = None, fixes=None) -> tuple[float, int]:
    """Cut with the video copied, starting on the keyframe at or before `start` (bleeped, and the
    music check's fixes applied: ffmpeg_cut). Returns that start and the number of bleeped spans."""
    k = keyframe_before(stream_dir, src, start)
    # ffmpeg backs an input seek off by 3/23 s when the video has B-frames (Kick's does).
    # MPEG-TS then lands on the keyframe at or after that point, so a hair past k is right;
    # indexed containers (the recorder's .mkv) land on the one at or before it, so the seek
    # has to clear the back-off or it copies a whole extra GOP ahead of the audio.
    # That back-off can't go below 0: near the start the sound is read from the first byte instead
    # (an .flv's lands 1.3 s in), up to 0.13 s ahead of the picture, which the join allows for.
    n = ffmpeg_cut(src, dst, sound_start(k), end, "copy", 0, bleep=bleep, fixes=fixes,
                   video_seek=k + (0.005 if src.suffix == ".ts" else 0.15))
    # the new file is in place: the old sidecar goes before the checks, so a cut that fails
    # them doesn't leave it vouching for this file
    dst.with_suffix(".json").unlink(missing_ok=True)
    check_sync(dst)
    got = stream_durations(dst).get("video", 0)
    if abs(got - (end - k)) > 0.5:
        raise ClipperError(f"{dst.name}: {got:.1f}s of video for {end - k:.1f}s from keyframe "
                         f"{k}; the seek missed it")
    return k, n


def check_sync(path: Path) -> None:
    # ~0.1 s of video offset is normal (B-frame delay, covered by the MP4 edit list).
    off = stream_offsets(path)
    if abs(off.get("video", 0) - off.get("audio", 0)) > 0.25:
        raise ClipperError(f"{path.name}: audio/video start {off}; the cut is out of sync")


def write_sidecar(path: Path, data: dict) -> None:
    jsonstate.write(path.with_suffix(".json"), data)


def cut_segments(stream_dir: Path, cfg: dict, ids: list[str] | None = None) -> None:
    cfg = for_stream(cfg, stream_dir)
    data = jsonstate.load(stream_dir / "segments.json")
    segs = [s for s in data["segments"] if (s["id"] in ids if ids else s["cut"])]
    src = source_file(stream_dir)
    out_dir = stream_dir / "segments"
    out_dir.mkdir(exist_ok=True)
    bleep, fx = make_bleep(stream_dir, cfg), music.fixes(stream_dir, cfg)
    keyframes(stream_dir, src)  # once, before the threads share the cache

    def one(s: dict) -> None:
        dst = out_dir / s["file"]
        t = time.time()
        s["cut_start_s"], s["bleeps"] = copy_cut(stream_dir, src, dst, s["start_s"], s["end_s"],
                                                 bleep, fx)
        # The fixes in the file's own time: it starts on the keyframe before the segment (cut_start_s).
        fixed = fx.within(sound_start(s["cut_start_s"]), s["end_s"]) if fx else []
        write_sidecar(dst, {**s, "music": fixed} if fixed else s)
        print(f"{s['id']} {s['duration_s'] / 60:5.1f} min -> {dst.name} "
              f"(+{s['start_s'] - s['cut_start_s']:.1f}s lead-in, {s['bleeps']} bleeps"
              f"{music.applied_note(fixed)}, {time.time() - t:.0f}s)", flush=True)

    # Each cut is one ffmpeg (copy + an AAC encode of audio that can't be copied), so a few run at once.
    with ThreadPoolExecutor(max(1, cfg["cut"]["parallel"])) as pool:
        list(pool.map(one, segs))


def compilation_parts(segs: list[dict]) -> tuple[list[tuple[float, float]], list[dict], float]:
    """Each part's (file start, end) in stream time, the chapters, and the total length.

    A part's keyframe lead-in replays the end of the part before it when the two are
    back to back in the stream, so each part ends where the next one's file begins.
    A copy can stop anywhere (only starts need keyframes); nothing is dropped. Chapters
    are each part's offset in the compilation, from those actual cut lengths."""
    begin = [s.get("cut_start_s", s["start_s"]) for s in segs]
    ends = [min(s["end_s"], b) if b > a else s["end_s"]
            for s, (a, b) in zip(segs, pairwise(begin))] + [segs[-1]["end_s"]]
    chapters, t = [], 0.0
    for s, b, end in zip(segs, begin, ends):
        chapters.append({"start_s": round(t, 1), "id": s["id"], "title": s["title"]})
        t += end - b
    return list(zip(begin, ends)), chapters, t


def part_offsets(spans: list[tuple[float, float]]) -> list[list[float]]:
    """[src_start, src_end, offset in the compilation] per part, unrounded (chapters are
    rounded to 0.1 s for display; a frame needs better)."""
    out, t = [], 0.0
    for b, end in spans:
        out.append([round(b, 3), round(end, 3), round(t, 3)])
        t += end - b
    return out


class Clock(NamedTuple):
    """Where a cut file's streams start, on the file's own clock."""
    video: float      # the first frame's time
    audio: float      # the first sound's time
    decode: float     # when that frame is decoded: earlier than its time with B-frames
    first: float      # the earliest stream's start


def file_clock(path: Path) -> Clock:
    out = media.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "v:0", "-read_intervals", "%+#1",
         "-show_entries", "packet=pts_time,dts_time", "-of", "json", str(path)],
        f"read {path.name}", capture_output=True, text=True).stdout
    try:
        first = json.loads(out)["packets"][0]
        video, decode = float(first["pts_time"]), float(first["dts_time"])
    except (LookupError, ValueError):
        raise ClipperError(f"{path.name}: no picture can be read from it; cut it again") from None
    at = stream_offsets(path)
    return Clock(video, at["audio"], decode, min(at.values()))


def join_lists(files: list[Path], lengths: list[float | None], runs_on: list[bool]) -> tuple[str, str]:
    """The concat lists for a join of `files`: one its video is read through, one its sound (#564).
    lengths: the seconds of each file to play from its first video frame; None: to its end.
    runs_on: for each file but the last, the next one starts at the moment in the stream it stops at.

    An outpoint stops a file at the first packet *decoded* at or after it. With B-frames a frame is
    decoded up to 0.067 s before it is shown, and sound isn't, so one outpoint for both either
    drops that much sound at each join or lets in the frame the next file starts with. Both lists
    give the same `duration`, so what follows sits at the same time in each. A file is laid down
    from its earliest stream, so the sound it has before its first frame (an encoder's first packet;
    up to 0.18 s in a cut from before #564) comes off the part before, or it would play twice. Copied
    sound can start up to a packet *after* that frame instead: the part before plays on until then.
    Neither holds where the next file is from elsewhere in the stream: this one just plays its length."""
    video, sound = [], []
    for i, (f, length) in enumerate(zip(files, lengths)):
        quoted = f.resolve().as_posix().replace("'", "'\\''")   # concat's own quoting
        for lines in (video, sound):
            lines.append(f"file '{quoted}'\n")
        if length is None:
            continue
        here = file_clock(f)
        then = file_clock(files[i + 1]) if i + 1 < len(files) and runs_on[i] else Clock(0, 0, 0, 0)
        stop = here.video + length - (then.video - then.first)
        # 5 ms short: the next file's keyframe is decoded at that very moment, and rounding mustn't let it in
        video.append(f"outpoint {here.decode + length - 0.005:.3f}\nduration {stop - here.first:.3f}\n")
        # half an AAC packet short: the last one in then ends within 11 ms of the next file's first
        sound.append(f"outpoint {stop + then.audio - then.first - 0.011:.3f}\nduration {stop - here.first:.3f}\n")
    return "".join(video), "".join(sound)


PARTS_DIR = "parts"   # compilations/parts/<topic>.<segment id>.mp4: a part with its own in/out points


def own_file(seg: dict, a: float, b: float) -> bool:
    """A compilation's part a-b of this segment needs a file of its own: the segment's file
    can't play it (it starts elsewhere, or ends too soon). One that only ends earlier can."""
    return not (abs(a - seg["start_s"]) < 0.05 and b <= seg["end_s"] + 0.05)


def override_parts(stream_dir: Path, cfg: dict, comp: dict, segs: list[dict], seg_dir: Path,
                   out_dir: Path) -> list[dict] | None:
    """The compilation's parts: each segment's sidecar with "path" (the file joined) and
    "file_end_s" (where that file ends). #306: a part in the compilation's parts_override
    ({segment id: [start_s, end_s]}, written by a retake of the compilation, or to keep it as it
    was when one of its segments is retaken) is its own file, cut from the stream like a
    segment, so the compilation and the segment never change each other. An override that only
    ends a part earlier needs no file of its own: the join stops it there. None when its row in
    segments.json changed meanwhile: a join of the newer row may have cut these parts, so they are
    put in place and removed only while that file is locked, and the row in it is still comp."""
    over = comp.get("parts_override") or {}
    rows = stream_dir / "segments.json"
    src = bleep = fx = None
    out = []
    for s in segs:
        a, b = over.get(s["id"]) or (s["start_s"], s["end_s"])
        if not own_file(s, a, b):
            out.append({**s, "path": seg_dir / s["file"], "file_end_s": s["end_s"], "end_s": min(b, s["end_s"])})
            continue
        dst = out_dir / PARTS_DIR / f"{Path(comp['file']).stem}.{s['id']}.mp4"
        side = jsonstate.read_or(dst.with_suffix(".json"), {}) or {}
        if src is None:
            src, bleep, fx = source_file(stream_dir), make_bleep(stream_dir, cfg), music.fixes(stream_dir, cfg)
        # The fixes in the file's own time: it starts on the keyframe before a (as a segment's).
        k = keyframe_before(stream_dir, src, a)
        fixed = fx.within(sound_start(k), b) if fx else []
        if not (dst.exists() and side.get("start_s") == a and side.get("end_s") == b
                and (side.get("music") or []) == fixed):   # cut again only when it moved
            dst.parent.mkdir(parents=True, exist_ok=True)
            atomic.sweep(dst)
            made = atomic.beside(dst, ".mp4")
            try:
                k, _ = copy_cut(stream_dir, src, made, a, b, bleep, fx)
                side = {"id": s["id"], "start_s": a, "end_s": b, "cut_start_s": k, "music": fixed}
                with jsonstate.locked(rows):
                    if compilation_row(stream_dir, comp["file"]) != comp:
                        return None
                    dst.with_suffix(".json").unlink(missing_ok=True)   # never beside the other cut's video
                    atomic.replace(made, dst)
                    write_sidecar(dst, side)
            finally:
                atomic.drop(made)
        out.append({**s, "path": dst, "start_s": a, "end_s": b, "cut_start_s": side["cut_start_s"],
                    "file_end_s": b})
    keep = {f"{Path(comp['file']).stem}.{i}" for i in over}
    with jsonstate.locked(rows):
        if compilation_row(stream_dir, comp["file"]) != comp:
            return None
        for f in (out_dir / PARTS_DIR).glob(f"{Path(comp['file']).stem}.*"):   # an override that's gone
            if f.name.removesuffix(".json").removesuffix(".mp4") not in keep and not atomic.is_temp(f.name):
                f.unlink(missing_ok=True)
    return out


def check_alike(stream_dir: Path, comp: dict, parts: list[dict], names: list[str]) -> None:
    """#560: refuse a join of parts (their files' `names`) that aren't in one format, and say
    which to cut again: the ones a cut of the source wouldn't give now. Cutting a segment again
    never deletes its file; a part's own file is only cut again once it is gone. Without the
    source nothing can be cut, so nothing is offered: a deleted part would be gone for good."""
    fmts = [media_format(x["path"]) for x in parts]
    if len(set(fmts)) == 1:
        return
    listed = "; ".join(f"{f}: {', '.join(n for n, g in zip(names, fmts) if g == f)}" for f in dict.fromkeys(fmts))
    said = f"{comp['file']}: its parts differ, and joining them would corrupt the sound ({listed}); "
    link = wiki.page("Bugs-to-remember", "a-compilation-plays-fine-then-turns-to-noise-2026-12-16")
    try:
        src = source_file(stream_dir)
    except ClipperError:
        raise ClipperError(f"{said}the stream's source is gone, so none can be cut again: {link}") from None
    want = cut_format(media_format(src))
    old = [(x, n) for x, n, f in zip(parts, names, fmts) if f != want]
    own = ", ".join(n for x, n in old if x["path"].parent.name == PARTS_DIR)
    segs = ",".join(x["id"] for x, n in old if x["path"].parent.name != PARTS_DIR)
    steps = [*([f"delete {own}"] if own else []),
             *([f"clippa cut {stream_dir.name} segments --items {segs}"] if segs else []),
             f"clippa cut {stream_dir.name} compilations"]
    raise ClipperError(f"{said}the ones that aren't {want} are from before a cut gave that: "
                       + ", then ".join(steps) + f": {link}")


def cut_compilations(stream_dir: Path, cfg: dict, topics: list[str] | None = None) -> None:
    """One video per topic with several segments, e.g. every Quartering segment in order."""
    cfg = for_stream(cfg, stream_dir)
    (stream_dir / "compilations").mkdir(exist_ok=True)
    rows = jsonstate.load(stream_dir / "segments.json").get("compilations", [])
    for name in [c["file"] for c in rows if topics is None or c["topic"] in topics]:
        for _ in range(3):
            # read for each try: a segment's trim writes the compilation's own points for it
            # (parts_override) here before it cuts the segment again
            data = jsonstate.load(stream_dir / "segments.json")
            comp = next((c for c in data.get("compilations", []) if c["file"] == name), None)
            if comp is None or join_compilation(stream_dir, cfg, comp, {s["id"]: s for s in data["segments"]}):
                break
        else:
            raise ClipperError(f"{name}: its segments kept being cut again while it was joined; when they "
                               f"are done: clippa cut {stream_dir.name} compilations")


def compilation_row(stream_dir: Path, name: str) -> dict | None:
    """The compilation with this file name, as segments.json has it now."""
    rows = jsonstate.load(stream_dir / "segments.json").get("compilations", [])
    return next((c for c in rows if c["file"] == name), None)


def file_marks(paths: Iterable[Path]) -> dict[Path, tuple[int, int]]:
    return {p: (st.st_mtime_ns, st.st_size) for p in paths for st in [p.stat()]}


def join_compilation(stream_dir: Path, cfg: dict, comp: dict, by_id: dict[str, dict]) -> bool:
    """Join one compilation. False, with nothing written, when a part was cut again meanwhile (a
    retake), since picture and sound are read separately and could be of two different cuts, or
    when its row in segments.json changed: a join that began later may have put that one in place."""
    seg_dir, out_dir = stream_dir / "segments", stream_dir / "compilations"
    segs = [by_id[i] for i in comp["segments"]]
    missing = [s["id"] for s in segs if not (seg_dir / s["file"]).with_suffix(".json").exists()
               or not (seg_dir / s["file"]).exists()]
    if missing:
        cut_segments(stream_dir, cfg, missing)
    before = file_marks([seg_dir / s["file"] for s in segs])   # as they are when their sidecars are read
    # The real cut starts (keyframes) live in each segment's sidecar.
    segs = [jsonstate.load((seg_dir / s["file"]).with_suffix(".json"))
            for s in segs]
    parts = override_parts(stream_dir, cfg, comp, segs, seg_dir, out_dir)
    if parts is None:
        return False
    before = {**file_marks([x["path"] for x in parts]), **before}
    part_files = [Path(os.path.relpath(x["path"], stream_dir)).as_posix() for x in parts]
    check_alike(stream_dir, comp, parts, part_files)
    spans, chapters, t = compilation_parts(parts)
    lists = join_lists([x["path"] for x in parts],
                       [end - b if end < x["file_end_s"] else None for x, (b, end) in zip(parts, spans)],
                       [abs(end - b) < 0.001 for (_, end), (b, _) in pairwise(spans)])
    dst = out_dir / comp["file"]   # <slug>.mp4, or <slug>-2.mp4 (segments.py)
    # this join's own, as its output is: another join of the same compilation has other parts in its
    listings = [atomic.beside(dst, ".txt") for _ in lists]
    inputs = [a for listing in listings for a in ("-f", "concat", "-safe", "0", "-protocol_whitelist", "file",
                                                  "-i", str(listing))]
    joined = atomic.beside(dst)   # B15: a crashed join leaves no half .mp4 behind
    atomic.sweep(dst)
    try:
        for listing, text in zip(listings, lists):
            listing.write_text(text, encoding="utf-8")
        media.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                   "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                   "-movflags", "+faststart", "-f", "mp4", str(joined)], f"join {dst.name}")
        chapter_text = "\n".join(f"{hms(c['start_s'])} {c['title']}" for c in chapters)
        side = {**comp, "duration_s": round(t, 1), "chapters": chapters,
                "parts": part_offsets(spans),
                # each part's file, for its sidecar (the fixes its cut applied)
                "part_files": part_files,
                # and those fixes as joined: a segment cut again later rewrites its
                # sidecar, not this video (the Music list and the check read these)
                "part_music": [(jsonstate.read_or(x["path"].with_suffix(".json"), {}) or {}).get("music")
                               or [] for x in parts],
                "chapter_text": chapter_text,
                "youtube_description": f"{comp['description']}\n\n{chapter_text}"}
        # The check, the video and its sidecar in one go: between two joins' they could end up
        # as one's video with the other's chapters and music fixes.
        with jsonstate.locked(dst.with_suffix(".json")):
            if file_marks(before) != before or compilation_row(stream_dir, comp["file"]) != comp:
                return False
            atomic.replace(joined, dst)
            write_sidecar(dst, side)
    finally:
        for f in (joined, *listings):
            atomic.drop(f)
    print(f"{comp['topic']}: {len(segs)} segments, {t / 60:.0f} min -> {dst.name}")
    return True


def unchanged_pick(dst: Path, p: dict, c: dict, fixed: list[dict] | None = None,
                   policy: dict | None = None) -> bool:
    """The clip is there and its sidecar has the same in/out, music fixes (`fixed`, as
    music.Fixes.within gives them) and bleep policy (Bleeper.policy; a sidecar from before it
    was kept passes): nothing to redo (a hand `clippa cut` used to re-encode every pick, and
    `thumbs` then re-paid every cover)."""
    side = dst.with_suffix(".json")
    if not dst.exists() or not side.exists():
        return False
    try:
        s = jsonstate.load(side)
    except (OSError, ValueError):
        return False
    return (s.get("in_s") == c["in_s"] and s.get("out_s") == c["out_s"] and s.get("id") == p["id"]
            and (s.get("music") or []) == (fixed or [])
            and ("bleep_policy" not in s or s["bleep_policy"] == policy))


def cut_picks(stream_dir: Path, cfg: dict, ids: list[str] | None = None, force: bool = False) -> None:
    cfg = for_stream(cfg, stream_dir)
    path = stream_dir / "candidates.json"
    if not path.exists():  # not scored, e.g. a pre-show: no picks by design
        print("no candidates.json: no picks to cut")
        return
    data = jsonstate.load(path)
    by_id = {r["id"]: r for r in data["pass_a"]}
    src = source_file(stream_dir)
    out_dir = stream_dir / "clips"
    out_dir.mkdir(exist_ok=True)
    cc = cfg["cut"]
    bleep, fx = make_bleep(stream_dir, cfg), music.fixes(stream_dir, cfg)
    policy = bleep[0].policy if bleep else None
    for i, p in numbered_picks(data["pass_b"].get("picks", [])):
        if ids is not None and p["id"] not in ids:
            continue
        c = by_id[p["id"]]
        dst = out_dir / f"{i:02d}_{p['id']}_{slug(p['title'])}.mp4"
        fixed = fx.within(c["in_s"], c["out_s"]) if fx else []
        if not force and unchanged_pick(dst, p, c, fixed, policy):
            # The video stands; the sidecar's text (hook, reason, category, score) is refreshed
            # from this score, since meta reads it from here.
            old = jsonstate.load(dst.with_suffix(".json"))
            write_sidecar(dst, {**p, "in_s": c["in_s"], "out_s": c["out_s"],
                                "short_in_s": c["short_in_s"], "short_out_s": c["short_out_s"],
                                "category": c["category"], "score_a": c["score"], "bleeps": old.get("bleeps", 0),
                                **({"bleep_policy": old["bleep_policy"]} if "bleep_policy" in old else {}),
                                **({"music": fixed} if fixed else {})})
            print(f"{p['id']} unchanged -> {dst.name} kept, sidecar refreshed (--force re-cuts)")
            continue
        t = time.time()
        n = ffmpeg_cut(src, dst, c["in_s"], c["out_s"], cc["clip_codec"], cc["crf"],
                       keyframe=keyframe_before(stream_dir, src, c["in_s"]), bleep=bleep, fixes=fx)
        # the new file is in place: the old sidecar goes before the sync check, so a recut that
        # fails it isn't kept next run as unchanged
        dst.with_suffix(".json").unlink(missing_ok=True)
        check_sync(dst)

        write_sidecar(dst, {**p, "in_s": c["in_s"], "out_s": c["out_s"],
                            "short_in_s": c["short_in_s"], "short_out_s": c["short_out_s"],
                            "category": c["category"], "score_a": c["score"], "bleeps": n,
                            "bleep_policy": policy, **({"music": fixed} if fixed else {})})

        print(f"{p['id']} {c['out_s'] - c['in_s']:5.0f}s -> {dst.name} "
              f"({n} bleeps{music.applied_note(fixed)}, {time.time() - t:.0f}s)")


# ---------- on the NAS ([cut] backend = "nas", #51) ----------
# Cutting is copying: segments are stream copies plus an AAC encode of the bleeped audio. On
# the laptop every byte crosses Wi-Fi twice (the share writes at ~23 MB/s), so a stream's cut
# took 1.5-2.5 h; on the NAS it reads and writes its own disk. Measured 2026-10-26 on
# kick-131151926, one 5 min segment: laptop to the share 20.4 s, on the NAS 10 s (0.5 s of it
# the copy, the rest the AAC encode; three at once share the NAS's 6 cores).

CUT_RUNNING = 75   # on_nas: the remote exit when a cut of the stream is still going there
OLD_IMAGES = {"clippa-record:latest": "clipper-record:latest"}   # #286 pass 3; the last pass drops it


def on_nas(stream_dir: Path, cfg: dict, argv: list[str]) -> None:
    """Run `clippa cut <argv>` in a one-off container of the recorder image on the NAS, with
    this checkout's clippa/ package and config (the image's own copy may be older)."""
    cc = for_stream(cfg, stream_dir)["cut"]
    missing = [k for k in ("nas_host", "nas_data") if not cc[k]]
    if missing:
        raise ClipperError(f"[cut] backend = \"nas\" needs [cut] {', '.join(missing)} in clipper.toml")
    if stream_dir.resolve().parent != Path(cfg["paths"]["streams"]).resolve():
        raise ClipperError(f"{stream_dir} is not under paths.streams; the NAS only sees those "
                         f"(CLIPPER_CUT_BACKEND=local to cut it here)")
    toml = (cfg.get("_root") or cfg).get("_file")  # a resolved config keeps the loaded one in _root
    if not toml:
        raise ClipperError("[cut] backend = \"nas\" needs a clipper.toml to send along")
    buf = io.BytesIO()
    pkg = Path(__file__).parent
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(pkg, "clippa", filter=lambda t: None if "__pycache__" in t.name else t)
        tar.add(toml, "clipper.toml")
    sid = stream_dir.name
    # The new spelling: it wins over the image's own CLIPPA_CONFIG (#286 pass 3), which the old
    # CLIPPER_CONFIG wouldn't, so the run reads the config sent in /code, not /data's.
    env = {"PYTHONPATH": "/code", "CLIPPA_CONFIG": "/code/clipper.toml",
           "CLIPPA_PATHS_STREAMS": "/data/streams", "CLIPPA_CUT_BACKEND": "local"}
    # The container's name is the lock on a stream's cut, so it keeps the old spelling until #286's
    # last pass: code from before the rename takes the same name, and docker refuses the second.
    docker = ["docker", "run", "--rm", "--init", "--name", f"clipper-cut-{sid}",
              *(["--user", cc["nas_user"]] if cc["nas_user"] else []),
              "-v", f"{cc['nas_data']}:/data",
              *[a for k, v in env.items() for a in ("-e", f"{k}={v}")]]
    # `python -m clippa.cli`, not the image's own `clipper` entry point: that one imports the
    # package by the name the image was built with, so an image from before #286's rename would
    # run its own (older) copy instead of the one sent in /code.
    run = ["-m", "clippa.cli", *show_args(cfg), "cut", sid, *argv]  # a --show pin carries over
    # The recorder image took the Clippa name (#286 pass 3): until deploy/record/deploy.sh has
    # built it, the NAS has only the old one, which runs the code sent in /code just the same.
    image = cc["nas_image"]
    pick = f"img={shlex.quote(image)}; "
    if old_image := OLD_IMAGES.get(image):
        pick += f'docker image inspect "$img" >/dev/null 2>&1 || img={shlex.quote(old_image)}; '
    # One folder per run (two cuts at once must not share code), gone when the run ends.
    # A cut of this stream still going (the lock is held): say so, rather than docker's name clash
    # and the rm -f hint below, which would kill it.
    held = shlex.quote(f"name=^/?clipper-cut-{sid}$")   # docker keeps the name with a leading /
    # It reads the tarball first: a remote that exits while ssh still sends it can end as ssh's
    # 255 instead of this exit, and the hint for that one says to rm -f the live cut.
    # docker ps on its own line, so set -e stops on its error rather than read it as "none running"
    guard = (f"running=$(docker ps -q --filter {held}); "
             f'if [ -n "$running" ]; then cat >/dev/null; exit {CUT_RUNNING}; fi; ')
    remote = ('set -e; ' + guard + pick + 'd=$(mktemp -d "$HOME/clippa-cut.XXXXXX"); trap \'rm -rf "$d"\' EXIT; '
              'tar -xzf - -C "$d"; chmod -R a+rX "$d"; '
              + shlex.join(docker) + ' -v "$d":/code:ro --entrypoint python "$img" ' + shlex.join(run))
    shown = f"{image}, or {old_image} where that isn't built yet" if old_image else image
    print(f"cutting on {cc['nas_host']} ({shown}, {cc['parallel']} at once)", flush=True)
    t = time.time()
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", cc["nas_host"], remote], input=buf.getvalue(),
                       check=False)
    if r.returncode == CUT_RUNNING:
        raise ClipperError(f"a cut of {sid} is still going on {cc['nas_host']} (clipper-cut-{sid}): wait for it "
                         f"to finish; only if it is stuck: ssh {cc['nas_host']} docker rm -f clipper-cut-{sid}")
    if r.returncode:
        raise ClipperError(f"cut on {cc['nas_host']} failed (exit {r.returncode}); if no cut of {sid} is "
                         f"running there any more (ssh {cc['nas_host']} docker ps), a stuck one goes with: "
                         f"ssh {cc['nas_host']} docker rm -f clipper-cut-{sid}")
    print(f"cut on {cc['nas_host']} in {time.time() - t:.0f}s", flush=True)

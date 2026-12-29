"""#564: a cut's sound starts with its picture, and a join of back-to-back cuts has no hole or repeat,
with real ffmpeg. The source beeps for 10 ms every 0.1 s, so a hole or a repeat moves the beeps."""
import array
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from clippa import cut, jsonstate, music
from clippa.errors import ClipperError

FF = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    """One 14 s stream, 30 fps with a keyframe every 2 s and B-frames, in the containers and codecs we cut."""
    d = tmp_path_factory.mktemp("src")
    mkv = d / "aac.mkv"
    subprocess.run([*FF, "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=14", "-f", "lavfi", "-i",
                    "aevalsrc='0.8*sin(2*PI*1000*t)*lt(mod(t,0.1),0.01)':s=48000:d=14", "-c:v", "libx264", "-bf", "2",
                    "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-c:a", "aac", "-ac", "2", str(mkv)],
                   check=True)
    for ext in ("ts", "flv"):
        subprocess.run([*FF, "-i", str(mkv), "-c", "copy", str(d / f"aac.{ext}")], check=True)
    subprocess.run([*FF, "-i", str(mkv), "-c:v", "copy", "-c:a", "pcm_s16le", str(d / "pcm.mkv")], check=True)
    return d


def beeps(path):
    """When each beep starts, on the file's clock (a hole in the sound is played as silence)."""
    raw = subprocess.run([*FF, "-i", str(path), "-map", "0:a:0", "-ac", "1", "-af",
                          "aresample=8000:async=1:min_hard_comp=0.002:first_pts=0", "-f", "s16le", "-"],
                         check=True, capture_output=True).stdout
    start = min(cut.stream_offsets(path).values())   # ffmpeg counts from the file's earliest stream
    loud = [start + i / 8000 for i, v in enumerate(array.array("h", raw)) if abs(v) > 6000]
    return [t for i, t in enumerate(loud) if i == 0 or t - loud[i - 1] > 0.03]


def packets(path):
    """When each packet of sound starts."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts_time", "-of",
                          "csv=p=0", str(path)], check=True, capture_output=True, text=True).stdout
    return [float(x.strip(",")) for x in out.split()]


def frames(path):
    out = subprocess.run([*FF, "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "framemd5", "-"],
                         check=True, capture_output=True, text=True).stdout
    return [line.split(",")[-1].strip() for line in out.splitlines() if not line.startswith("#")]


@needs_ffmpeg
@pytest.mark.parametrize("name", ["aac.mkv", "aac.ts", "pcm.mkv"])
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("join", [6.0, 8.0])   # 6.0 is inside an AAC packet, 8.0 at the start of one
def test_back_to_back_cuts_join_without_a_hole_or_a_repeat(sources, tmp_path, monkeypatch, defaults, name, edited,
                                                          join):
    src, seg_dir = sources / name, tmp_path / "segments"
    seg_dir.mkdir()
    # s01 is muted for a moment, so its sound is encoded; s02's is copied where it can be
    fx = music.Fixes([{"id": "m", "start_s": 4.0, "end_s": 4.5, "fix": "mute", "state": "hand"}], tmp_path)
    segs = []
    for sid, a, b in (("s01", 2.7, join + 0.4), ("s02", join + 0.4, 12.0)):
        dst = seg_dir / f"{sid}.mp4"
        k, _ = cut.copy_cut(tmp_path, src, dst, a, b, None, fx if edited and sid == "s01" else None)
        segs.append({"id": sid, "file": dst.name, "title": sid, "start_s": a, "end_s": b, "cut_start_s": k, "cut": True})
        jsonstate.write(dst.with_suffix(".json"), segs[-1])
        at = cut.stream_offsets(dst)
        assert abs(at["video"] - at["audio"]) < 0.03
        # keyframes are at whole seconds and beeps at every tenth, so they stay in step with the picture
        # from the start (a copy can begin partway into the first)
        first = [t - at["video"] for t in beeps(dst)][:5]
        assert first[0] < 0.12 and all(abs(t - round(t, 1)) < 0.012 for t in first)
    assert [s["cut_start_s"] for s in segs] == pytest.approx([2.0, join], abs=0.03)   # a .ts counts from its first sound
    if edited:   # muted from 4.0 to 4.5 in the stream, 2 s into the file
        at = cut.stream_offsets(seg_dir / "s01.mp4")["video"]
        assert not [t for t in beeps(seg_dir / "s01.mp4") if 2.02 < t - at < 2.48]

    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [
        {"topic": "t", "segments": ["s01", "s02"], "file": "t.mp4", "title": "t", "description": "d"}]})
    monkeypatch.setattr(cut, "for_stream", lambda cfg, d: cfg)
    cut.cut_compilations(tmp_path, defaults)
    joined = tmp_path / "compilations" / "t.mp4"
    near = [t for t in beeps(joined) if join - 3 < t < join - 0.5]   # the join is at join - 2
    gaps = [b - a for a, b in zip(near, near[1:])]
    assert len(near) >= 23 and all(abs(g - 0.1) < 0.03 for g in gaps)
    ends = packets(joined)
    assert max(b - a for a, b in zip(ends, ends[1:])) < 0.034 or name == "pcm.mkv"   # no 21 ms packet left out
    got, want = frames(joined), frames(sources / "aac.mkv")[60:]
    assert got[:-1] == want[:len(got) - 1] and len(got) > 290     # every frame, none twice
    assert not list((tmp_path / "compilations").glob("*.txt"))


@needs_ffmpeg
@pytest.mark.parametrize("name", ["aac.mkv", "aac.ts", "aac.flv", "pcm.mkv"])
def test_a_cut_from_the_very_start_keeps_its_sound(sources, tmp_path, name):
    """A seek near 0 is backed off below it, and an .flv then starts 1.3 s in."""
    dst = tmp_path / "s01.mp4"
    k, _ = cut.copy_cut(tmp_path, sources / name, dst, 0.0, 5.0)
    at = cut.stream_offsets(dst)
    assert k < 0.03 and abs(at["video"] - at["audio"]) < 0.05
    first = [t - at["video"] for t in beeps(dst)][:5]
    assert first[0] < 0.12 and all(abs(t - round(t, 1)) < 0.012 for t in first)


# ---------- the lists, without ffmpeg ----------

def clocks(monkeypatch, **by_name):
    monkeypatch.setattr(cut, "file_clock", lambda p: by_name[p.stem])


def points(text):
    return [line for line in text.splitlines() if not line.startswith("file ")]


def test_a_part_played_to_its_end_has_no_outpoint(tmp_path):
    video, sound = cut.join_lists([tmp_path / "a.mp4", tmp_path / "it's.mp4"], [None, None], [True])
    assert video == sound and points(video) == [] and video.endswith("it'\\''s.mp4'\n")


def test_sound_and_picture_stop_apart_but_last_as_long(tmp_path, monkeypatch):
    """a's first frame is at 0.067 and decoded at 0; b has 0.022 s of sound before its first frame."""
    clocks(monkeypatch, a=cut.Clock(0.067, 0.067, 0.0, 0.067), b=cut.Clock(0.067, 0.045, 0.0, 0.045))
    video, sound = cut.join_lists([tmp_path / "a.mp4", tmp_path / "b.mp4"], [60.0, None], [True])
    assert points(video) == ["outpoint 59.995", "duration 59.978"]
    assert points(sound) == ["outpoint 60.034", "duration 59.978"]


def test_the_last_part_can_stop_early_too(tmp_path, monkeypatch):
    clocks(monkeypatch, a=cut.Clock(0.0, 0.0, 0.0, 0.0))
    video, sound = cut.join_lists([tmp_path / "a.mp4"], [60.0], [])
    assert points(video) == ["outpoint 59.995", "duration 60.000"] and points(sound)[1] == "duration 60.000"


def test_a_files_clock_is_its_first_packet_and_its_earliest_stream(tmp_path, monkeypatch):
    def run(cmd, **_):
        return SimpleNamespace(stdout=json.dumps({"packets": [{"pts_time": "0.186", "dts_time": "0.119"}]})
                               if "-read_intervals" in cmd else "video,0.186000\naudio,0.000000\n")
    monkeypatch.setattr(cut.subprocess, "run", run)
    assert cut.file_clock(tmp_path / "x.mp4") == cut.Clock(0.186, 0.0, 0.119, 0.0)


def test_a_copy_whose_sound_starts_after_its_picture_gets_the_packet_from_the_part_before(tmp_path, monkeypatch):
    clocks(monkeypatch, a=cut.Clock(0.0, 0.0, 0.0, 0.0), b=cut.Clock(0.0, 0.016, 0.0, 0.0))
    video, sound = cut.join_lists([tmp_path / "a.mp4", tmp_path / "b.mp4"], [6.0, None], [True])
    assert points(video) == ["outpoint 5.995", "duration 6.000"] and points(sound) == ["outpoint 6.005", "duration 6.000"]


def test_a_part_that_stops_early_keeps_its_end(tmp_path, monkeypatch):
    """b is from elsewhere in the stream: its 0.18 s of early sound isn't this part's."""
    clocks(monkeypatch, a=cut.Clock(0.0, 0.0, 0.0, 0.0), b=cut.Clock(0.18, 0.0, 0.113, 0.0))
    _, sound = cut.join_lists([tmp_path / "a.mp4", tmp_path / "b.mp4"], [60.0, None], [False])
    assert points(sound) == ["outpoint 59.989", "duration 60.000"]


def test_a_file_with_no_picture_is_one_line(tmp_path, monkeypatch):
    monkeypatch.setattr(cut.subprocess, "run", lambda cmd, **_: SimpleNamespace(stdout='{"packets": []}'))
    with pytest.raises(ClipperError, match="x.mp4: no picture"):
        cut.file_clock(tmp_path / "x.mp4")


def test_the_sound_near_the_start_is_from_0():
    assert cut.sound_start(0.1) == 0.0 and cut.sound_start(4.0) == 4.0

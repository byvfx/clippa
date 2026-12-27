import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest import approx

from clippa import cut, jsonstate
from clippa.cut import compilation_parts
from clippa.errors import ClipperError


def seg(id, start, end, cut_start=None):
    s = {"id": id, "title": id.upper(), "start_s": start, "end_s": end}
    if cut_start is not None:
        s["cut_start_s"] = cut_start
    return s


def test_back_to_back_part_ends_where_the_next_file_begins():
    # b's keyframe lead-in starts at 195, inside a: a stops there instead of at 200.
    segs = [seg("a", 100, 200, 98), seg("b", 200, 300, 195), seg("c", 500, 600, 497)]
    spans, chapters, total = compilation_parts(segs)
    assert spans == [(98, 195), (195, 300), (497, 600)]
    assert [c["start_s"] for c in chapters] == [0, 97, 202]
    assert [c["title"] for c in chapters] == ["A", "B", "C"]
    assert total == approx(305)


def test_parts_out_of_stream_order_keep_their_own_ends():
    segs = [seg("late", 500, 600, 497), seg("early", 100, 200)]
    spans, chapters, total = compilation_parts(segs)
    assert spans == [(497, 600), (100, 200)]
    assert [c["start_s"] for c in chapters] == [0, 103]
    assert total == approx(203)


def test_part_offsets_are_exact():
    from clippa.cut import part_offsets
    spans = [(98.0, 195.04), (195.04, 300.0), (497.0, 600.0)]
    assert part_offsets(spans) == [[98.0, 195.04, 0.0], [195.04, 300.0, 97.04], [497.0, 600.0, 202.0]]


def test_an_unchanged_pick_is_not_cut_again(tmp_path):
    dst = tmp_path / "03_t03_x.mp4"
    p, c = {"id": "t03"}, {"in_s": 10.0, "out_s": 40.0}
    assert not cut.unchanged_pick(dst, p, c)  # nothing cut yet
    dst.write_bytes(b"x")
    jsonstate.write(dst.with_suffix(".json"), {"id": "t03", "in_s": 10.0, "out_s": 40.0})
    assert cut.unchanged_pick(dst, p, c)
    assert not cut.unchanged_pick(dst, p, {"in_s": 12.0, "out_s": 40.0})  # a re-score moved it


def test_a_nas_cut_runs_the_package_it_sends(tmp_path, monkeypatch):
    """#286: `python -m clippa.cli` from /code, not the image's entry point, which in an image built
    before the rename imports its own older copy; the tarball holds clippa/ and the config."""
    import io
    import tarfile
    from types import SimpleNamespace

    from clippa import config

    streams = tmp_path / "streams"
    (streams / "kick-1").mkdir(parents=True)
    toml = tmp_path / "clipper.toml"
    toml.write_text(f'[paths]\nstreams = "{streams.as_posix()}"\n'
                    '[cut]\nbackend = "nas"\nnas_host = "nas"\nnas_data = "/volume1/x"\n', encoding="utf-8")
    cfg = config.load(toml, use_local=False)
    seen = {}

    def run(cmd, input=None, check=False):
        seen["cmd"], seen["tar"] = cmd, input
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cut.subprocess, "run", run)
    cut.on_nas(streams / "kick-1", cfg, ["--only", "c01"])
    remote = seen["cmd"][-1]
    assert '--entrypoint python "$img" -m clippa.cli cut kick-1 --only c01' in remote
    # the renamed recorder image, or the old one where deploy/record hasn't built it yet
    assert "img=clippa-record:latest; " in remote and "|| img=clipper-record:latest; " in remote
    # #286 pass 3: the new spelling, which wins over the image's own CLIPPA_CONFIG, and the
    # container's old name, the lock code from before the rename takes as well
    assert "-e CLIPPA_CONFIG=/code/clipper.toml" in remote and "CLIPPER_CONFIG" not in remote
    assert "--name clipper-cut-kick-1 " in remote   # the lock pre-rename code takes too
    assert "--filter 'name=^/?clipper-cut-kick-1$'" in remote and remote.index("exit 75") < remote.index("docker run")
    assert "cat >/dev/null; exit 75" in remote   # reads the tarball first, so ssh ends with this exit
    assert "running=$(docker ps -q --filter" in remote   # a docker error stops the run, not read as none
    monkeypatch.setattr(cut.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=cut.CUT_RUNNING))
    with pytest.raises(ClipperError, match="still going .* wait for it"):
        cut.on_nas(streams / "kick-1", cfg, [])
    names = tarfile.open(fileobj=io.BytesIO(seen["tar"]), mode="r:gz").getnames()
    assert "clippa/cut.py" in names and "clipper.toml" in names and not any(n.startswith("clipper/") for n in names)


# ---------- #560: every copy cut of a stream has one audio format ----------

def test_a_kick_sources_audio_is_copied_when_nothing_is_edited():
    assert cut.copy_audio_args(cut.Format("h264", "aac", 48000, 2), edited=False) == ["-c:a", "copy"]


@pytest.mark.parametrize("audio, rate, channels, edits", [
    ("aac", 48000, 2, [True]),   # with no edits it is copied, in the same format as this gives
    ("aac", 44100, 2, [True]),
    ("opus", 48000, 2, [False, True]),
    ("aac", 48000, 6, [False, True]),
    ("aac", 48000, 1, [False, True]),
    ("ac3", 44100, 6, [False, True]),
])
def test_any_other_copy_cut_gets_aac_stereo_at_the_sources_rate(audio, rate, channels, edits):
    source = cut.Format("h264", audio, rate, channels)
    for edited in edits:
        assert cut.copy_audio_args(source, edited) == [
            "-c:a", "aac", "-b:a", "192k", "-ar", str(rate), "-ac", "2"]


@pytest.mark.parametrize("rate", [192000, 50000, 22254])
def test_a_rate_the_aac_encoder_refuses_becomes_48_khz(rate):
    args = cut.copy_audio_args(cut.Format("h264", "flac", rate, 2), edited=False)
    assert args[args.index("-ar") + 1] == "48000"


def two_segments(sdir):
    """A stream cut into s01 and s02, with a compilation of both that was joined before."""
    segs = [{"id": i, "file": f"{i}.mp4", "title": i, "start_s": a, "end_s": a + 10.0, "cut_start_s": a, "cut": True}
            for i, a in (("s01", 0.0), ("s02", 20.0))]
    (sdir / "segments").mkdir()
    (sdir / "compilations").mkdir()
    for s in segs:
        (sdir / "segments" / s["file"]).write_bytes(b"segment")
        jsonstate.write((sdir / "segments" / s["file"]).with_suffix(".json"), s)
    jsonstate.write(sdir / "segments.json", {"segments": segs, "compilations": [
        {"topic": "t", "segments": ["s01", "s02"], "file": "t.mp4", "title": "t", "description": "d"}]})
    joined = sdir / "compilations" / "t.mp4"
    joined.write_bytes(b"the old join")
    return joined


def fake_tools(monkeypatch, audio):
    """ffprobe answers from audio ({file name: (codec, rate, channels), or with a profile after
    them; None for a file it can't read}); ffmpeg writes its output."""
    def run(cmd, **_):
        out = Path(cmd[-1])
        if cmd[0] == "ffmpeg":
            out.write_bytes(b"a new join")
            return SimpleNamespace(returncode=0)
        if audio[out.name] is None:
            return SimpleNamespace(returncode=1, stdout="", stderr=f"{out}: moov atom not found\n")
        codec, rate, channels, *profile = audio[out.name]
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"streams": [
            {"codec_type": "video", "codec_name": "h264", "profile": "High"},
            *([{"codec_type": "audio", "codec_name": codec, "profile": (profile or ["LC"])[0],
                "sample_rate": str(rate), "channels": channels}] if codec else [])]}))
    monkeypatch.setattr(cut.subprocess, "run", run)


@pytest.mark.parametrize("other", [("opus", 48000, 2), ("aac", 44100, 2), ("aac", 48000, 6),
                                   ("aac", 48000, 2, "HE-AAC")])
def test_parts_with_different_audio_are_not_joined(tmp_path, monkeypatch, defaults, other):
    joined = two_segments(tmp_path)
    (tmp_path / "source.ts").write_bytes(b"source")
    audio = {"source.ts": ("aac", 48000, 2), "s01.mp4": ("aac", 48000, 2), "s02.mp4": other}
    fake_tools(monkeypatch, audio)
    with pytest.raises(ClipperError) as e:
        cut.cut_compilations(tmp_path, defaults)
    said = str(e.value)
    assert "t.mp4" in said and "segments/s01.mp4" in said and "segments/s02.mp4" in said and "\n" not in said
    # the way out names the one a cut of this source wouldn't give now, and never deletes a segment
    assert f"clippa cut {tmp_path.name} segments --items s02," not in said
    assert f"clippa cut {tmp_path.name} segments --items s02" in said and "delete" not in said
    assert joined.read_bytes() == b"the old join"
    assert [f.name for f in joined.parent.iterdir()] == ["t.mp4"]
    audio["s02.mp4"] = audio["s01.mp4"]   # cut again: they match
    cut.cut_compilations(tmp_path, defaults)
    assert joined.read_bytes() == b"a new join"


def test_with_the_source_pruned_the_refusal_offers_no_cut_and_no_delete(tmp_path, monkeypatch, defaults):
    """Nothing can be cut again without the source, and a deleted part would be gone for good."""
    two_segments(tmp_path)
    fake_tools(monkeypatch, {"s01.mp4": ("aac", 48000, 2), "s02.mp4": ("opus", 48000, 2)})
    with pytest.raises(ClipperError) as e:
        cut.cut_compilations(tmp_path, defaults)
    said = str(e.value)
    assert "source is gone" in said and "--items" not in said and "delete" not in said and "\n" not in said
    assert "Bugs-to-remember" in said


def test_he_aac_is_never_copied_as_if_it_were_what_an_encode_gives(tmp_path, monkeypatch):
    """An edited cut's audio is AAC-LC. HE-AAC is another bitstream under the same codec name, rate
    and channels, so a source in it is encoded like any other that isn't AAC-LC stereo."""
    fake_tools(monkeypatch, {"source.mp4": ("aac", 48000, 2, "HE-AAC"), "kick.ts": ("aac", 48000, 2)})
    args = cut.copy_audio_args(cut.media_format(tmp_path / "source.mp4"), edited=False)
    assert args[:2] == ["-c:a", "aac"]
    assert cut.copy_audio_args(cut.media_format(tmp_path / "kick.ts"), edited=False) == ["-c:a", "copy"]


def test_a_part_with_a_file_of_its_own_is_named_as_one_to_delete(tmp_path, monkeypatch, defaults):
    """Cutting the segments again doesn't touch a trimmed compilation's own part file: it is only
    cut again once it is gone, so the refusal says which file that is."""
    two_segments(tmp_path)
    with jsonstate.update(tmp_path / "segments.json", {}) as data:
        data["compilations"][0]["parts_override"] = {"s01": [2.0, 10.0], "s02": [22.0, 30.0]}
    (tmp_path / "source.ts").write_bytes(b"source")
    jsonstate.write(tmp_path / "keyframes.json", [0.0, 2.0, 20.0, 22.0])
    own = tmp_path / "compilations" / "parts" / "t.s01.mp4"
    own.parent.mkdir()
    for f, (a, b) in ((own, (2.0, 10.0)), (own.with_name("t.s02.mp4"), (22.0, 30.0))):
        f.write_bytes(b"part")
        jsonstate.write(f.with_suffix(".json"), {"id": f.stem[2:], "start_s": a, "end_s": b, "cut_start_s": a,
                                                 "music": []})
    # an Opus source: a cut gives AAC now, so the Opus part is the one from before
    fake_tools(monkeypatch, {"source.ts": ("opus", 48000, 2), "t.s01.mp4": ("opus", 48000, 2),
                             "t.s02.mp4": ("aac", 48000, 2)})
    with pytest.raises(ClipperError) as e:
        cut.cut_compilations(tmp_path, defaults)
    said = str(e.value)
    todo = said.split("delete")[1]
    assert "compilations/parts/t.s01.mp4" in todo and "t.s02.mp4" not in todo and "--items" not in said
    assert "\n" not in said and own.exists()


def test_a_part_ffprobe_cant_read_is_a_one_line_error(tmp_path, monkeypatch, defaults):
    two_segments(tmp_path)
    fake_tools(monkeypatch, {"s01.mp4": ("aac", 48000, 2), "s02.mp4": None})
    with pytest.raises(ClipperError, match=r"^s02\.mp4: .*moov atom not found$"):
        cut.cut_compilations(tmp_path, defaults)


def test_a_part_with_no_sound_is_a_one_line_error(tmp_path, monkeypatch, defaults):
    two_segments(tmp_path)
    fake_tools(monkeypatch, {"s01.mp4": ("aac", 48000, 2), "s02.mp4": (None, 0, 0)})
    with pytest.raises(ClipperError, match=r"^s02\.mp4: no audio"):
        cut.cut_compilations(tmp_path, defaults)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_an_opus_source_with_one_bleeped_segment_joins_cleanly(tmp_path, defaults):
    """A bleep re-encodes its segment's audio; the segment without one used to keep the Opus, and
    the compilation of both was noise from there on."""
    ff = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    subprocess.run([*ff, "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=8", "-f", "lavfi", "-i", "sine=f=440:d=8",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-c:a", "libopus", "-ac", "2",
                    str(tmp_path / "source.mkv")], check=True)
    jsonstate.write(tmp_path / "segments.json", {
        "segments": [{"id": i, "file": f"{i}.mp4", "title": i, "start_s": a, "end_s": a + 4, "duration_s": 4,
                      "cut": True} for i, a in (("s01", 0), ("s02", 4))],
        "compilations": [{"topic": "t", "segments": ["s01", "s02"], "file": "t.mp4", "title": "t",
                          "description": "d"}]})
    (tmp_path / "words.jsonl").write_text(json.dumps({"word": "bleepme", "start": 1.0, "end": 1.5, "seg": 0}) + "\n")
    defaults["bleep"].update(mode="bleep", patterns=["bleepme"])
    defaults["music"]["detector"] = "off"

    cut.cut_segments(tmp_path, defaults)
    cut.cut_compilations(tmp_path, defaults)

    assert [jsonstate.load(tmp_path / "segments" / f"{i}.json")["bleeps"] for i in ("s01", "s02")] == [1, 0]
    joined = tmp_path / "compilations" / "t.mp4"
    said = subprocess.run([*ff, "-i", str(joined), "-map", "0:a", "-f", "null", "-"], capture_output=True, text=True,
                          check=False)
    assert said.stderr == ""
    codecs = [subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name",
                              "-of", "csv=p=0", str(tmp_path / "segments" / f"{i}.mp4")],
                             capture_output=True, text=True, check=True).stdout.strip() for i in ("s01", "s02")]
    assert codecs == ["aac", "aac"]

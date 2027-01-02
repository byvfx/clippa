"""#306: a compilation part with its own in and out points (parts_override) is cut from the
stream for the compilation; the segment's own file is joined only where the part is the same."""
from pathlib import Path

import pytest

from clippa import atomic, cut, jsonstate
from clippa.errors import ClipperError


def override_parts(sdir, comp, segs):
    """As a join of this row calls it: it is the one in segments.json."""
    jsonstate.write(sdir / "segments.json", {"segments": segs, "compilations": [comp]})
    return cut.override_parts(sdir, {}, comp, segs, sdir / "segments", sdir / "compilations")


def setup(tmp_path, monkeypatch, over):
    sdir = tmp_path
    seg_dir, out = sdir / "segments", sdir / "compilations"
    seg_dir.mkdir()
    out.mkdir()
    segs = [{"id": "s1", "file": "s1_a.mp4", "title": "A", "start_s": 100.0, "end_s": 200.0, "cut_start_s": 98.0},
            {"id": "s2", "file": "s2_b.mp4", "title": "B", "start_s": 300.0, "end_s": 400.0, "cut_start_s": 299.0}]
    for s in segs:
        (seg_dir / s["file"]).write_bytes(b"segment")
    cuts = []

    def copy_cut(stream_dir, src, dst, a, b, bleep=None, fixes=None):
        cuts.append((dst.name.split(".mp4.")[0] + ".mp4", a, b))   # under a name of its own
        dst.write_bytes(b"part")
        return a - 1.5, 0
    monkeypatch.setattr(cut, "copy_cut", copy_cut)
    monkeypatch.setattr(cut, "keyframe_before", lambda d, src, t: t - 1.5)
    monkeypatch.setattr(cut, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "make_bleep", lambda *a: None)
    monkeypatch.setattr(cut.music, "fixes", lambda *a: None)
    comp = {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", **({"parts_override": over} if over else {})}
    return override_parts(sdir, comp, segs), cuts, segs


def test_without_overrides_the_segment_files_are_joined(tmp_path, monkeypatch):
    parts, cuts, _ = setup(tmp_path, monkeypatch, None)
    assert cuts == [] and [p["path"].name for p in parts] == ["s1_a.mp4", "s2_b.mp4"]


def test_a_moved_start_is_cut_from_the_stream_and_an_earlier_end_stops_the_join(tmp_path, monkeypatch):
    parts, cuts, segs = setup(tmp_path, monkeypatch, {"s1": [110.0, 200.0], "s2": [300.0, 380.0]})
    assert cuts == [("x.s1.mp4", 110.0, 200.0)]
    assert parts[0]["path"].name == "x.s1.mp4" and parts[0]["cut_start_s"] == 108.5
    assert parts[1]["path"].name == "s2_b.mp4" and parts[1]["end_s"] == 380.0 and parts[1]["file_end_s"] == 400.0
    spans, _, total = cut.compilation_parts(parts)
    assert spans == [(108.5, 200.0), (299.0, 380.0)] and total == 172.5
    assert (tmp_path / "segments" / "s1_a.mp4").read_bytes() == b"segment"   # the segment's video untouched
    assert segs[0]["start_s"] == 100.0


def test_a_part_already_cut_is_not_cut_again(tmp_path, monkeypatch):
    over = {"s2": [300.0, 420.0]}   # a later end: its own file
    parts, cuts, segs = setup(tmp_path, monkeypatch, over)
    assert cuts == [("x.s2.mp4", 300.0, 420.0)] and parts[1]["file_end_s"] == 420.0
    comp = {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "parts_override": over}
    override_parts(tmp_path, comp, segs)
    assert len(cuts) == 1
    comp["parts_override"] = {"s2": [300.0, 430.0]}   # moved again: cut again
    override_parts(tmp_path, comp, segs)
    assert cuts[-1] == ("x.s2.mp4", 300.0, 430.0)


def test_the_join_lists_the_parts_and_the_sidecar_keeps_the_overrides(tmp_path, monkeypatch, defaults):
    _, cuts, segs = setup(tmp_path, monkeypatch, None)
    for s in segs:
        jsonstate.write((tmp_path / "segments" / s["file"]).with_suffix(".json"), s)
    over = {"s1": [110.0, 200.0], "s2": [300.0, 380.0]}
    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [
        {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "title": "t", "description": "d",
         "parts_override": over}]})
    listed = []

    def run(cmd, check):
        lists = [Path(cmd[i + 1]) for i, a in enumerate(cmd) if a == "-i"]
        assert all(atomic.is_temp(p.name) for p in lists)   # its own: another join of X has other parts in its
        listed.extend(p.read_text() for p in lists)
        assert not cmd[-1].endswith(".mp4")   # a killed join's is no finished compilation
        Path(cmd[-1]).write_bytes(b"joined")
    monkeypatch.setattr(cut.subprocess, "run", run)
    monkeypatch.setattr(cut, "media_format", lambda p: cut.Format("h264", "aac", 48000, 2))
    monkeypatch.setattr(cut, "file_clock", lambda p: cut.Clock(0.0, 0.0, 0.0, 0.0))
    cut.cut_compilations(tmp_path, defaults, ["X"])
    assert not list((tmp_path / "compilations").glob("*.txt"))
    lines = listed[0].splitlines()
    assert lines[0].endswith("compilations/parts/x.s1.mp4'") and lines[1].endswith("segments/s2_b.mp4'")
    assert lines[2:] == ["outpoint 80.995", "duration 81.000"]   # the picture's list, then the sound's
    assert listed[1].splitlines() == [*lines[:2], "outpoint 80.989", "duration 81.000"]
    side = jsonstate.read(tmp_path / "compilations" / "x.json", {})
    assert side["parts_override"] == over and side["parts"] == [[108.5, 200.0, 0.0], [299.0, 380.0, 91.5]]
    assert side["part_files"] == ["compilations/parts/x.s1.mp4", "segments/s2_b.mp4"]
    assert side["part_music"] == [[], []]


@pytest.mark.parametrize("change", ["row", "part"])
def test_a_join_that_was_overtaken_puts_nothing_in_place(tmp_path, monkeypatch, defaults, change):
    """Its video and sidecar go in together, under the sidecar's lock, and only if they're still current:
    a newer join's were overwritten by the older one's chapters and music fixes."""
    _, _, segs = setup(tmp_path, monkeypatch, None)
    for s in segs:
        jsonstate.write((tmp_path / "segments" / s["file"]).with_suffix(".json"), s)
    comp = {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "title": "t", "description": "d"}
    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [comp]})
    out, locked = tmp_path / "compilations", []

    def run(cmd, check):
        Path(cmd[-1]).write_bytes(b"older")
        (out / "x.mp4").write_bytes(b"newer")
        jsonstate.write(out / "x.json", {"title": "newer"})
        if change == "row":
            jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [{**comp, "title": "newer"}]})
        else:
            (tmp_path / "segments" / "s1_a.mp4").write_bytes(b"cut again")
    monkeypatch.setattr(cut.subprocess, "run", run)
    monkeypatch.setattr(cut, "media_format", lambda p: cut.Format("h264", "aac", 48000, 2))
    monkeypatch.setattr(cut, "file_clock", lambda p: cut.Clock(0.0, 0.0, 0.0, 0.0))
    by_id = {s["id"]: s for s in segs}
    assert cut.join_compilation(tmp_path, defaults, comp, by_id) is False
    assert (out / "x.mp4").read_bytes() == b"newer" and jsonstate.load(out / "x.json") == {"title": "newer"}
    assert not [p for p in out.iterdir() if atomic.is_temp(p.name)]
    monkeypatch.setattr(cut.subprocess, "run", lambda cmd, check: Path(cmd[-1]).write_bytes(b"joined"))
    real = cut.write_sidecar
    monkeypatch.setattr(cut, "write_sidecar", lambda p, d: locked.append(
        ((out / "x.json.lock").exists(), p.read_bytes())) or real(p, d))
    assert cut.join_compilation(tmp_path, defaults, cut.compilation_row(tmp_path, "x.mp4"), by_id)
    assert locked == [(True, b"joined")]


@pytest.mark.parametrize("cutting", [True, False], ids=["while it cuts its part", "before it clears up"])
def test_an_older_rows_join_leaves_the_newer_ones_parts(tmp_path, monkeypatch, cutting):
    """It removed them as an override that's gone, or put its own cut in their place, and only then saw
    that its row had changed."""
    over = {"s1": [110.0, 200.0]} if cutting else {}
    parts, cuts, segs = setup(tmp_path, monkeypatch, None)
    old = {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "parts_override": over}
    new = {**old, "parts_override": {"s1": [120.0, 200.0], "s2": [300.0, 430.0]}}
    plain = cut.copy_cut

    def newer(*a, **kw):
        monkeypatch.setattr(cut, "copy_cut", plain)
        assert override_parts(tmp_path, new, segs)
        return plain(*a, **kw)
    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [old]})
    if cutting:
        monkeypatch.setattr(cut, "copy_cut", newer)
    else:
        override_parts(tmp_path, new, segs)
    assert cut.override_parts(tmp_path, {}, old, segs, tmp_path / "segments", tmp_path / "compilations") is None
    there = tmp_path / "compilations" / "parts"
    assert sorted(p.name for p in there.iterdir()) == ["x.s1.json", "x.s1.mp4", "x.s2.json", "x.s2.mp4"]
    assert jsonstate.load(there / "x.s1.json")["start_s"] == 120.0


def test_a_part_another_cut_is_writing_stays(tmp_path, monkeypatch):
    _, _, segs = setup(tmp_path, monkeypatch, None)
    out = tmp_path / "compilations"
    parts = out / cut.PARTS_DIR
    parts.mkdir()
    live = atomic.beside(parts / "x.s1.mp4", ".mp4")
    for p in (live, parts / "x.s9.mp4"):
        p.write_bytes(b"x")
    override_parts(tmp_path, {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4"}, segs)
    assert live.exists() and not (parts / "x.s9.mp4").exists()   # an override that's gone


def test_a_part_records_its_fixes_from_its_keyframe_as_a_segment_does(tmp_path, monkeypatch):
    """The Music list places a fix by the file's start (cut_start_s), the keyframe before a."""
    asked = []

    class Fixes:
        def within(self, a, b):
            asked.append((a, b))
            return [{"id": "m1", "start_s": round(510.0 - a, 3), "end_s": round(520.0 - a, 3)}]
    setup(tmp_path, monkeypatch, None)
    monkeypatch.setattr(cut.music, "fixes", lambda *a: Fixes())
    segs = [{"id": "s1", "file": "s1_a.mp4", "title": "A", "start_s": 100.0, "end_s": 200.0, "cut_start_s": 98.0}]
    comp = {"topic": "X", "segments": ["s1"], "file": "x.mp4", "parts_override": {"s1": [500.0, 600.0]}}
    override_parts(tmp_path, comp, segs)
    side = jsonstate.read(tmp_path / "compilations" / "parts" / "x.s1.json", {})
    assert asked == [(498.5, 600.0)] and side["cut_start_s"] == 498.5 and side["music"][0]["start_s"] == 11.5


def test_a_dropped_override_takes_its_part_file_with_it(tmp_path, monkeypatch):
    parts_dir = tmp_path / "compilations" / "parts"
    setup(tmp_path, monkeypatch, {"s1": [110.0, 200.0]})
    other = parts_dir / "y.s1.mp4"   # another compilation's
    other.write_bytes(b"part")
    assert (parts_dir / "x.s1.mp4").exists()
    segs = [{"id": "s1", "file": "s1_a.mp4", "title": "A", "start_s": 100.0, "end_s": 200.0, "cut_start_s": 98.0}]
    override_parts(tmp_path, {"topic": "X", "segments": ["s1"], "file": "x.mp4"}, segs)
    assert not (parts_dir / "x.s1.mp4").exists() and not (parts_dir / "x.s1.json").exists() and other.exists()


def test_own_file():
    seg = {"start_s": 100.0, "end_s": 200.0}
    assert not cut.own_file(seg, 100.0, 200.0) and not cut.own_file(seg, 100.0, 150.0)
    assert cut.own_file(seg, 110.0, 200.0) and cut.own_file(seg, 100.0, 220.0)


def test_a_part_cut_again_during_the_join_is_joined_again(tmp_path, monkeypatch, defaults):
    _, _, segs = setup(tmp_path, monkeypatch, None)
    for s in segs:
        jsonstate.write((tmp_path / "segments" / s["file"]).with_suffix(".json"), s)
    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [
        {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "title": "X", "description": "d"}]})
    runs, recuts = [], 1

    def run(cmd, check):
        runs.append(cmd)
        Path(cmd[-1]).write_bytes(b"join %d" % len(runs))
        if len(runs) <= recuts:
            (tmp_path / "segments" / "s1_a.mp4").write_bytes(b"cut again" * len(runs))
            with jsonstate.update(tmp_path / "segments.json", {}) as data:   # as retake.trim_segment
                data["compilations"][0]["parts_override"] = {"s1": [90.0, 200.0]}
    monkeypatch.setattr(cut.subprocess, "run", run)
    monkeypatch.setattr(cut, "media_format", lambda p: cut.Format("h264", "aac", 48000, 2))
    cut.cut_compilations(tmp_path, defaults, ["X"])
    assert len(runs) == 2 and (tmp_path / "compilations" / "x.mp4").read_bytes() == b"join 2"
    side = jsonstate.load(tmp_path / "compilations" / "x.json")
    assert side["part_files"] == ["compilations/parts/x.s1.mp4", "segments/s2_b.mp4"]   # its own part, not the trim
    runs, recuts = [], 9
    with pytest.raises(ClipperError, match="kept being cut again"):
        cut.cut_compilations(tmp_path, defaults, ["X"])
    assert (tmp_path / "compilations" / "x.mp4").read_bytes() == b"join 2"
    assert not list((tmp_path / "compilations").glob("*.tmp*"))

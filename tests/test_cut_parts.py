"""#306: a compilation part with its own in and out points (parts_override) is cut from the
stream for the compilation; the segment's own file is joined only where the part is the same."""
from clippa import cut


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
        cuts.append((dst.name, a, b))
        dst.write_bytes(b"part")
        return a - 1.5, 0
    monkeypatch.setattr(cut, "copy_cut", copy_cut)
    monkeypatch.setattr(cut, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "make_bleep", lambda *a: None)
    monkeypatch.setattr(cut.music, "fixes", lambda *a: None)
    comp = {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", **({"parts_override": over} if over else {})}
    return cut.override_parts(sdir, {}, comp, segs, seg_dir, out), cuts, segs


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
    cut.override_parts(tmp_path, {}, comp, segs, tmp_path / "segments", tmp_path / "compilations")
    assert len(cuts) == 1
    comp["parts_override"] = {"s2": [300.0, 430.0]}   # moved again: cut again
    cut.override_parts(tmp_path, {}, comp, segs, tmp_path / "segments", tmp_path / "compilations")
    assert cuts[-1] == ("x.s2.mp4", 300.0, 430.0)


def test_the_join_lists_the_parts_and_the_sidecar_keeps_the_overrides(tmp_path, monkeypatch, defaults):
    from clippa import jsonstate
    _, cuts, segs = setup(tmp_path, monkeypatch, None)
    for s in segs:
        jsonstate.write((tmp_path / "segments" / s["file"]).with_suffix(".json"), s)
    over = {"s1": [110.0, 200.0], "s2": [300.0, 380.0]}
    jsonstate.write(tmp_path / "segments.json", {"segments": segs, "compilations": [
        {"topic": "X", "segments": ["s1", "s2"], "file": "x.mp4", "title": "t", "description": "d",
         "parts_override": over}]})
    listed = []

    def run(cmd, check):
        listed.append((tmp_path / "compilations" / "x.txt").read_text())
        (tmp_path / "compilations" / "x.mp4.part").write_bytes(b"joined")
    monkeypatch.setattr(cut.subprocess, "run", run)
    monkeypatch.setattr(cut, "drop_output_link", lambda *a: None)
    cut.cut_compilations(tmp_path, defaults, ["X"])
    lines = listed[0].splitlines()
    assert lines[0].endswith("compilations/parts/x.s1.mp4'") and lines[1].endswith("segments/s2_b.mp4'")
    assert lines[2] == "outpoint 81.000"
    side = jsonstate.read(tmp_path / "compilations" / "x.json", {})
    assert side["parts_override"] == over and side["parts"] == [[108.5, 200.0, 0.0], [299.0, 380.0, 91.5]]

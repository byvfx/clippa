import pytest

from clippa.audioedit import Edit, Tone, filter_script, flatten, stem_inputs
from clippa.bleep import Bleeper
from clippa.errors import ClipperError

SPANS = [(0, 0.95), (9.95, 10.65), (12.0, 12.5)]
MUTE = "[enter] volume@dry volume 0, [leave] volume@dry volume 1"
BEEP = MUTE + ", [enter] volume@tone volume 0.25, [leave] volume@tone volume 0"


def bleeper(mode):
    return Bleeper({"mode": mode, "pad_s": 0.1, "tone_hz": 1000, "tone_level": 0.25, "patterns": ["x"]})


def written(path):
    esc = path.with_suffix(".cmd").resolve().as_posix().replace(":", "\\:")
    return (path.read_text(encoding="utf-8").replace(esc, "<CMD>"),
            path.with_suffix(".cmd").read_text(encoding="utf-8"))


def test_bleep_graph_is_the_one_cut_wrote_before(tmp_path):
    # The exact graph and command file bleep.filter_script wrote before audioedit (#396 step 1).
    b = bleeper("bleep")
    graph, cmd = written(filter_script(b.edits(SPANS), 30.0, tmp_path / "g.txt", b.tone))
    assert graph == ("[0:a]asendcmd=f='<CMD>',volume@dry=1[dry];"
                     "sine=frequency=1000:sample_rate=48000:duration=31.000,"
                     "aformat=channel_layouts=stereo,volume@tone=0[tone];"
                     "[dry][tone]amix=inputs=2:normalize=0:duration=first[aout]")
    assert cmd == (f"0.000-0.950 {BEEP};\n9.950-10.650 {BEEP};\n12.000-12.500 {BEEP};\n")


def test_mute_graph_is_the_one_cut_wrote_before(tmp_path):
    b = bleeper("mute")
    graph, cmd = written(filter_script(b.edits(SPANS), 30.0, tmp_path / "g.txt", b.tone))
    assert graph == "[0:a]asendcmd=f='<CMD>',volume@dry=1[aout]"
    assert cmd == (f"0.000-0.950 {MUTE};\n9.950-10.650 {MUTE};\n12.000-12.500 {MUTE};\n")


def test_flatten_splits_overlaps_so_no_leave_unmutes_another_stretch():
    edits = [Edit(1.0, 5.0, "mute", "music"), Edit(2.0, 3.0, "bleep", "bleep"), Edit(4.5, 6.0, "mute", "music")]
    assert flatten(edits) == [(1.0, 2.0, {"mute"}), (2.0, 3.0, {"bleep", "mute"}),
                              (3.0, 6.0, {"mute"})]


def test_flatten_keeps_gaps_and_drops_empty_edits():
    assert flatten([Edit(1.0, 2.0, "mute", "bleep"), Edit(3.0, 3.0, "bleep", "bleep"), Edit(4.0, 5.0, "mute", "bleep")]) == [
        (1.0, 2.0, {"mute"}), (4.0, 5.0, {"mute"})]
    assert flatten([]) == []


def test_a_bleep_inside_a_muted_stretch_still_beeps(tmp_path):
    edits = [Edit(1.0, 5.0, "mute", "music"), Edit(2.0, 3.0, "bleep", "bleep")]
    graph, cmd = written(filter_script(edits, 10.0, tmp_path / "g.txt", Tone(1000, 0.25)))
    assert "sine=frequency=1000" in graph
    assert cmd == f"1.000-2.000 {MUTE};\n2.000-3.000 {BEEP};\n3.000-5.000 {MUTE};\n"


def test_a_bleep_needs_a_tone_and_an_action_must_be_known(tmp_path):
    with pytest.raises(ClipperError, match="tone"):
        filter_script([Edit(1.0, 2.0, "bleep", "bleep")], 10.0, tmp_path / "g.txt")
    with pytest.raises(ClipperError, match="unknown audio edit"):
        Edit(1.0, 2.0, "smear", "music")
    with pytest.raises(ClipperError, match="voice stem"):
        Edit(1.0, 2.0, "erase", "music")


def test_an_erase_plays_its_stem_and_a_bleep_inside_it_still_silences(tmp_path):
    edits = [Edit(2.0, 4.0, "erase", "music", stem="a.flac", stem_at=1.5),
             Edit(3.0, 3.5, "bleep", "bleep"), Edit(6.0, 7.0, "erase", "music", stem="b.flac", stem_at=5.5)]
    assert stem_inputs(edits) == ["a.flac", "b.flac"]
    graph, cmd = written(filter_script(edits, 10.0, tmp_path / "g.txt", Tone(1000, 0.25)))
    assert graph.startswith("[0:a]asendcmd=f='<CMD>',volume@src=1[src];[1:a]atrim=start=0.500:duration=2.000,")
    assert "adelay=delays=96000S:all=1[v1];" in graph and "adelay=delays=288000S:all=1[v2];" in graph
    assert "afade=t=out:st=1.980:d=0.020" in graph
    assert "[src][v1][v2]amix=inputs=3:normalize=0:duration=first,volume@dry=1[dry];sine=" in graph
    erase = "[enter] volume@src volume 0, [leave] volume@src volume 1"
    assert cmd == (f"2.000-3.000 {erase};\n3.000-3.500 {BEEP}, {erase};\n3.500-4.000 {erase};\n"
                   f"6.000-7.000 {erase};\n")

"""The music check (clippa/music.py, #396 step 3a): windows, spans, fixes, hand edits, the cache.
The models (clippa/modal_music.py) are stood in for: these tests are offline and need no torch."""
import shutil
import subprocess

import pytest

from clippa import jsonstate, modal_music, music, shorts, stages
from clippa.errors import ClipperError


@pytest.fixture
def mc(defaults):
    return {**defaults["music"], "detector": "tagger", "strip": "all"}


SONG = {"ref": "r0001", "title": "Jingle", "artist": "", "claimed": False, "score": 40}
CLAIMED = {"ref": "r0002", "title": "Free Bird (Edit)", "artist": "Lynyrd Skynyrd", "claimed": True, "score": 90}


def span(a, b, under=False, **kw):
    return {"id": f"m{int(a):06d}", "start_s": a, "end_s": b, "music": {"under_talk": under}, **kw}


def test_windows_pad_merge_and_stay_in_the_stream():
    assert music.windows([(100, 200), (203, 300), (10, 20)], 5) == [[5, 25], [95, 305]]
    assert music.windows([(2, 8)], 5, length=10) == [[0, 10]]
    assert music.windows([], 5) == []


def test_picked_reads_the_segments_to_cut_and_the_picks(tmp_path):
    jsonstate.write(tmp_path / "segments.json", {"segments": [
        {"id": "s01", "start_s": 0, "end_s": 600, "cut": True},
        {"id": "s02", "start_s": 600, "end_s": 900, "cut": False}]})
    jsonstate.write(tmp_path / "candidates.json", {
        "pass_a": [{"id": "c1", "in_s": 1000, "out_s": 1040}, {"id": "c2", "in_s": 2000, "out_s": 2030}],
        "pass_b": {"picks": [{"id": "c2"}, {"id": "gone"}]}})
    assert music.picked(tmp_path) == [(0, 600), (2000, 2030)]
    assert music.picked(tmp_path / "nothing") == []


def test_runs_join_close_stretches_and_drop_short_ones():
    scores = [0, 0.8, 0.9, 0, 0, 0.7, 0.6, 0.7, 0, 0, 0, 0, 0, 0, 0.9]
    found = music.runs(scores, 100, 0.5, 0.3)
    assert found == [[100.5, 101.5], [102.5, 104.0], [107.0, 107.5]]
    assert music.join_runs(found, gap=1.5, min_len=3) == [[100.5, 104.0]]
    assert music.join_runs(found, gap=1.5, min_len=0.5) == [[100.5, 104.0], [107.0, 107.5]]


def test_talk_share_leaves_out_sung_words():
    words = [{"word": "so", "start": 10, "end": 12}, {"word": "la", "start": 12, "end": 20, "speaker": "music"},
             {"word": "yes", "start": 15, "end": 16}]
    assert music.talk_share(words, 10, 20) == 0.3
    assert music.talk_share(words, 30, 30) == 0.0


@pytest.mark.parametrize(("change", "s", "fix", "why"), [
    ({"strip": "off"}, span(0, 30, under=True), "keep", "strip off"),
    ({"strip": "identified"}, span(0, 30), "keep", "not a known song"),
    ({}, span(0, 30, under=True), "erase", "under talk"),
    ({"separator": "none"}, span(0, 30, under=True), "mute", "needs a separator"),
    ({"under_talk": "replace"}, span(0, 30, under=True), "erase", "replace needs [music] library"),
    ({"under_talk": "replace", "library": "lib", "separator": "none"}, span(0, 30, under=True), "mute", "separator"),
    ({}, span(0, 8), "mute", "music_only auto"),
    ({}, span(0, 80), "cut", "music_only auto"),
    ({"music_only": "keep"}, span(0, 80), "keep", "music_only"),
    # step 4: the song library's match
    ({"strip": "identified"}, span(0, 30, under=True, match=SONG), "erase", "under talk, [music] under_talk"),
    ({"strip": "identified"}, span(0, 8, match=SONG), "mute", "music_only auto"),
    ({}, span(0, 30, under=True, match=CLAIMED), "erase", "a song claimed before, [music] claimed"),
    ({"claimed": "mute"}, span(0, 30, under=True, match=CLAIMED), "mute", "[music] claimed"),
    ({"claimed": "replace"}, span(0, 30, match=CLAIMED), "erase", "replace needs [music] library"),
    ({"strip": "identified", "claimed": "keep"}, span(0, 80, match=CLAIMED), "keep", "[music] claimed"),
    ({"allow": ["Free Bird (Edit)"]}, span(0, 30, under=True, match=CLAIMED), "keep", "cleared"),
    ({"allow": ["free bird (edit) – lynyrd skynyrd"]}, span(0, 30, match=CLAIMED), "keep", "cleared"),
    ({"allow": ["r0002"]}, span(0, 30, match=CLAIMED), "keep", "cleared"),
    ({"allow": ["Something else"]}, span(0, 30, match=CLAIMED), "erase", "[music] claimed"),
])
def test_the_fix_follows_the_settings(mc, change, s, fix, why):
    got, said = music.decide(s, {**mc, **change})
    assert got == fix and why in said


def test_spans_from_scores(mc):
    hop = 0.5
    wins = [[100.0, 130.0]]
    scores = [0.0] * 10 + [0.8] * 30 + [0.0] * 20       # music at 105-120 s
    words = [{"word": "hi", "start": 106, "end": 116}]     # talk over 10 of its 15 s
    [s] = music.spans_from(wins, [{"music": scores}], hop, words, mc)
    assert (s["start_s"], s["end_s"], s["id"]) == (105.0, 120.0, "m000105")
    assert s["music"] == {"under_talk": True, "talk_share": 0.667, "score": 0.8}
    assert s["fix"] == "erase" and s["state"] == "auto" and s["who"] == "clippa" and not s["review"]
    [s] = music.spans_from([[0.0, 200.0]], [{"music": [0.9] * 400}], hop, [], mc)
    assert s["fix"] == "cut" and s["review"]            # 200 s cut: over cut_review_s, check by ear
    # Music over the 1 s between two windows is one 20 s stretch (cut), not two 10 s ones (mute).
    wins = [[0.0, 105.0], [106.0, 205.0]]
    parts = [{"music": [0.0] * 192 + [0.9] * 18}, {"music": [0.9] * 20 + [0.0] * 378}]
    [s] = music.spans_from(wins, parts, hop, [], {**mc, "gap_s": 3, "min_s": 4, "mute_max_s": 10})
    assert (s["start_s"], s["end_s"], s["fix"]) == (96.0, 116.0, "cut")


def test_a_span_set_by_hand_wins():
    hand = {**span(100, 130), "state": "hand", "who": "brandon", "fix": "keep"}
    new = [span(105, 125, fix="cut"), span(300, 320, fix="mute")]
    assert [(s["start_s"], s["fix"]) for s in music.keep_hand(new, [hand])] == [(100, "keep"), (300, "mute")]
    assert music.keep_hand(new, [span(100, 130, state="auto")]) == new


def test_stems_are_kept_only_for_the_same_bounds(tmp_path):
    old = [{**span(10, 40), "stems": {"start_s": 9.5, "end_s": 40.5, "voice": "v.flac", "music": "m.flac"}}]
    new = [span(10, 40), {**span(10, 41), "id": "m000010"}]
    music.keep_stems(new, old, tmp_path)
    assert new[0].get("stems") is None                    # the files aren't there
    (tmp_path / "v.flac").write_bytes(b"v")
    (tmp_path / "m.flac").write_bytes(b"m")
    music.keep_stems(new, old, tmp_path)
    assert new[0]["stems"]["voice"] == "v.flac" and new[1].get("stems") is None


@pytest.fixture
def stream(tmp_path, defaults, monkeypatch):
    """A stream with one segment to cut (music at 105-120 s) and a tagger stand-in that counts its calls."""
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    (sdir / "source.mp4").write_bytes(b"")
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s01", "start_s": 105, "end_s": 125, "cut": True}]})
    (sdir / "words.jsonl").write_text('{"word": "hi", "start": 106, "end": 116}\n', encoding="utf-8")
    calls = []

    def tag(src, wins):
        calls.append(wins)
        parts = [{"music": [0.8 if 105 <= a + i * 0.5 < 120 else 0.0 for i in range(int((b - a) / 0.5))],
                  "speech": []} for a, b in wins]
        return {"hop_s": 0.5, "parts": parts, "where": "stand-in"}

    monkeypatch.setattr(music, "tag_local", tag)
    cfg = {**defaults, "music": {**defaults["music"], "detector": "tagger", "strip": "all", "run_on": "local",
                                 "separator": "none"}}
    return sdir, cfg, calls


def test_the_stage_writes_music_json_and_reuses_its_scores(stream, capsys):
    sdir, cfg, calls = stream
    data = music.run(sdir, cfg)
    assert data["windows"] == [[100.0, 130.0]] and len(calls) == 1
    [s] = data["spans"]
    assert (s["start_s"], s["end_s"], s["fix"]) == (105.0, 120.0, "mute")   # erase without a separator
    assert jsonstate.load(sdir / "music.json")["spans"] == data["spans"]
    assert "1 music stretches" in capsys.readouterr().out
    # New settings re-read the cached scores: no model call.
    cfg["music"]["under_talk"] = "keep"
    assert music.run(sdir, cfg)["spans"][0]["fix"] == "keep" and len(calls) == 1
    music.run(sdir, cfg, force=True)
    assert len(calls) == 2
    # A hand edit survives a rerun.
    doc = jsonstate.load(sdir / "music.json")
    doc["spans"][0].update(state="hand", who="brandon", fix="cut")
    jsonstate.write(sdir / "music.json", doc)
    assert [(x["fix"], x["state"]) for x in music.run(sdir, cfg)["spans"]] == [("cut", "hand")]


def test_off_dry_run_and_bad_settings(stream, capsys):
    sdir, cfg, calls = stream
    assert music.run(sdir, {**cfg, "music": {**cfg["music"], "detector": "off"}}) is None
    assert "off" in capsys.readouterr().out
    assert music.run(sdir, cfg, dry_run=True) is None and not calls
    assert capsys.readouterr().out.startswith("1 windows, 0:30 of picked audio; tagger: here")
    assert not (sdir / "music.json").exists()
    with pytest.raises(ClipperError, match="strip must be one of"):
        music.run(sdir, {**cfg, "music": {**cfg["music"], "strip": "some"}})
    (sdir / "segments.json").unlink()
    assert music.run(sdir, cfg) is None and "nothing picked" in capsys.readouterr().out


def test_the_estimate_prices_modal_and_names_local(mc):
    assert "Modal L4" in music.estimate({**mc, "run_on": "modal"}, 3600, 0)
    assert music.estimate({**mc, "run_on": "local"}, 3600, 0).startswith("here")


def test_the_stage_runs_after_segments_and_before_any_cut():
    names = stages.NAMES
    assert names.index("segments") < names.index("music") < min(names.index("clips"), names.index("cut"))
    assert "music" in stages.FAST_LANE


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_span_decodes_exactly_as_long_as_asked(tmp_path):
    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                    "-ar", "32000", "-ac", "1", str(wav)], check=True)
    assert modal_music.decode_span(str(wav), 1.0, 1.5, 32000, 1).shape == (1, 48000)
    assert modal_music.decode_span(str(wav), 2.5, 1.5, 32000, 1).shape == (1, 48000)   # past the end: silence
    pcm = modal_music.decode_span(str(wav), 0, 1, 44100, 2)
    flac = modal_music.encode_flac(modal_music.to_float(pcm), 44100)
    assert modal_music.decode_bytes(flac, 44100, 2).shape == (2, 44100)


def test_doctor_checks_the_settings_and_the_extra(defaults, monkeypatch):
    from clippa import doctor

    assert doctor.collect(doctor.check_music, defaults)[0][0] == "OK"          # off
    defaults["music"].update(detector="tagger", strip="sometimes")
    said = doctor.collect(doctor.check_music, defaults)[0]
    assert said[0] == "FAIL" and "strip = 'sometimes'" in said[2]
    defaults["music"].update(strip="all", run_on="local")
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)
    said = doctor.collect(doctor.check_music, defaults)[0]
    assert said[0] == "FAIL" and "panns_inference, demucs" in said[2] and "--extra music" in said[3]


def test_a_hand_span_wins_over_any_overlap_and_ids_stay_unique():
    hand = {**span(100, 110), "state": "hand", "who": "brandon", "fix": "keep"}
    new = [span(105.6, 140, fix="cut"), span(108, 112, fix="mute"), span(300, 320, fix="mute")]
    assert [s["start_s"] for s in music.keep_hand(new, [hand])] == [100, 300]   # partly over it: gone too
    # A found span starting in the same second as a hand span gets an id of its own.
    hand2 = {**span(105, 106), "state": "hand", "fix": "mute"}
    got = music.keep_hand([span(105.6, 140, fix="cut"), span(300, 320)], [hand2])
    assert [s["id"] for s in got] == ["m000105", "m000300"]
    got = music.keep_hand([{**span(107, 140), "id": "m000105"}], [hand2])
    assert [s["id"] for s in got] == ["m000105", "m000105_2"]
    # A hand span without an id gets one; one with a fix that isn't one is an error.
    [s] = music.keep_hand([], [{"start_s": 50, "end_s": 70, "state": "hand", "fix": "erase"}])
    assert s["id"] == "m000050"
    with pytest.raises(ClipperError, match="fix 'mut'"):
        music.keep_hand([], [{"start_s": 50, "end_s": 70, "state": "hand", "fix": "mut"}])
    # Two hand spans given the same id (stems are filed by id): the second gets one of its own.
    twins = [{**span(10, 40), "state": "hand", "fix": "erase", "id": "m000010"},
             {**span(100, 130), "state": "hand", "fix": "erase", "id": "m000010"}]
    assert [s["id"] for s in music.keep_hand([span(10.5, 12)], twins)] == ["m000010", "m000010_2"]


def test_the_report_says_when_an_erase_has_no_stems():
    data = {"spans": [{**span(10, 40), "label": "music (by hand)", "fix": "erase", "stems": None},
                      {**span(50, 60), "label": "music only", "fix": "mute", "stems": None}]}
    out = music.report(data)
    assert "0:10-0:40 music (by hand) -> erase (no stems: needs [music] separator = \"demucs\")" in out
    assert out.splitlines()[-1] == "  0:50-1:00 music only -> mute"   # a mute needs no stems


def test_settings_rerun_needs_no_source_and_the_dry_run_counts_the_split(stream, capsys):
    sdir, cfg, calls = stream
    music.run(sdir, cfg)
    (sdir / "source.mp4").unlink()
    cfg["music"]["under_talk"] = "keep"
    assert music.run(sdir, cfg)["spans"][0]["fix"] == "keep" and len(calls) == 1
    capsys.readouterr()
    cfg["music"].update(under_talk="erase", separator="demucs")
    music.run(sdir, cfg, dry_run=True)
    assert "scores cached, no tagger call; split 0:16: here" in capsys.readouterr().out


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_window_goes_to_modal_as_48k_opus_and_comes_back_at_the_tagger_rate(tmp_path):
    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                    str(wav)], check=True)
    data = music._encode_span(wav, 0.5, 2, modal_music.TAG_SR, 1, "opus")
    assert abs(modal_music.decode_bytes(data, modal_music.TAG_SR, 1).shape[1] - 2 * 32000) < 400


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_gap_in_the_timestamps_stays_silence_so_times_line_up(tmp_path):
    """A tone 0-1 s, then a 2 s jump in the timestamps, then the tone again from 3 s (Copilot, #469)."""
    import numpy as np

    gap = tmp_path / "gap.mka"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                    "-af", "asetpts='PTS+gte(T,1)*2/TB'", "-c:a", "pcm_s16le", str(gap)], check=True)

    def loud(pcm, sr, a, b):
        return float(np.abs(pcm[0, int(a * sr):int(b * sr)].astype(float)).mean())

    pcm = modal_music.decode_span(str(gap), 0.5, 3, 16000, 1)        # 0.5-3.5 s
    assert pcm.shape == (1, 48000)
    assert loud(pcm, 16000, 1.0, 2.0) < 50 < loud(pcm, 16000, 2.7, 3.0)   # 1.5-2.5 silent, 3.2-3.5 tone
    data = music._encode_span(gap, 2, 3, 16000, 1, "flac")
    back = modal_music.decode_bytes(data, 16000, 1)
    assert back.shape[1] == 48000 and loud(back, 16000, 0.2, 0.8) < 50 < loud(back, 16000, 1.2, 2.8)


def test_a_new_source_scores_again_and_drops_its_stems(stream):
    sdir, cfg, calls = stream
    music.run(sdir, cfg)
    assert jsonstate.load(sdir / "music" / "scores.json")["source"]["size"] == 0
    music.run(sdir, cfg)
    assert len(calls) == 1                                   # same source: cached
    (sdir / "source.mp4").write_bytes(b"a re-download")
    music.run(sdir, cfg)
    assert len(calls) == 2                                   # another file: read again
    assert music.same_source({"size": 1, "mtime_ns": 5}, None)            # pruned: what's cached stands
    assert not music.same_source(None, {"size": 1, "mtime_ns": 5})       # cached before sources were kept
    # Stems of another source, or a hand span's whose files are gone, are split again.
    (sdir / "music" / "v.flac").write_bytes(b"v")
    (sdir / "music" / "m.flac").write_bytes(b"m")
    st = {"start_s": 9.5, "end_s": 40.5, "voice": "v.flac", "music": "m.flac"}
    old = [{**span(10, 40), "stems": st}]
    new = [span(10, 40)]
    music.keep_stems(new, old, sdir / "music", reuse=False)
    assert new[0].get("stems") is None
    hand = [{**span(10, 40, fix="erase"), "state": "hand", "stems": {**st, "voice": "gone.flac"}}]
    music.keep_stems(hand, [], sdir / "music")
    assert hand[0]["stems"] is None and music.to_split(hand, {"separator": "demucs"}) == hand


def test_a_hand_edit_saved_while_the_models_run_is_kept(stream, monkeypatch):
    sdir, cfg, calls = stream
    music.run(sdir, cfg)
    tag = music.tag_local

    def tag_while_someone_edits(src, wins):
        doc = jsonstate.load(sdir / "music.json")
        doc["spans"][0].update(state="hand", who="brandon", fix="keep")
        jsonstate.write(sdir / "music.json", doc)
        return tag(src, wins)

    monkeypatch.setattr(music, "tag_local", tag_while_someone_edits)
    data = music.run(sdir, cfg, force=True)
    assert [(s["state"], s["fix"]) for s in data["spans"]] == [("hand", "keep")]
    assert jsonstate.load(sdir / "music.json")["spans"] == data["spans"]


def test_a_hand_span_with_only_its_times_and_fix_runs_and_reports(stream, capsys):
    sdir, cfg, calls = stream
    jsonstate.write(sdir / "music.json", {"spans": [{"start_s": 50, "end_s": 70, "state": "hand", "fix": "mute"}]})
    data = music.run(sdir, cfg)
    hand = [s for s in data["spans"] if s["state"] == "hand"]
    assert hand[0]["label"] == "music (by hand)" and hand[0]["id"] == "m000050"
    assert "0:50-1:10 music (by hand) -> mute" in capsys.readouterr().out


def test_doctor_asks_for_demucs_only_when_the_settings_split(defaults, monkeypatch):
    from clippa import doctor

    defaults["music"].update(detector="tagger", strip="off", run_on="local", separator="demucs")
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None if name == "demucs" else object())
    said = [s for s in doctor.collect(doctor.check_music, defaults) if s[1] == "music"]
    assert [s[0] for s in said] == ["OK", "WARN"] and "by hand" in said[1][2]
    defaults["music"]["strip"] = "all"     # under_talk erase: found spans split
    said = doctor.collect(doctor.check_music, defaults)
    assert said[0][0] == "FAIL" and "demucs" in said[0][2]


def test_the_shorts_windows_and_a_retakes_override_are_checked_too(tmp_path, defaults):
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "candidates.json", {"pass_a": [{"id": "t1", "in_s": 200, "out_s": 210}],
                                               "pass_b": {"picks": [{"id": "t1", "n": 3}]}})
    jsonstate.write(sdir / "meta.json", {"duration_s": 3600})
    [(a, b)] = shorts.windows_of(sdir, defaults)
    assert a <= 200 and b >= 210
    jsonstate.write(sdir / "shorts.json", {"v03_t1": {"window_override": [150, 209]}})
    assert shorts.windows_of(sdir, defaults) == [(150, 209)]
    assert (150, 209) in music.picked(sdir, defaults) and (200, 210) in music.picked(sdir, defaults)


def test_stems_split_for_other_times_are_split_again(tmp_path):
    (tmp_path / "v.flac").write_bytes(b"v")
    (tmp_path / "m.flac").write_bytes(b"m")
    moved = [{**span(10, 60, fix="erase"), "state": "hand",
              "stems": {"start_s": 9.5, "end_s": 40.5, "voice": "v.flac", "music": "m.flac"}}]
    music.keep_stems(moved, [], tmp_path)
    assert moved[0]["stems"] is None


def test_a_forced_pipeline_run_forces_the_music_check():
    wc = {"fast_lane": True, "notify": True}
    assert stages.argv("music", "kick-1", wc, force=True) == ["music", "kick-1", "--force"]
    assert stages.argv("music", "kick-1", wc) == ["music", "kick-1"]


# ---------- step 3b: the cut applies the fixes ----------

def stems_at(sdir, sid, a, b):
    """Stem files for span sid, split for stream time a..b."""
    sdir.mkdir(exist_ok=True)
    for k in ("voice", "music"):
        (sdir / f"{sid}.{k}.flac").write_bytes(b"x")
    return {"start_s": a, "end_s": b, "voice": f"{sid}.voice.flac", "music": f"{sid}.music.flac"}


def test_fixes_map_onto_a_cut_window(tmp_path):
    sdir = tmp_path / "music"
    spans = [{**span(10, 20), "fix": "erase", "stems": stems_at(sdir, "m000010", 9.5, 20.5)},
             {**span(30, 40), "fix": "erase", "stems": None},           # no stems: muted
             {**span(50, 60), "fix": "cut"},                             # muted until the cut can drop it
             {**span(70, 80), "fix": "replace", "stems": stems_at(sdir, "m000070", 69.5, 80.5)},
             {**span(90, 95), "fix": "keep"}]
    fx = music.Fixes(spans, sdir)
    assert [(f["start_s"], f["end_s"], f["applied"]) for f in fx.within(15, 100)] == [
        (0.0, 5.0, "erase"), (15.0, 25.0, "mute"), (35.0, 45.0, "mute"), (55.0, 65.0, "erase")]
    [e] = fx.edits(15, 25, 14.0)                         # seek on the keyframe 1 s before the window
    assert (e.start, e.end, e.action, e.stem_at) == (1.0, 6.0, "erase", -4.5)
    assert e.stem.endswith("m000010.voice.flac")
    assert music.Fixes([{**span(90, 95), "fix": "keep"}], sdir).within(0, 100) == [] and not music.Fixes([], sdir)
    with pytest.raises(ClipperError, match="no start_s"):
        music.Fixes([{"id": "x", "fix": "mute", "start_s": None, "end_s": 3}], sdir)


def test_edits_start_at_the_seek_point_and_overlapping_erases_dont_double(tmp_path):
    sdir = tmp_path / "music"
    st = stems_at(sdir, "m000010", 9.5, 40.5)
    # The seek lands 0.15 s past the window's start (copy_cut on an .mkv): nothing before 0.
    [e] = music.Fixes([{**span(10, 20), "fix": "mute"}], sdir).edits(10.0, 30.0, 10.15)
    assert (e.start, e.end) == (0.0, pytest.approx(9.85))
    hand = [{**span(10, 30), "fix": "erase", "stems": st}, {**span(20, 40), "fix": "erase", "stems": st},
            {**span(22, 28), "fix": "erase", "stems": st}]
    got = [(e.start, e.end) for e in music.Fixes(hand, sdir).edits(0.0, 60.0, 0.0)]
    assert got == [(10, 30), (30, 40)]
    # A span added by hand without an id yet (the stage names it on its next run).
    [f] = music.Fixes([{"start_s": 50, "end_s": 70, "state": "hand", "fix": "mute"}], sdir).within(0, 100)
    assert f["id"] == "m000050"


def test_fixes_follow_the_settings(tmp_path, defaults):
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "music.json", {"spans": [{**span(10, 20), "fix": "mute", "state": "auto"},
                                                    {**span(30, 40), "fix": "mute", "state": "hand"}]})
    cfg = {**defaults, "music": {**defaults["music"], "detector": "off", "strip": "all"}}
    assert music.fixes(sdir, cfg) is None                             # the check off: the sound as it was
    cfg["music"]["detector"] = "tagger"
    assert [s["start_s"] for s in music.fixes(sdir, cfg).spans] == [10, 30]
    cfg["music"]["strip"] = "off"                                    # only a hand edit still applies
    assert [s["start_s"] for s in music.fixes(sdir, cfg).spans] == [30]
    (sdir / "music.json").unlink()
    assert music.fixes(sdir, cfg) is None
    assert music.applied_note([]) == ""
    assert music.applied_note([{"applied": "erase"}, {"applied": "mute"}]) == ", 2 music fixes (1 erased, 1 muted)"


def test_a_clip_is_cut_again_when_its_fixes_change(tmp_path):
    from clippa import cut

    dst = tmp_path / "01_t1_x.mp4"
    dst.write_bytes(b"v")
    p, c = {"id": "t1"}, {"in_s": 10, "out_s": 40}
    jsonstate.write(dst.with_suffix(".json"), {"id": "t1", "in_s": 10, "out_s": 40})
    assert cut.unchanged_pick(dst, p, c) and cut.unchanged_pick(dst, p, c, [])
    fixed = [{"id": "m000012", "start_s": 2.0, "end_s": 5.0, "fix": "mute", "applied": "mute"}]
    assert not cut.unchanged_pick(dst, p, c, fixed)
    jsonstate.write(dst.with_suffix(".json"), {"id": "t1", "in_s": 10, "out_s": 40, "music": fixed})
    assert cut.unchanged_pick(dst, p, c, fixed) and not cut.unchanged_pick(dst, p, c)


def test_a_shorts_signature_changes_only_with_fixes(defaults):
    sc = defaults["shorts"]
    layouts = {"full": {"panels": []}}
    args = (sc, "libx264", 10.0, 40.0, [[0.0, 30.0, "full"]], layouts)
    assert shorts.short_signature(*args) == shorts.short_signature(*args, music=[])
    assert shorts.short_signature(*args) != shorts.short_signature(*args, music=[{"id": "m1", "applied": "mute"}])


def crossings(path, a, b, rate=8000):
    """Sign changes per second of path's audio over a..b: twice its pitch, near 0 when silent."""
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
                          "-i", str(path), "-ss", str(a), "-t", str(b - a), "-ac", "1", "-ar", str(rate),
                          "-f", "s16le", "-"], check=True, capture_output=True).stdout
    vals = [int.from_bytes(raw[i:i + 2], "little", signed=True) for i in range(0, len(raw) - 1, 2)]
    loud = [v for v in vals if abs(v) > 300]
    if len(loud) < len(vals) / 4:
        return 0.0
    return sum((x < 0) != (y < 0) for x, y in zip(loud, loud[1:])) / (b - a)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_cut_plays_the_voice_stem_over_an_erase_and_silences_a_mute(tmp_path):
    from clippa import cut

    ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    src, sdir = tmp_path / "source.mp4", tmp_path / "music"
    subprocess.run([*ff, "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:d=6", "-f", "lavfi", "-i",
                    "sine=f=440:d=6:sample_rate=48000", "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(src)],
                   check=True)
    st = stems_at(sdir, "m000002", 1.5, 4.5)
    subprocess.run([*ff, "-f", "lavfi", "-i", "sine=f=1200:d=3:sample_rate=44100", "-ac", "2",
                    str(sdir / st["voice"])], check=True)
    fx = music.Fixes([{**span(2, 4), "fix": "erase", "stems": st}, {**span(4.5, 5.5), "fix": "mute"}], sdir)
    dst = tmp_path / "out.mp4"
    cut.ffmpeg_cut(src, dst, 0.0, 6.0, "copy", 0, fixes=fx)
    assert 800 < crossings(dst, 0.5, 1.5) < 960            # the source's 440 Hz
    assert 2300 < crossings(dst, 2.5, 3.5) < 2500          # the stem's 1200 Hz, the source gone
    assert crossings(dst, 4.7, 5.3) == 0.0                 # muted
    assert not list(tmp_path.glob("out.audio*"))           # the graph's files are cleaned up


def test_a_short_drops_a_cut_stretch_off_the_words_and_on_whole_frames(tmp_path):
    sdir = tmp_path / "music"
    fx = music.Fixes([{**span(110, 130), "fix": "cut"}, {**span(140, 150), "fix": "mute"},
                      {**span(160, 160.4), "fix": "cut"}], sdir)
    words = [{"word": "so", "start": 109.5, "end": 110.52}, {"word": "la", "start": 120, "end": 121},
             {"word": "anyway", "start": 129.9, "end": 130.6}]
    # 110-130 in a window from 100: off "so" (to 110.52) and "anyway" (from 129.9), onto 30 fps.
    assert fx.drops(100, 200, words, 30) == [{"from": 10.533, "to": 29.9, "music": "m000110"}]
    dropped = {d["music"] for d in fx.drops(100, 200, words, 30)}
    assert [f["applied"] for f in fx.within(100, 200, dropped)] == ["cut", "mute", "mute"]   # 0.4 s: muted
    assert [f["applied"] for f in fx.within(100, 200)] == ["mute", "mute", "mute"]
    assert music.applied_note(fx.within(100, 200, dropped)) == ", 3 music fixes (2 muted, 1 cut out)"
    # Dropping 19.4 s of a 30 s window would leave it under a 15 s min_s: nothing is dropped (muted).
    assert fx.drops(100, 130, words, 30, keep_s=15) == []
    assert fx.drops(100, 130, words, 30, keep_s=10)


def test_an_erases_record_names_its_stem_and_a_shorts_moves_past_its_pauses(tmp_path):
    from clippa import tighten

    sdir = tmp_path / "music"
    st = stems_at(sdir, "m000010", 9.5, 20.5)
    [f] = music.Fixes([{**span(10, 20), "fix": "erase", "stems": st}], sdir).within(0, 30)
    assert f["stem"].startswith("m000010.voice.flac:9.5-20.5:")
    before = f["stem"]
    import os
    os.utime(sdir / st["voice"], ns=(1, 1))                     # split again: the record changes
    assert music.Fixes([{**span(10, 20), "fix": "erase", "stems": st}], sdir).within(0, 30)[0]["stem"] != before
    tl = tighten.Timeline([{"from": 2.0, "to": 5.0}, {"from": 12.0, "to": 20.0, "music": "m1"}], 30.0)
    fixed = [{"id": "a", "start_s": 8.0, "end_s": 10.0, "applied": "mute"},
             {"id": "b", "start_s": 3.0, "end_s": 4.0, "applied": "mute"},      # inside a pause: not heard
             {"id": "m1", "start_s": 12.0, "end_s": 20.0, "applied": "cut"}]    # cut out: kept, at the join
    assert [(f["id"], f["start_s"], f["end_s"]) for f in shorts.on_short(fixed, tl)] == [
        ("a", 5.0, 7.0), ("m1", 9.0, 9.0)]

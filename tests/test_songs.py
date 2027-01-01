"""The song library (clippa/songs.py, clippa/fingerprint.py, #396 step 4): fingerprints find a
song again under talk, learning from claims, and the music check naming stretches. The songs
are made up here (notes and a beat from a seeded random), read through the real ffmpeg."""
import shutil
import wave

import numpy as np
import pytest

from clippa import fingerprint as fp
from clippa import jsonstate, media, music, songs
from clippa.errors import ClipperError

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
SR = 22050


def song(seed: int, secs: float, sr: int = SR) -> np.ndarray:
    """A made-up song: notes of three harmonics, and a beat on some, each song in its own key
    and tempo (one beat for all of them would match across songs, as no two real ones do)."""
    rng = np.random.default_rng(seed)
    n = int(secs * sr)
    out = np.zeros(n, dtype=np.float32)
    step = int(rng.uniform(0.17, 0.33) * sr)
    base = rng.uniform(90, 180)
    t = np.arange(step) / sr
    env = np.exp(-t * 6).astype(np.float32)
    for i in range(0, n - step, step):
        f = base * 2 ** (rng.integers(0, 36) / 12)
        note = sum(np.sin(2 * np.pi * f * k * t) / k for k in (1, 2, 3)) * env
        if rng.random() < 0.4:
            note = note + rng.normal(0, 0.3, step) * np.exp(-t * 40)
        out[i:i + step] += note.astype(np.float32) * 0.3
    return out


def talk(seed: int, secs: float, sr: int = SR) -> np.ndarray:
    """Something like a voice over it: a wandering low tone in bursts, and noise."""
    rng = np.random.default_rng(seed)
    n = int(secs * sr)
    t = np.arange(n) / sr
    pitch = 140 + 30 * np.sin(2 * np.pi * 0.7 * t)
    voice = np.sin(2 * np.pi * np.cumsum(pitch) / sr) * (np.sin(2 * np.pi * 3 * t) > 0)
    return (0.25 * voice + rng.normal(0, 0.05, n)).astype(np.float32)


def write_bytes(path, data: bytes):
    path.write_bytes(data)
    return path


def write_wav(path, x: np.ndarray, sr: int = SR):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32000).astype(np.int16).tobytes())
    return path


def at(x: np.ndarray, a: float, b: float, sr: int = SR) -> np.ndarray:
    return x[int(a * sr):int(b * sr)]


def test_a_song_is_found_again_under_talk_and_another_is_not(tmp_path):
    s = song(1, 60)
    ref = fp.prints(fp.decode(write_wav(tmp_path / "ref.wav", at(s, 10, 40))))
    under = at(s, 20, 35) * 0.6 + talk(2, 15)
    q = fp.prints(fp.decode(write_wav(tmp_path / "q.wav", under)))
    [m] = fp.Index([ref]).match(q, 20)
    assert m.ref == 0 and m.score >= 40
    assert abs(m.offset_s - 10) < 0.1          # the query starts 10 s into the reference
    assert m.start_s < 1.5 and m.end_s > 12    # most of it matched
    other = fp.prints(fp.decode(write_wav(tmp_path / "o.wav", at(song(3, 40), 5, 20) + talk(4, 15))))
    assert fp.Index([ref]).match(other, 20) == []
    assert all(m.score < 20 for m in fp.Index([ref]).match(other, 1))


def test_silence_and_nothing_have_no_prints():
    assert len(fp.prints(np.zeros(SR, dtype=np.float32))) == 0
    assert len(fp.prints(np.zeros(10, dtype=np.float32))) == 0
    assert fp.Index([]).match(np.zeros((0, 2), dtype=np.int32), 1) == []


@pytest.fixture
def lib(tmp_path, defaults):
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": tmp_path / "streams",
                                 "schedule": tmp_path / "schedule.json", "claims": tmp_path / "claims",
                                 "music_refs": tmp_path / "music_refs"}}
    return cfg


def claim(title, start, dur, type_="AUDIO", **kw):
    return {"type": type_, "title": title, "artist": "", "label": "", "start": start, "dur": dur,
            "policy": "MONETIZE", **kw}


def test_learn_reads_each_music_claim_once_from_the_uploaded_file(lib):
    write_wav(lib["paths"]["streams"] / "kick-1" / "segments" / "s01.wav", song(1, 60))
    jsonstate.write(lib["paths"]["schedule"], {"entries": [
        # from before 11-05: the laptop's own path, resolved here as schedule does
        {"video_id": "VID", "key": "kick-1/s01", "stream": "kick-1",
         "file": "\\\\NAS\\docker\\clipper\\streams\\kick-1\\segments\\s01.wav"},
        {"video_id": "GONE", "key": "kick-1/s02", "file": "kick-1/segments/s02.wav"}]})
    lib["paths"]["claims"].mkdir()
    jsonstate.write(lib["paths"]["claims"] / "claims.json", {"videos": {
        "VID": {"key": "kick-1/s01", "claims": [
            claim("Song", 10, 20, artist="Band"), claim("tvEpisode", 0, 12, "VISUAL"), claim("Blip", 40, 2),
            claim("Old", 30, 10, released_at="2026-11-20T00:00:00+00:00"), claim("composition", 45, 10)]},
        "GONE": {"key": "kick-1/s02", "claims": [claim("Song", 0, 30)]},
        "ELSE": {"claims": [claim("Song", 0, 30)]}}})
    dry = songs.learn(lib, dry_run=True)
    assert len(dry["added"]) == 3 and not songs.refs(lib)
    res = songs.learn(lib)
    # a released claim is still a song; Studio's "composition" (a publisher's) is no title
    assert [r["title"] for r in res["added"]] == ["Song", "Old", ""]
    why = {vid: w for vid, _c, w in res["skipped"]}
    assert "under 3 s" in why["VID"] and "gone" in why["GONE"] and "schedule" in why["ELSE"]
    r = res["added"][0]
    assert r["id"] == "r0001" and r["origin"] == "claim" and r["from"]["key"] == "kick-1/s01"
    assert r["from"]["file"] == "kick-1/segments/s01.wav"
    assert (lib["paths"]["music_refs"] / "r0001.flac").exists()
    assert (lib["paths"]["music_refs"] / f"r0001.fp{fp.VERSION}.npy").exists()
    again = songs.learn(lib)
    assert again["added"] == [] and again["known"] == 3
    listed = songs.list_report(songs.refs(lib))
    assert '"Song", Band' in listed and "an unnamed song (r0003)" in listed
    assert "learned 3 songs" in songs.learn_report(res)


def test_add_and_remove_by_hand(lib, tmp_path):
    f = write_wav(tmp_path / "jingle.wav", song(5, 20))
    with pytest.raises(ClipperError, match="at least 3 s"):
        songs.add(lib, f, 0, 2)
    with pytest.raises(ClipperError, match="too little"):
        songs.add(lib, write_wav(tmp_path / "quiet.wav", np.zeros(SR * 5, dtype=np.float32)), 0, 5)
    with pytest.raises(ClipperError, match=r"ffmpeg couldn't read broken.wav at .+ \(exit "):
        songs.add(lib, write_bytes(tmp_path / "broken.wav", b"not audio"), 0, 5)
    assert songs.refs(lib) == [] and not list(lib["paths"]["music_refs"].glob("new-*"))   # nothing left behind
    r = songs.add(lib, f, 2, 15, title="Jingle")
    assert r["origin"] == "hand" and r["prints"] > 100
    (lib["paths"]["music_refs"] / f"r0001.fp{fp.VERSION}.npy").unlink()   # a new VERSION: made again from the clip
    assert len(songs.prints_of(lib, r)) == r["prints"]
    songs.remove(lib, "r0001")
    assert songs.refs(lib) == [] and not list(lib["paths"]["music_refs"].glob("r0001.*"))
    with pytest.raises(ClipperError, match="no reference"):
        songs.remove(lib, "r0001")
    again = songs.add(lib, f, 2, 15, title="Jingle")
    assert again["id"] == "r0002"   # never r0001 again: a stream's cached matches name the library by its ids


def test_the_music_check_names_a_stretch_and_caches_the_match(lib, tmp_path, capsys):
    s = song(1, 60)
    mix = np.concatenate([s, song(7, 30)])            # another song from 60 s
    mix[int(30 * SR):int(60 * SR)] += talk(2, 30)
    sdir = lib["paths"]["streams"] / "kick-2"
    write_wav(sdir / "source.wav", mix)
    songs.add(lib, write_wav(tmp_path / "claimed.wav", s), 20, 30, title="Song", artist="Band", origin="claim")
    cfg = {**lib, "music": {**lib["music"], "detector": "tagger", "strip": "identified"}}
    found = [[25.0, 55.0], [70.0, 85.0]]   # the first under talk; the second another song
    got = music.match_runs(sdir, found, cfg, music.source_id(sdir))
    m = got["25.000-55.000"]
    assert m["title"] == "Song" and m["claimed"] and m["score"] >= 20 and "70.000-85.000" not in got
    assert "matched 1 of 2" in capsys.readouterr().out
    cached = jsonstate.read(sdir / "music" / "matches.json")
    assert cached["spans"]["70.000-85.000"] is None   # a miss is remembered too
    (sdir / "source.wav").unlink()                    # pruned: the cache still answers
    assert music.match_runs(sdir, found, cfg, music.source_id(sdir)) == got
    songs.add(lib, write_wav(tmp_path / "other.wav", song(9, 20)), 0, 15, title="Other")
    assert music.match_runs(sdir, found, cfg, None) == {}   # a new library, and no source to read
    assert "left unmatched" in capsys.readouterr().out
    off = {**cfg, "music": {**cfg["music"], "matcher": "off"}}
    assert music.match_runs(sdir, found, off, None) == {}


def test_a_match_names_the_span_and_picks_its_fix(defaults):
    mc = {**defaults["music"], "detector": "tagger", "strip": "identified"}
    m = {"ref": "r0001", "title": "Song", "artist": "Band", "label": "", "claimed": True, "score": 50}
    scores = [0.8] * 40
    [s] = music.spans_from([[0.0, 20.0]], [{"music": scores}], 0.5, [], mc, {"0.000-20.000": m})
    assert s["match"] == m and s["label"] == '"Song", Band only' and s["fix"] == "erase"
    [s] = music.spans_from([[0.0, 20.0]], [{"music": scores}], 0.5, [], mc, {})
    assert s["match"] is None and s["fix"] == "keep" and s["label"] == "music only"


def test_doctor_says_what_the_library_holds(lib, tmp_path):
    from clippa import doctor

    lib["music"].update(detector="tagger", strip="identified")
    [s] = doctor.collect(doctor.check_song_library, lib)
    assert s[0] == "WARN" and "strips nothing" in s[2]
    lib["music"]["matcher"] = "off"
    [s] = doctor.collect(doctor.check_song_library, lib)
    assert s[0] == "FAIL"
    lib["music"].update(matcher="local", strip="all")
    songs.add(lib, write_wav(tmp_path / "a.wav", song(1, 20)), 0, 10, title="A")
    [s] = doctor.collect(doctor.check_song_library, lib)
    assert s[0] == "OK" and "1 songs, 1 references" in s[2]
    (lib["paths"]["music_refs"] / "r0001.flac").unlink()
    assert [x[0] for x in doctor.collect(doctor.check_song_library, lib)] == ["WARN", "OK"]


def test_allow_matches_ids_and_titles_loosely():
    m = {"ref": "r0003", "title": "Free Bird (Edit)", "artist": "Lynyrd Skynyrd"}
    assert songs.allowed(m, ["  free  bird (EDIT) "])
    assert songs.allowed(m, ["Free Bird (Edit) — Lynyrd Skynyrd"])
    assert songs.allowed(m, ["R0003"])
    assert not songs.allowed(m, ["Free Bird"]) and not songs.allowed(None, ["x"]) and not songs.allowed(m, [""])


def test_an_unreadable_stretch_is_left_unmatched_and_a_dry_run_reads_nothing(lib, tmp_path, monkeypatch, capsys):
    s = song(1, 60)
    sdir = lib["paths"]["streams"] / "kick-3"
    write_wav(sdir / "source.wav", s)
    ref = songs.add(lib, write_wav(tmp_path / "c.wav", s), 10, 30, title="Song")
    cfg = {**lib, "music": {**lib["music"], "detector": "tagger"}}
    found = [[12.0, 30.0], [40.0, 55.0]]
    real = fp.decode

    def decode(src, a=0.0, dur=None):
        if a == 40.0:
            raise ClipperError("ffmpeg couldn't read source.wav (exit 1)")
        return real(src, a, dur)

    monkeypatch.setattr(fp, "decode", decode)
    got = music.match_runs(sdir, found, cfg, None)
    assert list(got) == ["12.000-30.000"] and "couldn't read 1 stretches" in capsys.readouterr().out
    assert "40.000-55.000" not in jsonstate.read(sdir / "music" / "matches.json")["spans"]   # tried again next run
    (lib["paths"]["music_refs"] / f"{ref['id']}.fp{fp.VERSION}.npy").unlink()
    assert music.match_runs(sdir, found, cfg, None, cached_only=True) == got
    assert not (lib["paths"]["music_refs"] / f"{ref['id']}.fp{fp.VERSION}.npy").exists()   # the dry run made none


def test_learning_stops_without_ffmpeg(lib, monkeypatch):
    """Each claim was skipped with the same message, and the command ended well."""
    write_wav(lib["paths"]["streams"] / "kick-1" / "segments" / "s01.wav", song(1, 30))
    jsonstate.write(lib["paths"]["schedule"], {"entries": [
        {"video_id": "VID", "key": "kick-1/s01", "stream": "kick-1", "file": "kick-1/segments/s01.wav"}]})
    lib["paths"]["claims"].mkdir()
    jsonstate.write(lib["paths"]["claims"] / "claims.json", {"videos": {
        "VID": {"key": "kick-1/s01", "claims": [claim("Song", 0, 20)]}}})

    def run(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(media.subprocess, "run", run)
    with pytest.raises(media.ToolMissing, match="ffmpeg not found"):
        songs.learn(lib)


def test_without_ffmpeg_no_song_is_called_unmatched(lib, tmp_path, monkeypatch):
    """Every stretch fails then, and with strip = "identified" the claimed songs would go out."""
    sdir = lib["paths"]["streams"] / "kick-3"
    f = write_wav(sdir / "source.wav", song(1, 60))
    songs.add(lib, f, 10, 30, title="Song")
    cfg = {**lib, "music": {**lib["music"], "detector": "tagger"}}

    def run(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(media.subprocess, "run", run)
    with pytest.raises(media.ToolMissing, match="ffmpeg not found"):
        music.match_runs(sdir, [[12.0, 30.0]], cfg, None)
    with pytest.raises(media.ToolMissing, match="ffmpeg not found"):
        songs.add(lib, f, 0, 20)


def test_a_stretch_of_two_songs_names_both_and_a_claimed_one_wins(lib, tmp_path, defaults):
    a, b = song(1, 40), song(7, 40)
    songs.add(lib, write_wav(tmp_path / "a.wav", a), 0, 30, title="Cleared")
    songs.add(lib, write_wav(tmp_path / "b.wav", b), 0, 30, title="Claimed", origin="claim")
    x = fp.decode(write_wav(tmp_path / "q.wav", np.concatenate([at(a, 5, 25), at(b, 5, 25)])))
    m = songs.Library(lib).identify(x, 20)
    assert {m["title"], m["also"][0]["title"]} == {"Cleared", "Claimed"}
    mc = {**defaults["music"], "detector": "tagger", "strip": "identified", "allow": ["Cleared"]}
    span = {"start_s": 0, "end_s": 40, "music": {"under_talk": False}, "match": m}
    fix, why = music.decide(span, mc)
    assert fix == "erase" and "claimed" in why   # the cleared one doesn't clear the claimed one
    assert music.decide(span, {**mc, "allow": ["Cleared", "Claimed"]})[0] == "keep"
    [s] = music.spans_from([[0.0, 40.0]], [{"music": [0.8] * 80}], 0.5, [], mc, {"0.000-40.000": m})
    assert "and 1 more" in s["label"]


def test_a_reference_without_its_clip_is_out_whatever_prints_are_left(lib, tmp_path):
    r = songs.add(lib, write_wav(tmp_path / "a.wav", song(1, 20)), 0, 10, title="A")
    (lib["paths"]["music_refs"] / "r0001.flac").unlink()
    assert songs.prints_of(lib, r) is None and len(songs.Library(lib)) == 0


def test_a_song_added_by_hand_keeps_a_claim_on_the_same_song(lib, tmp_path):
    s = song(1, 40)
    songs.add(lib, write_wav(tmp_path / "a.wav", s), 0, 35, title="Song")   # by hand, longer: scores higher
    songs.add(lib, write_wav(tmp_path / "b.wav", s), 10, 20, title="Song", origin="claim")
    m = songs.Library(lib).identify(fp.decode(write_wav(tmp_path / "q.wav", at(s, 0, 35))), 20)
    assert m["ref"] == "r0001" and m["claimed"] and not m.get("also")

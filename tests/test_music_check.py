"""#396 step 6: the review check's music kind (music.findings, review_check's music pass) and
the upload hold for a known song left in (music.held_songs, schedule.candidates)."""
from zoneinfo import ZoneInfo

import pytest

from clippa import config, jsonstate, music, review_check, schedule
from clippa.checkup import BAD, WARN

BIRD = {"ref": "r0007", "title": "Free Bird", "artist": "Lynyrd Skynyrd", "claimed": True, "score": 40}


def row(sid, at, until, song="", applied="keep", **kw):
    return {"id": sid, "at": at, "until": until, "song": song, "applied": applied, "pending": False,
            "hand": False, "claimed": False, **kw}


def span(a, b, fix="keep", match=None, **kw):
    return {"id": f"m{int(a):06d}", "kind": "music", "start_s": a, "end_s": b, "label": "music under talk",
            "state": "auto", "music": {"under_talk": True}, "match": match, "fix": fix, "why": fix, **kw}


@pytest.fixture
def mc(defaults):
    return {**defaults["music"], "warn_s": 5, "allow": []}


def test_a_song_left_in_is_bad_and_long_unknown_music_a_warning(mc):
    spans = [span(42, 70, match=BIRD)]
    rows = [row("m000042", 42, 70, '"Free Bird", Lynyrd Skynyrd', claimed=True),
            row("m000100", 100, 110, '"Other", X', applied="erase"),   # fixed: nothing to say
            row("m000200", 200, 210),                                  # unknown, 10 s: a warning
            row("m000300", 300, 303),                                  # 3 s: under warn_s
            row("m000400", 400, 420, hand=True, fix="keep")]            # kept by hand: decided
    assert music.findings(rows, spans, mc) == [
        (BAD, '0:42-1:10 "Free Bird", Lynyrd Skynyrd left in (claimed before)'),
        (WARN, "3:20-3:30 music left in, not a known song")]


def test_a_cleared_song_isnt_flagged_and_a_pending_fix_is_said(mc):
    spans = [span(42, 70, match=BIRD)]
    rows = [row("m000042", 42, 70, '"Free Bird", Lynyrd Skynyrd', pending=True)]
    [(level, text)] = music.findings(rows, spans, mc)
    assert level == BAD and text.endswith("; a fix is saved, not cut yet")
    for allow in (["r0007"], ["free bird"], ["Free Bird - Lynyrd Skynyrd"]):
        assert music.findings(rows, spans, {**mc, "allow": allow}) == []


def stream(tmp_path, fix="keep", match=BIRD):
    """A stream with two approved picks; c01 holds the span 100-130 (its file 95-140)."""
    d = tmp_path / "streams" / "kick-1"
    (d / "clips").mkdir(parents=True)
    jsonstate.write(d / "meta.json", {"started_at": "2026-11-01T12:00:00+00:00", "duration_s": 3600, "channel": "x"})
    jsonstate.write(d / "segments.json", {"segments": []})
    jsonstate.write(d / "review_state.json", {k: {"kind": "pick", "id": k[4:], "file": f"clips/{k}.mp4",
                                                  "entity_id": "E"} for k in ("c01_t20", "c02_t30")})
    jsonstate.write(d / "review.json", {k: {"kind": "pick", "id": k[4:], "file": f"clips/{k}.mp4",
                                            "decision": "approved", "fields": {}} for k in ("c01_t20", "c02_t30")})
    jsonstate.write(d / "clips" / "c01_t20.json", {"in_s": 95, "out_s": 140,
                                                   "music": [{"id": "m000100", "start_s": 5, "end_s": 35,
                                                              "fix": fix, "applied": fix}]})
    jsonstate.write(d / "clips" / "c02_t30.json", {"in_s": 500, "out_s": 540})
    jsonstate.write(music.music_json(d), {"version": 1, "spans": [span(100, 130, fix, match)]})
    return d


def test_held_songs_follows_block_upload(tmp_path, mc):
    d = stream(tmp_path)
    files = {k: d / "clips" / f"{k}.mp4" for k in ("c01_t20", "c02_t30")}
    assert music.held_songs(d, mc, files) == {
        "c01_t20": '0:05-0:35 "Free Bird", Lynyrd Skynyrd left in (claimed before); [music] block_upload'}
    assert music.held_songs(d, {**mc, "block_upload": False}, files) == {}
    e = stream(tmp_path / "b", fix="erase")
    assert music.held_songs(e, mc, {k: e / "clips" / f"{k}.mp4" for k in files}) == {}   # erased: goes up


def test_the_schedule_holds_an_approved_video_with_a_song_left_in(defaults, tmp_path, monkeypatch):
    d = stream(tmp_path)
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent}}
    items, skipped = schedule.candidates(cfg, d.parent, cfg["schedule"], ZoneInfo("UTC"))
    assert [i["key"] for i in items] == ["kick-1/c02_t30"]
    [why] = [s["reason"] for s in skipped if s["key"] == "kick-1/c01_t20"]
    assert why.startswith('0:05-0:35 "Free Bird"') and why.endswith("[music] block_upload")
    real = config.for_stream   # Cleared: the song is in the show's allow
    monkeypatch.setattr(config, "for_stream", lambda c, s: {**real(c, s), "music": {**c["music"], "allow": ["r0007"]}})
    items, _ = schedule.candidates(cfg, d.parent, cfg["schedule"], ZoneInfo("UTC"))
    assert [i["key"] for i in items] == ["kick-1/c01_t20", "kick-1/c02_t30"]


def test_an_uploaded_video_isnt_held_for_its_music(defaults, tmp_path):
    d = stream(tmp_path)
    jsonstate.write(tmp_path / "schedule.json", {"entries": [{"key": "kick-1/c01_t20", "status": "uploaded"}]})
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent, "schedule": tmp_path / "schedule.json"}}
    items, _ = schedule.candidates(cfg, d.parent, cfg["schedule"], ZoneInfo("UTC"))
    assert "kick-1/c01_t20" in [i["key"] for i in items]   # its fix is Studio's Erase song


def test_the_check_keeps_music_findings_current_without_a_recheck(defaults, tmp_path, monkeypatch):
    d = stream(tmp_path)
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent}}
    todo = [{"key": k, "file": d / "clips" / f"{k}.mp4", "kind": "pick"} for k in ("c01_t20", "c02_t30")]
    text = {"key": "text:c01_t20:0", "check": "text", "level": WARN, "text": "no description", "look": "",
            "stream": "kick-1"}
    jsonstate.write(review_check.path(d), {"c01_t20": {"sig": "s1", "at": "2026-11-01T00:00:00+00:00",
                                                       "findings": [text]},
                                           "c02_t30": {"sig": "s2", "at": "2026-11-01T00:00:00+00:00",
                                                       "findings": []}})
    monkeypatch.setattr(review_check, "select", lambda *a: todo)
    review_check.refresh_music(d, cfg, ["c01_t20", "c02_t30"])
    got = review_check.load(d)
    assert [f["check"] for f in got["c01_t20"]["findings"]] == ["text", "music"]
    assert got["c01_t20"]["findings"][1]["level"] == BAD and got["c01_t20"]["sig"] == "s1"
    assert got["c02_t30"]["findings"] == []
    # Cleared: the song is in allow now; the music finding goes, the text one stays
    monkeypatch.setattr(config, "for_stream", lambda c, s: {**c, "music": {**c["music"], "allow": ["r0007"]}})
    monkeypatch.setattr(review_check, "for_stream", config.for_stream)
    review_check.refresh_music(d, cfg, ["c01_t20"])
    assert review_check.load(d)["c01_t20"]["findings"] == [text]


def test_refresh_music_leaves_a_stream_never_checked_alone(defaults, tmp_path, monkeypatch):
    d = tmp_path / "kick-2"
    d.mkdir()
    monkeypatch.setattr(review_check, "select", lambda *a: pytest.fail("read the items"))
    review_check.refresh_music(d, defaults, ["c01_t20"])
    assert not review_check.path(d).exists()


def test_the_tile_sets_block_upload_and_warn_s():
    assert config.tile_value("block_upload", False) and config.tile_value("block_upload", True)
    assert not config.tile_value("block_upload", 1) and not config.tile_value("block_upload", "true")
    assert config.tile_value("warn_s", 5) and not config.tile_value("warn_s", -1)
    assert not config.tile_value("warn_s", True)


def test_a_hand_fix_not_cut_yet_still_warns(mc):
    rows = [row("m000200", 200, 210, hand=True, fix="erase", pending=True),   # saved, not cut
            row("m000300", 300, 320, hand=True, fix="keep")]                   # kept by hand
    assert music.findings(rows, [], mc) == [
        (WARN, "3:20-3:30 music left in, not a known song; a fix is saved, not cut yet")]


def test_a_compilation_row_is_kept_if_any_part_kept_it():
    spans = [span(100, 130, "mute", BIRD)]
    comp = {"parts": [[88.0, 115.0, 0.0], [113.0, 140.0, 27.0]], "segments": ["s01", "s02"]}
    parts = [{"music": [{"id": "m000100", "start_s": 12.0, "end_s": 27.0, "fix": "mute", "applied": "mute"}]},
             {"music": [{"id": "m000100", "start_s": 0.0, "end_s": 17.0, "fix": "keep", "applied": "keep"}]}]
    [r] = music.comp_rows(spans, comp, parts)
    assert r["applied"] == "keep"   # audible in the second part: the check and the hold see it


def test_the_upload_checks_the_music_holds_again(defaults, tmp_path):
    from clippa import retake

    d = stream(tmp_path)
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent}}
    e = {"key": "kick-1/c01_t20", "stream": "kick-1", "file": "kick-1/clips/c01_t20.mp4"}
    assert music.held_songs(d, cfg["music"], {"c01_t20": d / "clips" / "c01_t20.mp4"})
    assert schedule.music_hold(cfg, e).endswith("[music] block_upload")
    assert schedule.music_hold(cfg, {**e, "key": "kick-1/c02_t30", "file": "kick-1/clips/c02_t30.mp4"}) == ""
    retake.queue_music(d, "c02_t30", [{"id": "m000100"}], "muted", "war room", ["c02_t30"])
    assert schedule.music_hold(cfg, {**e, "key": "kick-1/c02_t30", "file": "kick-1/clips/c02_t30.mp4"}) \
        == "a music fix not cut yet"


def test_upload_one_skips_a_held_entry(defaults, tmp_path, monkeypatch, capsys):
    from clippa import youtube

    d = stream(tmp_path)
    (d / "clips" / "c01_t20.mp4").write_bytes(b"x")
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent}}
    e = {"key": "kick-1/c01_t20", "stream": "kick-1", "file": "kick-1/clips/c01_t20.mp4"}
    monkeypatch.setattr(youtube, "metadata", lambda *a: pytest.fail("got as far as the upload"))
    youtube.upload_one(cfg, None, e, {"entries": [e]}, tmp_path / "s.json", {}, {}, tmp_path / "p.json",
                       ZoneInfo("UTC"))
    assert "skipped kick-1/c01_t20: 0:05-0:35" in capsys.readouterr().out

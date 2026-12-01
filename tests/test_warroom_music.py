"""#396 step 5: the war room's Music list. music.set_fixes / item_rows / change_line,
actions.set_music, the queued music retake (retake.recut_music, run_queued) and
clippa/warroom/music.py (the rows, Save, Original)."""
import http.client
import json
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer

import pytest

from clippa import actions, jsonstate, music, retake, warroom
from clippa.errors import ClipperError
from clippa.warroom import music as wmusic


def span(a, b, fix="erase", **kw):
    return {"id": f"m{int(a):06d}", "kind": "music", "lane": "audio", "start_s": a, "end_s": b,
            "label": "music under talk", "state": "auto", "who": "clippa",
            "music": {"under_talk": True, "talk_share": 0.6, "score": 0.8}, "match": None,
            "fix": fix, "why": f"{fix}: under talk", "review": False, "stems": None, **kw}


@pytest.fixture
def sdir(tmp_path):
    d = tmp_path / "streams" / "kick-1"
    d.mkdir(parents=True)
    jsonstate.write(music.music_json(d), {"version": 1, "spans": [span(100, 130), span(200, 210, "keep")]})
    return d


@pytest.fixture
def cfg(defaults, sdir):
    return {**defaults, "paths": {**defaults["paths"], "streams": sdir.parent},
            "music": {**defaults["music"], "detector": "tagger", "strip": "all"}}


# ---------- music.py ----------

def test_set_fixes_makes_hand_spans_and_leaves_the_rest(sdir):
    ch = music.set_fixes(sdir, {"m000100": "keep", "m000200": "keep"}, "war room")
    assert ch == [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music under talk",
                   "was": "erase", "fix": "keep"}]   # m000200 was keep already: not touched
    spans = {s["id"]: s for s in jsonstate.read(music.music_json(sdir))["spans"]}
    assert spans["m000100"]["state"] == "hand" and spans["m000100"]["who"] == "war room"
    assert spans["m000100"]["why"] == "keep: set by hand (war room; was erase)"
    assert spans["m000200"]["state"] == "auto"
    # a rerun of the stage keeps it: keep_hand drops a found span over it
    kept = music.keep_hand([span(95, 135)], jsonstate.read(music.music_json(sdir))["spans"])
    assert [(s["start_s"], s["fix"]) for s in kept] == [(100, "keep")]


def test_set_fixes_refuses_and_writes_nothing(sdir, tmp_path):
    before = music.music_json(sdir).read_text(encoding="utf-8")
    with pytest.raises(ClipperError, match="not a music fix"):
        music.set_fixes(sdir, {"m000100": "louder"}, "x")
    with pytest.raises(ClipperError, match="no music span m009999"):
        music.set_fixes(sdir, {"m000100": "mute", "m009999": "mute"}, "x")
    assert music.music_json(sdir).read_text(encoding="utf-8") == before
    with pytest.raises(ClipperError, match="hasn't run"):
        music.set_fixes(tmp_path, {"m000100": "mute"}, "x")


def test_change_line_reads_like_a_note():
    ch = [{"start_s": 42, "end_s": 70, "label": '"Free Bird" under talk', "was": "erase", "fix": "keep"},
          {"start_s": 115, "end_s": 123, "label": "music only", "was": "mute", "fix": "cut"}]
    assert music.change_line(ch) == ('kept 0:42-1:10 "Free Bird" under talk (was erase); '
                                     "cut 1:55-2:03 music only (was mute)")


def test_item_rows_place_each_span_in_the_item():
    spans = [span(100, 130, match={"title": "Free Bird", "artist": "Lynyrd Skynyrd", "claimed": True}),
             span(200, 210, "keep"), span(400, 410)]
    # a segment: file time 0 is cut_start_s (the keyframe before start_s)
    seg = {"start_s": 95.0, "end_s": 215.0, "cut_start_s": 94.0,
           "music": [{"id": "m000100", "start_s": 6.0, "end_s": 36.0, "fix": "erase", "applied": "erase"}]}
    rows = music.item_rows(spans, seg)
    assert [r["id"] for r in rows] == ["m000100", "m000200"]       # 400 s is outside it
    a, b = rows
    assert (a["at"], a["until"], a["applied"], a["pending"]) == (6.0, 36.0, "erase", False)
    assert a["song"] == '"Free Bird", Lynyrd Skynyrd' and a["claimed"] and a["under_talk"]
    assert (b["at"], b["until"], b["applied"], b["pending"]) == (106.0, 116.0, "keep", False)   # keep: not in the cut's list
    # changed since the cut: pending until it's cut again
    spans[1]["fix"] = "mute"
    assert music.item_rows(spans, seg)[1]["pending"]
    # a clip: its in_s is 0; a span crossing its end is clipped to it
    assert [(r["at"], r["until"]) for r in music.item_rows(spans, {"in_s": 120.0, "out_s": 205.0})] \
        == [(0.0, 10.0), (80.0, 85.0)]
    assert music.item_rows(spans, {}) == [] and music.item_rows(spans, {"in_s": 130.0, "out_s": 199.995}) == []


# ---------- actions.set_music ----------

@pytest.fixture
def item(sdir, monkeypatch):
    jsonstate.write(sdir / "review_state.json", {"c01_t20": {"kind": "pick", "id": "t20", "file": "clips/01_t20.mp4"}})
    rows = {"c01_t20": {"uploaded": False, "short": "kick-1/c01"}}
    monkeypatch.setattr(actions, "describe", lambda cfg, d: rows)
    monkeypatch.setattr(actions, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(actions, "_touched", lambda *a: None)
    return actions.Item(sdir, "c01_t20", {"kind": "pick", "id": "t20"}), rows


def test_set_music_saves_and_queues_a_retake(cfg, item):
    it, _ = item
    res = actions.set_music(cfg, it, {"m000100": "mute"}, "war room")
    assert res["changes"][0]["fix"] == "mute" and "Cutting again" in res["note"]
    [(d, key, h)] = retake.queued(cfg)
    assert key == "c01_t20" and h["plan"] == {"music": res["changes"]} and h["cost_usd"] == 0
    assert h["comment"].startswith("Music, set by war room: muted 1:40-2:10")
    assert actions.set_music(cfg, it, {"m000100": "mute"}, "war room")["changes"] == []   # the same again: nothing
    assert len(retake.queued(cfg)) == 1


def test_set_music_refuses_what_it_cannot_do(cfg, item):
    it, rows = item
    with pytest.raises(ClipperError, match="needs a folder of cleared music"):
        actions.set_music(cfg, it, {"m000100": "replace"}, "x")
    with pytest.raises(ClipperError, match="music check is off"):
        actions.set_music({**cfg, "music": {**cfg["music"], "detector": "off"}}, it, {"m000100": "mute"}, "x")
    rows["c01_t20"]["uploaded"] = True
    with pytest.raises(ClipperError, match="Erase song"):
        actions.set_music(cfg, it, {"m000100": "mute"}, "x")
    assert retake.queued(cfg) == []


# ---------- the queued retake ----------

def test_recut_music_cuts_every_video_over_the_change_that_isnt_up(cfg, sdir, monkeypatch):
    import clippa.cut as cut
    import clippa.shorts as shorts

    jsonstate.write(sdir / "review_state.json", {
        "c01_t20": {"kind": "pick", "id": "t20", "file": "clips/01_t20.mp4"},
        "c02_t30": {"kind": "pick", "id": "t30", "file": "clips/02_t30.mp4"},
        "v01_t20": {"kind": "short", "id": "t20", "file": "shorts/v01_t20.mp4"},
        "s01_rtu": {"kind": "segment", "id": "s01", "file": "segments/s01_rtu.mp4"},
        "c03_t40": {"kind": "pick", "id": "t40", "file": "clips/03_t40.mp4"}})
    jsonstate.write(sdir / "candidates.json", {"pass_a": [{"id": "t20", "in_s": 110, "out_s": 140},
                                                          {"id": "t30", "in_s": 300, "out_s": 330},
                                                          {"id": "t40", "in_s": 95, "out_s": 120}]})
    jsonstate.write(sdir / "shorts.json", {"v01_t20": {"in_s": 112, "out_s": 140}})
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s01", "start_s": 90, "end_s": 250}]})
    monkeypatch.setattr(actions, "describe", lambda c, d: {"c03_t40": {"uploaded": True}})
    did = []
    monkeypatch.setattr(cut, "cut_picks", lambda d, c, ids: did.append(("pick", ids)))
    monkeypatch.setattr(shorts, "run", lambda d, c, ids: did.append(("short", ids)))
    monkeypatch.setattr(retake, "trim_segments", lambda c, d, wins: did.append(("seg", wins)) or [])
    monkeypatch.setattr(music, "run", lambda d, c: did.append("split"))
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert ("pick", ["t20"]) in did and ("short", ["v01"]) in did and ("seg", {"s01": (90, 250)}) in did
    assert "split" not in did                        # a mute needs no stems
    assert videos == ["c01_t20", "s01_rtu", "v01_t20"]   # not c02 (elsewhere), not c03 (on YouTube)
    assert done[0].startswith("muted 1:40-2:10") and "c03" in done[1]
    did.clear()
    retake.recut_music(cfg, sdir, [{**ch[0], "fix": "erase", "was": "keep"}])
    assert did[0] == "split"                         # a new erase: its stems first


def test_a_queued_music_retake_runs_once_without_a_model(cfg, sdir, monkeypatch):
    jsonstate.write(sdir / "review_state.json", {"c01_t20": {"kind": "pick", "id": "t20", "file": "clips/01_t20.mp4"}})
    entry = retake.queue_music(sdir, "c01_t20", [{"id": "m000100"}], "muted 1:40-2:10 music", "war room")
    monkeypatch.setattr(retake, "for_stream", lambda c, d: c)
    monkeypatch.setattr(retake, "plan", lambda *a: pytest.fail("no model for a music retake"))
    monkeypatch.setattr(retake, "pending", lambda c, s=None: [])
    monkeypatch.setattr(retake, "review_dirs", lambda c: [sdir])
    monkeypatch.setattr(retake, "apply", lambda c, d, k, st, p, who: (["muted 1:40-2:10 music"], ["c01_t20"]))
    published = []
    monkeypatch.setattr(retake, "publish_retake", lambda c, d, k, e: published.append(e))
    out = retake.run(cfg, sync=False)
    assert [e["result"] for e in out] == ["applied"] and published[0]["comment_id"] == entry["comment_id"]
    assert retake.queued(cfg) == []                 # handled: not again
    assert retake.run(cfg, sync=False) == []


# ---------- warroom/music.py ----------

def test_studio_url_from_any_youtube_link():
    for u in ("https://youtu.be/abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk&t=3",
              "https://youtube.com/shorts/abcdefghijk"):
        assert wmusic.studio_url(u) == "https://studio.youtube.com/video/abcdefghijk/copyright"
    assert wmusic.studio_url("") == ""


def test_item_music_reads_each_items_sidecar(sdir):
    (sdir / "clips").mkdir()
    jsonstate.write(sdir / "clips" / "01_t20.json", {"in_s": 110, "out_s": 140})
    rows = wmusic.item_music(sdir, {"c01_t20": {"file": sdir / "clips" / "01_t20.mp4"},
                                    "c02_t30": {"file": sdir / "clips" / "02_t30.mp4"}})   # no sidecar
    assert list(rows) == ["c01_t20"] and rows["c01_t20"][0]["at"] == 0.0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_original_makes_a_short_m4a_once(cfg, sdir):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=4",
                    str(sdir / "source.wav")], check=True)
    jsonstate.write(music.music_json(sdir), {"spans": [span(1, 2)]})
    r = wmusic.music_original(cfg, "kick-1", "m000001")
    assert r["url"] == "/media/kick-1/music/listen/m000001_0.0_3.0.m4a" and r["start_s"] == 0.0
    f = sdir / "music" / "listen" / "m000001_0.0_3.0.m4a"
    assert f.stat().st_size > 0
    stamp = f.stat().st_mtime_ns
    wmusic.music_original(cfg, "kick-1", "m000001")
    assert f.stat().st_mtime_ns == stamp             # made once
    for bad in (("../x", "m000001"), ("kick-1", "../m"), ("kick-1", "m999999")):
        with pytest.raises(ClipperError):
            wmusic.music_original(cfg, *bad)


def test_save_route_goes_through_actions(cfg, sdir, monkeypatch):
    cfg = {**cfg, "warroom": {**cfg["warroom"], "token": ""}}
    seen = {}
    monkeypatch.setattr(actions, "resolve", lambda c, ref: actions.Item(sdir, "c01_t20", {}))
    monkeypatch.setattr(actions, "set_music", lambda c, it, fixes, who: seen.update(fixes=fixes, who=who)
                        or {"changes": [{"id": "m000100"}], "note": "Saved"})
    monkeypatch.setattr(actions, "describe", lambda c, d: {"c01_t20": {"key": "c01_t20", "ref": "kick-1/c01_t20"}})
    monkeypatch.setattr(wmusic, "start_retake", lambda c: True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), warroom.make_handler(cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("POST", "/api/music", body=json.dumps({"ref": "kick-1/c01", "fixes": {"m000100": "keep"}}),
                  headers={"Host": "localhost", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"})
        r = c.getresponse()
        body = json.loads(r.read())
        assert r.status == 200 and body["note"] == "Saved" and seen == {"fixes": {"m000100": "keep"}, "who": "war room"}
        c.request("POST", "/api/music", body=json.dumps({"ref": "kick-1/c01", "fixes": ["keep"]}),
                  headers={"Host": "localhost", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"})
        r = c.getresponse()
        assert r.status == 400 and "span id" in json.loads(r.read())["error"]
    finally:
        srv.shutdown()
    assert "/api/music/original" in warroom.GET_API and "/api/music" in warroom.POST_API


def test_a_failed_recut_can_be_saved_again(cfg, item):
    it, _ = item
    actions.set_music(cfg, it, {"m000100": "mute"}, "war room")
    [(d, key, h)] = retake.queued(cfg, "kick-1")
    retake._settle(d, key, h, result="error", error="Modal down")
    assert retake.queued(cfg) == []
    res = actions.set_music(cfg, it, {"m000100": "mute"}, "war room")   # the same fix: cut it again
    assert res["changes"][0]["was"] == "mute" and "(cut again)" in res["note"]
    assert len(retake.queued(cfg, "kick-1")) == 1


def test_a_segments_lead_in_counts_and_small_overlaps_show(cfg, sdir, monkeypatch):
    jsonstate.write(sdir / "review_state.json", {"s01_rtu": {"kind": "segment", "id": "s01", "file": "segments/s01_rtu.mp4"}})
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s01", "start_s": 132, "end_s": 250}]})
    (sdir / "segments").mkdir()
    jsonstate.write(sdir / "segments" / "s01_rtu.json", {"start_s": 132, "end_s": 250, "cut_start_s": 129.5})
    monkeypatch.setattr(actions, "describe", lambda c, d: {})
    did = []
    monkeypatch.setattr(retake, "trim_segments", lambda c, d, wins: did.append(wins) or [])
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    retake.recut_music(cfg, sdir, ch)
    assert did == [{"s01": (132, 250)}]              # 129.5-130 is in its file
    spans = [span(100, 130)]
    assert [r["until"] for r in music.item_rows(spans, {"in_s": 129.7, "out_s": 160})] == [0.3]

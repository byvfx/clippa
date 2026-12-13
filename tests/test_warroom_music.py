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
    monkeypatch.setattr(cut, "cut_segments", lambda d, c, ids: did.append(("seg", ids)))
    monkeypatch.setattr(cut, "cut_compilations", lambda d, c, topics: did.append(("comp", topics)))
    monkeypatch.setattr(music, "run", lambda d, c: did.append("split"))
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert ("pick", ["t20"]) in did and ("short", ["v01"]) in did and ("seg", ["s01"]) in did
    assert not [d for d in did if d[0] == "comp"]    # no compilation in this stream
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
    monkeypatch.setattr(retake, "apply", lambda c, d, k, st, p, who, **kw: (["muted 1:40-2:10 music"], ["c01_t20"]))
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
    jsonstate.write(music.music_json(sdir), {"spans": [span(1, 3.5)]})
    r = wmusic.music_original(cfg, "kick-1", "m000001", "2.5")   # an item that starts inside it
    assert r["start_s"] == 1.5
    assert wmusic.music_original(cfg, "kick-1", "m000001", "99")["start_s"] == 2.5   # never past the span
    assert wmusic.music_original(cfg, "kick-1", "m000001", "x")["start_s"] == 0.0
    assert wmusic.music_original(cfg, "kick-1", "m000001", "nan")["start_s"] == 0.0


def test_save_route_goes_through_actions(cfg, sdir, monkeypatch):
    cfg = {**cfg, "warroom": {**cfg["warroom"], "token": ""}}
    seen = {}
    monkeypatch.setattr(actions, "resolve", lambda c, ref: actions.Item(sdir, "c01_t20", {}))
    monkeypatch.setattr(actions, "set_music", lambda c, it, fixes, who, songs=None: seen.update(fixes=fixes, who=who)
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
    import clippa.cut as cut

    monkeypatch.setattr(cut, "cut_segments", lambda d, c, ids: did.append(ids))
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    retake.recut_music(cfg, sdir, ch)
    assert did == [["s01"]]                          # 129.5-130 is in its file
    spans = [span(100, 130)]
    assert [r["until"] for r in music.item_rows(spans, {"in_s": 129.7, "out_s": 160})] == [0.3]


# ---------- Copilot on #474 ----------

def comp_stream(sdir):
    """Two segments over the span (100-130) and one compilation joining them."""
    jsonstate.write(sdir / "review_state.json", {
        "s01_rtu": {"kind": "segment", "id": "s01", "file": "segments/s01_rtu.mp4"},
        "s02_rtu": {"kind": "segment", "id": "s02", "file": "segments/s02_rtu.mp4"},
        "comp-rtu": {"kind": "compilation", "id": "comp-rtu", "file": "compilations/rtu.mp4"}})
    jsonstate.write(sdir / "segments.json", {
        "segments": [{"id": "s01", "start_s": 90, "end_s": 115, "file": "s01_rtu.mp4"},
                     {"id": "s02", "start_s": 115, "end_s": 140, "file": "s02_rtu.mp4"}],
        "compilations": [{"topic": "RTU", "file": "rtu.mp4", "segments": ["s01", "s02"]}]})


def test_recut_music_joins_the_compilation_again_unless_up_or_a_part_is(cfg, sdir, monkeypatch):
    import clippa.cut as cut

    comp_stream(sdir)
    did = []
    monkeypatch.setattr(cut, "cut_segments", lambda d, c, ids: did.append(("seg", ids)))
    monkeypatch.setattr(cut, "cut_compilations", lambda d, c, topics: did.append(("comp", topics)))
    monkeypatch.setattr(retake, "window", lambda d, st: {"s01": (90, 115), "s02": (115, 140), "comp-rtu": (90, 140)}.get(st["id"]))
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    up = {}
    monkeypatch.setattr(actions, "describe", lambda c, d: up)
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert did == [("seg", ["s01", "s02"]), ("comp", ["RTU"])] and videos == ["comp-rtu", "s01_rtu", "s02_rtu"]
    did.clear()
    up["comp-rtu"] = {"uploaded": True}              # the compilation is up: its file stays
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert did == [("seg", ["s01", "s02"])] and "comp" in done[-1]
    did.clear()
    up.clear()
    up["s01_rtu"] = {"uploaded": True}               # a part is up: that file isn't cut, so no new join
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert did == [("seg", ["s02"])] and videos == ["s02_rtu"]
    assert any("comp-rtu not cut again" in d and "s01" in d for d in done)


def test_a_compilations_own_part_over_the_change_joins_it_again(cfg, sdir, monkeypatch):
    """Copilot on #488: s01 trimmed to 120-135 after its compilation kept 90-115 for itself; a
    fix at 100-110 is over the compilation's part, not over the segment."""
    import clippa.cut as cut

    comp_stream(sdir)
    data = jsonstate.read(sdir / "segments.json", {})
    data["segments"][0].update(start_s=120, end_s=135)
    data["compilations"][0]["parts_override"] = {"s01": [90, 115]}
    jsonstate.write(sdir / "segments.json", data)
    did = []
    monkeypatch.setattr(cut, "cut_segments", lambda d, c, ids: did.append(("seg", ids)))
    monkeypatch.setattr(cut, "cut_compilations", lambda d, c, topics: did.append(("comp", topics)))
    monkeypatch.setattr(retake, "window", lambda d, st: {"s01": (120, 135), "s02": (115, 140)}.get(st["id"]))
    monkeypatch.setattr(actions, "describe", lambda c, d: {})
    ch = [{"id": "m000100", "start_s": 100, "end_s": 110, "label": "music", "was": "erase", "fix": "mute"}]
    done, videos = retake.recut_music(cfg, sdir, ch)
    assert did == [("comp", ["RTU"])] and videos == ["comp-rtu"]


def test_schedule_holds_what_a_music_change_will_cut_again(cfg, item, monkeypatch):
    it, rows = item
    rows["v01_t20"] = {}
    rows["c09_t90"] = {"uploaded": True}
    monkeypatch.setattr(retake, "music_hits", lambda d, ch: {"v01_t20": None, "c09_t90": None})
    actions.set_music(cfg, it, {"m000100": "mute"}, "war room")
    sdir = it.stream_dir
    assert retake.music_held(sdir) == {"c01_t20", "v01_t20"}   # not the uploaded one
    [(d, key, h)] = retake.queued(cfg, "kick-1")
    retake._settle(d, key, h, result="applied", publish="pending")
    assert retake.music_held(sdir) == {"c01_t20", "v01_t20"}   # cut, not sent for review yet
    retake._settle(d, key, h, publish="done")
    assert retake.music_held(sdir) == set()
    retake._settle(d, key, h, result="error")
    assert retake.music_held(sdir) == {"c01_t20", "v01_t20"}   # failed: still the old sound


def test_comp_rows_place_each_part_in_the_compilation():
    spans = [span(100, 130)]
    comp = {"parts": [[88.0, 115.0, 0.0], [113.0, 140.0, 27.0]], "segments": ["s01", "s02"]}
    parts = [{"music": [{"id": "m000100", "start_s": 12.0, "end_s": 27.0, "fix": "erase", "applied": "mute"}]},
             {"music": [{"id": "m000100", "start_s": 0.0, "end_s": 17.0, "fix": "erase", "applied": "mute"}]}]
    [r] = music.comp_rows(spans, comp, parts)
    assert (r["at"], r["until"], r["applied"]) == (12.0, 44.0, "mute")   # one row over both parts
    [r] = music.comp_rows(spans, comp, [{}, {}])     # no fixes listed: placed from the parts
    assert (r["at"], r["until"]) == (12.0, 44.0) and r["applied"] == "keep"


def test_a_tightened_shorts_rows_skip_its_pauses():
    spans = [span(100, 130), span(140, 142)]
    side = {"in_s": 95, "out_s": 150, "tightened": {"pauses": [{"from": 0.0, "to": 4.0}, {"from": 44.0, "to": 48.0}]}}
    rows = music.item_rows(spans, side)
    assert [(r["at"], r["until"]) for r in rows] == [(1.0, 31.0)]   # 140-142 is all in the second pause


def test_item_music_lists_a_compilations_rows(sdir):
    comp_stream(sdir)
    jsonstate.write(music.music_json(sdir), {"version": 1, "spans": [span(100, 130)]})
    (sdir / "segments").mkdir()
    (sdir / "compilations").mkdir()
    jsonstate.write(sdir / "segments" / "s01_rtu.json", {"cut_start_s": 88, "end_s": 115})
    jsonstate.write(sdir / "segments" / "s02_rtu.json", {"cut_start_s": 113, "end_s": 140})
    jsonstate.write(sdir / "compilations" / "rtu.json", {"parts": [[88, 115, 0], [113, 140, 27]],
                                                          "segments": ["s01", "s02"]})
    out = wmusic.item_music(sdir, {"comp-rtu": {"file": str(sdir / "compilations" / "rtu.mp4")}})
    assert [(r["at"], r["until"]) for r in out["comp-rtu"]] == [(12.0, 44.0)]


def test_a_compilations_rows_follow_the_files_it_joined(sdir):
    """#306: a part with its own in and out points is its own file (compilations/parts), with the
    fixes its cut applied; the segment's sidecar is another video's."""
    comp_stream(sdir)
    jsonstate.write(music.music_json(sdir), {"version": 1, "spans": [span(100, 130)]})
    for d in ("segments", "compilations", "compilations/parts"):
        (sdir / d).mkdir()
    jsonstate.write(sdir / "segments" / "s01_rtu.json", {"cut_start_s": 50, "end_s": 70})   # trimmed away
    jsonstate.write(sdir / "compilations" / "parts" / "rtu.s01.json", {"cut_start_s": 88, "end_s": 115, "music": [
        {"id": "m000100", "start_s": 12.0, "end_s": 27.0, "fix": "erase", "applied": "mute"}]})
    jsonstate.write(sdir / "segments" / "s02_rtu.json", {"cut_start_s": 113, "end_s": 140, "music": [
        {"id": "m000100", "start_s": 0.0, "end_s": 17.0, "fix": "erase", "applied": "mute"}]})
    jsonstate.write(sdir / "compilations" / "rtu.json", {
        "parts": [[88, 115, 0], [113, 140, 27]], "segments": ["s01", "s02"],
        "part_files": ["compilations/parts/rtu.s01.mp4", "segments/s02_rtu.mp4"]})
    out = wmusic.item_music(sdir, {"comp-rtu": {"file": str(sdir / "compilations" / "rtu.mp4")}})
    assert [(r["at"], r["until"], r["applied"]) for r in out["comp-rtu"]] == [(12.0, 44.0, "mute")]



def test_a_compilations_rows_are_its_fixes_as_joined(sdir):
    """Copilot on #488: a segment cut again later rewrites its sidecar, not the compilation."""
    comp_stream(sdir)
    jsonstate.write(music.music_json(sdir), {"version": 1, "spans": [span(100, 130)]})
    (sdir / "segments").mkdir()
    (sdir / "compilations").mkdir()
    jsonstate.write(sdir / "segments" / "s02_rtu.json", {"cut_start_s": 120, "end_s": 140, "music": []})   # cut again
    mute = lambda a, b: [{"id": "m000100", "start_s": a, "end_s": b, "fix": "erase", "applied": "mute"}]
    jsonstate.write(sdir / "compilations" / "rtu.json", {
        "parts": [[88, 115, 0], [113, 140, 27]], "segments": ["s01", "s02"],
        "part_files": ["segments/s01_rtu.mp4", "segments/s02_rtu.mp4"], "part_music": [mute(12.0, 27.0), mute(0.0, 17.0)]})
    out = wmusic.item_music(sdir, {"comp-rtu": {"file": str(sdir / "compilations" / "rtu.mp4")}})
    assert [(r["at"], r["until"], r["applied"]) for r in out["comp-rtu"]] == [(12.0, 44.0, "mute")]


def test_schedule_leaves_out_an_item_whose_music_fix_isnt_cut(defaults, tmp_path):
    from zoneinfo import ZoneInfo

    from clippa import schedule

    d = tmp_path / "streams" / "kick-1"
    d.mkdir(parents=True)
    jsonstate.write(d / "meta.json", {"started_at": "2026-11-01T12:00:00+00:00", "duration_s": 3600, "channel": "x"})
    jsonstate.write(d / "segments.json", {"segments": []})
    jsonstate.write(d / "review_state.json", {k: {"kind": "pick", "id": k[4:], "file": f"clips/{k}.mp4",
                                                  "entity_id": "E"} for k in ("c01_t20", "c02_t30")})
    jsonstate.write(d / "review.json", {k: {"kind": "pick", "id": k[4:], "file": f"clips/{k}.mp4",
                                            "decision": "approved", "fields": {}} for k in ("c01_t20", "c02_t30")})
    retake.queue_music(d, "c01_t20", [{"id": "m000100"}], "muted", "war room", ["c01_t20"])
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": d.parent}}
    items, skipped = schedule.candidates(cfg, d.parent, cfg["schedule"], ZoneInfo("UTC"))
    assert [i["key"] for i in items] == ["kick-1/c02_t30"]
    assert {"key": "kick-1/c01_t20", "reason": "a music fix not cut yet"} in skipped


def test_a_storys_segment_isnt_cut_from_its_source(cfg, sdir, monkeypatch):
    comp_stream(sdir)
    jsonstate.write(sdir / "meta.json", {"kind": "story"})
    monkeypatch.setattr(actions, "describe", lambda c, d: {})
    monkeypatch.setattr(retake, "window", lambda d, st: (90, 140))
    ch = [{"id": "m000100", "start_s": 100, "end_s": 130, "label": "music", "was": "erase", "fix": "mute"}]
    with pytest.raises(ClipperError, match="story cut"):
        retake.recut_music(cfg, sdir, ch)


def test_save_can_teach_the_song_library(cfg, item, monkeypatch):
    from clippa import music_tile

    it, _ = item
    seen = []
    monkeypatch.setattr(music_tile, "mark", lambda c, d, marks, who: seen.append(marks) or [])
    res = actions.set_music(cfg, it, {"m000100": "cleared"}, "war room")
    assert seen == [{"m000100": {"as": "cleared"}}] and res["changes"] == []
    assert res["note"] == "Saved: 1 cleared (left in, in every video). Nothing to cut again."
    assert retake.queued(cfg) == []
    monkeypatch.setattr(music_tile, "mark", lambda c, d, marks, who: seen.append(marks) or [
        {"id": "m000100", "start_s": 100, "end_s": 130, "label": "Axel F under talk", "was": "keep", "fix": "erase"}])
    res = actions.set_music(cfg, it, {"m000100": "song"}, "war room", {"m000100": {"title": "Axel F"}})
    assert seen[-1] == {"m000100": {"title": "Axel F", "as": "song"}}
    assert res["note"].startswith("Saved: 1 added to the song library; erased 1:40-2:10 Axel F under talk")
    assert len(retake.queued(cfg)) == 1


def test_a_failed_teach_saves_none_of_the_fixes(cfg, item, monkeypatch):
    from clippa import music_tile

    it, _ = item

    def fail(*a):
        raise ClipperError("too little to fingerprint (silence?)")

    monkeypatch.setattr(music_tile, "mark", fail)
    before = jsonstate.read(music.music_json(it.stream_dir))
    with pytest.raises(ClipperError, match="fingerprint"):
        actions.set_music(cfg, it, {"m000100": "mute", "m000200": "song"}, "war room")
    assert jsonstate.read(music.music_json(it.stream_dir)) == before and retake.queued(cfg) == []
    with pytest.raises(ClipperError, match="not a music fix"):
        actions.set_music(cfg, it, {"m000100": "loud", "m000200": "song"}, "war room")


def test_a_gone_span_teaches_nothing(cfg, item, monkeypatch):
    from clippa import music_tile

    it, _ = item
    taught = []
    monkeypatch.setattr(music_tile, "mark", lambda *a: taught.append(a) or [])
    with pytest.raises(ClipperError, match="m999999"):
        actions.set_music(cfg, it, {"m999999": "mute", "m000200": "song"}, "war room")
    assert taught == []


def test_keep_i_listened_ends_the_warning_with_nothing_to_cut(cfg, item):
    it, _ = item
    res = actions.set_music(cfg, it, {"m000200": "heard"}, "war room")   # m000200: kept by the check
    assert res["changes"] == [] and res["note"] == "Saved: 1 kept, listened to. Nothing to cut again."
    assert retake.queued(cfg) == []
    s = {x["id"]: x for x in jsonstate.read(music.music_json(it.stream_dir))["spans"]}["m000200"]
    assert (s["fix"], s["state"], s["who"], s["why"]) == ("keep", "hand", "war room", "keep: listened to by war room")
    rows = music.item_rows([s], {"in_s": 190, "out_s": 220})
    assert music.findings(rows, [s], {**cfg["music"], "warn_s": 5}) == []   # a hand keep: no warning
    # one whose fix changed since the page loaded is set to keep, and cut again
    res = actions.set_music(cfg, it, {"m000100": "heard"}, "war room")
    assert [c["fix"] for c in res["changes"]] == ["keep"] and len(retake.queued(cfg)) == 1

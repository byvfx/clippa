"""Astra audit part 04: the recorder, YouTube, the war room, covers and the weekly (offline)."""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from clippa import actions, jsonstate, review, schedule, youtube
from clippa.bleep import Bleeper
from clippa.errors import ClipperError
from clippa.record import Recording, Segment, State, hls
from clippa.record import chat as rec_chat
from clippa.thumbs import editor, pick
from clippa.warroom import covers, data, lowres
from clippa.warroom import review as wr
from clippa.weekly import gather

# ---------- the recorder ----------

T = datetime(2026, 12, 1, 20, 0, tzinfo=UTC).timestamp()


def state() -> State:
    return State(stream_id="kick-1", channel="kino", channel_id=1, user_id=1, chatroom_id=1,
                 sessions=[1], title="t", stream_started_at="", max_height=1080)


def test_each_start_gets_its_own_stop_event_and_a_failed_save_still_records(tmp_path, defaults, monkeypatch):
    """#9: a thread from before a pause keeps its own (set) event; #24: the threads run even when
    the first save fails."""
    rec = Recording(tmp_path, state(), defaults, lambda *a, **k: None, defaults["record"])
    seen, release = [], threading.Event()

    def worker(stop=None):
        seen.append(stop)
        release.wait(5)
    monkeypatch.setattr(rec, "_video", worker)
    monkeypatch.setattr(rec, "_chat", lambda stop=None: seen.append(stop))
    rec.start()
    first = rec.stop_evt
    rec.stop_evt.set()                 # pause() without its 30 s join
    calls = []

    def broken_save():
        calls.append(1)
        raise OSError("disk full")
    monkeypatch.setattr(rec, "save", broken_save)
    with pytest.raises(OSError):
        rec.start()
    release.set()
    for t in rec.threads:
        t.join(5)
    assert calls and len(seen) == 4                       # both starts started both threads
    assert seen[0] is first and first.is_set()            # the old thread still sees its stop
    assert seen[2] is rec.stop_evt and not rec.stop_evt.is_set()
    assert rec.st.status == "recording"


class NoWait:
    def __init__(self):
        self.flag = False

    def set(self):
        self.flag = True

    def is_set(self):
        return self.flag

    def wait(self, s=None):
        return self.flag


MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\nhttps://cdn.example/720.m3u8\n"


def ended_playlist(first_seq: int, n: int, at: float) -> str:
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
             f"#EXT-X-PROGRAM-DATE-TIME:{datetime.fromtimestamp(at, UTC).isoformat()}"]
    for i in range(n):
        lines += ["#EXTINF:2.000,live", f"seg{first_seq + i}.ts"]
    return "\n".join(lines + ["#EXT-X-ENDLIST", ""])


def test_endlist_waits_for_a_held_segments_retry(tmp_path, defaults):
    """#22: a segment that failed just before ENDLIST is retried, not dropped with the tail."""
    rec = Recording(tmp_path, state(), defaults, lambda *a, **k: None,
                    {**defaults["record"], "segment_retry_s": 60})
    rec.stop_evt = NoWait()
    gets = Counter()

    def get(url, timeout):
        gets[url] += 1
        ok = not (url.endswith("seg11.ts") and gets[url] <= 3)   # seg11's first download fails
        return SimpleNamespace(status_code=200 if ok else 503, content=b"ts" if ok else b"")

    class Kick:
        s = SimpleNamespace(get=get)
        polls = 0

        def channel(self, slug):
            return {"playback_url": "https://cdn.example/master.m3u8"}

        def text(self, url, timeout=15):
            if url.endswith("master.m3u8"):
                return 200, MASTER
            Kick.polls += 1
            if Kick.polls > 5:
                rec.stop_evt.set()
            return 200, ended_playlist(10, 2, T)
    rec.kick = Kick()
    rec._video()
    assert rec.ended and rec.st.last_seq == 11
    assert sum(p.segments for p in rec.st.parts) == 2


def test_a_quick_restart_is_a_new_broadcast_not_a_repeat():
    """#23: a lower sequence stamped after the last written end is new, inside the 30 s too."""
    end = T + 100
    assert not hls.have(Segment(2, end + 3, 2, "", "", False), 50, end)    # restarted 3 s later
    assert hls.have(Segment(49, end - 4, 2, "", "", False), 50, end)       # a repeat stays a repeat
    assert hls.have(Segment(50, end - 2, 2, "", "", False), 50, end)


def test_the_chat_span_ends_when_the_socket_drops_not_after_the_backoff(tmp_path, monkeypatch):
    """#21"""
    import websockets.sync.client as wsc

    clock = [1000.0]
    monkeypatch.setattr(rec_chat, "_now", lambda: clock[0])

    class Stop:
        flag = False

        def is_set(self):
            return self.flag

        def wait(self, s=None):
            clock[0] += 50            # the backoff passes
            self.flag = True
            return True

    frames = [json.dumps({"id": 1, "connect": {"ttl": 0}}), json.dumps({"id": 2, "subscribe": {}})]

    class WS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send(self, text):
            pass

        def recv(self, timeout=None):
            if frames:
                return frames.pop(0)
            raise OSError("connection reset")
    monkeypatch.setattr(wsc, "connect", lambda *a, **k: WS())
    st = state()
    http = SimpleNamespace(post=lambda path, body: {"data": {"token": "x", "connections": []}})
    rec = SimpleNamespace(st=st, chat_http=http, d=tmp_path, cfg={"kick": {"user_agent": "ua"}},
                          lock=threading.Lock(), save=lambda: None, alert=lambda *a, **k: None, stop_evt=Stop())
    (tmp_path / "live").mkdir()
    rec_chat.listen(rec)
    assert st.chat == [[1000.0, 1000.0]]


# ---------- YouTube ----------

def test_titles_are_cut_at_100_characters_not_bytes():
    """#45"""
    title = "🔥" * 30 + "x" * 70                       # 100 characters, 190 bytes
    assert youtube.clean(title, 100, chars=True) == title
    assert len(youtube.clean(title + "y", 100, chars=True)) == 100
    assert youtube.clean(title, 100) != title          # a description's limit stays in bytes


def test_a_retitle_retries_only_what_the_spare_quota_pays_for(defaults, tmp_path, monkeypatch):
    """#40 (and #10: under the snippet lock)."""
    defaults["paths"].update(streams=tmp_path / "streams", schedule=tmp_path / "schedule.json",
                             youtube_quota=tmp_path / "quota.json")
    (tmp_path / "streams" / "kick-1").mkdir(parents=True)
    jsonstate.write(defaults["paths"]["schedule"], {"timezone": "UTC", "entries": [
        {"key": "kick-1/s02", "stream": "kick-1", "kind": "segment", "title": "Old", "status": "uploaded",
         "video_id": "abcdefghijk", "url": "https://youtu.be/abcdefghijk"}]})
    monkeypatch.setattr(youtube, "spare", lambda cfg: 75)
    tries, held = [], []

    class Req:
        def __init__(self, out):
            self.out = out

        def execute(self):
            return self.out

    def run(request, tries_=6, **kw):
        tries.append(kw.get("tries", tries_))
        held.append((tmp_path / "youtube_snippet.lock").exists())
        return request.execute()
    monkeypatch.setattr(youtube, "execute_with_retry", lambda request, tries=6: run(request, tries))
    yt = SimpleNamespace(videos=lambda: SimpleNamespace(
        list=lambda part, id: Req({"items": [{"snippet": {"title": "Old"}}]}),
        update=lambda part, body: Req({})))
    youtube.retitle(defaults, "kick-1/s02", "New title", yt=yt)
    assert tries == [2, 1] and all(held)   # few retries while the lock is held


def test_a_failure_after_the_upload_is_a_warning(defaults, tmp_path, monkeypatch, capsys):
    """#35: the extras (captions' state write...) failing doesn't make the upload a failure."""
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": tmp_path, "youtube_quota": tmp_path / "q.json"}}
    path = tmp_path / "schedule.json"
    e = {"key": "kick-1/s01", "stream": "kick-1", "kind": "short", "id": "s01", "title": "T",
         "file": str(tmp_path / "x.mp4"), "status": "scheduled",
         "publish_at": (datetime.now(UTC) + timedelta(hours=5)).isoformat(timespec="seconds")}
    (tmp_path / "x.mp4").write_bytes(b"x")
    jsonstate.write(path, {"timezone": "UTC", "entries": [e]})
    monkeypatch.setattr(youtube, "for_stream", lambda cfg, sdir: cfg)
    monkeypatch.setattr(youtube, "metadata", lambda e, cfg: {
        "title": "T", "description": "d", "tags": [], "srt": None, "thumb": None, "playlist": "", "masked": []})
    monkeypatch.setattr(youtube, "source_parents", lambda *a: [])
    monkeypatch.setattr(youtube, "source_links", lambda *a: "")
    monkeypatch.setattr(youtube, "upload_video", lambda *a: "vid123")
    monkeypatch.setattr(youtube, "finish", lambda *a: (_ for _ in ()).throw(OSError("schedule.json busy")))
    youtube.upload_one(cfg, object(), e, {"entries": [e]}, path, {}, {}, tmp_path / "pl.json", UTC)
    assert "warning: after the upload" in capsys.readouterr().out
    assert jsonstate.load(path)["entries"][0]["status"] == "uploaded"


def test_attach_dry_run_writes_no_review_state(defaults, tmp_path, monkeypatch):
    """#43"""
    defaults["paths"].update(schedule=tmp_path / "schedule.json", streams=tmp_path)
    jsonstate.write(defaults["paths"]["schedule"], {"timezone": "UTC", "entries": [
        {"key": "kick-1/s01", "stream": "kick-1", "kind": "short", "id": "s01", "title": "T",
         "file": "x.mp4", "status": "scheduled", "publish_at": "2026-12-20T10:00:00+00:00"}]})
    monkeypatch.setattr(actions, "resolve", lambda cfg, ref: SimpleNamespace(ref="kick-1/s01"))
    synced = []
    monkeypatch.setattr(youtube, "refresh_review", lambda cfg, es: synced.append(es))
    monkeypatch.setattr(youtube, "metadata", lambda e, cfg: {"title": "T", "tags": [], "srt": None,
                                                            "thumb": None, "playlist": ""})
    monkeypatch.setattr(schedule, "video", lambda cfg, e: tmp_path / "x.mp4")

    class Req:
        def execute(self):
            return {"items": [{"status": {"privacyStatus": "private"}, "snippet": {"title": "x"}}]}
    monkeypatch.setattr(youtube, "service", lambda paths: SimpleNamespace(
        videos=lambda: SimpleNamespace(list=lambda part, id: Req())))
    youtube.attach(defaults, "kick-1/s01", "abcdefghijk", dry_run=True)
    assert synced == []


# ---------- the war room ----------

@pytest.fixture
def undo_cfg(defaults, tmp_path, monkeypatch):
    defaults["paths"]["warroom_undo"] = tmp_path / "undo.json"
    defaults["discord"]["replan"] = True
    defaults["retake"]["auto"] = False
    monkeypatch.setattr(actions, "resolve", lambda cfg, ref: actions.Item(tmp_path / ref.split("/")[0],
                                                                          ref.split("/")[1], {}))
    monkeypatch.setattr(wr, "row_json", lambda sdir, row: row)
    return defaults


def test_a_partial_undo_retries_only_what_failed_and_runs_once(undo_cfg, monkeypatch):
    """#50, #51"""
    wr.remember(undo_cfg, "hold", "hold 2", [{"ref": "kick-1/a", "before": {"hold": False}},
                                             {"ref": "kick-1/b", "before": {"hold": False}}])
    uid = jsonstate.load(undo_cfg["paths"]["warroom_undo"])["actions"][0]["id"]
    inverted, fail = [], {"b"}
    monkeypatch.setattr(schedule, "run", lambda cfg, sync_first=False: None)

    def inverse(cfg, item, action, before, values, who):
        if item.key in fail:
            raise ClipperError("Kitsu down")
        inverted.append(item.key)
        return {}
    monkeypatch.setattr(wr, "_inverse", inverse)
    out = wr.do_undo(undo_cfg, uid)
    assert out["undone"] == 1 and out["failed"][0]["ref"] == "kick-1/b"
    fail.clear()
    assert wr.do_undo(undo_cfg, uid)["undone"] == 1
    assert inverted == ["a", "b"]                       # a isn't inverted a second time
    with pytest.raises(ClipperError, match="already undone"):
        wr.do_undo(undo_cfg, uid)


def test_a_failed_replan_keeps_the_undo_record(undo_cfg, monkeypatch):
    """#52"""
    monkeypatch.setattr(wr, "_before", lambda cfg, it: {})
    monkeypatch.setattr(wr, "_apply", lambda *a: {"hold": True})
    monkeypatch.setattr(schedule, "run", lambda cfg, sync_first=False: (_ for _ in ()).throw(OSError("busy")))
    out = wr.do_bulk(undo_cfg, {"refs": ["kick-1/a"], "action": "hold", "on": True})
    assert out["undo"] and "not replanned" in out["note"]
    monkeypatch.setattr(actions, "replan", lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    out = wr.do_action(undo_cfg, {"ref": "kick-1/a", "action": "hold", "on": True})
    assert out["undo"] and "not replanned" in out["note"]


def test_replace_works_on_the_texts_as_they_are_now(undo_cfg, monkeypatch):
    """#13: an edit since the rows were cached isn't overwritten."""
    monkeypatch.setattr(wr, "all_rows", lambda cfg: [{"ref": "kick-1/a", "short": "a", "title": "Old cat"}])
    monkeypatch.setattr(wr, "_before", lambda cfg, it: {"title": "New cat title", "uploaded": False})
    sent = []
    monkeypatch.setattr(actions, "edit_meta", lambda cfg, item, values, who, rename_live: sent.append(values) or {})
    monkeypatch.setattr(wr, "remember", lambda *a: "u1")
    out = wr.do_replace(undo_cfg, {"refs": ["kick-1/a"], "fields": ["title"], "find": "cat",
                                   "replace": "dog", "dry_run": False})
    assert out["done"] == 1 and sent == [{"YouTube title": "New dog title"}]


def test_the_stream_end_is_the_recorders_wall_end():
    """#55, #85: a recording with a gap ends when it ended, not after its joined media."""
    meta = {"started_at": "2026-12-01T20:00:00+00:00", "duration_s": 3600,
            "recording": {"ended_at": "2026-12-01T21:30:00+00:00"}}
    assert schedule.stream_end(meta) == datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
    del meta["recording"]
    assert schedule.stream_end(meta) == datetime(2026, 12, 1, 21, 0, tzinfo=UTC)


def test_uploads_panel_says_missed_and_puts_preshows_first(defaults):
    """#56"""
    now = datetime.now(UTC)
    at = lambda h: (now + timedelta(hours=h)).isoformat(timespec="seconds")
    sched = {"entries": [
        {"key": "missed", "stream": "kick-1", "title": "m", "kind": "short", "status": "scheduled", "publish_at": at(0.05)},
        {"key": "due", "stream": "kick-1", "title": "d", "kind": "short", "status": "scheduled", "publish_at": at(2)},
        {"key": "pre", "stream": "kick-1", "title": "p", "kind": "segment", "status": "scheduled", "publish_at": at(50), "source": "asap"},
    ]}
    defaults["youtube"].update(min_lead_minutes=20, upload_ahead_hours=6)
    defaults["paths"]["serve_log"] = None
    nxt = {e["key"]: e for e in data.upload_status(defaults, sched)["next"]}
    assert [e["key"] for e in data.upload_status(defaults, sched)["next"]][0] == "pre"
    assert nxt["pre"]["due"] and nxt["due"]["due"] and not nxt["due"]["missed"]
    assert nxt["missed"]["missed"] and not nxt["missed"]["due"]


def test_the_uploads_panel_lists_them_as_the_upload_takes_them(defaults):
    """A long-lead show's next upload was behind six earlier slots, so never on the panel."""
    slow = defaults["paths"]["streams"] / "slow"
    slow.mkdir(parents=True)
    (slow / "config.toml").write_text("[youtube]\nmin_lead_minutes = 7200\n", encoding="utf-8")   # five days
    at = lambda h: (datetime.now(UTC) + timedelta(hours=h)).isoformat(timespec="seconds")
    rows = [(f"s{h}", "kick-1", h) for h in range(20, 90, 10)] + [("long", "slow", 130)]
    sched = {"entries": [{"key": k, "stream": s, "title": k, "kind": "short", "status": "scheduled", "publish_at": at(h)}
                         for k, s, h in rows]}
    defaults["paths"]["serve_log"] = None
    nxt = data.upload_status(defaults, sched)["next"]
    assert [e["key"] for e in nxt] == ["long", "s20", "s30", "s40", "s50", "s60"] and nxt[0]["due"]


def test_a_broken_stream_config_doesnt_take_the_uploads_panel_down(defaults):
    """Its show's lead is read from there; the page is every show's."""
    sdir = defaults["paths"]["streams"] / "kick-1"
    sdir.mkdir(parents=True)
    (sdir / "config.toml").write_text("[youtube]\nno_such_setting = 1\n", encoding="utf-8")
    at = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="seconds")
    sched = {"entries": [{"key": "a", "stream": "kick-1", "title": "a", "kind": "short", "status": "scheduled",
                          "publish_at": at}]}
    defaults["paths"]["serve_log"] = None
    assert data.upload_status(defaults, sched)["next"][0]["due"]


def test_a_dead_workers_run_shows_stale_not_running(defaults, tmp_path):
    """#54"""
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    jsonstate.write(sdir / "run.json", {"status": "running", "heartbeat": old})
    assert data.stream_info(defaults, sdir)["run_status"] == "stale"


def test_the_card_plays_the_file_when_the_preview_is_older(tmp_path):
    """#34"""
    sdir = tmp_path / "kick-1"
    (sdir / "review").mkdir(parents=True)
    (sdir / "clips").mkdir()
    prev, file = sdir / "review" / "c1.mp4", sdir / "clips" / "c1.mp4"
    prev.write_bytes(b"p")
    file.write_bytes(b"f")
    os.utime(prev, (time.time() - 100, time.time() - 100))
    assert data.row_json(sdir, {"preview": prev, "file": file}, review.Listing())["video_url"].endswith("clips/c1.mp4")
    os.utime(prev, (time.time() + 100, time.time() + 100))
    assert data.row_json(sdir, {"preview": prev, "file": file}, review.Listing())["video_url"].endswith("review/c1.mp4")


def test_a_lowres_copy_of_a_cut_replaced_meanwhile_is_dropped(tmp_path, monkeypatch):
    """#33"""
    src = tmp_path / "c1.mp4"
    src.write_bytes(b"v")
    bump = [True]

    def ffmpeg(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"lo")
        if bump[0]:
            os.utime(src, (time.time() - 50, time.time() - 50))   # replaced: a new mtime
    monkeypatch.setattr(lowres.subprocess, "run", ffmpeg)
    with pytest.raises(ClipperError, match="changed while"):
        lowres.render_lowres(src, 360)
    assert not lowres.lowres_path(src).exists()
    bump[0] = False
    lowres.render_lowres(src, 360)
    assert lowres.lowres_ready(src)


def test_cover_preview_needs_no_change_and_save_drops_the_editors_preview(defaults, tmp_path, monkeypatch):
    """#70, #71"""
    sdir = tmp_path / "kick-1"
    item = actions.Item(sdir, "c1", {"file": "clips/c1.mp4"})
    monkeypatch.setattr(actions, "resolve", lambda cfg, ref: item)
    monkeypatch.setattr(covers, "cover_key", lambda item: "clips__c1")
    import clippa.thumbs as thumbs
    monkeypatch.setattr(thumbs, "edit_cover", lambda sdir_, cfg, key, changes, preview=False:
                        sdir / ("thumbs/clips__c1/_preview.jpg" if preview else "clips/c1.jpg"))
    assert covers.cover_post(defaults, {"ref": "kick-1/c1", "changes": {}, "preview": True})["url"]
    with pytest.raises(ClipperError, match="nothing changed"):
        covers.cover_post(defaults, {"ref": "kick-1/c1", "changes": {}})
    preview = sdir / "thumbs" / "clips__c1" / "_preview.jpg"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"x")
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir_: {"c1": {}})
    covers.cover_post(defaults, {"ref": "kick-1/c1", "changes": {"teaser": "x"}})
    assert not preview.exists()


def test_a_cover_save_keeps_a_repick_and_redraws_the_band_everywhere(defaults, tmp_path, monkeypatch):
    """#29: only the changes go onto the entry as it is now; #32: a band edit re-renders them all."""
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    entry = {"id": "c1", "frames": [{"t": 1.0, "path": "f1.jpg"}, {"t": 2.0, "path": "f2.jpg"}], "frame": 1,
             "t": 1.0, "text": "OLD"}
    jsonstate.write(sdir / "thumbnails.json", {"k1": entry})
    monkeypatch.setattr(editor, "for_stream", lambda cfg, sdir_: cfg)
    monkeypatch.setattr(editor, "_clean_changes", lambda cfg, e, changes: dict(changes))
    monkeypatch.setattr(editor, "asset_key", lambda x: "k1")

    def assets(sdir_):   # a worker re-pick lands between the editor's read and its write
        jsonstate.write(sdir / "thumbnails.json", {"k1": {**entry, "text": "REPICKED", "why": "new"}})
        return [{"video": sdir / "c1.mp4"}]
    monkeypatch.setattr(editor, "load_assets", assets)
    runs = []
    monkeypatch.setattr(editor, "run", lambda sdir_, cfg, ids, compose_only: runs.append(ids))
    editor.edit_cover(sdir, defaults, "k1", {"band_headline": "BIG NEWS"})
    saved = jsonstate.load(sdir / "thumbnails.json")["k1"]
    assert saved["text"] == "REPICKED" and saved["why"] == "new" and saved["band_headline"] == "BIG NEWS"
    assert runs == [None]


def test_cover_words_with_a_house_word_are_asked_again(defaults):
    """#19"""
    bleeper = Bleeper({**defaults["bleep"], "mode": "bleep"})
    tc = {"max_words": 4, "_house_words": defaults["checkup"]["words"]}
    assert not pick.clean_classic({"text": "THE HOSTS LIED"}, tc, bleeper)
    assert pick.clean_classic({"text": "THE CAST LIED"}, tc, bleeper)


# ---------- the weekly ----------

def test_weekly_faces_take_the_1_based_frame(tmp_path):
    """#25"""
    jsonstate.write(tmp_path / "thumbnails.json", {"k1": {
        "main_person": "Andy", "face": {"x": 0.4, "y": 0.2, "width": 0.2, "height": 0.3},
        "frames": [{"path": "f1.jpg"}, {"path": "f2.jpg"}], "frame": 2}})
    f = gather.faces_of(tmp_path)
    assert len(f) == 1 and f[0]["frame"].endswith("f2.jpg")


def test_week_stats_count_chatters_once_and_every_emote(tmp_path):
    """#58, #59, #60"""
    def s(hours, chat, preshow=False, fucks=0):
        return {"preshow": preshow, "hours": hours, "segments": [], "shorts": 0, "spoken_words": 0,
                "words": {"_fuck": fucks}, "chat": chat}
    week = {"streams": {"a": s(2, {"messages": 5, "chatters": 2, "emotes": {"KEKW": 1}}, fucks=2),
                        "b": s(2, {"messages": 5, "chatters": 2, "emotes": {"KEKW": 1}}),
                        "p": s(4, {}, preshow=True, fucks=2)}}
    users = {"a": {"ann", "bob"}, "b": {"bob", "cy"}, "p": set()}
    emotes = {"a": Counter({"KEKW": 1, "LUL": 9}), "b": Counter({"KEKW": 1, "LUL": 9})}
    st = gather.stats_of(week, users, emotes)
    assert st["chatters"] == 3
    assert st["top_emotes"][0] == ("LUL", 18)
    assert st["fuck_every_s"] == round(8 * 3600 / 4)    # f-words of all streams over all their hours
    assert gather.stats_of(week)["chatters"] == 4        # without the sets: the old per-stream sum


def test_said_by_prefers_the_words_in_order():
    """#61: two windows with the same words; the one in the hook's order names who said it."""
    words = [{"word": w, "start": i, "speaker": sp} for i, (w, sp) in enumerate(
        [("cats", "Andy"), ("love", "Andy"), ("dogs", "Andy"), ("x", "PPP"), ("x", "PPP"), ("x", "PPP"),
         ("dogs", "PPP"), ("love", "PPP"), ("cats", "PPP")])]
    assert gather.said_by(words, "dogs love cats", 0, 99, 0.6) == "PPP"


def test_weekly_page_lists_are_checked():
    """#66"""
    from clippa import weekly

    assert weekly.parse_write("04, 5") == [4, 5]
    for bad in ("x", "03,09"):
        with pytest.raises(ClipperError, match="--write"):
            weekly.parse_write(bad)
    assert weekly.parse_only("1,07_quote") == {"01", "07_quote"} and weekly.parse_only("") is None
    with pytest.raises(ClipperError, match="99"):
        weekly.parse_only("99")


def test_a_failed_redraft_leaves_issue_json(defaults, tmp_path, monkeypatch):
    """#27 (and #26: written through jsonstate)"""
    from clippa import weekly

    defaults["paths"]["weekly"] = tmp_path
    monkeypatch.setattr(weekly.gather, "gather", lambda cfg, a, b, here: ({"streams": {}}, {
        "shows": 1, "preshows": 0, "hours": 1.0, "chat_messages": 0}))
    monkeypatch.setattr(weekly.style, "masthead", lambda wc: ["A", "B"])
    here = weekly.gather.issue_dir(defaults, weekly.gather.week_of(defaults, "2026-12-09")[0])
    here.mkdir(parents=True)
    jsonstate.write(here / "issue.json", {"issue": 7})
    monkeypatch.setattr(weekly.draft, "draft", lambda *a: (_ for _ in ()).throw(ClipperError("refused")))
    with pytest.raises(ClipperError, match="refused"):
        weekly.run(defaults, "2026-12-09", redraft=True)
    assert jsonstate.load(here / "issue.json") == {"issue": 7}
    assert jsonstate.load(here / "week.json") == {"streams": {}}

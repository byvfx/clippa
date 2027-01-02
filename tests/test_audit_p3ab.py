"""Fixes from the 2026-12-13 audit, part 3 (schedule, X, review, retake, scoring, Shorts, ...)."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import requests
from conftest import ROOT
from test_story_edit import EditLLM

from clippa import jsonstate, review, review_check, schedule, xpost
from clippa.errors import ClipperError

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=TZ)        # a Monday
START = date(2026, 11, 3)
LONG_AGO = NOW - timedelta(days=2)


@pytest.fixture
def sc(defaults):
    return {**defaults["schedule"], "horizon_days": 5}


def item(key, kind="segment", started=LONG_AGO, **kw):
    return {"key": key, "stream": key.split("/")[0], "show": "kino", "kind": kind, "id": key,
            "file": f"{key}.mp4", "title": key, "score": 0, "stream_start": started,
            "earliest": started, "override_text": "", "asap": False, "priority": False, **kw}


def old_entry(key, when, source="auto", kind="segment"):
    return {"key": key, "stream": key.split("/")[0], "kind": kind, "id": key, "title": key,
            "file": f"{key}.mp4", "publish_at": when.isoformat(), "source": source, "status": "scheduled"}


def run_plan(items, sc, old=None, skipped=None):
    placed, left = schedule.plan(items, list(skipped or []), old or {}, {}, sc, TZ, NOW, START,
                                 reshuffle=False)
    return placed, {s["key"]: s["reason"] for s in left}


# ---------- x ----------

def test_a_failed_copy_for_x_leaves_the_old_one(tmp_path, monkeypatch):
    from clippa import xpost

    (tmp_path / "x").mkdir()
    (old := tmp_path / "x" / "v.mp4").write_bytes(b"the copy from before")

    def full(cmd, what, **kw):
        Path(cmd[-1]).write_bytes(b"half")
        raise ClipperError("ffmpeg: No space left on device")
    monkeypatch.setattr(xpost.media, "size", lambda p: (1920, 1080))
    monkeypatch.setattr(xpost.media, "run", full)
    with pytest.raises(ClipperError):
        xpost.fit(tmp_path / "v.mp4", tmp_path, 720)
    assert old.read_bytes() == b"the copy from before" and list((tmp_path / "x").iterdir()) == [old]


# ---------- schedule ----------

def test_a_kept_compilation_loses_its_slot_when_a_segment_is_rejected(sc):   # #2
    sat = datetime(2026, 11, 7, 14, 0, tzinfo=TZ)
    tue = datetime(2026, 11, 3, 16, 0, tzinfo=TZ)
    items = [item("s/a"), item("s/comp", "compilation", segment_keys=["s/a", "s/b"])]
    old = {"s/a": old_entry("s/a", tue), "s/comp": old_entry("s/comp", sat, kind="compilation")}
    placed, _ = run_plan(items, sc, old, [{"key": "s/b", "reason": "pending"}])
    assert "s/comp" in placed                               # not rejected: it keeps its slot
    placed, left = run_plan(items, sc, old, [{"key": "s/b", "reason": "rejected"}])
    assert "s/comp" not in placed and left["s/comp"] == "a segment has no slot yet"


def test_a_compilation_gone_from_segments_json_is_left_out(defaults, tmp_path):   # #37
    defaults["paths"]["streams"] = tmp_path
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "meta.json", {"channel": "x", "started_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                                         "duration_s": 3600})
    jsonstate.write(sdir / "segments.json", {"segments": [], "compilations": []})
    jsonstate.write(sdir / "review.json", {"comp-old": {"kind": "compilation", "id": "comp-old",
                                                        "file": "compilations/old.mp4",
                                                        "decision": "approved", "fields": {}}})
    jsonstate.write(sdir / "review_state.json", {"comp-old": {"entity_id": "e1"}})
    items, skipped = schedule.candidates(defaults, tmp_path, defaults["schedule"], TZ)
    assert items == [] and skipped == [{"key": "kick-1/comp-old", "reason": "gone from segments.json"}]


def test_a_new_pin_moves_a_kept_slot_at_the_same_time(sc):   # #38
    wed = datetime(2026, 11, 4, 16, 0, tzinfo=TZ)
    items = [item("s/a"), item("s/b", override_text="2026-11-04 16:00")]
    placed, _ = run_plan(items, {**sc, "max_per_day": 1}, {"s/a": old_entry("s/a", wed)})
    assert placed["s/b"]["publish_at"] == wed.isoformat()
    assert placed["s/a"]["publish_at"] != wed.isoformat()
    assert datetime.fromisoformat(placed["s/a"]["publish_at"]).date() != wed.date()   # max 1 a day


def test_a_cleared_pin_gives_up_its_time(sc):   # #39
    odd = datetime(2026, 11, 4, 3, 17, tzinfo=TZ)
    placed, _ = run_plan([item("s/a")], sc, {"s/a": old_entry("s/a", odd, source="pinned")})
    assert placed["s/a"]["publish_at"] != odd.isoformat() and placed["s/a"]["source"] == "auto"
    placed, _ = run_plan([item("s/a", override_text="2026-11-04 03:17")], sc,
                         {"s/a": old_entry("s/a", odd, source="pinned")})
    assert placed["s/a"]["publish_at"] == odd.isoformat()   # still pinned: kept


def test_a_pin_before_the_kick_first_wait_moves_to_it(sc, capsys):   # #40
    later = datetime(2026, 11, 4, 18, 0, tzinfo=TZ)
    placed, _ = run_plan([item("s/a", earliest=later, override_text="2026-11-04 13:00")], sc)
    assert placed["s/a"]["publish_at"] == later.isoformat() and placed["s/a"]["source"] == "pinned"
    assert "before it may go out" in capsys.readouterr().out
    schedule.place_pinned(schedule.Placed({}, {}), [item("s/b", override_text="2026-11-02 09:10")], [], sc,
                          TZ, NOW, timedelta(minutes=30))
    assert "inside the upload lead time" in capsys.readouterr().out


def test_an_uploaded_item_now_held_is_in_one_list_only(sc):   # #44
    tue = datetime(2026, 11, 3, 16, 0, tzinfo=TZ)
    old = {"s/up": {**old_entry("s/up", tue), "status": "uploaded", "video_id": "v"}}
    placed, left = run_plan([], {**sc, "backfill": False}, old, [{"key": "s/up", "reason": "hold"}])
    assert "s/up" in placed and "s/up" not in left


def test_a_blank_typed_after_a_push_is_put_right(defaults, tmp_path, monkeypatch):   # #47
    data = {"e1": {"f_sched": ""}}
    calls = []
    shot = SimpleNamespace(
        get_shot=lambda eid: calls.append(("get", eid)) or {"data": dict(data[eid])},
        update_shot_data=lambda eid, d: calls.append(("put", eid, d)) or data[eid].update(d))
    gazu = SimpleNamespace(shot=shot, project=SimpleNamespace(get_project_by_name=lambda n: {}))
    monkeypatch.setattr(review, "connect", lambda rc: gazu)
    monkeypatch.setattr(review, "column_fields", lambda g, p: {("Shot", "Scheduled"): "f_sched"})
    cfg = {**defaults, "paths": {**defaults["paths"], "streams": tmp_path / "streams",
                                 "schedule": tmp_path / "schedule.json"}}
    sdir = tmp_path / "streams" / "s"
    sdir.mkdir(parents=True)
    jsonstate.write(sdir / "review_state.json", {"a": {"kind": "pick", "entity_id": "e1"}})
    jsonstate.write(sdir / "review.json", {"a": {"fields": {"Scheduled": ""}}})
    items = [{"key": "s/a", "entity": ("Shot", "e1")}]
    placed = {"s/a": {"publish_at": "2026-11-04T16:00:00-08:00"}}
    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls[-1] == ("put", "e1", {"f_sched": "2026-11-04 16:00"})
    jsonstate.write(sdir / "review.json", {"a": {"fields": {"Scheduled": "2026-11-04 16:00"}}})   # a sync saw it
    calls.clear()
    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls == []
    data["e1"]["f_sched"] = ""   # cleared by hand in Kitsu, and a sync read the blank
    jsonstate.write(sdir / "review.json", {"a": {"fields": {"Scheduled": ""}}})
    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls == [("get", "e1"), ("put", "e1", {"f_sched": "2026-11-04 16:00"})]


# ---------- X ----------

def x_entry(key, x=None, status="uploaded"):
    e = {"key": f"kick-1/{key}", "stream": "kick-1", "kind": "short", "status": status,
         "publish_at": "2026-11-01T09:00:00-08:00", "file": f"{key}.mp4"}
    if x:
        e["platforms"] = {"x": x}
    return e


def test_a_dead_runs_claim_is_due_again():   # #14
    now = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
    xc = {"kinds": ["short"], "after_youtube": False, "max_age_hours": 0}
    sched = {"entries": [
        x_entry("v01_t01", {"status": "posting", "claimed_at": (now - timedelta(hours=3)).isoformat()}),
        x_entry("v02_t02", {"status": "posting", "claimed_at": (now - timedelta(minutes=2)).isoformat()})]}
    assert [e["key"] for e in xpost.due(sched, lambda e: xc, now)] == ["kick-1/v01_t01"]


@pytest.fixture
def x_post(tmp_path, monkeypatch):
    """xpost.post with everything past the files faked; returns (cfg, saved records, the POST)."""
    rumble = xpost.rumble

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    sched = {"entries": [x_entry("v01_t01")]}
    saved = {}
    post_call = {"fn": lambda: {"data": {"id": "99"}}}
    monkeypatch.setattr(rumble, "load_schedule", lambda cfg: sched)
    monkeypatch.setattr(rumble, "resolve", lambda s, ref: s["entries"][0])
    monkeypatch.setattr(rumble, "save_platform", lambda cfg, recs, name: saved.update(recs))
    monkeypatch.setattr(xpost, "whoami", lambda cfg: "me")
    monkeypatch.setattr(xpost, "used_last_24h", lambda cfg, s, now=None: 0)
    monkeypatch.setattr(xpost.schedule, "video", lambda cfg, e: video)
    monkeypatch.setattr(xpost, "text_for", lambda e, cfg: "a title")
    monkeypatch.setattr(xpost, "fit", lambda v, d, h: v)
    monkeypatch.setattr(xpost, "upload_video", lambda paths, v: "m1")
    monkeypatch.setattr(xpost, "claim", lambda cfg, key: "")
    monkeypatch.setattr(xpost, "mark_step", lambda *a: None)   # with claim: no schedule.json here
    monkeypatch.setattr(xpost, "call", lambda *a, **kw: post_call["fn"]())
    monkeypatch.setattr(xpost.costs, "record", lambda *a, **kw: None)
    cfg = {"paths": {"streams": tmp_path, "costs": None},
           "x": {"max_per_24h": 5, "kinds": ["short"], "max_height": 1080, "post_usd": 0.01}}
    monkeypatch.setattr(xpost, "xc_of", lambda c: lambda e: cfg["x"])
    return cfg, saved, post_call


def test_a_lost_connection_after_the_post_is_unknown_not_failed(x_post, tmp_path):   # #10
    cfg, saved, post_call = x_post
    (tmp_path / "kick-1").mkdir()
    jsonstate.write(tmp_path / "kick-1" / "review.json", {"v01_t01": {"decision": "approved", "fields": {}}})

    def reset():
        raise requests.ConnectionError("connection reset")
    post_call["fn"] = reset
    with pytest.raises(ClipperError, match="no answer"):
        xpost.post(cfg, ["kick-1/v01_t01"])
    assert saved["kick-1/v01_t01"]["status"] == "unknown"


def test_an_item_rejected_mid_run_isnt_posted(x_post, tmp_path, capsys):   # #5
    cfg, saved, _ = x_post
    (tmp_path / "kick-1").mkdir()
    jsonstate.write(tmp_path / "kick-1" / "review.json", {"v01_t01": {"decision": "rejected", "fields": {}}})
    xpost.post(cfg, ["kick-1/v01_t01"])
    assert saved == {} and "no longer approved" in capsys.readouterr().out
    jsonstate.write(tmp_path / "kick-1" / "review.json", {"v01_t01": {"decision": "approved", "fields": {}}})
    xpost.post(cfg, ["kick-1/v01_t01"])
    assert saved["kick-1/v01_t01"]["status"] == "posted"


def test_a_weekly_post_without_an_answer_waits_for_a_hand_check(defaults, tmp_path):   # #11
    here = tmp_path / "weekly" / "2026-10-31"
    here.mkdir(parents=True)
    jsonstate.write(here / "issue.json", {"post": {"x": ["one", "two", "three"]}})
    for n in range(1, 11):
        (here / f"{n:02d}_p.jpg").write_bytes(b"")
    jsonstate.write(here / "x.json", {"posts": [{"id": "1", "url": "u1", "posted_at": "2026-10-31T10:00:00+00:00"}],
                                      "unknown": {"post": 2, "text": "two", "failed_at": "2026-10-31T10:01:00+00:00"}})
    cfg = {**defaults, "paths": {**defaults["paths"], "weekly": tmp_path / "weekly"}}
    with pytest.raises(ClipperError, match="--mark weekly/2026-10-31"):
        xpost.post_issue(cfg, "2026-10-31")
    with pytest.raises(ClipperError, match="link"):
        xpost.mark(cfg, "weekly/2026-10-31", "posted")
    xpost.mark(cfg, "weekly/2026-10-31", "posted:https://x.com/me/status/222")
    rec = jsonstate.load(here / "x.json")
    assert "unknown" not in rec and [p["id"] for p in rec["posts"]] == ["1", "222"]
    with pytest.raises(ClipperError, match="no post waiting"):
        xpost.mark(cfg, "weekly/2026-10-31", "failed")


# ---------- review ----------

def test_fill_columns_leaves_a_newer_revision_alone(tmp_path, monkeypatch):   # #6
    path = tmp_path / "review_state.json"
    old = {"c01_t20": {"kind": "pick", "entity_id": "e1", "preview_id": "p2", "fields": {}}}
    jsonstate.write(path, {**old, "c01_t20": {**old["c01_t20"], "preview_id": "p3"}})   # a retake published since
    monkeypatch.setattr(review, "column_fields", lambda g, p: {("Shot", "YouTube title"): "f_title"})
    monkeypatch.setattr(review, "entity_data", lambda g, t, e: {})
    monkeypatch.setattr(review, "write_data", lambda g, t, e, d: None)
    todo = [{"key": "c01_t20", "kind": "pick", "fields": {"YouTube title": "New"}}]
    out = review.fill_columns(None, {}, todo, old, path)
    got = jsonstate.load(path)["c01_t20"]
    assert got["preview_id"] == "p3" and got["fields"] == {"YouTube title": "New"}
    assert out["c01_t20"]["preview_id"] == "p3"


def test_a_whole_stream_sync_keeps_an_item_synced_meanwhile(tmp_path, monkeypatch):   # #7
    sdir = tmp_path
    jsonstate.write(sdir / "review_state.json", {"c01_t20": {"kind": "pick", "id": "t20", "file": "clips/c01_t20.mp4",
                                                             "task_id": "t1", "entity_id": "e1"}})

    def get_task(tid):   # meanwhile the worker publishes a segment and another sync records it
        jsonstate.write(sdir / "review_state.json", {**jsonstate.load(sdir / "review_state.json"),
                                                     "s01_x": {"kind": "segment", "id": "s01"}})
        jsonstate.write(sdir / "review.json", {"s01_x": {"decision": "approved", "updated_at": "z"}})
        return {"task_status_id": "wfa", "updated_at": "a"}
    gazu = SimpleNamespace(project=SimpleNamespace(get_project_by_name=lambda n: {}),
                           task=SimpleNamespace(all_task_statuses=lambda: [{"id": "wfa", "short_name": "wfa"}],
                                                get_task=get_task))
    monkeypatch.setattr(review, "for_stream", lambda c, d: c)
    monkeypatch.setattr(review, "connect", lambda rc: gazu)
    monkeypatch.setattr(review, "project_name", lambda c: "P")
    monkeypatch.setattr(review, "column_fields", lambda g, p: {})
    monkeypatch.setattr(review, "entity_data", lambda g, t, e: {})
    monkeypatch.setattr(review, "handled_replies", lambda d: set())
    out = review.sync(sdir, {"review": {}}, quiet=True)
    assert list(out) == ["c01_t20", "s01_x"] and out["s01_x"]["decision"] == "approved"


def test_the_check_reads_the_new_draft_not_the_last_proposal(tmp_path):   # #55
    jsonstate.write(tmp_path / "review.json", {"a": {"fields": {"YouTube title": "Old draft"}},
                                              "b": {"fields": {"YouTube title": "Typed by a reviewer"}}})
    jsonstate.write(tmp_path / "review_state.json", {"a": {"fields": {"YouTube title": "Old draft"}},
                                                    "b": {"fields": {"YouTube title": "Old draft"}}})
    todo = [{"key": k, "title": "New draft", "description": "d", "fields": {"YouTube title": "New draft"}}
            for k in ("a", "b")]
    a, b = review_check.as_edited(tmp_path, todo)
    assert a["title"] == "New draft" and b["title"] == "Typed by a reviewer"


def test_a_compilations_spans_are_its_parts_as_cut():   # #56
    segs = {"s01": {"start_s": 130, "end_s": 180}, "s02": {"start_s": 300, "end_s": 400}}
    it = {"kind": "compilation", "segments": ["s01", "s02"],
          "meta": {"parts": [[100.0, 200.0, 0.0], [300.0, 400.0, 100.0]]}}
    assert review_check.item_spans(it, segs) == [(100.0, 200.0), (300.0, 400.0)]
    assert review_check.item_spans({**it, "meta": {}}, segs) == [(130, 180), (300, 400)]


# ---------- retake ----------

def test_an_undo_after_the_upload_restores_nothing_but_the_title(defaults, tmp_path):   # #27
    from clippa import retake

    st = {"kind": "pick", "id": "t12", "file": "clips/03_t12_x.mp4"}
    p = {"title": "Old title", "cut_restore": {"file": "x"}, "layout_restore": {"layout": "cams"},
         "cover_restore": {"file": "c.jpg"}}
    words = retake.settle_plan(defaults, tmp_path, st, {"uploaded": True}, p)
    assert not any(p.get(k) for k in ("cut_restore", "layout_restore", "cover_restore"))
    assert p["title"] == "Old title" and "the video can't change there" in words[-1]


def test_a_plan_cut_down_while_it_waited_has_a_new_tag():   # #28
    from clippa import retake

    h = {"comment_id": "n1", "talk": []}
    assert retake.plan_tag(h) == retake.plan_tag(dict(h))
    assert retake.plan_tag({**h, "revision": 1}) != retake.plan_tag(h)


def test_a_failed_trim_leaves_the_points_as_they_were(defaults, tmp_path, monkeypatch):   # #30
    from clippa import cut, retake, shorts

    jsonstate.write(tmp_path / "candidates.json", {"pass_a": [{"id": "t12", "in_s": 100.0, "out_s": 160.0}]})

    def broken(*a, **kw):
        raise ClipperError("encode failed")
    monkeypatch.setattr(cut, "cut_picks", broken)
    with pytest.raises(ClipperError):
        retake.trim_pick(defaults, tmp_path, {"id": "t12"}, 106.0, 150.0)
    assert jsonstate.load(tmp_path / "candidates.json") == {"pass_a": [{"id": "t12", "in_s": 100.0, "out_s": 160.0}]}

    jsonstate.write(tmp_path / "shorts.json", {"v01_t12": {"layout": "cams"}})
    monkeypatch.setattr(shorts, "run", broken)
    with pytest.raises(ClipperError):
        retake.trim_short(defaults, tmp_path, {"kind": "short", "id": "t12", "file": "shorts/v01_t12_x.mp4"}, 1, 2)
    assert jsonstate.load(tmp_path / "shorts.json") == {"v01_t12": {"layout": "cams"}}

    segs = {"segments": [{"id": "s01", "file": "s01_x.mp4", "start_s": 10.0, "end_s": 90.0, "duration_s": 80.0}],
            "compilations": [{"topic": "T", "file": "t.mp4", "segments": ["s01"]}]}
    jsonstate.write(tmp_path / "segments.json", segs)
    monkeypatch.setattr(cut, "cut_segments", broken)
    with pytest.raises(ClipperError):
        retake.trim_segment(defaults, tmp_path, {"id": "s01"}, 20.0, 80.0)
    assert jsonstate.load(tmp_path / "segments.json") == segs


def test_a_compilation_a_music_change_couldnt_fix_stays_held(defaults, tmp_path):   # #18
    from clippa import retake

    jsonstate.write(tmp_path / "segments.json", {"segments": [{"id": "s01", "start_s": 0, "end_s": 50}],
                                                 "compilations": [{"topic": "T", "file": "t.mp4", "segments": ["s01"]}]})
    held, done = [], []
    keys = retake._recut_comps(defaults, tmp_path, {}, {"comp-t": {}}, {"s01"}, set(), done, [], held)
    assert keys == [] and held == ["comp-t"] and "held back" in done[-1]
    jsonstate.write(tmp_path / "retakes.json", {"s01_x": [
        {"plan": {"music": [{}]}, "items": ["s01_x", "comp-t"], "at": "1", "result": "applied",
         "publish": "done", "held": ["comp-t"]}]})
    assert retake.music_held(tmp_path) == {"comp-t"}


def test_a_retake_dry_run_doesnt_sync(defaults, monkeypatch):   # #73
    from clippa import retake

    monkeypatch.setattr(review, "sync", lambda *a, **kw: pytest.fail("a dry run synced"))
    monkeypatch.setattr(retake, "review_dirs", lambda c: [defaults["paths"]["streams"]])
    monkeypatch.setattr(retake, "pending", lambda c, s=None: [])
    assert retake.run(defaults, dry_run=True) == []


# ---------- scoring ----------

class _Prompts:
    version = "v5"

    def get(self, name, **fill):
        return name


class _Claude:
    def __init__(self, picks=None, cost=0.0):
        self.picks, self.cost, self.calls = picks or [], cost, 0

    def json_call(self, *a, **k):
        self.calls += 1
        return {"picks": self.picks, "rejected": []}, {}

    def text_call(self, *a, **k):
        self.calls += 1
        return "a summary", {}


def _kept(i):
    return {"id": i, "in_s": 0, "out_s": 10, "short_in_s": 0, "short_out_s": 5, "category": "c",
            "score": 8, "heat": 1.0, "hook": "h", "title": "t", "why": "w"}


def test_pass_b_keeps_to_max_picks(defaults, monkeypatch):   # #82
    from clippa import analytics, scoring

    monkeypatch.setattr(analytics, "feedback_block", lambda cfg, key: "")
    defaults["scoring"]["max_picks"] = 1
    out = scoring.run_pass_b([_kept("t01"), _kept("t02")], [], [], defaults,
                             _Claude([{"id": "t01", "title": "a"}, {"id": "t02", "title": "b"}]), _Prompts())
    assert [p["id"] for p in out["picks"]] == ["t01"] and out["dropped"] == ["t02 (over max_picks 1)"]


def test_a_refused_pass_b_writes_no_score_and_keeps_pass_a(defaults, tmp_path, monkeypatch):   # #23
    from clippa import scoring

    ckpt = tmp_path / "pass_a_v5.json"
    jsonstate.write(ckpt, {"pass_a": []})
    monkeypatch.setattr(scoring, "run_pass_b", lambda *a: {"pass": "B", "status": "refused"})
    with pytest.raises(ClipperError, match="refused Pass B"):
        scoring._finish(tmp_path, defaults, {}, _Prompts(), _Claude(), [], [], [{"id": "w01", "status": "kept"}],
                        ckpt, 0.0)
    assert ckpt.exists() and not (tmp_path / "candidates.json").exists()
    # refused again: scored with no picks, not raised for the worker to retry at a cost
    scoring._finish(tmp_path, defaults, {}, _Prompts(), _Claude(), [], [], [{"id": "w01", "status": "kept"}],
                    ckpt, 0.0)
    assert jsonstate.read(tmp_path / "candidates.json")["pass_b"]["status"] == "refused"


def test_a_resumed_score_keeps_what_it_asked_again_and_what_it_paid(defaults, tmp_path, monkeypatch):   # #79, #80
    from clippa import scoring

    jsonstate.write(tmp_path / "meta.json", {"duration_s": 60})
    jsonstate.write(tmp_path / "windows.json", {"windows": [{"rank": 1, "start_s": 0, "end_s": 30}]})
    jsonstate.write(tmp_path / "pass_a_v5.json", {"pass_a": [{"id": "w01", "status": "error"}], "cost_usd": 5.0})
    for name, fn in {"for_stream": lambda c, d: c, "for_length": lambda c, h: c, "stream_hours": lambda d: 1,
                     "Prompts": lambda c: _Prompts(), "Claude": lambda c: _Claude(cost=0.5),
                     "preflight": lambda c, m: None, "load_words": lambda d: [], "load_signals": lambda d: {},
                     "stream_summary": lambda *a: [],
                     "run_pass_a": lambda ws, *a: [{"id": "w01", "status": "kept"}]}.items():
        monkeypatch.setattr(scoring, name, fn)
    seen = {}

    def finish(*a):
        seen["prior"] = a[-1]
        raise ClipperError("Pass B failed")
    monkeypatch.setattr(scoring, "_finish", finish)
    with pytest.raises(ClipperError):
        scoring.run(tmp_path, defaults)
    saved = jsonstate.load(tmp_path / "pass_a_v5.json")
    assert saved["pass_a"] == [{"id": "w01", "status": "kept"}] and saved["cost_usd"] == 5.5
    assert seen["prior"] == 5.0


def test_summary_and_scan_caches_follow_the_transcript(defaults, tmp_path):   # #81
    from clippa import scoring

    words = [{"word": "hi", "start": 1.0, "end": 2.0, "seg": 0}]
    claude = _Claude()
    scoring.stream_summary(tmp_path, words, 60, defaults, claude, _Prompts())
    scoring.stream_summary(tmp_path, words, 60, defaults, claude, _Prompts())
    assert claude.calls == 1                                 # cached
    scoring.stream_summary(tmp_path, [{**words[0], "word": "hello"}], 60, defaults, claude, _Prompts())
    assert claude.calls == 2                                 # transcribed again: summed up again
    assert not list(tmp_path.glob("summary_v*words*"))       # pick.py reads every summary_v*.json
    path = tmp_path / "scan_v5.json"
    jsonstate.write(path, {"prompt_sha": "p", "words_sha": scoring.words_sha(words), "moments": [{"m": 1}]})
    assert scoring.cached_scan(path, "p", scoring.words_sha(words)) == [{"m": 1}]
    assert scoring.cached_scan(path, "p", scoring.words_sha([{**words[0], "start": 3.0}])) is None
    jsonstate.write(path, {"prompt_sha": "p", "moments": []})   # kept before the digest: still used
    assert scoring.cached_scan(path, "p", "anything") == []


# ---------- Shorts ----------

def test_a_moved_window_is_looked_at_again_for_a_model_layout():   # #59
    from clippa import shorts

    layouts = {"watch": {}, "cams": {}}
    prev = {"layout": "cams", "in_s": 10.0, "out_s": 40.0}
    assert shorts.choose_layout(None, {}, prev, layouts, 10.0, 40.0, False) == ([[0.0, 30.0, "cams"]], "model")
    assert shorts.choose_layout(None, {}, prev, layouts, 20.0, 50.0, False) == (None, "")
    by_hand = {**prev, "layout_by": "kitsu"}
    assert shorts.choose_layout(None, {}, by_hand, layouts, 20.0, 50.0, False) == ([[0.0, 30.0, "cams"]], "kitsu")


def test_a_captions_tail_stops_at_its_scene(defaults, tmp_path):   # #68
    from clippa import shorts
    from clippa.bleep import Bleeper

    sc = {**defaults["shorts"], "caption_uppercase": False}
    words = [{"word": "end.", "start": 9.5, "end": 9.95, "seg": 0}, {"word": "next", "start": 11.0, "end": 11.5, "seg": 1}]
    scenes = [(0.0, 10.0, {"caption_y": 0.7}), (10.0, 20.0, {"caption_y": 0.3})]
    path = tmp_path / "c.ass"
    shorts.write_ass(words, 0.0, 20.0, sc, scenes, Bleeper({**defaults["bleep"], "patterns": []}), path)
    first = next(line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue") and "end." in line)
    assert first.split(",")[2] == shorts.ass_time(10.0)    # the scene's end, not 10.20 in its old place


def test_the_words_signature_follows_words_and_bleeps(defaults):   # #16
    from clippa import shorts
    from clippa.bleep import Bleeper

    words = [{"word": "hello", "start": 1.0, "end": 1.5}, {"word": "darn", "start": 2.0, "end": 2.5}]
    off = Bleeper({**defaults["bleep"], "mode": "off", "patterns": []})
    on = Bleeper({**defaults["bleep"], "mode": "bleep", "patterns": ["darn"]})
    base = shorts.words_signature(words, 0, 10, off, off)
    assert base == shorts.words_signature(words, 0, 10, off, Bleeper({**defaults["bleep"], "mode": "bleep",
                                                                           "patterns": ["zzz"]}))   # no hit: same
    assert base != shorts.words_signature(words, 0, 10, on, on)
    assert base != shorts.words_signature([{**words[0], "word": "hullo"}, words[1]], 0, 10, off, off)


def test_an_unchanged_short_still_gets_its_draft_voice_and_layout_owner(defaults, tmp_path):   # #62, #65
    from clippa import shorts

    dst = tmp_path / "shorts" / "v01_t20_x.mp4"
    dst.parent.mkdir()
    jsonstate.write(dst.with_suffix(".json"), {"key": "v01_t20", "layout_by": "model"})
    clip = tmp_path / "clips" / "01_t20_x.mp4"
    (tmp_path / "metadata" / "clips").mkdir(parents=True)
    jsonstate.write(tmp_path / "metadata" / "clips" / "01_t20_x.json",
                    {"title": "T", "description": "New words", "hashtags": ["Drama"], "tags": []})
    state = tmp_path / "shorts.json"
    jsonstate.write(state, {"v01_t20": {"layout": "watch", "layout_by": "model", "sig": "s"}})
    shorts.refresh_unchanged(tmp_path, state, jsonstate.load(state)["v01_t20"], "v01_t20", dst, clip,
                             {"title": "T"}, defaults["shorts"], "cli", 12.5, "w1")
    draft = jsonstate.load(tmp_path / "metadata" / "shorts" / "v01_t20_x.json")
    assert draft["description"].startswith("New words")
    assert jsonstate.load(dst.with_suffix(".json")) == {"key": "v01_t20", "layout_by": "cli", "source_audio_s": 12.5}
    assert jsonstate.load(state)["v01_t20"] == {"layout": "watch", "layout_by": "cli", "sig": "s", "words_sig": "w1"}


def test_a_short_retitled_meanwhile_gets_no_half_a_sidecar(defaults, tmp_path, monkeypatch):
    """Another render's new title removed it between the read and the write: merge made it again with two
    fields, and review.items failed on the missing ones."""
    from clippa import shorts

    dst = tmp_path / "shorts" / "v01_t20_old.mp4"
    dst.parent.mkdir()
    dst.write_bytes(b"x")
    jsonstate.write(dst.with_suffix(".json"), {"key": "v01_t20", "layout_by": "model"})
    state = tmp_path / "shorts.json"
    jsonstate.write(state, {"v01_t20": {"file": "shorts/v01_t20_old.mp4", "layout_by": "model", "sig": "s"}})
    prev = jsonstate.load(state)["v01_t20"]
    side = {"key": "v01_t20", "in_s": 1.0, "out_s": 9.0, "layout": "watch", "layout_by": "model"}
    real = jsonstate.locked
    other = []

    def locked(path, *a, **kw):   # the other render finishes just before this one has the lock
        if not other:
            other.append(1)
            (made := tmp_path / "made.mp4").write_bytes(b"x")
            shorts.save_short(tmp_path, state, made, dst.with_name("v01_t20_new.mp4"), side, dst, {"title": "New"},
                              defaults["shorts"], "s2", "w2")
        return real(path, *a, **kw)
    monkeypatch.setattr(jsonstate, "locked", locked)
    shorts.refresh_unchanged(tmp_path, state, prev, "v01_t20", dst, dst, {"title": "Old"}, defaults["shorts"],
                             "cli", 12.5, "w1")
    assert other and sorted(p.name for p in dst.parent.iterdir()) == ["v01_t20_new.json", "v01_t20_new.mp4"]
    row = jsonstate.load(state)["v01_t20"]
    assert (row["file"], row["layout_by"], row["words_sig"]) == ("shorts/v01_t20_new.mp4", "model", "w2")


# ---------- worker, auto-approve ----------

def test_a_short_reframed_after_faces_goes_to_review(tmp_path, defaults, monkeypatch):   # #64
    from clippa import worker

    slow = ["signals", "transcribe", "score", "segments", "faces", "cut", "meta", "thumbs", "shorts", "review"]
    cam = {"panels": [{"src": [0.7, 0.6, 0.3, 0.4], "focus": "face"}]}
    c = {**defaults, "worker": {**defaults["worker"], "fast_lane": True, "stages": slow},
         "shorts": {**defaults["shorts"], "layouts": {"cam": cam}}}
    jsonstate.write(tmp_path / "shorts.json", {"v01_t01": {"sig": "before"}})   # the fast lane's
    calls = []

    def call(cmd, **kw):
        calls.append(cmd[3])
        if cmd[3] == "shorts":   # the face crop moved it
            jsonstate.write(tmp_path / "shorts.json", {"v01_t01": {"sig": "after"}})
        return 0
    monkeypatch.setattr(worker.subprocess, "call", call)
    monkeypatch.setattr(worker, "keep_awake", lambda on: None)
    monkeypatch.setattr(worker, "kitsu_on", lambda cfg, d: True)
    assert worker.run_stream(c, tmp_path, lane="slow")
    assert calls[:2] == ["faces", "shorts"] and calls[-1] == "review"


def test_an_approval_made_by_an_overlapping_pass_isnt_sent_again(defaults, tmp_path, monkeypatch):   # #49
    from clippa import actions, review_auto, review_check

    jsonstate.write(tmp_path / "review_state.json", {"v01_t01": {"kind": "short", "id": "t01"}})
    jsonstate.write(review_auto.path(tmp_path), {"v01_t01": {"approved_at": "2026-12-13T10:00:00+00:00"}})
    monkeypatch.setattr(review_auto, "for_stream", lambda c, d: c)
    monkeypatch.setattr(review, "sync", lambda *a, **kw: {})
    monkeypatch.setattr(review_check, "run", lambda *a, **kw: {})
    monkeypatch.setattr(review_auto, "verdicts", lambda *a, **kw: {"v01_t01": review_auto.Verdict("v01_t01", "due")})
    monkeypatch.setattr(review_auto, "_remember", lambda *a: None)
    monkeypatch.setattr(actions, "approve", lambda *a, **kw: pytest.fail("approved twice"))
    assert review_auto.approve_due(defaults, tmp_path, ["v01_t01"], say=lambda m: None) == []


def test_two_quick_retake_requests_start_one_child(defaults, monkeypatch):   # #74
    import asyncio

    from clippa import serve

    s = serve.Serve(defaults)
    started = []
    s.loop = SimpleNamespace(create_task=lambda c: (started.append(c), c.close()))
    s.start_retake()
    s.start_retake()   # before the first child exists
    assert len(started) == 1 and s.retake_again

    async def finished(*a, **kw):
        return 0
    monkeypatch.setattr(s, "run_clipper", finished)
    s.retake_again = False
    asyncio.run(s._retake())
    assert not s.retake_active


# ---------- story edit ----------

def test_bleeping_is_in_a_storys_signature_and_part_names(defaults, tmp_path):   # #17
    from clippa import story_edit
    from clippa.bleep import Bleeper

    off = Bleeper(defaults["bleep"])
    on = Bleeper({**defaults["bleep"], "mode": "bleep"})
    assert story_edit.bleep_mark(off) == []
    assert story_edit.bleep_mark(on)[:2] == ["bleep", "bleep"]
    part = {"id": "P01", "item": "yt-a", "start": 1.0, "end": 9.0, "channel": "c", "date": "", "title": "t"}
    lufs = story_edit.loud(-14.0)
    assert story_edit.part_file(tmp_path, part, lufs) != story_edit.part_file(tmp_path, part, lufs + story_edit.bleep_mark(on))


@pytest.fixture
def story(tmp_path):
    """test_story_edit's config and planned story (its fixtures, called as functions)."""
    import test_story_edit

    cfg = test_story_edit.cfg.__wrapped__(tmp_path)
    return cfg, test_story_edit.planned.__wrapped__(cfg, tmp_path)


def test_a_failed_story_render_keeps_the_old_video(story, monkeypatch):   # #9
    from clippa import media, receipts, story_edit

    cfg, slug = story
    cfg["story"].update(show="kino", narrate=False)
    story_edit.plan(cfg, slug, claude=EditLLM(["M01", "M02"]))

    def good_clip(cfg, idir, r, src, fonts, bug, bleeper, dst, label="", seek=False):
        dst.write_bytes(b"part")
        return 0
    monkeypatch.setattr(receipts, "clip", good_clip)
    monkeypatch.setattr(receipts, "first_font", lambda paths: ROOT)
    monkeypatch.setattr(receipts, "join", lambda parts, dst: dst.write_bytes(b"whole video"))
    monkeypatch.setattr(story_edit, "fetch", lambda cfg, p, dst: dst.write_bytes(b"s") and "")
    monkeypatch.setattr(media, "duration", lambda p: 20.0)
    final = story_edit.cut(cfg, slug, review=False)

    def disk_full(parts, dst):
        dst.write_bytes(b"half")
        raise ClipperError("ffmpeg: No space left on device")
    monkeypatch.setattr(receipts, "join", disk_full)
    with pytest.raises(ClipperError):
        story_edit.cut(cfg, slug, force=True, review=False)
    assert final.read_bytes() == b"whole video"

    def broken_clip(cfg, idir, r, src, fonts, bug, bleeper, dst, label="", seek=False):
        dst.write_bytes(b"half a part")
        raise ClipperError("encode failed")
    monkeypatch.setattr(receipts, "clip", broken_clip)
    with pytest.raises(ClipperError):
        story_edit.cut(cfg, slug, force=True, review=False)
    work = story_edit.stream_dir(cfg, slug) / "work"
    assert all(f.read_bytes() == b"part" for f in work.glob("P0*.mp4") if ".rendering" not in f.name)


# ---------- receipts ----------

@pytest.fixture
def receipts_find(defaults, tmp_path, monkeypatch):
    """receipts.find with the model, the archive and the transcript faked: (run, answers)."""
    from clippa import archive_index, llm, prompts, receipts, transcript

    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "segments.json", {"segments": [{"id": "s01", "title": "T", "start_s": 0, "end_s": 60}]})
    defaults["receipts"].update(subject="jer", maybe=False, per_story=2)
    got = {"out": None, "hits": {}}
    monkeypatch.setattr(receipts, "for_stream", lambda c, d: c)
    monkeypatch.setattr(receipts, "subject_dir", lambda cfg, s: tmp_path / "archive")
    monkeypatch.setattr(receipts, "clip_bounds", lambda idir, start, quote, rc: (start, start + 20, True))
    monkeypatch.setattr(transcript, "load_words", lambda d: [])
    monkeypatch.setattr(prompts, "Prompts", lambda cfg: SimpleNamespace(vars={}, get=lambda name: name))
    monkeypatch.setattr(llm, "Claude", lambda cfg: SimpleNamespace(cost=0.0, json_call=lambda *a, **k: (got["out"], {})))
    monkeypatch.setattr(llm, "preflight", lambda c, m: None)
    monkeypatch.setattr(archive_index, "quiet_http", lambda: None)
    monkeypatch.setattr(archive_index, "answer", lambda cfg, subj, q, *a: got["hits"][q])
    return lambda: receipts.find(sdir, defaults, only=["s01"]), got, sdir


def test_a_refused_receipts_search_leaves_the_edit_alone(receipts_find):   # #86
    run, got, sdir = receipts_find
    (sdir / "receipts").mkdir()
    jsonstate.write(sdir / "receipts" / "receipts.json", {"hand": "edited"})
    with pytest.raises(ClipperError, match="refused"):
        run()
    assert jsonstate.load(sdir / "receipts" / "receipts.json") == {"hand": "edited"}
    assert [p.name for p in (sdir / "receipts").iterdir()] == ["receipts.json"]


def test_a_weak_hit_leaves_its_moment_to_a_later_story(receipts_find):   # #87
    run, got, sdir = receipts_find
    hit = {"item": "yt-a", "start": 100.0, "date": "2020-01-01", "channel": "c", "title": "t",
           "url": "https://www.youtube.com/watch?v=a", "source": "youtube", "quote": "q", "why": "w"}
    got["out"] = {"stories": [{"story": s, "question": s, "now": "n", "before": "", "segments": ["s01"]}
                              for s in ("one", "two")]}
    got["hits"] = {"one": [{**hit, "fit": "weak"}], "two": [{**hit, "fit": "strong"}]}
    run()
    stories = jsonstate.load(sdir / "receipts" / "receipts.json")["stories"]
    assert [r["use"] for r in stories[0]["receipts"]] == [False]
    assert [r["use"] for r in stories[1]["receipts"]] == [True]


def receipt_data(start=120.0):
    return {"subject": "jer", "show": "Kino", "title": "jer receipts: one", "description": "Intro.",
            "stories": [{"id": "r1", "use": True, "story": "one", "now": "now",
                         "receipts": [{"id": "r1a", "use": True, "date": "2020-01-01", "channel": "c", "title": "t",
                                       "url": "https://www.youtube.com/watch?v=a", "source": "youtube",
                                       "start": start, "end": start + 20, "link": "https://www.youtube.com/watch?v=a&t=20s"}]}]}


def test_a_receipt_link_follows_a_hand_trim():   # #88
    from clippa import receipts

    assert "watch?v=a&t=120s" in receipts.describe(receipt_data(), [])


def test_the_upload_describes_receipts_json_as_it_is_now(defaults, tmp_path, monkeypatch):   # #89, #90
    from clippa import receipts, youtube

    sdir = tmp_path / "kick-1"
    (sdir / "receipts").mkdir(parents=True)
    (sdir / "receipts" / "receipts.mp4").write_bytes(b"v")
    (sdir / "receipts" / "description.txt").write_text("title\n\nOld words.", encoding="utf-8")
    data = {**receipt_data(), "description": "New words, the hosts said.",
            "cut_at": "2000-01-01T00:00:00+00:00", "chapters": [[0.0, "one"]]}
    receipts.save(sdir, data)
    sent = {}
    monkeypatch.setattr(receipts, "for_stream", lambda c, d: c)
    monkeypatch.setattr(youtube, "service", lambda paths: None)
    monkeypatch.setattr(youtube, "upload_video", lambda svc, f, body, notify: sent.update(body) or "vid")
    lines = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: lines.append(" ".join(map(str, a))))
    receipts.upload(sdir, defaults)
    assert sent["snippet"]["description"].startswith("New words")
    assert any("say host(s)" in x for x in lines)

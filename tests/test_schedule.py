from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from clippa import schedule

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=TZ)        # a Monday
START = date(2026, 11, 3)                            # slots from Tuesday
LONG_AGO = NOW - timedelta(days=2)


@pytest.fixture
def sc(defaults):
    return {**defaults["schedule"], "horizon_days": 3}


def item(key, kind="segment", show="kino", started=LONG_AGO, **kw):
    return {"key": key, "stream": key.split("/")[0], "show": show, "kind": kind, "id": key,
            "file": f"{key}.mp4", "title": key, "score": 0, "stream_start": started,
            "earliest": started, "override_text": "", "asap": False, "priority": False, **kw}


def plan(items, sc, old=None, platforms=None):
    placed, skipped = schedule.plan(items, [], old or {}, platforms or {}, sc, TZ, NOW, START,
                                    reshuffle=False)
    when = {k: datetime.fromisoformat(e["publish_at"]).strftime("%a %H:%M")
            for k, e in placed.items()}
    return placed, {s["key"]: s["reason"] for s in skipped}, when


def test_shows_take_turns(sc):
    shorts = [item("k1/a", "short", started=LONG_AGO), item("k1/b", "short", started=LONG_AGO),
              item("k1/c", "short", started=LONG_AGO),
              item("c1/a", "short", show="c404", started=LONG_AGO + timedelta(hours=1))]
    _, skipped, when = plan(shorts, sc)
    assert when == {"k1/a": "Tue 10:00", "c1/a": "Wed 10:00", "k1/b": "Thu 10:00"}
    assert skipped == {"k1/c": "no free short slot in 3 days"}

    _, skipped, when = plan(shorts, {**sc, "mix_shows": False})
    assert when == {"k1/a": "Tue 10:00", "k1/b": "Wed 10:00", "k1/c": "Thu 10:00"}
    assert list(skipped) == ["c1/a"]


def test_pins(sc):
    items = [item("s/at", override_text="2026-11-04 13:00"),
             item("s/day", override_text="2026-11-05"),       # that day's first segment slot
             item("s/past", override_text="2026-11-01 12:00"),
             item("s/bad", override_text="next tuesday")]
    placed, skipped, when = plan(items, sc)
    assert when["s/at"] == "Wed 13:00" and placed["s/at"]["source"] == "pinned"
    assert when["s/day"] == "Thu 16:00"
    assert when["s/past"] == "Tue 16:00" and placed["s/past"]["source"] == "auto"
    assert skipped == {"s/bad": "bad Publish at 'next tuesday'"}


def test_asap_goes_out_now(sc):
    placed, _, _ = plan([item("yt/pre", asap=True)], sc)
    assert placed["yt/pre"]["source"] == "asap"
    assert placed["yt/pre"]["publish_at"] == NOW.isoformat()


def test_daily_cap_and_earliest(sc):
    # Same stream, so the segments queue by key: a_seg, then b_late.
    items = [item("s/short", "short"), item("s/a_seg"),
             item("s/b_late", earliest=datetime(2026, 11, 4, 0, 0, tzinfo=TZ))]
    _, _, when = plan(items, {**sc, "max_per_day": 1})
    assert when == {"s/short": "Tue 10:00", "s/a_seg": "Wed 16:00", "s/b_late": "Thu 16:00"}
    _, _, when = plan(items, sc)
    assert when == {"s/short": "Tue 10:00", "s/a_seg": "Tue 16:00", "s/b_late": "Wed 16:00"}


def test_compilation_after_its_segments(sc):
    sc = {**sc, "horizon_days": 5}   # through Saturday, the compilation day
    items = [item("s/a"), item("s/b"),
             item("s/comp", "compilation", segment_keys=["s/a", "s/b"]),
             item("s/comp2", "compilation", segment_keys=["s/a", "s/gone"])]
    _, skipped, when = plan(items, sc)
    assert when["s/comp"] == "Sat 14:00"
    assert skipped == {"s/comp2": "a segment has no slot yet"}


def test_uploaded_entries_stay(sc):
    old = {"s/up": {"key": "s/up", "stream": "s", "kind": "segment", "id": "s/up", "title": "",
                    "file": "", "publish_at": datetime(2026, 11, 3, 16, 0, tzinfo=TZ).isoformat(),
                    "source": "auto", "status": "uploaded", "video_id": "abc"}}
    placed, _, when = plan([item("s/new")], sc, old)
    assert placed["s/up"]["video_id"] == "abc"
    assert "no longer approved" in placed["s/up"]["note"]
    assert when["s/new"] == "Wed 16:00"   # Tuesday's slot is the uploaded one's


def test_needs_push():
    last = {"entity_id": "e1", "value": "2026-11-03 16:00", "over": ""}
    assert not schedule.needs_push("2026-11-03 16:00", "2026-11-03 16:00", None, "e1")  # synced so
    assert schedule.needs_push("2026-11-03 16:00", "", None, "e1")        # new slot
    assert schedule.needs_push("", None, None, "e1")                      # never read
    # Written by the last push, and no sync has seen the column since: no call.
    assert not schedule.needs_push("2026-11-03 16:00", "", last, "e1")
    assert schedule.needs_push("2026-11-04 16:00", "", last, "e1")        # the slot moved again
    assert schedule.needs_push("2026-11-03 16:00", "", last, "e2")        # another entity
    # Back to what the last sync read: review.json says so, but the push changed it since.
    assert schedule.needs_push("", "", last, "e1")
    # A sync read something else there after that push (typed in Kitsu): put it right.
    assert schedule.needs_push("2026-11-03 16:00", "2026-11-09 10:00", last, "e1")
    assert not schedule.needs_push("2026-11-03 16:00", "2026-11-03 16:00", last, "e1")


def test_push_to_kitsu_writes_only_changed_slots(defaults, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from clippa import jsonstate, review

    data = {"e1": {"f_sched": ""}, "e2": {"f_sched": "2026-11-03 16:00"}, "e3": {"f_sched": "x"}}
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
    jsonstate.write(sdir / "review_state.json", {
        k: {"kind": "pick", "entity_id": e} for k, e in (("a", "e1"), ("b", "e2"), ("c", "e3"))})
    jsonstate.write(sdir / "review.json", {
        "a": {"fields": {"Scheduled": None}}, "b": {"fields": {"Scheduled": "2026-11-03 16:00"}},
        "c": {"fields": {"Scheduled": ""}}})   # c was typed into Kitsu after the last sync
    items = [{"key": f"s/{k}", "entity": ("Shot", e)} for k, e in (("a", "e1"), ("b", "e2"))]
    placed = {"s/a": {"publish_at": "2026-11-04T16:00:00-08:00"},
              "s/b": {"publish_at": "2026-11-03T16:00:00-08:00"}}

    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls == [("get", "e1"), ("put", "e1", {"f_sched": "2026-11-04 16:00"})]
    calls.clear()
    schedule.push_to_kitsu(cfg, items, placed, TZ)   # review.json not synced since: no calls
    assert calls == []
    jsonstate.write(sdir / "review.json", {**jsonstate.load(sdir / "review.json"),
                                           "c": {"fields": {"Scheduled": "x"}}})  # a sync saw it
    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls == [("get", "e3"), ("put", "e3", {"f_sched": ""})]
    calls.clear()
    del placed["s/a"]   # unscheduled again before any sync: review.json still shows ""
    schedule.push_to_kitsu(cfg, items, placed, TZ)
    assert calls == [("get", "e1"), ("put", "e1", {"f_sched": ""})]
    calls.clear()
    schedule.push_to_kitsu(cfg, items, placed, TZ, every=True)
    assert calls == [("get", "e1"), ("get", "e2"), ("get", "e3")]


def test_budget_scales_with_length(defaults):
    ssc = {**defaults["schedule"], "stream_budget": {"segment": 10, "short": 8}, "budget_hours": 8}
    assert schedule.budget_for(ssc, 8.2) == {"segment": 10, "short": 8}
    assert schedule.budget_for(ssc, 5.5) == {"segment": 7, "short": 6}
    assert schedule.budget_for(ssc, 0.3) == {"segment": 1, "short": 1}
    assert schedule.budget_for(defaults["schedule"], 8) == {}
    ssc["stream_budget"] = {"segment": 6, "compilation": 0}
    assert schedule.budget_for(ssc, 5.5) == {"segment": 4, "compilation": 0}  # 0 = none, not 1


def test_budget_keeps_the_best(sc):
    sc = {**sc, "short_times": ["10:00", "15:00", "20:00"]}
    old = {"s/up": {"key": "s/up", "stream": "s", "kind": "short", "id": "s/up", "title": "",
                    "file": "", "publish_at": datetime(2026, 11, 3, 10, 0, tzinfo=TZ).isoformat(),
                    "source": "auto", "status": "uploaded"}}
    shorts = [item("s/up", "short", score=1, budget=3), item("s/low", "short", score=2, budget=3),
              item("s/mid", "short", score=5, budget=3), item("s/top", "short", score=9, budget=3)]
    placed, skipped, _ = plan(shorts, sc, old)
    assert set(placed) == {"s/up", "s/top", "s/mid"}       # the uploaded one counts first
    assert skipped == {"s/low": "over the stream's short budget (3)"}


def test_stale_items_drop_out(sc):
    soon = NOW + timedelta(days=1, hours=8)                  # Tue 17:00
    old = {"s/far": {"key": "s/far", "stream": "s", "kind": "segment", "id": "s/far", "title": "",
                     "file": "", "publish_at": datetime(2026, 11, 5, 16, 0, tzinfo=TZ).isoformat(),
                     "source": "auto", "status": "scheduled"}}
    items = [item("s/far", expires=soon), item("s/next", expires=soon),
             item("s/gone", expires=NOW - timedelta(days=1))]
    _, skipped, when = plan(items, sc, old)
    assert when == {"s/far": "Tue 16:00"}                  # its Thursday slot was past expiry
    assert skipped["s/next"].startswith("stale: no free segment slot by 11-03 17:00")
    assert skipped["s/gone"].startswith("stale:")


def test_compilation_skips_segments_that_wont_go(sc):
    sc = {**sc, "horizon_days": 5, "compilation_days": ["sat"]}
    items = [item("s/a", score=5, budget=1), item("s/b", score=1, budget=1),
             item("s/comp", "compilation", segment_keys=["s/a", "s/b"])]
    _, skipped, when = plan(items, sc)
    assert when["s/comp"] == "Sat 14:00"
    assert skipped == {"s/b": "over the stream's segment budget (1)"}


def test_a_budget_of_0_lets_only_a_pinned_one_go(sc):
    sc = {**sc, "horizon_days": 5, "compilation_days": ["sat"]}
    items = [item("s/a"), item("s/comp", "compilation", segment_keys=["s/a"], budget=0),
             item("t/comp", "compilation", segment_keys=[], budget=0, override_text="2026-11-07 14:00")]
    _, skipped, when = plan(items, sc)
    assert skipped == {"s/comp": "over the stream's compilation budget (0)"}
    assert when["t/comp"] == "Sat 14:00"


def test_a_pin_that_has_passed_still_goes_at_budget_0(sc):
    sc = {**sc, "horizon_days": 5, "compilation_days": ["sat"]}
    items = [item("s/comp", "compilation", segment_keys=[], budget=0, override_text="2026-11-01 14:00")]
    placed, skipped, when = plan(items, sc)
    assert skipped == {}
    assert when["s/comp"] == "Sat 14:00" and placed["s/comp"]["source"] == "auto"


def test_entry_files_are_stream_relative(tmp_path):
    # Entries from before 2026-11-05 hold the laptop's UNC path; every machine maps them onto
    # its own streams root by the part from the stream's folder on (#9).
    cfg = {"paths": {"streams": tmp_path}}
    old = {"stream": "kick-1", "file": r"\\192.168.0.155\docker\clipper\streams\kick-1\shorts\v01_x.mp4"}
    assert schedule.stream_file(old) == "kick-1/shorts/v01_x.mp4"
    assert schedule.stream_file({"stream": "kick-1", "file": "/data/streams/kick-1/clips/01.mp4"}) == "kick-1/clips/01.mp4"
    new = {"stream": "kick-1", "file": "kick-1/segments/s02_x.mp4"}
    assert schedule.stream_file(new) == new["file"]
    assert schedule.video(cfg, old) == tmp_path / "kick-1" / "shorts" / "v01_x.mp4"
    assert schedule.video(cfg, new) == tmp_path / "kick-1" / "segments" / "s02_x.mp4"
    # a path with no stream folder in it is left as it is
    assert schedule.video(cfg, {"stream": "kick-2", "file": "/elsewhere/a.mp4"}).as_posix() == "/elsewhere/a.mp4"


def test_previous_rewrites_old_paths(tmp_path):
    from clippa import jsonstate
    path = tmp_path / "schedule.json"
    jsonstate.write(path, {"entries": [{"key": "kick-1/v01", "stream": "kick-1", "status": "uploaded",
                                        "file": "//nas/streams/kick-1/shorts/v01.mp4"}]})
    old, _ = schedule.previous(path)
    assert old["kick-1/v01"]["file"] == "kick-1/shorts/v01.mp4"


def test_next_free_keeps_the_rules(sc):
    sc = {**sc, "segment_times": ["10:00", "16:00"], "min_gap_minutes": 90}
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=TZ)
    nxt = lambda taken, after=NOW: schedule.next_free("segment", taken, sc, TZ, after)
    assert nxt([]) == at(2, 10)                          # Monday's 10:00, an hour from NOW
    assert nxt([], at(2, 10)) == at(2, 16)               # strictly after `after`
    assert nxt([at(2, 10)]) == at(2, 16)                 # taken
    assert nxt([at(2, 9, 0)]) == at(2, 16)               # 10:00 is within 90 min of 9:00
    assert nxt([at(2, 10), at(2, 16)]) == at(3, 10)
    assert nxt([at(2, 12)], at(2, 9)) == at(2, 10)       # 2 h apart is fine
    assert schedule.next_free("segment", [at(2, 12)], {**sc, "max_per_day": 1}, TZ, NOW) == at(3, 10)
    assert schedule.next_free("short", [], {**sc, "short_days": []}, TZ, NOW) is None
    full = [at(d, h) for d in (2, 3, 4) for h in (10, 16)]
    assert nxt(full) is None                             # nothing in horizon_days (3)


def test_release_window(defaults, tmp_path):
    meta = {"started_at": "2026-11-01T18:00:00-08:00", "duration_s": 7200}
    sc = defaults["schedule"]
    end = datetime.fromisoformat("2026-11-01T20:00:00-08:00")
    earliest = end + timedelta(hours=sc["kick_first_hours"])
    assert schedule.release_window(defaults, tmp_path, meta) == (
        earliest, earliest + timedelta(days=sc["stale_days"]) if sc["stale_days"] else None)
    started = datetime.fromisoformat(meta["started_at"])
    defaults["preshow"]["publish"] = "asap"
    assert schedule.release_window(defaults, tmp_path, {**meta, "kind": "preshow"}) == (started, None)
    defaults["schedule"]["stale_days"] = 2
    assert schedule.release_window(defaults, tmp_path, meta)[1] == earliest + timedelta(days=2)


def test_a_pinned_item_is_never_stale():
    """An explicit Publish at is a decision; once passed it takes the next slot, it isn't dropped."""
    gone = datetime(2026, 11, 1, tzinfo=UTC)
    it = {"expires": gone, "override_text": ""}
    assert not schedule.current(it, gone + timedelta(days=1))
    assert schedule.current({**it, "override_text": "2026-11-01 20:00"}, gone + timedelta(days=1))


def test_fill_leaves_slots_inside_the_upload_lead_time():
    """Upload calls a slot within min_lead_minutes missed; the scheduler mustn't hand one out."""
    now = datetime(2026, 11, 3, 11, 50, tzinfo=UTC)
    sc = {"max_per_day": 10, "min_gap_minutes": 0}
    slots = [(now + timedelta(minutes=10), "short"), (now + timedelta(hours=2), "short")]
    placed = []

    class P:
        def __init__(self):
            self.taken = []

        def __contains__(self, key):
            return False

        def place(self, it, when, how):
            placed.append(when)
    item = {"earliest": now - timedelta(days=1), "key": "k"}
    schedule.fill(P(), {"short": [item]}, slots, ("short",), sc, now + timedelta(minutes=20))
    assert placed == [now + timedelta(hours=2)]


def bf(sc, **kw):
    return {**sc, "backfill": True, **kw}


GONE = NOW - timedelta(days=1)                               # its stream's window closed


def test_backfill_is_off_by_default(sc):
    _, skipped, when = plan([item("s/a", "short", expires=GONE, backfill_score=9)], sc)
    assert when == {} and skipped["s/a"].startswith("stale:")


def test_backfill_fills_free_slots_with_good_leftovers(sc):
    items = [item("s/good", "short", expires=GONE, backfill_score=7),
             item("s/meh", "short", expires=GONE, backfill_score=5),            # under the floor
             item("s/seg", expires=GONE, backfill_score=4),
             item("s/unscored", expires=GONE, backfill_score=None),
             item("o/old", "short", expires=GONE, backfill_score=9,
                  started=NOW - timedelta(days=60)),                          # past max age
             item("c/comp", "compilation", expires=GONE, segment_keys=[])]
    placed, skipped, when = plan(items, bf(sc))
    assert when == {"s/good": "Tue 10:00", "s/seg": "Tue 16:00"}
    assert {placed[k]["source"] for k in when} == {"backfill"}
    assert "s/good" not in skipped and "s/seg" not in skipped
    assert {"s/meh", "s/unscored", "o/old", "c/comp"} <= skipped.keys()


def test_backfill_takes_only_what_current_items_leave(sc):
    sc = bf(sc, horizon_days=1)                              # one Short slot: Tue 10:00
    items = [item("n/new", "short", expires=NOW + timedelta(days=3)),
             item("s/old", "short", expires=GONE, backfill_score=9)]
    _, skipped, when = plan(items, sc)
    assert when == {"n/new": "Tue 10:00"}
    _, rows = schedule.plan(items, [], {}, {}, sc, TZ, NOW, START, reshuffle=False)
    assert {r["key"]: r.get("backfill") for r in rows} == {"s/old": "no free slot"}
    assert skipped["s/old"].startswith("stale:")


def test_backfill_best_first_then_newest(sc):
    sc = bf(sc, short_times=["10:00", "15:00", "20:00"], horizon_days=1, mix_shows=False)
    items = [item("a/x", "short", expires=GONE, backfill_score=6, started=NOW - timedelta(days=9)),
             item("b/x", "short", expires=GONE, backfill_score=6, started=NOW - timedelta(days=3)),
             item("c/x", "short", expires=GONE, backfill_score=8, started=NOW - timedelta(days=20))]
    _, _, when = plan(items, sc)
    assert when == {"c/x": "Tue 10:00", "b/x": "Tue 15:00", "a/x": "Tue 20:00"}


def test_backfill_waits_for_an_over_budget_streams_window(sc):
    open_ = NOW + timedelta(days=2)
    items = [item("s/top", score=9, budget=1, expires=open_, backfill_score=9),
             item("s/over", score=1, budget=1, expires=open_, backfill_score=8),   # stream still current
             item("t/top", score=9, budget=1, backfill_score=9),
             item("t/over", score=1, budget=1, backfill_score=8)]                 # never goes stale
    _, skipped, when = plan(items, bf(sc))
    assert "t/over" in when and "s/over" not in when
    assert skipped["s/over"] == "over the stream's segment budget (1)"


def test_backfill_keeps_its_slot_on_a_rerun(sc):
    sc = bf(sc, short_times=["10:00", "15:00"])
    old = {"s/b": {"key": "s/b", "stream": "s", "kind": "short", "id": "s/b", "title": "", "file": "",
                   "publish_at": datetime(2026, 11, 4, 15, 0, tzinfo=TZ).isoformat(),
                   "source": "backfill", "status": "scheduled"}}
    placed, _, when = plan([item("s/b", "short", expires=GONE, backfill_score=7)], sc, old)
    assert when == {"s/b": "Wed 15:00"} and placed["s/b"]["source"] == "backfill"


@pytest.mark.parametrize("source, kept", [("auto", False), ("backfill", False), ("pinned", True)])
def test_an_earlier_slot_inside_a_longer_lead_is_given_up(sc, source, kept):
    """Its show's min_lead_minutes went up since: the upload calls the slot missed. A pin is a decision."""
    at = NOW + timedelta(hours=2)
    old = {"s/a": {"key": "s/a", "stream": "s", "kind": "short", "id": "s/a", "title": "", "file": "",
                   "publish_at": at.isoformat(), "source": source, "status": "scheduled"}}
    it = item("s/a", "short", lead=timedelta(hours=6), override_text="2026-11-03 10:00" if kept else "")
    p = schedule.Placed(old, {})
    schedule.keep_earlier(p, [it], [], {**sc, "min_gap_minutes": 0}, TZ, NOW, False)
    assert ("s/a" in p) is kept
    p = schedule.Placed(old, {})
    schedule.keep_earlier(p, [{**it, "lead": timedelta(hours=1)}], [], {**sc, "min_gap_minutes": 0}, TZ, NOW, False)
    assert "s/a" in p


@pytest.mark.parametrize("source, lead_h, at", [
    ("auto", 30, "Wed 14:00"),      # its segment moved to Tuesday 16:00, after it: the next one
    ("auto", 1, "Mon 17:00"),       # nothing moved
    ("pinned", 30, "Mon 17:00"),    # yours
])
def test_a_kept_compilation_moves_when_a_segment_moves_past_it(sc, source, lead_h, at):
    sc = {**sc, "horizon_days": 5, "compilation_days": ["mon", "wed"]}

    def was(key, kind, hour, source="auto"):
        return {"key": key, "stream": "s", "kind": kind, "id": key, "title": "", "file": "", "source": source,
                "publish_at": NOW.replace(hour=hour).isoformat(), "status": "scheduled"}
    old = {"s/a": was("s/a", "segment", 11), "s/comp": was("s/comp", "compilation", 17, source)}
    items = [item("s/a", lead=timedelta(hours=lead_h)),
             item("s/comp", "compilation", segment_keys=["s/a"],
                  override_text="2026-11-02 17:00" if source == "pinned" else "")]
    _, _, when = plan(items, sc, old)
    assert when["s/comp"] == at


def kept(key, kind, at):
    return {"key": key, "stream": "s", "kind": kind, "id": key, "title": "", "file": "", "source": "auto",
            "publish_at": at.isoformat(), "status": "scheduled"}


def test_a_kept_compilation_lets_go_before_its_segment_is_placed(sc):
    """It took the day its own segment needed, so the segment came after it and it had no slot left."""
    sc = {**sc, "horizon_days": 2, "max_per_day": 1, "compilation_days": ["tue", "wed"]}
    old = {"s/comp": kept("s/comp", "compilation", datetime(2026, 11, 3, 17, 0, tzinfo=TZ))}
    _, skipped, when = plan([item("s/a"), item("s/comp", "compilation", segment_keys=["s/a"])], sc, old)
    assert when["s/a"].startswith("Tue") and when["s/comp"].startswith("Wed") and not skipped


def test_a_kept_compilation_gets_its_slot_back_when_it_still_fits(sc):
    """Its segment got another slot, and an earlier compilation slot is free: it stays where it was."""
    sc = {**sc, "horizon_days": 5, "compilation_days": ["wed", "fri"]}
    at = datetime(2026, 11, 6, 15, 0, tzinfo=TZ)   # no slot of today's settings either
    _, skipped, when = plan([item("s/a"), item("s/comp", "compilation", segment_keys=["s/a"])], sc,
                            {"s/comp": kept("s/comp", "compilation", at)})
    assert when["s/a"] == "Tue 16:00" and when["s/comp"] == "Fri 15:00" and not skipped


def test_a_released_slot_is_only_for_the_compilations_own_segments(sc):
    """s/b finds no slot before it goes stale, so the compilation goes without it: its day is still its own,
    not a new Short's."""
    sc = {**sc, "horizon_days": 2, "max_per_day": 1, "segment_days": ["mon"], "compilation_days": ["tue", "wed"]}
    old = {"s/comp": kept("s/comp", "compilation", datetime(2026, 11, 3, 17, 0, tzinfo=TZ))}
    _, _, when = plan([item("s/b", expires=datetime(2026, 11, 4, 9, 0, tzinfo=TZ)), item("k/new", "short"),
                       item("s/comp", "compilation", segment_keys=["s/b"])], sc, old)
    assert when == {"s/comp": "Tue 17:00", "k/new": "Wed 10:00"}


def test_a_slot_the_compilation_cant_have_back_goes_to_others(sc):
    """Its segment is pinned a day later: a Short that can only go on Tuesday was left out, and Tuesday
    stayed empty."""
    sc = {**sc, "horizon_days": 3, "max_per_day": 1, "compilation_days": ["tue", "thu"]}
    old = {"s/comp": kept("s/comp", "compilation", datetime(2026, 11, 3, 17, 0, tzinfo=TZ))}
    short = lambda: item("k/tue", "short", expires=datetime(2026, 11, 4, 9, 0, tzinfo=TZ))
    comp = lambda: item("s/comp", "compilation", segment_keys=["s/a"])
    _, _, when = plan([item("s/a", override_text="2026-11-04 16:00"), short(), comp()], sc, old)
    assert when == {"s/a": "Wed 16:00", "k/tue": "Tue 10:00", "s/comp": "Thu 14:00"}
    # only known once its segment is placed, after Tuesday was passed over
    late = datetime(2026, 11, 4, 0, 0, tzinfo=TZ)
    _, _, when = plan([item("s/a", earliest=late), short(), comp()], sc, old)
    assert when == {"s/a": "Wed 16:00", "k/tue": "Tue 10:00", "s/comp": "Thu 14:00"}


def test_a_segment_in_its_compilations_slot_counts_once(sc):
    """The Tuesday slot the segment took still counted as the compilation's too, so the day looked full."""
    sc = {**sc, "horizon_days": 2, "max_per_day": 2, "segment_times": ["16:00", "19:00"],
          "compilation_days": ["wed"]}
    old = {"s/comp": kept("s/comp", "compilation", datetime(2026, 11, 3, 16, 0, tzinfo=TZ))}
    _, _, when = plan([item("s/a"), item("t/b"), item("s/comp", "compilation", segment_keys=["s/a"])], sc, old)
    assert when["s/a"] == "Tue 16:00" and when["t/b"] == "Tue 19:00"


def test_a_moved_compilation_still_goes_without_a_held_segment(sc):
    """It had its slot with s/held held or pending; s/a moving past it is no reason to drop it. A new one
    still waits for both."""
    sc = {**sc, "horizon_days": 5, "compilation_days": ["mon", "wed"]}
    old = {"s/a": kept("s/a", "segment", NOW.replace(hour=11)),
           "s/comp": kept("s/comp", "compilation", NOW.replace(hour=17))}
    items = lambda: [item("s/a", lead=timedelta(hours=30)),
                     item("s/comp", "compilation", segment_keys=["s/a", "s/held"])]
    _, _, when = plan(items(), sc, old)
    assert when["s/a"] == "Tue 16:00" and when["s/comp"] == "Wed 14:00"
    _, skipped, when = plan(items(), sc, {"s/a": old["s/a"]})
    assert "s/comp" not in when and skipped["s/comp"] == "a segment has no slot yet"


def test_number():
    assert schedule.number("6.5") == 6.5 and schedule.number(7) == 7.0
    assert schedule.number("") is None and schedule.number(None) is None and schedule.number("x") is None


def test_backfill_skips_a_segment_its_compilation_went_without(sc):
    sc = bf(sc, horizon_days=5, compilation_days=["sat"])
    items = [item("s/a", score=5, budget=1, backfill_score=8),
             item("s/b", score=1, budget=1, backfill_score=8),                 # over, never stale
             item("s/comp", "compilation", segment_keys=["s/a", "s/b"])]
    _, skipped, when = plan(items, sc)
    assert "s/comp" in when and "s/b" not in when
    assert skipped["s/b"] == "over the stream's segment budget (1)"


def test_an_uploaded_backfill_takes_no_budget_room(sc):
    old = {"s/bf": {"key": "s/bf", "stream": "s", "kind": "short", "id": "s/bf", "title": "", "file": "",
                    "publish_at": datetime(2026, 11, 1, 10, 0, tzinfo=TZ).isoformat(),
                    "source": "backfill", "status": "uploaded"}}
    items = [item("s/bf", "short", score=9, budget=1), item("s/new", "short", score=8, budget=1)]
    _, skipped, when = plan(items, bf(sc), old)
    assert "s/new" in when and "s/new" not in skipped


def test_backfill_skips_segments_of_an_uploaded_compilation_no_longer_approved(sc):
    old = {"s/comp": {"key": "s/comp", "stream": "s", "kind": "compilation", "id": "t", "title": "",
                      "file": "", "publish_at": datetime(2026, 11, 1, 14, 0, tzinfo=TZ).isoformat(),
                      "source": "auto", "status": "uploaded"}}
    _, _, when = plan([item("s/b", expires=GONE, backfill_score=8, compilations=["s/comp"])], bf(sc), old)
    assert "s/b" not in when


def test_backfill_keeps_the_kick_first_wait(sc):
    later = NOW + timedelta(days=2, hours=8)                 # Wed 17:00: not before then
    items = [item("s/top", score=9, budget=1, backfill_score=9),
             item("s/over", score=1, budget=1, backfill_score=8, earliest=later)]
    _, _, when = plan(items, bf(sc))
    assert when == {"s/top": "Tue 16:00", "s/over": "Thu 16:00"}


def test_backfill_keys_come_from_the_base_config(defaults):
    root = {**defaults, "schedule": {**defaults["schedule"], "backfill": False}}
    pinned = {**root, "schedule": {**root["schedule"], "backfill": True, "max_per_day": 3}, "_root": root}
    sc = schedule.schedule_config(pinned)
    assert sc["backfill"] is False and sc["max_per_day"] == 3


def test_backfill_never_shares_a_slot(sc):
    sc = bf(sc, min_gap_minutes=0, horizon_days=1)          # one Short slot: Tue 10:00
    items = [item("n/new", "short", expires=NOW + timedelta(days=3)),
             item("s/old", "short", expires=GONE, backfill_score=9)]
    _, _, when = plan(items, sc)
    assert when == {"n/new": "Tue 10:00"}


def test_a_waiting_backfill_entry_yields_its_slot():
    assert schedule.yields({"source": "backfill", "status": "scheduled"})
    assert not schedule.yields({"source": "backfill", "status": "uploaded"})
    assert not schedule.yields({"source": "auto", "status": "scheduled"})


def test_compilations_of():
    seg = {"compilations": [{"file": "a.mp4", "segments": ["s01", "s02"]}, {"file": "b.mp4", "segments": ["s02"]}]}
    assert schedule.compilations_of("k", seg) == {"s01": ["k/comp-a"], "s02": ["k/comp-a", "k/comp-b"]}


def test_backfill_skips_segments_of_a_compilation_that_may_still_go(sc):
    sc = bf(sc, compilation_days=["sat"])                    # no compilation slot Tue-Thu
    items = [item("s/a", score=5, budget=1, backfill_score=8),
             item("s/b", score=1, budget=1, backfill_score=8),
             item("s/comp", "compilation", segment_keys=["s/a", "s/b"])]
    _, _, when = plan(items, sc)
    assert "s/comp" not in when and "s/b" not in when


def test_one_slot_one_item_with_no_gap(sc):
    sc = {**sc, "min_gap_minutes": 0, "horizon_days": 1}
    items = [item("p/pin", "short", override_text="2026-11-03 10:00"), item("q/auto", "short")]
    _, _, when = plan(items, sc)
    assert when == {"p/pin": "Tue 10:00"}


def test_a_waiting_backfill_says_so(tmp_path):
    from clippa import actions, jsonstate
    path = tmp_path / "schedule.json"
    jsonstate.write(path, {"entries": [], "unscheduled": [
        {"key": "s/a", "reason": "stale: not out by 11-01 10:00"},
        {"key": "s/b", "reason": "stale: not out by 11-01 10:00", "backfill": "no free slot"}]})
    assert actions.schedule_dropped({"paths": {"schedule": path}}) == {
        "s/a": "stale: not out by 11-01 10:00",
        "s/b": f"stale: not out by 11-01 10:00; {schedule.BACKFILL_WAIT}"}


def test_a_compilation_blocked_for_good_doesnt_hold_its_segments(sc):
    sc = bf(sc, compilation_days=["sat"])
    items = [item("s/b", score=1, budget=0, backfill_score=8),                 # over, never stale
             item("s/comp", "compilation", segment_keys=["s/b", "s/x"])]
    for reason, goes in (("rejected", True), ("pending", False), ("hold", False)):
        placed, _ = schedule.plan([dict(it) for it in items], [{"key": "s/x", "reason": reason}], {}, {},
                                  sc, TZ, NOW, START, reshuffle=False)
        assert ("s/b" in placed) is goes, reason
    placed, _ = schedule.plan([dict(it) for it in items], [], {}, {}, sc, TZ, NOW, START, reshuffle=False)
    assert "s/b" in placed                                                     # s/x gone from review


def test_a_compilation_missing_a_segment_from_review_holds_none(sc):
    sc = bf(sc, compilation_days=["sat"])
    items = [item("s/b", score=1, budget=0, backfill_score=8),
             item("s/comp", "compilation", segment_keys=["s/b"], segments_gone=True)]
    _, _, when = plan(items, sc)
    assert "s/b" in when

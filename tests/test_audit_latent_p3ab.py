"""Latent fixes from the 2026-12-13 audit, part 3 (verdicts part03-a and part03-b, REAL-LATENT)."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from clippa import (
    jsonstate,
    repairs,
    retake,
    review,
    review_auto,
    schedule,
    segments,
    segscore,
    shorts,
    streams,
    tiktok,
    transcribe,
)
from clippa.errors import ClipperError

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=TZ)        # a Monday
EVERY_DAY = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def item(key, kind="segment", **kw):
    return {"key": key, "stream": key.split("/")[0], "show": "kino", "kind": kind, "id": key,
            "file": f"{key}.mp4", "title": key, "score": 0, "stream_start": NOW - timedelta(days=2),
            "earliest": NOW - timedelta(days=2), "override_text": "", "asap": False, "priority": False, **kw}


# ---------- schedule ----------

def test_a_pinned_date_needs_no_times_of_its_kind(defaults):   # 41
    sc = {**defaults["schedule"], "segment_times": []}
    p = schedule.Placed({}, {})
    it = item("s/a", override_text="2026-11-05")
    schedule.place_pinned(p, [it], [], sc, TZ, NOW)
    assert p.entries["s/a"]["publish_at"].startswith("2026-11-05T12:00")


def test_a_start_still_ahead_is_kept_with_stale_days(defaults):   # 42
    sc = {**defaults["schedule"], "start": "2026-11-05", "stale_days": 4, "horizon_days": 10,
          "segment_days": EVERY_DAY, "segment_times": ["16:00"], "max_per_day": 9, "min_gap_minutes": 0}
    placed, _ = schedule.plan([item("s/a", budget=None)], [], {}, {}, sc, TZ, NOW,
                              schedule.first_day(sc, NOW), reshuffle=False)
    assert placed["s/a"]["publish_at"].startswith("2026-11-05T16:00")


def test_a_start_that_has_passed_counts_from_today():   # 43
    assert schedule.first_day({"start": "2026-01-01"}, NOW) == NOW.date()
    assert schedule.first_day({"start": "2026-11-09"}, NOW) == date(2026, 11, 9)
    assert schedule.first_day({"start": ""}, NOW) == NOW.date() + timedelta(days=1)


def test_a_compilation_waits_for_a_segment_that_may_still_get_a_slot():   # 45
    seg = item("s/a", expires=NOW + timedelta(days=10))
    comp = item("s/comp", "compilation", segment_keys=["s/a"])
    queue = {"segment": [seg], "compilation": [comp]}
    skipped = []
    schedule.after_segments(schedule.Placed({}, {}), [seg, comp], queue, skipped, NOW, NOW + timedelta(days=5))
    assert queue["compilation"] == [] and skipped == [{"key": "s/comp", "reason": "a segment has no slot yet"}]
    queue = {"segment": [seg], "compilation": [comp]}   # going stale inside the slots looked at: let go
    schedule.after_segments(schedule.Placed({}, {}), [seg, comp], queue, [], NOW, NOW + timedelta(days=21))
    assert queue["compilation"] == [comp]


def test_a_segment_stale_already_doesnt_block_its_compilation():   # 46
    seg = item("s/a", expires=NOW - timedelta(days=1))   # queues() left it out: not in the queue
    comp = item("s/comp", "compilation", segment_keys=["s/a"])
    queue = {"segment": [], "compilation": [comp]}
    schedule.after_segments(schedule.Placed({}, {}), [seg, comp], queue, [], NOW, NOW + timedelta(days=5))
    assert queue["compilation"] == [comp]


# ---------- review / auto-approve ----------

def test_a_new_revision_takes_a_persons_approval_back_in_review_json(tmp_path):   # 1
    jsonstate.write(tmp_path / "review.json", {"v01": {"decision": "approved", "status": "done"}})
    review_auto.republished(tmp_path, "v01")
    assert jsonstate.read(tmp_path / "review.json")["v01"] == {"decision": "pending", "status": "wfa"}


def auto_cfg(defaults):
    defaults["review"].update(auto_approve=True, auto_min_short=6, auto_grace_minutes=0)
    return defaults


def test_a_cut_kitsu_refused_waits_for_a_person(defaults):   # 3
    cfg = auto_cfg(defaults)
    st = {"kind": "short", "fields": {"Score": "8"}, "published_at": "2026-11-01T00:00:00+00:00",
          "preview_mtime": 1.0}
    args = ({"decision": "pending"}, {"sig": "x", "findings": []}, {}, False, datetime.now(UTC))
    assert review_auto.verdict(cfg, "stream", "v01", st, *args).state == "due"
    v = review_auto.verdict(cfg, "stream", "v01", {**st, "over_mtime": 2.0}, *args)
    assert v.state == "person" and "max_upload_mb" in v.why


def test_an_edit_under_clippas_own_hold_is_remembered():   # 51
    st = {"fields": {"Hold": "true"}}
    v = review_auto.held_or_edited("v01", st, {"fields": {"Hold": "true"}, "edited": ["YouTube title"]})
    assert v.lasting and v.why.startswith("edited in Kitsu")
    v = review_auto.held_or_edited("v01", st, {"fields": {"Hold": "true"}})
    assert not v.lasting and v.why == "held for other voices"


def test_a_reviewer_edit_a_draft_matches_isnt_taken_for_ours():   # 54
    kept = review.proposals_to_keep({"YouTube title": "V"}, {"YouTube title": "P0"}, set())
    assert kept == {"YouTube title": "P0"}   # the column shows the person's V: not ours
    assert review.proposals_to_keep({"YouTube title": "P1"}, {"YouTube title": "P0"},
                                    {"YouTube title"}) == {"YouTube title": "P1"}
    assert review.proposals_to_keep({"Topic": "x"}, {}, set()) == {"Topic": "x"}   # nothing earlier
    assert review.proposals_to_keep({"YouTube title": "V", "Hold": "true"}, {"YouTube title": "P0"}, set(),
                                    {"Hold"}) == {"YouTube title": "V"}   # not a column: as proposed


def segment_stream(tmp_path, score_record):
    sdir = tmp_path / "kick-1"
    (sdir / "segments").mkdir(parents=True)
    segs = [{"id": "s01", "cut": True, "start_s": 0.0, "end_s": 600.0},
            {"id": "s02", "cut": True, "start_s": 600.0, "end_s": 1200.0, "score": 7}]
    jsonstate.write(sdir / "segments.json", {"segments": segs, "compilations": [], **score_record})
    for s in segs:
        side = {"id": s["id"], "title": s["id"], "description": "d", "topic": "Jer", "source_share": "none",
                "start_s": s["start_s"], "end_s": s["end_s"], "score": 9, "file": f"{s['id']}_x.mp4"}
        jsonstate.write(sdir / "segments" / f"{s['id']}_x.json", side)
        (sdir / "segments" / f"{s['id']}_x.mp4").write_bytes(b"v")
    (sdir / "compilations").mkdir()
    jsonstate.write(sdir / "compilations" / "jer.json", {"topic": "Jer", "title": "Jer", "description": "",
                                                          "duration_s": 1200, "segments": ["s01", "s02"]})
    (sdir / "compilations" / "jer.mp4").write_bytes(b"v")
    return sdir


def test_a_segment_the_score_run_left_out_has_no_score(defaults, tmp_path):   # 53, 52
    sdir = segment_stream(tmp_path, {"score": {"ids": ["s01", "s02"]}})
    got = {it["key"].split("_")[0]: it["fields"].get("Score")
           for it in review.items(sdir, ["segments", "compilations"], defaults)}
    assert got["s01"] == "" and got["s02"] == 7   # not the sidecar's old 9
    assert got["comp-jer"] == 7                   # its best segment's score
    sdir = segment_stream(tmp_path / "old", {})   # no score run: the sidecar's, as before
    got = {it["key"].split("_")[0]: it["fields"].get("Score") for it in review.items(sdir, ["segments"], defaults)}
    assert got["s01"] == 9


# ---------- TikTok ----------

def tiktok_cfg(defaults, tmp_path, entries, unscheduled=()):
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    jsonstate.write(defaults["paths"]["schedule"], {"entries": entries, "unscheduled": list(unscheduled)})
    defaults["tiktok"]["max_per_24h"] = 2
    return defaults


def test_tiktok_status_shows_a_row_without_a_title(defaults, tmp_path, capsys):   # 12
    cfg = tiktok_cfg(defaults, tmp_path, [], [{"key": "kick-1/v01_t1", "platforms": {"tiktok": {
        "status": "posted", "sent_at": "2026-11-01T00:00:00+00:00"}}}])
    tiktok.status(cfg, check=False)
    assert "kick-1/v01_t1" in capsys.readouterr().out


def test_a_tiktok_send_is_claimed_once(defaults, tmp_path):   # 13
    cfg = tiktok_cfg(defaults, tmp_path, [{"key": "kick-1/v01_t1"}, {"key": "kick-1/v02_t2"},
                                          {"key": "kick-1/v03_t3"}])
    assert tiktok.claim(cfg, "kick-1/v01_t1", False) == ("", {})
    assert tiktok.claim(cfg, "kick-1/v01_t1", False)[0] == "being sent by another run"
    assert tiktok.claim(cfg, "kick-1/v02_t2", False)[0] == ""
    assert tiktok.claim(cfg, "kick-1/v03_t3", False)[0].startswith("not sent, 2 drafts")   # the allowance
    with jsonstate.update(cfg["paths"]["schedule"]) as sched:   # a run that died mid-upload: a hand check, then --resend
        sched["entries"][0]["platforms"]["tiktok"]["claimed_at"] = "2026-01-01T00:00:00+00:00"
        sched["entries"][1]["platforms"]["tiktok"]["claimed_at"] = "2026-01-01T00:00:00+00:00"
        sched["entries"][1]["platforms"]["tiktok"]["sent_at"] = "2026-01-01T00:00:00+00:00"
    assert "TikTok inbox" in tiktok.claim(cfg, "kick-1/v01_t1", False)[0]
    assert tiktok.claim(cfg, "kick-1/v01_t1", True)[0] == ""


def test_a_failed_tiktok_upload_gives_the_claim_back(defaults, tmp_path, monkeypatch):   # 13
    cfg = tiktok_cfg(defaults, tmp_path, [{"key": "kick-1/v01_t1", "kind": "short", "stream": "kick-1",
                                           "file": "kick-1/shorts/v01_t1.mp4", "title": "x"}])
    defaults["paths"]["streams"] = tmp_path
    (tmp_path / "kick-1" / "shorts").mkdir(parents=True)
    (tmp_path / "kick-1" / "shorts" / "v01_t1.mp4").write_bytes(b"v")
    monkeypatch.setattr(tiktok, "whoami", lambda cfg: "me")
    monkeypatch.setattr(tiktok, "caption", lambda e, cfg: "a caption")
    monkeypatch.setattr(tiktok.media, "duration", lambda p: 30.0)

    def upload(paths, video):
        raise ClipperError("TikTok said no")
    monkeypatch.setattr(tiktok, "upload_file", upload)
    with pytest.raises(ClipperError):
        tiktok.send(cfg, ["kick-1/v01_t1", "v01_t1"], stream="kick-1")
    assert "platforms" not in jsonstate.read(cfg["paths"]["schedule"])["entries"][0]


# ---------- retake ----------

def test_a_music_change_syncs_the_videos_it_re_cut(defaults, tmp_path, monkeypatch):   # 19
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "review_state.json", {"s01_x": {"kind": "segment", "revision": 2}})
    synced = []
    monkeypatch.setattr(review, "sync", lambda d, c, keys=None, quiet=False: synced.append(keys))
    monkeypatch.setattr(retake, "_mark", lambda *a, **k: None)
    defaults["discord"]["enabled"] = False
    retake.publish_retake(defaults, sdir, "s01_x", {"applied": ["x"], "kitsu": "done", "comment_id": "n1",
                                                    "videos": ["s01_x", "comp-jer"], "plan": {"music": [1]}})
    assert synced == [["s01_x", "comp-jer"]]


def test_a_pick_id_a_rescore_gave_another_moment_is_refused():   # 25
    data = {"pass_a": [{"id": "t12", "in_s": 1.0, "out_s": 2.0}],
            "pass_b": {"picks": [{"id": "t12", "n": 7}], "numbers": {"retired:t12": 3}}}
    with pytest.raises(ClipperError, match="current picks"):
        retake.pick_record(data, {"id": "t12", "file": "clips/03_t12_x.mp4"})
    assert retake.pick_record(data, {"id": "t12", "file": "clips/07_t12_x.mp4"})["in_s"] == 1.0


def test_a_shorts_clip_is_the_one_it_was_cut_from(tmp_path):   # 26
    jsonstate.write(tmp_path / "review_state.json", {"c03_t12": {"kind": "pick", "id": "t12"},
                                                     "c07_t12": {"kind": "pick", "id": "t12"}})
    st = {"kind": "short", "id": "t12", "file": "shorts/v07_t12.mp4"}
    assert retake.clip_of(tmp_path, st) == "c07_t12"
    jsonstate.write(tmp_path / "shorts.json", {"v07_t12": {"clip": "03_t12_x.mp4"}})
    assert retake.clip_of(tmp_path, st) == "c03_t12"


def test_apply_is_refused_after_a_failed_replan(defaults, tmp_path):   # 29
    jsonstate.write(tmp_path / "retakes.json", {"c03_t12": [{"comment_id": "n1", "result": "proposed",
                                                             "plan": {"trim": {"start_s": 1, "end_s": 9}},
                                                             "replan_failed": True}]})
    with pytest.raises(ClipperError, match="couldn't be made again"):
        retake.answer(defaults, tmp_path, "c03_t12", "apply", "me")


def test_legacy_note_ids_are_handled_per_item(tmp_path):   # 71
    done = retake.handled_notes({"c03_t12": [{"comment_id": "text:abc", "reply_ids": ["k1"]}]})
    assert retake.handled_id("c03_t12", "text:abc") in done
    assert retake.handled_id("v01_t12", "text:abc") not in done   # the same words on another item
    assert retake.handled_id("v01_t12", "k1") in done             # a Kitsu id is one note anywhere


def test_an_explicit_retake_of_a_handled_note_is_refused(tmp_path):   # 72
    jsonstate.write(tmp_path / "retakes.json", {"c03_t12": [{"comment_id": "k9"}]})
    it = SimpleNamespace(key="c03_t12", stream_dir=tmp_path, ref="kick-1/c03")
    with pytest.raises(ClipperError, match="handled already"):
        retake.refuse_handled(it, "k9")
    retake.refuse_handled(it, "k10")


def test_a_tightened_shorts_lengths_leave_its_pauses_out(tmp_path):   # 69
    (tmp_path / "shorts").mkdir()
    jsonstate.write(tmp_path / "shorts" / "v01_t1.json",
                    {"in_s": 100.0, "tightened": {"pauses": [{"from": 10.0, "to": 12.0}]}})
    st = {"kind": "short", "file": "shorts/v01_t1.mp4"}
    (now, after), k = retake.trim_lengths(tmp_path, st, (100.0, 130.0), (105.0, 130.0))
    assert (now, after, k) == (28.0, 23.0, None)
    (_, after), _ = retake.trim_lengths(tmp_path, st, (100.0, 130.0), (111.0, 130.0))
    assert after == 18.0   # only the second of the pause that's left inside


def test_preview_pieces_stay_inside_a_short_window():   # 70
    spans = retake.preview_spans((100.0, 104.0), (101.0, 103.0), 6)
    assert spans[:2] == [(100.0, 4.0, "BEFORE - how it starts now"), (101.0, 2.0, "AFTER - how it would start")]
    assert spans[2:] == [(100.0, 4.0, "BEFORE - how it ends now"), (101.0, 2.0, "AFTER - how it would end")]
    assert retake.preview_pieces((100.0, 160.0), (100.0, 150.0), 6) == [
        (154.0, "BEFORE - how it ends now"), (144.0, "AFTER - how it would end")]


# ---------- streams prune ----------

def prune_stream(defaults, tmp_path, retakes=None):
    defaults["paths"]["streams"] = tmp_path
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    jsonstate.write(sdir / "meta.json", {"started_at": "2026-01-01T00:00:00+00:00", "duration_s": 3600})
    jsonstate.write(sdir / "review_state.json", {"s01_x": {"kind": "segment", "file": "segments/s01_x.mp4"}})
    jsonstate.write(sdir / "review.json", {"s01_x": {"decision": "approved"}})
    if retakes:
        jsonstate.write(sdir / "retakes.json", retakes)
    return sdir


def test_prune_keeps_the_source_a_queued_music_fix_needs(defaults, tmp_path):   # 4
    sdir = prune_stream(defaults, tmp_path, {"s01_x": [{"comment_id": "m1", "plan": {"music": [1]},
                                                        "items": ["s01_x"], "result": "queued", "at": "x"}]})
    c = streams.check(defaults, sdir, {}, 30)
    assert not c["ok"] and c["why"] == "1 waiting on a music fix"


def test_prune_keeps_a_scheduled_compilation_without_a_review_row(defaults, tmp_path):   # 32
    sdir = prune_stream(defaults, tmp_path)
    assert streams.check(defaults, sdir, {}, 30)["ok"]
    entries = {"kick-1/comp-jer": {"key": "kick-1/comp-jer", "stream": "kick-1", "status": "scheduled"}}
    c = streams.check(defaults, sdir, entries, 30)
    assert not c["ok"] and c["why"] == "1 scheduled, not uploaded"
    entries["kick-1/comp-jer"]["status"] = "uploaded"
    assert streams.check(defaults, sdir, entries, 30)["ok"]


# ---------- transcribe, segments, scoring ----------

def test_two_decodes_get_their_own_temps(tmp_path):   # 21
    a, b = transcribe.decode_tmp(tmp_path / "audio.wav"), transcribe.decode_tmp(tmp_path / "audio.wav")
    assert a != b and a.name.startswith("audio.") and a.name.endswith(".tmp.wav")


def test_a_word_with_no_probability_is_written(tmp_path, defaults):   # 36
    segs = [{"start": 0.0, "end": 1.0, "text": "hi", "words": [{"word": "hi", "start": 0.0, "end": 1.0, "score": None}]}]
    transcribe.write(tmp_path, {**defaults["transcribe"], "backend": "mlx"}, segs, 1.0, 0.0)
    assert '"score": null' in (tmp_path / "words.jsonl").read_text(encoding="utf-8")


def test_no_words_is_a_clear_error(tmp_path):   # 35
    (tmp_path / "words.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(ClipperError, match="no words"):
        segments.words_or_raise(tmp_path)


class CompLLM:
    cost = 0.0

    def json_call(self, *a, **k):
        return {"title": "t", "description": "d"}, {}


def test_two_topics_with_one_slug_get_their_own_files(defaults):   # 84
    segs = [{"id": f"s0{i}", "cut": True, "topic": t, "title": "x", "description": "", "duration_s": 600}
            for i, t in enumerate(["Jer!", "Jer!", "jer", "jer"], 1)]
    got = segments.compilations({"segments": segs}, defaults, CompLLM(), SimpleNamespace(get=lambda n: ""))
    assert [c["file"] for c in got] == ["jer.mp4", "jer-2.mp4"]
    again = segments.compilations({"segments": segs, "compilations": got}, defaults, CompLLM(),
                                  SimpleNamespace(get=lambda n: ""))
    assert [c["file"] for c in again] == ["jer.mp4", "jer-2.mp4"]   # kept as they were


def test_a_segments_rerun_keeps_a_retakes_points():   # 85
    data = {"segments": [{"id": "s01", "start_s": 10.0, "end_s": 70.0, "duration_s": 60.0, "cut": True}],
            "compilations": [{"file": "jer.mp4", "segments": ["s01"]}]}
    now = {"segments": [{"id": "s01", "start_s": 12.0, "end_s": 70.0, "duration_s": 58.0,
                         "orig_start_s": 10.0, "orig_end_s": 70.0}],
           "compilations": [{"file": "jer.mp4", "parts_override": {"s01": [10.0, 70.0]}}]}
    segments.keep_retake_edits(data, now)
    assert data["segments"][0] == {"id": "s01", "start_s": 12.0, "end_s": 70.0, "duration_s": 58.0, "cut": True,
                                   "orig_start_s": 10.0, "orig_end_s": 70.0}
    assert data["compilations"][0]["parts_override"] == {"s01": [10.0, 70.0]}


def test_a_shrunken_cut_set_is_scored_again(defaults, tmp_path, monkeypatch):   # 83
    asked = []
    monkeypatch.setattr(segscore.lift, "rows", lambda cfg, heat: [])
    monkeypatch.setattr(segscore, "score", lambda sdir, cfg, segs, *a: asked.append([s["id"] for s in segs])
                        or {s["id"]: {"score": 5, "why": "w"} for s in segs})
    data = {"segments": [{"id": "s01", "cut": True, "score": 6}, {"id": "s02", "cut": True, "score": 7}],
            "score": {"ids": ["s01", "s02", "s03"]}}
    assert segscore.score_stream(tmp_path, defaults, data, SimpleNamespace(cost=0.0)) == 2
    assert asked == [["s01", "s02"]]
    assert segscore.score_stream(tmp_path, defaults, data, SimpleNamespace(cost=0.0)) == 0   # covered now
    old = {"segments": [{"id": "s01", "cut": True, "score": 6}], "score": {"model": "x"}}   # no ids: as before
    assert segscore.score_stream(tmp_path, defaults, old, SimpleNamespace(cost=0.0)) == 0


# ---------- Shorts ----------

def test_uneven_free_panels_add_up(defaults):   # 67
    heights = shorts.panel_heights({"panels": [{"h": 1001}, {}, {}]}, 1920)
    assert sum(heights) == 1920 and all(h % 2 == 0 for h in heights[:-1])


def test_a_saved_scene_with_a_removed_layout_is_labelled_again():   # 66
    layouts = {"cams": {"panels": []}, "wide": {"panels": []}}
    prev = {"in_s": 1.0, "out_s": 9.0, "scenes": [[0.0, 8.0, "gone"]]}
    assert shorts.choose_layout(None, {}, prev, layouts, 1.0, 9.0, False) == (None, "")
    prev["scenes"] = [[0.0, 8.0, "cams"]]
    assert shorts.choose_layout(None, {}, prev, layouts, 1.0, 9.0, False)[0] == [[0.0, 8.0, "cams"]]


def test_a_changed_encode_setting_renders_the_short_again(defaults):   # 61
    sc = dict(defaults["shorts"])
    layouts = {"cams": {"panels": []}}
    base = shorts.short_signature(sc, "libx264", 1.0, 9.0, [[0.0, 8.0, "cams"]], layouts)
    assert shorts.short_signature(dict(sc), "libx264", 1.0, 9.0, [[0.0, 8.0, "cams"]], layouts) == base
    for k, v in (("crf", 23), ("fade_out_s", 0.5), ("lra", 7)):
        assert shorts.short_signature({**sc, k: v}, "libx264", 1.0, 9.0, [[0.0, 8.0, "cams"]], layouts) != base


# ---------- repairs ----------

def test_the_repair_cap_is_checked_under_the_ledger_lock(defaults, tmp_path):   # 76
    defaults["paths"]["streams"] = tmp_path
    now = datetime.now(UTC)
    e = {"at": now.isoformat(timespec="seconds"), "key": "run:kick-1", "kind": "retry", "did": True, "ok": False,
         "text": "being repaired"}
    assert repairs._reserve(defaults, e, 1, now)
    assert not repairs._reserve(defaults, dict(e), 1, now)   # a run alongside sees the first one's
    repairs._settle(defaults, e, {**e, "ok": True, "text": "done"})
    assert repairs.ledger(defaults) == [{**e, "ok": True, "text": "done"}]


def test_a_retry_is_not_given_for_a_newer_failure(defaults, tmp_path):   # 77
    jsonstate.write(tmp_path / "run.json", {"status": "failed", "attempts": 3, "error": "429 rate limit",
                                            "updated": "2026-11-02T10:00:00+00:00"})
    with pytest.raises(ClipperError, match="failed again"):
        repairs._give_back(defaults, tmp_path, ("timed out", "2026-11-02T09:00:00+00:00"))
    assert repairs._give_back(defaults, tmp_path, ("429 rate limit", "2026-11-02T10:00:00+00:00"))
    assert jsonstate.read(tmp_path / "run.json")["attempts"] == 2


def test_the_ledger_keeps_recent_repairs_past_its_size(monkeypatch):   # 78
    monkeypatch.setattr(repairs, "KEEP", 2)
    now = datetime.now(UTC)
    fix = {"at": (now - timedelta(days=1)).isoformat(), "key": "a", "did": True}
    would = [{"at": now.isoformat(), "key": f"w{i}", "did": False} for i in range(3)]
    assert repairs._trim([fix, *would], now) == [fix, would[2]]

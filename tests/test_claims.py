"""YouTube claims on the uploads (clippa/claims.py, #396 step 2): import, release, todo, digest."""
import json
from datetime import UTC, datetime

import pytest

from clippa import catalog, claims, jsonstate
from clippa.errors import ClipperError

FREE_BIRD = {"type": "AUDIO", "title": "Free Bird (Edit)", "artist": "Lynyrd Skynyrd", "label": "Geffen*",
             "start": 2625, "dur": 42, "policy": "MONETIZE"}
KASHMIR = {"type": "AUDIO", "title": "Kashmir", "artist": "Led Zeppelin", "label": "", "start": 295,
           "dur": 240, "policy": "BLOCK"}
HELLRAISER = {"type": "AUDIOVISUAL", "title": "Hellraiser III", "artist": "", "label": "", "start": 662,
              "dur": 117, "policy": "MONETIZE"}


@pytest.fixture
def cfg(defaults, tmp_path):
    defaults["paths"]["schedule"], defaults["paths"]["claims"] = tmp_path / "schedule.json", tmp_path / "claims"
    jsonstate.write(defaults["paths"]["schedule"], {"entries": [
        {"key": "kick-1/s10_quartering", "stream": "kick-1", "kind": "segment", "title": "KINO | The Quartering",
         "video_id": "vidA"},
        {"key": "kick-2/s02_h3", "stream": "kick-2", "kind": "segment", "title": "404 | H3", "video_id": "vidB"},
        {"key": "kick-3/s16_hellraiser", "stream": "kick-3", "kind": "segment", "title": "CHUD | Hellraiser",
         "video_id": "vidC"}]})
    return defaults


def studio_file(tmp_path, videos, name="studio.json"):
    p = tmp_path / "in" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(videos), encoding="utf-8")
    return p


def test_import_fills_items_from_the_schedule_and_keeps_a_copy(cfg, tmp_path):
    f = studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None},
                               {"video_id": "vidZ", "claims": [], "err": None}])
    res = claims.import_file(cfg, f)
    assert res["videos"] == 2 and res["claims"] == 1 and len(res["new"]) == 1
    assert res["unknown"] == ["vidZ"]
    store = jsonstate.load(claims.store_path(cfg))
    a = store["videos"]["vidA"]
    assert a["key"] == "kick-1/s10_quartering" and a["kind"] == "segment"
    assert a["claims"][0]["title"] == "Free Bird (Edit)" and a["claims"][0]["first_seen"]
    assert store["imports"][-1]["new"] == 1
    assert [p.name for p in claims.folder(cfg).iterdir() if p.name.startswith("studio_")]


def test_importing_the_same_file_again_changes_nothing(cfg, tmp_path):
    f = studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}])
    claims.import_file(cfg, f)
    again = claims.import_file(cfg, f)
    assert again["new"] == [] and again["released"] == []
    assert len(jsonstate.load(claims.store_path(cfg))["videos"]["vidA"]["claims"]) == 1


def test_a_claim_gone_from_a_video_is_released_and_one_unread_is_kept(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None},
                                                   {"video_id": "vidB", "claims": [KASHMIR], "err": None}]))
    # Erase song on vidA; Studio can't read vidB this time; vidC isn't in this file at all.
    res = claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": None},
                                                         {"video_id": "vidB", "claims": [], "err": "ERR 404"}],
                                              "later.json"))
    assert [c["title"] for _, c in res["released"]] == ["Free Bird (Edit)"]
    assert res["errors"] == [("vidB", "ERR 404")]
    rows = claims.todo(cfg)
    assert [r["video_id"] for r in rows] == ["vidB"]   # Kashmir still stands
    # ...and a claim that comes back counts as new again.
    res = claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}],
                                              "again.json"))
    assert len(res["new"]) == 1 and "released_at" not in res["new"][0][1]


def test_a_longer_match_of_the_same_claim_is_the_same_claim(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}]))
    res = claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [{**FREE_BIRD, "dur": 60}],
                                                          "err": None}], "b.json"))
    assert res["new"] == [] and res["released"] == []
    assert jsonstate.load(claims.store_path(cfg))["videos"]["vidA"]["claims"][0]["dur"] == 60


def test_todo_puts_blocked_first_then_most_claims(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [
        {"video_id": "vidA", "claims": [FREE_BIRD], "err": None},
        {"video_id": "vidC", "claims": [HELLRAISER, {**FREE_BIRD, "start": 10}], "err": None},
        {"video_id": "vidB", "claims": [KASHMIR], "err": None}]))
    rows = claims.todo(cfg)
    assert [r["video_id"] for r in rows] == ["vidB", "vidC", "vidA"]
    assert rows[0]["blocked"] and rows[0]["studio"] == "https://studio.youtube.com/video/vidB/copyright"
    assert [c["start"] for c in rows[1]["claims"]] == [10, 662]   # in time order
    assert [r["video_id"] for r in claims.todo(cfg, "clip")] == ["vidC"]
    text = claims.todo_report(rows, show=1)
    assert text.startswith("3 uploads claimed, 1 blocked somewhere\nBLOCKED kick-2/s02_h3: 404 | H3")
    assert '4:55–8:55 "Kashmir", Led Zeppelin (music, BLOCK)' in text and text.endswith("+2 more: clippa claims todo")


def test_csv_with_minutes_and_a_video_with_no_claims(cfg, tmp_path):
    p = tmp_path / "claims.csv"
    p.write_text("video_id,type,title,artist,label,start,dur,policy\n"
                 "vidA,AUDIO,Free Bird (Edit),Lynyrd Skynyrd,Geffen*,43:45,0:42,monetize\n"
                 "vidB,,,,,,,\n", encoding="utf-8")
    videos = claims.read_file(p)
    assert videos[0]["claims"][0]["start"] == 2625 and videos[0]["claims"][0]["dur"] == 42
    assert videos[0]["claims"][0]["policy"] == "MONETIZE"
    assert videos[1] == {"video_id": "vidB", "claims": [], "err": None}


def test_bad_files_are_one_line_errors(cfg, tmp_path):
    with pytest.raises(ClipperError, match="no claims file"):
        claims.read_file(tmp_path / "missing.json")
    with pytest.raises(ClipperError, match="entry 1 has no video_id"):
        claims.read_file(studio_file(tmp_path, [{"claims": []}]))
    with pytest.raises(ClipperError, match="not a time"):
        claims.read_file(studio_file(tmp_path, [{"video_id": "x", "claims": [{**FREE_BIRD, "start": "soon"}]}]))
    with pytest.raises(ClipperError, match="claims should be a list"):
        claims.read_file(studio_file(tmp_path, [{"video_id": "x", "claims": "Free Bird"}]))
    bad = tmp_path / "bad.csv"
    bad.write_text("id,title\nx,y\n", encoding="utf-8")
    with pytest.raises(ClipperError, match="header needs"):
        claims.read_file(bad)


def test_kinds_and_description():
    assert claims.kind(FREE_BIRD) == "music" and claims.kind(HELLRAISER) == "clip"
    assert claims.kind({"type": "VISUAL"}) == "clip"
    assert claims.describe({**FREE_BIRD, "title": "", "artist": ""}).startswith(
        "43:45–44:27 unnamed (composition or publisher)")


def test_digest_lists_new_claims_and_the_count_still_claimed(cfg, tmp_path):
    # The first import is the baseline: its claims were there already, so they aren't news.
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidC", "claims": [HELLRAISER], "err": None}]))
    assert claims.digest_lines(cfg, datetime.now(UTC)) == ["Uploads still claimed: 1: clippa claims todo"]
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None},
                                                   {"video_id": "vidB", "claims": [KASHMIR], "err": None}], "b.json"))
    lines = claims.digest_lines(cfg, datetime.now(UTC), show=1)
    assert lines[0] == "New claims on uploads: 2" and lines[2] == "  +1 more"
    assert lines[-1] == "Uploads still claimed: 3 (1 blocked): clippa claims todo"
    later = datetime(2099, 1, 1, tzinfo=UTC)   # nothing new by then; the count stays
    assert claims.digest_lines(cfg, later) == ["Uploads still claimed: 3 (1 blocked): clippa claims todo"]
    cfg["music"]["claims_from"] = "off"
    assert claims.digest_lines(cfg, datetime.now(UTC)) == []


def test_a_claim_back_after_its_release_is_news_again(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}]))
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": None}], "b.json"))
    assert claims.new_since(cfg, datetime(2000, 1, 1, tzinfo=UTC)) == []   # the baseline
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}], "c.json"))
    [(rec, c)] = claims.new_since(cfg, datetime(2000, 1, 1, tzinfo=UTC))
    assert rec["key"] == "kick-1/s10_quartering" and c["back_at"]


def test_the_same_match_listed_twice_is_one_claim(cfg, tmp_path):
    res = claims.import_file(cfg, studio_file(tmp_path, [
        {"video_id": "vidA", "claims": [FREE_BIRD, {**FREE_BIRD, "dur": 50}], "err": None}]))
    assert res["claims"] == 1 and len(res["new"]) == 1
    [c] = jsonstate.load(claims.store_path(cfg))["videos"]["vidA"]["claims"]
    assert c["dur"] == 50   # the longer one
    res = claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": None}], "b.json"))
    assert len(res["released"]) == 1 and claims.todo(cfg) == []


def test_a_broken_store_is_an_error_not_an_empty_list(cfg):
    claims.folder(cfg).mkdir(parents=True)
    claims.store_path(cfg).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        claims.todo(cfg)


def test_nothing_on_record(cfg):
    assert claims.todo(cfg) == [] and claims.last_import(cfg) is None
    assert claims.digest_lines(cfg, datetime.now(UTC)) == []
    assert "No upload has a claim" in catalog.prepare(cfg, "claims", {}).text


def test_the_chat_read_lists_claims(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": [KASHMIR], "err": None}]))
    assert "BLOCKED kick-2/s02_h3" in catalog.prepare(cfg, "claims", {"kind": "music"}).text
    # Limited to a kind with none: says so, not that nothing is on record.
    assert "No upload has a clip claim still on record." == catalog.prepare(cfg, "claims", {"kind": "clip"}).text


def test_doctor_warns_when_the_studio_task_has_not_imported_for_a_week(cfg, tmp_path):
    from clippa import doctor

    assert doctor.collect(doctor.check_claims, cfg)[0][0] == "OK"   # "file": by hand, nothing to check
    cfg["music"]["claims_from"] = "studio_pane"
    said = doctor.collect(doctor.check_claims, cfg)[0]
    assert said[0] == "WARN" and "never" in said[2] and "YouTube-channel" in said[3]
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": None}]))
    assert doctor.collect(doctor.check_claims, cfg)[0][0] == "OK"


def test_a_csv_header_with_spaces_reads_and_a_short_one_is_refused(cfg, tmp_path):
    ok = tmp_path / "spaced.csv"
    ok.write_text("Video_ID, type, title, artist, label, start, dur, policy\n"
                  "vidA, AUDIO, Kashmir, Led Zeppelin, , 4:55, 4:00, BLOCK\n\n", encoding="utf-8")
    [v] = claims.read_file(ok)
    assert v["video_id"] == "vidA" and v["claims"][0]["title"] == "Kashmir" and v["claims"][0]["start"] == 295
    # A header without type would read every video as having no claims, and release them all.
    short = tmp_path / "short.csv"
    short.write_text("video_id,title\nvidA,Kashmir\n", encoding="utf-8")
    with pytest.raises(ClipperError, match="missing type"):
        claims.read_file(short)


def test_a_video_named_twice_in_a_json_file_is_one_snapshot(cfg, tmp_path):
    f = studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None},
                               {"video_id": "vidA", "claims": [KASHMIR], "err": None},
                               {"video_id": "vidB", "claims": [], "err": "ERR 404"},
                               {"video_id": "vidB", "claims": [HELLRAISER], "err": None}])
    a, b = claims.read_file(f)
    assert [c["title"] for c in a["claims"]] == ["Free Bird (Edit)", "Kashmir"]
    assert b["err"] is None and len(b["claims"]) == 1
    claims.import_file(cfg, f)
    claims.import_file(cfg, f)
    assert [len(r["claims"]) for r in claims.todo(cfg)] == [2, 1]   # nothing released by its own file


def test_a_claim_released_the_same_day_is_not_news(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidC", "claims": [], "err": None}]))  # baseline
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": [KASHMIR], "err": None}], "b.json"))
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": [], "err": None}], "c.json"))
    assert claims.digest_lines(cfg, datetime.now(UTC)) == []


def test_a_csv_error_names_the_file_line(cfg, tmp_path):
    p = tmp_path / "multi.csv"
    p.write_text('video_id,type,title,artist,label,start,dur,policy\n'
                 'vidA,AUDIO,"Two\nlines",x,,0,1,MONETIZE\n'
                 ',AUDIO,y,,,0,1,MONETIZE\n', encoding="utf-8")
    with pytest.raises(ClipperError, match="line 4: no video_id"):
        claims.read_file(p)


def test_an_unread_entry_for_a_video_read_elsewhere_in_the_file_adds_nothing(cfg, tmp_path):
    for order in (1, -1):
        f = studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": None},
                                   {"video_id": "vidA", "claims": [FREE_BIRD], "err": "ERR 404"}][::order])
        [v] = claims.read_file(f)
        assert v["err"] is None and v["claims"] == []
    [v] = claims.read_file(studio_file(tmp_path, [{"video_id": "vidA", "claims": [], "err": "ERR 404"},
                                                  {"video_id": "vidA", "claims": [], "err": "ERR 500"}]))
    assert v["err"] == "ERR 404"


def test_the_digest_names_an_upload_not_in_the_schedule_by_its_studio_page(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidC", "claims": [], "err": None}]))  # baseline
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "MQNnbvpC3Ys", "claims": [FREE_BIRD], "err": None}],
                                        "b.json"))
    lines = claims.digest_lines(cfg, datetime.now(UTC))
    assert lines[1].startswith("  " + claims.STUDIO.format("MQNnbvpC3Ys") + ": 43:45")


def test_the_same_match_twice_keeps_its_worst_policy(cfg, tmp_path):
    for pair in ([{**KASHMIR, "policy": "MONETIZE"}, KASHMIR], [KASHMIR, {**KASHMIR, "policy": "MONETIZE", "dur": 300}]):
        claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": pair, "err": None}]))
        [row] = claims.todo(cfg)
        assert row["blocked"] and len(row["claims"]) == 1


def test_a_block_nearly_everywhere_is_a_block(cfg, tmp_path):
    nearly = {**FREE_BIRD, "policy": "MOSTLY_GLOBAL_BLOCK"}
    claims.import_file(cfg, studio_file(tmp_path, [
        {"video_id": "vidA", "claims": [nearly], "err": None},
        {"video_id": "vidB", "claims": [{**KASHMIR, "policy": "SOME_NEW_BLOCK"}], "err": None},
        {"video_id": "vidC", "claims": [HELLRAISER, {**HELLRAISER, "start": 5, "policy": "NEW"}], "err": None}]))
    rows = claims.todo(cfg)
    assert [(r["video_id"], r["blocked"]) for r in rows] == [("vidA", True), ("vidB", True), ("vidC", False)]
    assert claims.digest_lines(cfg, datetime.now(UTC)) == ["Uploads still claimed: 3 (2 blocked): clippa claims todo"]
    # One match listed twice keeps the worse block, whichever comes first.
    for pair in ([nearly, {**nearly, "policy": "BLOCK"}], [{**nearly, "policy": "BLOCK"}, nearly]):
        claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": pair, "err": None}]))
        assert claims.todo(cfg)[0]["claims"][0]["policy"] == "MOSTLY_GLOBAL_BLOCK"


def test_a_deleted_video_leaves_the_list_and_keeps_its_record(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidC", "claims": [], "err": None}]))  # baseline
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": [KASHMIR], "err": None}], "b.json"))
    assert len(claims.digest_lines(cfg, datetime.now(UTC))) == 3
    # Deleted, and still deleted when Studio later doesn't return the video at all.
    for err in (claims.DELETED, "not found in Studio"):
        claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB", "claims": [], "err": err}], "c.json"))
        assert claims.todo(cfg) == [] and claims.digest_lines(cfg, datetime.now(UTC)) == []
    [c] = jsonstate.load(claims.store_path(cfg))["videos"]["vidB"]["claims"]
    assert "released_at" not in c


def test_json_fields_are_trimmed(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidB ", "claims": [
        {**KASHMIR, "type": " AUDIO ", "policy": "BLOCK\n"}], "err": None}]))
    [row] = claims.todo(cfg, "music")
    assert row["video_id"] == "vidB" and row["key"] == "kick-2/s02_h3" and row["blocked"]


def test_an_unread_entry_leaves_the_read_entrys_key_and_title(cfg, tmp_path):
    [v] = claims.read_file(studio_file(tmp_path, [
        {"video_id": "MQNnbvpC3Ys", "title": "Real title", "claims": [FREE_BIRD], "err": None},
        {"video_id": "MQNnbvpC3Ys", "title": "Unavailable", "key": "not-a-real-key", "claims": [], "err": "ERR 404"}]))
    assert v["title"] == "Real title" and "key" not in v and len(v["claims"]) == 1


def test_an_unread_entry_names_nothing_and_its_claims_are_not_read(cfg, tmp_path):
    good = {"video_id": "MQNnbvpC3Ys", "key": "kick-9/s01", "title": "Real title", "claims": [FREE_BIRD], "err": None}
    bad = {"video_id": "MQNnbvpC3Ys", "key": "not-a-real-key", "title": "Unavailable", "claims": [], "err": "ERR 404"}
    [v] = claims.read_file(studio_file(tmp_path, [bad, {**good, "key": None}]))
    assert "key" not in v and v["title"] == "Real title"
    claims.import_file(cfg, studio_file(tmp_path, [good], "a.json"))
    claims.import_file(cfg, studio_file(tmp_path, [bad], "b.json"))
    rec = jsonstate.load(claims.store_path(cfg))["videos"]["MQNnbvpC3Ys"]
    assert (rec["key"], rec["title"], rec["err"]) == ("kick-9/s01", "Real title", "ERR 404")
    # A malformed claim on an unread entry doesn't stop the rest of the file.
    vids = claims.read_file(studio_file(tmp_path, [{"video_id": "vidA", "claims": [{"type": "AUDIO", "start": "x"}],
                                                    "err": "timeout"},
                                                   {"video_id": "vidB", "claims": [KASHMIR], "err": None}], "c.json"))
    assert [(v["video_id"], len(v["claims"])) for v in vids] == [("vidA", 0), ("vidB", 1)]


def test_a_claim_with_no_start_or_dur_is_refused_not_read_as_0(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}]))
    for blank in ({"start": None}, {"dur": ""}):
        with pytest.raises(ClipperError, match="needs a start and a dur"):
            claims.read_file(studio_file(tmp_path, [{"video_id": "vidA", "claims": [{**FREE_BIRD, **blank}]}]))
    p = tmp_path / "blank.csv"
    p.write_text("video_id,type,title,artist,label,start,dur,policy\n"
                 "vidA,AUDIO,Free Bird (Edit),Lynyrd Skynyrd,Geffen*,,,BLOCK\n", encoding="utf-8")
    with pytest.raises(ClipperError, match="line 2: a claim needs a start"):
        claims.import_file(cfg, p)
    assert claims.todo(cfg)[0]["claims"][0]["start"] == 2625   # the claim on record stays


def test_two_files_of_one_name_in_the_same_second_are_both_kept(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(claims, "now_iso", lambda: "2026-11-30T07:30:26+00:00")
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "studio.json").write_text(json.dumps([{"video_id": "vidA", "claims": [], "err": None}]),
                                                  encoding="utf-8")
        claims.import_file(cfg, tmp_path / d / "studio.json")
    assert sorted(p.name for p in claims.folder(cfg).glob("studio_*")) == [
        "studio_2026-11-30T073026.json", "studio_2026-11-30T073026_2.json"]


def test_the_digest_reads_the_store_once(cfg, tmp_path, monkeypatch):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}]))
    reads = []
    real = claims._store
    monkeypatch.setattr(claims, "_store", lambda c: reads.append(1) or real(c))
    assert claims.digest_lines(cfg, datetime.now(UTC)) and len(reads) == 1


def test_a_read_entry_needs_a_claims_list_and_a_broken_file_is_one_line(cfg, tmp_path):
    claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "claims": [FREE_BIRD], "err": None}]))
    for bad in ({}, {"claims": None}, {"claims": {}}, {"claims": ""}):
        with pytest.raises(ClipperError, match="vidA's claims should be a list"):
            claims.import_file(cfg, studio_file(tmp_path, [{"video_id": "vidA", "err": None, **bad}], "b.json"))
    assert len(claims.todo(cfg)[0]["claims"]) == 1   # nothing released
    p = tmp_path / "in" / "cut.json"
    p.write_text('[{"video_id": "vidA", "claims": [', encoding="utf-8")
    with pytest.raises(ClipperError, match="cut.json: not a JSON file"):
        claims.import_file(cfg, p)

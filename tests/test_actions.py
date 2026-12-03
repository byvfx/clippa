"""clippa/actions.py: the row every card, list and panel is built from (describe), from the
local files alone, and the small formatters it uses."""
from clippa import actions, jsonstate, review


def test_other_voices_only_speaks_over_the_limit():
    assert actions.other_voices(22, 5) == "22 s of other voices (limit 5 s)"
    assert actions.other_voices(3, 5) == ""
    assert actions.other_voices(None, 5) == "" and actions.other_voices("n/a", 5) == ""


def test_describe_builds_a_row_from_the_local_files(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-1"
    (sdir / "clips").mkdir(parents=True)
    state = {"c01_t20": {"kind": "pick", "id": "t20", "file": "clips/01_t20.mp4", "task_id": "T", "entity_id": "E",
                         "kitsu_url": "http://k/t", "episode_url": "http://k/e", "revision": 2,
                         "fields": {"YouTube title": "Proposed title", "Hook": "a hook", "Score": "8"}}}
    jsonstate.write(sdir / "review_state.json", state)
    jsonstate.write(sdir / "review.json", {"c01_t20": {
        "decision": "approved", "status": "approved", "comment": "", "updated_at": "2026-11-08T10:00:00",
        "fields": {"YouTube title": "Edited title", "Hold": "true", "Publish at": "2026-11-09 16:00"}}})
    jsonstate.write(sdir / "meta.json", {"started_at": "2026-11-07T20:00:00-08:00"})
    monkeypatch.setattr(actions, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(review, "ensure_links", lambda d, cfg, gazu=None: state)
    monkeypatch.setattr(review, "items", lambda d, include, cfg: [{"key": "c01_t20", "duration_s": 42.0, "why": "Don's own take"}])
    monkeypatch.setattr(actions, "schedule_entries", lambda cfg: {
        "kick-1/c01_t20": {"publish_at": "2026-11-09T16:00:00-08:00", "status": "uploaded"}})
    monkeypatch.setattr(actions, "schedule_dropped", lambda cfg: {})

    row = actions.describe(defaults, sdir)["c01_t20"]
    assert row["title"] == "Edited title" and row["hook"] == "a hook"   # Kitsu's edit wins over the proposal
    assert row["decision"] == "approved" and row["hold"] is True and row["publish_at"] == "2026-11-09 16:00"
    assert row["scheduled"] == "2026-11-09T16:00:00-08:00" and row["uploaded"] is True and row["dropped"] == ""
    assert row["duration_s"] == 42.0 and row["date"] == "2026-11-07" and row["thumbnail"] is None
    assert row["ref"] == "kick-1/c01_t20" and row["short"] == "kick-1/c01" and row["revision"] == 2
    assert row["kitsu_url"] == "http://k/t" and row["synced_at"] == "2026-11-08T10:00:00"
    assert row["why"] == "Don's own take" and row["score"] == "8"   # #324: the card's badge and line
    assert row["retake_offer"] is False   # approved


def test_describe_offers_a_retake_for_a_reject_that_reads_like_a_fix(defaults, tmp_path, monkeypatch):
    """#306: "say PPP, not Andy" was a reject that a retake could have fixed."""
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    state = {"c01_t20": {"kind": "pick", "id": "t20", "file": "clips/01_t20.mp4", "fields": {}}}
    jsonstate.write(sdir / "review_state.json", state)
    monkeypatch.setattr(actions, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(review, "ensure_links", lambda d, cfg, gazu=None: state)
    monkeypatch.setattr(review, "items", lambda d, include, cfg: [])
    monkeypatch.setattr(actions, "schedule_entries", lambda cfg: {})
    monkeypatch.setattr(actions, "schedule_dropped", lambda cfg: {})
    for reason, offer in (("say PPP, not Andy", True), ("not funny", False)):
        jsonstate.write(sdir / "review.json", {"c01_t20": {"decision": "rejected", "comment": reason}})
        assert actions.describe(defaults, sdir)["c01_t20"]["retake_offer"] is offer


def test_describe_flags_a_long_segment_for_resplit(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-3"
    sdir.mkdir()
    state = {"s06_topic": {"kind": "segment", "id": "s06", "file": "segments/s06_topic.mp4",
                           "task_id": "T", "entity_id": "E", "kitsu_url": "http://k/t",
                           "episode_url": "", "fields": {"YouTube title": "The long one"}}}
    jsonstate.write(sdir / "review_state.json", state)
    jsonstate.write(sdir / "segments.json", {"segments": [
        {"id": "s06", "resplit": True, "duration_s": 4200, "title": "The long one"}]})
    defaults["segments"]["split_over_s"] = 3000
    monkeypatch.setattr(actions, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(review, "ensure_links", lambda d, cfg, gazu=None: state)
    monkeypatch.setattr(review, "items", lambda d, include, cfg: [{"key": "s06_topic", "duration_s": 4200}])
    monkeypatch.setattr(actions, "schedule_entries", lambda cfg: {})
    monkeypatch.setattr(actions, "schedule_dropped", lambda cfg: {})
    row = actions.describe(defaults, sdir)["s06_topic"]
    assert row["resplit"] is True and row["resplit_limit_s"] == 3000
    defaults["segments"]["split_over_s"] = 0
    assert actions.describe(defaults, sdir)["s06_topic"]["resplit"] is False


def test_describe_defaults_for_an_item_nobody_decided_on(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-2"
    sdir.mkdir()
    state = {"s02_topic": {"kind": "segment", "id": "s02", "file": "segments/s02_topic.mp4", "task_id": "T",
                           "entity_id": "E", "kitsu_url": "", "episode_url": "", "fields": {}}}
    jsonstate.write(sdir / "review_state.json", state)
    monkeypatch.setattr(actions, "for_stream", lambda cfg, d: cfg)
    monkeypatch.setattr(review, "ensure_links", lambda d, cfg, gazu=None: state)
    monkeypatch.setattr(review, "items", lambda d, include, cfg: [])
    monkeypatch.setattr(actions, "schedule_entries", lambda cfg: {})
    monkeypatch.setattr(actions, "schedule_dropped", lambda cfg: {"kick-2/s02_topic": "stale"})
    row = actions.describe(defaults, sdir)["s02_topic"]
    assert (row["title"], row["decision"], row["status"], row["hold"]) == ("s02_topic", "pending", "wfa", False)
    assert row["scheduled"] == "" and row["uploaded"] is False and row["dropped"] == "stale"
    assert row["duration_s"] is None and row["date"] == "" and row["why"] == ""


def test_done_words_are_one_table_for_every_surface():
    """#499: the bot, the war room and Clippa chat say the same word once an action is done."""
    assert actions.done_word("changes") == "Sent back for a retake"
    assert actions.done_word("hold", {"hold": True}) == "Held"
    assert actions.done_word("hold", {"hold": False}) == "Released"
    assert actions.done_word("pin", {"publish_at": "2026-12-05 09:00"}) == "Pinned"
    assert actions.done_word("pin", {"publish_at": ""}) == "Unpinned"
    assert actions.done_word("thumbtext") == "New thumbnail text"
    assert actions.done_word("nonsense") == "Done"
    assert all(w and w[0].isupper() for w in actions.DONE_WORDS.values())

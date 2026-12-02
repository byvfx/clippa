"""#306: a retake note makes a plan that waits for a yes; Apply makes it, Change it plans again
in the same conversation, Cancel drops it, and a Kitsu reply does any of the three."""
import pytest

from clippa import actions, jsonstate, llm, retake
from clippa.errors import ClipperError

MISSED_NOTES = retake.missed_notes

KEY = "c03_t12"
ST = {"kind": "pick", "id": "t12", "file": "clips/03_t12_x.mp4", "task_id": "task"}
ROW = {"short": "kick-1/c03", "title": "Old title", "uploaded": False}
PLAN = {"summary": "Start 6 s later.", "trim": {"start_s": 106.0, "end_s": 160.0}, "layout": None,
        "title": None, "description": None, "hashtags": None, "thumbnail": None, "unsupported": None,
        "question": None}


@pytest.fixture
def stream(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "streams" / "kick-1"
    sdir.mkdir(parents=True)
    defaults["paths"]["streams"] = sdir.parent
    jsonstate.write(sdir / "review_state.json", {KEY: ST})
    jsonstate.write(sdir / "candidates.json", {"pass_a": [{"id": "t12", "in_s": 100.0, "out_s": 160.0}]})
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {KEY: dict(ROW)})
    monkeypatch.setattr(retake, "snap_trim", lambda cfg, sdir, st, trim: (trim["start_s"], trim["end_s"]))
    monkeypatch.setattr(retake, "keep_before", lambda *a: {})
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [])
    seen = {"notes": [], "discord": [], "plans": [], "applied": [], "published": []}
    monkeypatch.setattr(retake, "_kitsu_note", lambda cfg, sdir, key, text: seen["notes"].append(text))
    monkeypatch.setattr(retake, "discord_message",
                        lambda cfg, sdir, text, components=None: seen["discord"].append((text, components)))

    def plan(cfg, sdir, key, st, row, note, talk=None):
        seen["plans"].append((note, talk))
        return dict(PLAN), 0.02
    monkeypatch.setattr(retake, "plan", plan)

    def apply(cfg, sdir, key, st, p, who, rename_live=False):
        seen["applied"].append((p.get("window"), who, rename_live))
        return ["cut 100.0-160.0 s -> 106.0-160.0 s (54 s)"], [key]
    monkeypatch.setattr(retake, "apply", apply)
    monkeypatch.setattr(retake, "publish_retake", lambda cfg, sdir, key, entry: seen["published"].append(key))
    return defaults, sdir, seen


def entries(sdir):
    return jsonstate.read(sdir / "retakes.json", {})[KEY]


def test_a_note_makes_a_plan_and_changes_nothing(stream):
    cfg, sdir, seen = stream
    h = retake.process(cfg, sdir, KEY, "start later", "n1")
    assert h["result"] == "proposed" and seen["applied"] == [] and seen["published"] == []
    assert h["plan"]["window"] == [106.0, 160.0]   # what apply will cut, snapped at plan time
    assert h["words"][0].startswith("Starts 6.0 s later")
    assert "waiting for a yes" in seen["notes"][0]
    _, components = seen["discord"][0]
    tag = retake.plan_tag(h)
    assert [c["custom_id"] for c in components[0]["components"]] == [
        f"clippa:rtapply:kick-1/c03~{tag}", f"clippa:rtchange:kick-1/c03~{tag}", f"clippa:rtcancel:kick-1/c03~{tag}"]
    assert retake.pending(cfg) == []   # the note is handled: not planned again


def test_apply_makes_the_stored_plan_without_a_second_model_call(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert retake.answer(cfg, sdir, KEY, "apply", "Brandon")["result"] == "go"
    with pytest.raises(ClipperError, match="no retake plan is waiting"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon")   # once
    retake.run(cfg, sync=False)
    assert len(seen["plans"]) == 1
    assert seen["applied"] == [([106.0, 160.0], "Brandon", True)]   # a title would rename a live video
    assert entries(sdir)[0]["result"] == "applied" and seen["published"] == [KEY]


def test_change_it_plans_again_with_the_conversation(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    with pytest.raises(ClipperError, match="say what"):
        retake.answer(cfg, sdir, KEY, "change", "Brandon", "  ")
    assert retake.answer(cfg, sdir, KEY, "change", "Brandon", "no, the cover")["result"] == "replan"
    retake.run(cfg, sync=False)
    note, talk = seen["plans"][-1]
    assert note == "start later" and talk[0]["text"] == "no, the cover" and talk[0]["summary"] == "Start 6 s later."
    h = entries(sdir)[0]
    assert h["result"] == "proposed" and h["cost_usd"] == 0.04 and seen["applied"] == []
    assert "round 2" in seen["notes"][-1]


def test_an_answer_on_an_older_round_is_refused(stream):
    """Copilot on #488: Apply on the first plan's message, after it was planned again."""
    cfg, sdir, seen = stream
    first = retake.plan_tag(retake.process(cfg, sdir, KEY, "start later", "n1"))
    retake.answer(cfg, sdir, KEY, "change", "Brandon", "no, the cover", tag=first)
    retake.run(cfg, sync=False)
    with pytest.raises(ClipperError, match="has changed since"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon", tag=first)
    assert retake.answer(cfg, sdir, KEY, "apply", "Brandon", tag=retake.plan_tag(entries(sdir)[0]))["result"] == "go"


def test_cancel_drops_the_plan(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    assert retake.answer(cfg, sdir, KEY, "cancel", "Brandon")["result"] == "cancelled"
    assert "cancelled by Brandon" in seen["notes"][-1]
    assert retake.answered(cfg) == [] and retake.waiting(sdir, KEY) is None


def test_a_plan_that_only_asks_cannot_be_applied(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (
        {**PLAN, "trim": None, "question": "The cover or the length?"}, 0.02))
    h = retake.process(cfg, sdir, KEY, "single issue", "n1")
    assert h["words"] == ["Question: The cover or the length?"]
    assert [c["custom_id"].split(":")[1] for c in seen["discord"][0][1][0]["components"]] == ["rtchange", "rtcancel"]
    with pytest.raises(ClipperError, match="changes nothing"):
        retake.answer(cfg, sdir, KEY, "apply", "Brandon")


def test_a_kitsu_reply_applies_changes_or_cancels(stream):
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "Yes, do it!",
                                                 "comment_id": "n2"}})
    assert [k for _, k, _ in retake.pending(cfg)] == [KEY]
    retake.run(cfg, sync=False)
    assert seen["applied"] and entries(sdir)[0]["result"] == "applied"
    assert entries(sdir)[0]["reply_ids"] == ["n2"] and retake.pending(cfg) == []

    retake.process(cfg, sdir, KEY, "end earlier", "n3")
    retake.process(cfg, sdir, KEY, "and keep the laugh", "n4")   # a reply that changes it
    h = entries(sdir)[-1]
    assert h["result"] == "proposed" and h["talk"][0]["text"] == "and keep the laugh" and h["talk"][0]["who"] == "Kitsu"
    retake.process(cfg, sdir, KEY, "cancel", "n5")
    assert entries(sdir)[-1]["result"] == "cancelled"


def test_confirm_off_applies_straight_away(stream):
    cfg, sdir, seen = stream
    cfg["retake"]["confirm"] = False
    h = retake.process(cfg, sdir, KEY, "start later", "n1")
    assert h["result"] == "applied" and seen["applied"] == [([106.0, 160.0], "clippa retake", False)]
    assert seen["notes"] == []


def test_a_video_on_youtube_keeps_its_cut_in_the_plan(stream, monkeypatch):
    cfg, sdir, _ = stream
    p = {**PLAN, "title": "New title", "thumbnail": {"redo": True, "guidance": "Jer", "text": None}}
    words = retake.settle_plan(cfg, sdir, ST, {**ROW, "uploaded": True}, p)
    assert p["trim"] is None and p["thumbnail"] is None and p["title"] == "New title"
    assert words[0] == "Title: New title (renames the video on YouTube)"
    assert "the cut and the cover can't change there" in words[-1]


def test_the_plan_says_where_snapping_moved_the_cut(stream, monkeypatch):
    cfg, sdir, _ = stream
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (108.3, 160.0))
    p = dict(PLAN, trim={"start_s": 110.0, "end_s": 160.0})
    assert retake.settle_plan(cfg, sdir, ST, ROW, p) == [
        "Starts 8.3 s later (at 1:48 in the stream)", "Runs 0:52 instead of 1:00; moved to the nearest clean cut, between words"]
    monkeypatch.setattr(retake, "snap_trim", lambda *a: None)   # what it already is
    p = dict(PLAN)
    assert retake.settle_plan(cfg, sdir, ST, ROW, p) == [] and p["trim"] is None


def test_a_segment_trim_names_the_compilations_that_keep_their_cut(tmp_path):
    jsonstate.write(tmp_path / "segments.json", {"segments": [], "compilations": [
        {"file": "c1.mp4", "segments": ["s01", "s02"]}, {"file": "c2.mp4", "segments": ["s03"]}]})
    assert retake.kept_by(tmp_path, {"kind": "segment", "id": "s01"}) == ["comp-c1"]
    assert retake.kept_by(tmp_path, {"kind": "pick", "id": "t1"}) == []


def test_the_planner_gets_the_conversation(defaults, tmp_path, monkeypatch):
    sent = {}

    class Fake:
        cost = 0.01

        def __init__(self, cfg):
            pass

        def json_call(self, model, system, user, schema, effort):
            sent["user"], sent["schema"] = user, schema
            return dict(PLAN), {}
    monkeypatch.setattr(llm, "Claude", Fake)
    monkeypatch.setattr(retake, "context", lambda *a: "CONTEXT")
    talk = [{"who": "Brandon", "text": "no, the cover", "summary": "Start 6 s later.", "words": ["Starts 6.0 s later"]}]
    retake.plan(defaults, tmp_path, KEY, ST, ROW, "start later", talk)
    assert sent["user"].index("start later") < sent["user"].index("Your plan:\n- Start 6 s later.\n- Starts 6.0 s later") \
        < sent["user"].index("Reviewer's reply:\nno, the cover") < sent["user"].index("Plan again")
    assert "question" in sent["schema"]["required"]


def test_a_yes_to_a_question_answers_it(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "plan", lambda *a, **k: (
        {**PLAN, "trim": None, "question": "Start on the laugh?"}, 0.02))
    retake.process(cfg, sdir, KEY, "start later", "n1")
    h = retake.process(cfg, sdir, KEY, "yes", "n2")
    assert h["talk"][0]["text"] == "yes" and h["result"] == "proposed" and seen["applied"] == []


def test_a_plan_that_cannot_be_settled_is_handled_once(stream, monkeypatch):
    cfg, sdir, seen = stream
    monkeypatch.setattr(retake, "settle_plan", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        retake.process(cfg, sdir, KEY, "start later", "n1")
    assert entries(sdir)[0]["result"] == "error"
    jsonstate.write(sdir / "review.json", {KEY: {"decision": "changes_requested", "comment": "start later",
                                                 "comment_id": "n1"}})
    assert retake.pending(cfg) == []


def test_a_gone_pick_is_a_cant_do_not_a_crash(stream, monkeypatch):
    cfg, sdir, _ = stream
    monkeypatch.setattr(retake, "window", lambda *a: next(iter([])))
    p = dict(PLAN)
    words = retake.settle_plan(cfg, sdir, ST, ROW, p)
    assert p["trim"] is None and words[-1].startswith("Can't do: Not the trim")


def test_an_end_kept_as_it_was_is_not_called_snapped(stream, monkeypatch):
    cfg, sdir, _ = stream
    p = dict(PLAN, trim={"start_s": 106.0, "end_s": 159.6})
    monkeypatch.setattr(retake, "snap_trim", lambda *a: (106.0, 160.0))
    assert retake.settle_plan(cfg, sdir, ST, ROW, p)[-1] == "Runs 0:54 instead of 1:00"


def test_compilation_chapters_follow_its_own_parts(defaults, tmp_path, monkeypatch):
    """A part trimmed 10 s later: its segment's chapters move 10 s earlier, and one now before
    the part's start is gone."""
    jsonstate.write(tmp_path / "segments.json", {"segments": [
        {"id": "s1", "file": "s1_a.mp4", "start_s": 100.0}, {"id": "s2", "file": "s2_b.mp4", "start_s": 300.0}]})
    for d in ("segments", "metadata/segments", "compilations"):
        (tmp_path / d).mkdir(parents=True)
    jsonstate.write(tmp_path / "segments" / "s1_a.json", {"cut_start_s": 98.0})
    jsonstate.write(tmp_path / "segments" / "s2_b.json", {"cut_start_s": 299.0})
    jsonstate.write(tmp_path / "metadata" / "segments" / "s1_a.json", {"chapters": [
        {"t": 0, "title": "intro"}, {"t": 5, "title": "gone"}, {"t": 40, "title": "a1"}]})
    jsonstate.write(tmp_path / "metadata" / "segments" / "s2_b.json", {"chapters": [
        {"t": 0, "title": "intro"}, {"t": 31, "title": "b1"}]})
    jsonstate.write(tmp_path / "compilations" / "x.json", {
        "chapters": [{"start_s": 0.0, "id": "s1", "title": "A"}, {"start_s": 91.5, "id": "s2", "title": "B"}],
        "parts": [[108.5, 200.0, 0.0], [299.0, 380.0, 91.5]]})
    got = {}
    monkeypatch.setattr(retake, "rewrite_draft", lambda cfg, path, ch: got.update(path=path.name, ch=ch))
    retake.comp_chapters(defaults, tmp_path, {"file": "x.mp4"})
    assert got["ch"] == [{"t": 0.0, "title": "A"}, {"t": 29.5, "title": "a1"},
                         {"t": 91.5, "title": "B"}, {"t": 122.5, "title": "b1"}]


# ---------- Copilot on #488: a trim's lengths as the cut makes them ----------

def test_a_segments_trim_counts_from_its_keyframe(tmp_path, monkeypatch):
    from clippa import cut, media
    st = {"kind": "segment", "id": "s01", "file": "segments/s01_x.mp4"}
    (tmp_path / "segments").mkdir()
    jsonstate.write(tmp_path / "segments" / "s01_x.json", {"cut_start_s": 98.0})
    monkeypatch.setattr(media, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "keyframe_before", lambda d, src, t: t - 1.5)
    (now, after), k = retake.trim_lengths(tmp_path, st, (100.0, 200.0), (110.0, 200.0))
    assert (now, after, k) == (102.0, 91.5, 108.5)
    words = retake.trim_words((100.0, 200.0), (110.0, 200.0), {"start_s": 110.0, "end_s": 200.0}, (now, after), k)
    assert words[0].endswith("; the video starts 1.5 s before that, on the keyframe (its cut copies the stream)")
    assert words[-1] == "Runs 1:32 instead of 1:42"
    assert retake.trim_lengths(tmp_path, st, (100.0, 200.0), (100.0, 190.0)) == ((102.0, 92.0), None)


def test_a_compilations_trim_counts_its_parts_not_the_gaps(tmp_path, monkeypatch):
    from clippa import cut, media
    st = {"kind": "compilation", "id": "comp-x", "file": "compilations/x.mp4"}
    (tmp_path / "compilations").mkdir()
    jsonstate.write(tmp_path / "compilations" / "x.json", {"parts": [[98.5, 200.0, 0.0], [299.0, 400.0, 101.5]]})
    monkeypatch.setattr(media, "source_file", lambda d: d / "source.ts")
    monkeypatch.setattr(cut, "keyframe_before", lambda d, src, t: t - 1.0)
    (now, after), k = retake.trim_lengths(tmp_path, st, (100.0, 400.0), (110.0, 400.0))
    assert (now, after, k) == (202.5, 192.0, 109.0)   # not 300 and 290
    jsonstate.write(tmp_path / "compilations" / "x.json", {})   # cut before parts were kept: from segments.json
    jsonstate.write(tmp_path / "segments.json", {"segments": [{"id": "s1", "start_s": 100.0, "end_s": 200.0},
                                                               {"id": "s2", "start_s": 300.0, "end_s": 400.0}],
                                                  "compilations": [{"file": "x.mp4", "segments": ["s1", "s2"]}]})
    assert retake.trim_lengths(tmp_path, st, (100.0, 400.0), (100.0, 390.0))[0] == (200.0, 190.0)


def test_an_answer_given_while_a_run_goes_is_made_by_it(stream, monkeypatch):
    """Copilot on #488: the war room's start_retake found the lock taken, so this run makes it."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    monkeypatch.setattr(retake, "unpublished", lambda cfg: [1])   # something to do: finishing a publish
    monkeypatch.setattr(retake, "finish_pending", lambda cfg: retake.answer(cfg, sdir, KEY, "apply", "Brandon"))
    retake.run(cfg, sync=False)   # the answer came after the run read what waits
    assert entries(sdir)[0]["result"] == "applied" and seen["published"] == [KEY]


def test_a_run_makes_what_waits_when_it_takes_the_lock(stream, monkeypatch):
    """Copilot on #488: what was read before the lock may have been made by the run before."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "apply", "Brandon")
    real = retake.Lock.__enter__

    def other_run_first(self):
        retake._settle(sdir, KEY, entries(sdir)[0], result="applied")   # the run before made it
        return real(self)
    monkeypatch.setattr(retake.Lock, "__enter__", other_run_first)
    retake.run(cfg, sync=False)
    assert seen["applied"] == []


def test_a_plan_applied_after_its_item_went_up_is_asked_again(stream, monkeypatch):
    """Copilot on #488: Apply on a trim, but the video was uploaded while the plan waited."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    retake.answer(cfg, sdir, KEY, "apply", "Brandon")
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {KEY: {**ROW, "uploaded": True}})
    retake.run(cfg, sync=False)
    h = entries(sdir)[0]
    assert seen["applied"] == [] and h["result"] == "proposed" and h["plan"]["trim"] is None
    assert any("on YouTube already" in w for w in h["words"]) and len(seen["discord"]) == 2


def test_a_correction_the_sync_missed_is_planned_before_an_apply(stream, monkeypatch):
    """Copilot on #488: "end at the laugh", then "apply", both before the next sync."""
    cfg, sdir, seen = stream
    retake.process(cfg, sdir, KEY, "start later", "n1")
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n2", "end at the laugh"), ("n3", "ok")])
    h = retake.process(cfg, sdir, KEY, "apply", "n4")
    assert seen["applied"] == [] and h["result"] == "proposed" and seen["plans"][-1][1][-1]["text"] == "end at the laugh"
    assert entries(sdir)[0]["reply_ids"] == ["n2", "n3", "n4"]   # the "ok" was for the plan before: taken too
    monkeypatch.setattr(retake, "missed_notes", lambda *a: [("n5", "ok")])   # no correction: taken as it is
    h = retake.process(cfg, sdir, KEY, "apply", "n6")
    assert entries(sdir)[0]["reply_ids"][-1] == "n6" and "n5" not in entries(sdir)[0]["reply_ids"]


def test_missed_notes_are_the_kitsu_comments_since_the_plan(stream, monkeypatch):
    from clippa import review
    cfg, sdir, seen = stream
    h = {"comment_id": "n1", "at": "2026-12-01T10:00:00+00:00", "reply_ids": ["n2"],
         "talk": [{"at": "2026-12-01T10:05:00+00:00"}]}
    comments = [{"id": "n1", "text": "start later", "created_at": "2026-12-01T09:59:00"},
                {"id": "old", "text": "before this round", "created_at": "2026-12-01T10:04:00"},
                {"id": "n2", "text": "taken", "created_at": "2026-12-01T10:06:00"},
                {"id": "c", "text": f"{review.NOTE_PREFIX} Retake plan", "created_at": "2026-12-01T10:06:30"},
                {"id": "n4", "text": "apply", "created_at": "2026-12-01T10:08:00"},
                {"id": "n3", "text": "end at the laugh", "created_at": "2026-12-01T10:07:00"}]
    task = type("T", (), {"get_task": staticmethod(lambda tid: {"id": tid}),
                          "all_comments_for_task": staticmethod(lambda t: comments)})
    monkeypatch.setattr(review, "connect", lambda rc: type("G", (), {"task": task}))
    assert MISSED_NOTES(cfg, sdir, KEY, h, "n4") == [("n3", "end at the laugh")]

    def down(rc):
        raise ConnectionError("no Kitsu")
    monkeypatch.setattr(review, "connect", down)
    assert MISSED_NOTES(cfg, sdir, KEY, h, "n4") == []

"""The v0.5.1 hardening pass, step 1: compilations at budget 0 (#566), held items (#567), a quieter
nightly checkup (#568)."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from clippa import (
    alerts,
    checkup,
    cli,
    config,
    jsonstate,
    notify,
    review,
    review_check,
    schedule,
    services,
    warroom,
)

NOW = datetime(2026, 12, 28, 16, 30, tzinfo=UTC)
COMP = {"kind": "compilation", "key": "comp-dsp"}
SEG = {"kind": "segment", "key": "s01_dsp"}


# ---------- #566 ----------

@pytest.fixture
def stream(defaults, tmp_path):
    defaults["paths"]["streams"] = tmp_path
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    return defaults, sdir


def budget(cfg: dict, **kinds) -> None:
    cfg["schedule"]["stream_budget"] = kinds


def test_a_compilation_never_released_isnt_sent_to_review(stream):
    cfg, sdir = stream
    todo = [SEG, COMP]
    budget(cfg, segment=6, compilation=0)
    assert review.to_review(sdir, cfg, todo) == ([SEG], ["comp-dsp"])
    budget(cfg, segment=6, compilation=1)
    assert review.to_review(sdir, cfg, todo) == (todo, [])
    budget(cfg, segment=6)                                         # no key: no cap
    assert review.to_review(sdir, cfg, todo) == (todo, [])
    budget(cfg, segment=6, compilation=0)
    jsonstate.write(sdir / "review_state.json", {"comp-dsp": {}})  # in Kitsu already, maybe pinned
    assert review.to_review(sdir, cfg, todo) == (todo, [])


class Stop(Exception):
    pass


@pytest.mark.parametrize("only, sent", [(None, ["s01_dsp"]), (["segments"], ["s01_dsp"]),
                                        (["compilations"], ["s01_dsp", "comp-dsp"])])
def test_publish_leaves_it_out_unless_asked_for(stream, monkeypatch, capsys, only, sent):
    cfg, sdir = stream
    budget(cfg, compilation=0)
    cfg["review"]["checks"] = False
    monkeypatch.setattr(review, "items", lambda *a: [SEG, COMP])
    monkeypatch.setattr(review, "already_published", lambda *a: False)
    seen = []

    def render(sdir, cfg, todo):
        seen.extend(it["key"] for it in todo)
        raise Stop   # before Kitsu

    monkeypatch.setattr(review, "render_previews", render)
    with pytest.raises(Stop):
        review.publish(sdir, cfg, only=only)
    assert seen == sent
    assert ("comp-dsp" in jsonstate.read_or(sdir / review.LEFT_OUT, {})) == ("comp-dsp" not in sent)
    assert ("compilation budget is 0: comp-dsp" in capsys.readouterr().out) == ("comp-dsp" not in sent)


def test_a_compilation_stays_noted_until_it_is_in_review(stream, monkeypatch):
    cfg, sdir = stream
    review.note_left_out(sdir, [], ["comp-dsp"])
    assert not (sdir / review.LEFT_OUT).exists()          # nothing left out: no file
    review.note_left_out(sdir, ["comp-dsp"])
    budget(cfg, compilation=1)                            # raised, and the publish that sends it fails
    cfg["review"]["checks"] = False
    monkeypatch.setattr(review, "items", lambda *a: [SEG, COMP])
    monkeypatch.setattr(review, "already_published", lambda *a: False)

    def render(sdir, cfg, todo):
        raise Stop

    monkeypatch.setattr(review, "render_previews", render)
    with pytest.raises(Stop):
        review.publish(sdir, cfg)
    assert "comp-dsp" in jsonstate.load(sdir / review.LEFT_OUT)
    review.note_left_out(sdir, [], ["s01_dsp", "comp-dsp"])   # too big for Kitsu: with its segments again
    assert jsonstate.load(sdir / review.LEFT_OUT) == {}


def test_review_check_skips_it_unless_named(stream, monkeypatch):
    cfg, sdir = stream
    budget(cfg, compilation=0)
    monkeypatch.setattr(review, "items", lambda *a: [SEG, COMP])
    assert review_check.select(sdir, cfg, None, None) == [SEG]
    assert review_check.select(sdir, cfg, None, ["comp-dsp"]) == [COMP]


def test_a_named_compilations_music_finding_clears(stream, monkeypatch):
    cfg, sdir = stream
    budget(cfg, compilation=0)
    monkeypatch.setattr(review, "items", lambda *a: [SEG, COMP])
    old = {"sig": "x", "findings": [{"check": "music", "text": "a song"}, {"check": "title", "text": "t"}]}
    jsonstate.write(review_check.path(sdir), {"comp-dsp": old})
    monkeypatch.setattr(review_check, "_with_music", lambda sdir, cfg, todo, done, fresh: fresh.update(
        {it["key"]: {"sig": "x", "findings": []} for it in todo}))
    review_check.refresh_music(sdir, cfg, ["comp-dsp"])
    assert [f["check"] for f in review_check.load(sdir)["comp-dsp"]["findings"]] == ["title"]


def test_a_compilation_left_out_of_review_is_never_scheduled_unseen(stream):
    cfg, sdir = stream
    at = datetime.now(UTC) - timedelta(days=2)
    jsonstate.write(sdir / "meta.json", {"started_at": at.isoformat(), "duration_s": 3600, "channel": "x"})
    jsonstate.write(sdir / "segments.json", {
        "segments": [{"id": "s01", "start_s": 0, "end_s": 600}],
        "compilations": [{"topic": "DSP", "title": "DSP", "file": "dsp.mp4", "segments": ["s01"]}]})
    jsonstate.write(sdir / "review.json", {"s01_dsp": {"kind": "segment", "id": "s01", "decision": "approved",
                                                       "file": "segments/s01_dsp.mp4", "fields": {}}})
    jsonstate.write(sdir / "review_state.json", {"s01_dsp": {"entity_id": "e"}})
    (sdir / "compilations").mkdir()
    (sdir / "compilations" / "dsp.mp4").write_bytes(b"")

    def plan():
        items, skipped = schedule.candidates(cfg, sdir.parent, cfg["schedule"], ZoneInfo("UTC"))
        return {i["key"] for i in items}, {s["key"]: s["reason"] for s in skipped}

    cfg["review"]["include"] = ["segments", "compilations"]
    assert "kick-1/comp-dsp" in plan()[0]     # missing for another reason (too big for Kitsu): goes as before
    review.note_left_out(sdir, ["comp-dsp"])
    kept, left = plan()
    assert kept == {"kick-1/s01_dsp"} and "not sent to review" in left["kick-1/comp-dsp"]
    config.base(cfg)["_resolved"].clear()     # the stream's config is kept between calls
    cfg["review"]["include"] = ["segments"]   # not reviewed on their own: approved with their segments
    kept, left = plan()
    assert "kick-1/comp-dsp" in kept, left


# ---------- #567 ----------

def test_a_held_item_isnt_waiting_for_a_slot(stream, monkeypatch):
    cfg, _ = stream
    row = {"decision": "approved", "scheduled": "", "uploaded": False, "hold": False, "show_name": "", "show": ""}
    rows = [{**row, "ref": "a"}, {**row, "ref": "b", "hold": True}, {**row, "ref": "c", "dropped": "stale"},
            {**row, "ref": "d", "decision": "pending", "hold": True}]
    monkeypatch.setattr(warroom.data, "all_rows", lambda *a: rows)
    counts = warroom.overview(cfg)["counts"]
    assert (counts["approved_unscheduled"], counts["approved_held"], counts["held"]) == (1, 1, 2)


# ---------- #568 ----------

def test_a_recorder_with_every_channel_off_is_paused_not_down(stream):
    cfg, sdir = stream
    p = sdir.parent / ".record" / "status.json"
    p.parent.mkdir()
    jsonstate.write(p, {"at": (NOW - timedelta(days=6)).isoformat(), "channels": {"x": "offline"}})
    down = lambda: "service:recorder" in {f["key"] for f in checkup.check_services(cfg, NOW)}
    cfg["record"]["channels"] = [{"slug": "x", "enabled": False}, {"slug": "y"}]
    assert down()
    cfg["record"]["channels"] = [{"slug": "x", "enabled": False}]
    assert not down() and "paused" in services.recorder_lines(services.recorder(cfg, NOW))[0]
    p.write_text("{", encoding="utf-8")   # unreadable: nothing is known, so not called paused
    assert down()


def test_an_undone_approval_is_news_once(stream, monkeypatch):
    cfg, _ = stream
    news = checkup.finding("auto:kick-1/v01", "auto", checkup.WARN, "approved itself")
    stuck = checkup.finding("stuck:kick-1:cut", "streams", checkup.BAD, "stuck")
    monkeypatch.setattr(checkup, "CHECKS", {"auto": lambda *a: [dict(news)], "streams": lambda *a: [dict(stuck)]})

    def keys(**kw):
        return [f["key"] for f in checkup.run(cfg, now=NOW, **kw)["findings"]]

    both = [news["key"], stuck["key"]]
    assert keys() == both and keys(mark=True) == both     # unmarked runs use nothing up
    assert keys(mark=True) == [stuck["key"]] == keys(mark=True)   # still marked, so it stays told

    def broken(*a):
        raise ValueError("x")

    monkeypatch.setitem(checkup.CHECKS, "auto", broken)
    assert keys(mark=True) == ["check:auto", stuck["key"]] == keys(mark=True)   # a crash isn't news: every night
    monkeypatch.setitem(checkup.CHECKS, "auto", lambda *a: [dict(news)])
    assert keys(mark=True) == [stuck["key"]]              # and it didn't forget


def test_only_what_the_report_had_is_marked(stream, monkeypatch, tmp_path):
    """A finding from while the DM was being written wasn't in it, so the next run reports it."""
    cfg, _ = stream
    first, late = (checkup.finding(f"auto:kick-1/{v}", "auto", checkup.WARN, "approved itself") for v in ("v01", "v02"))
    now = [first]
    monkeypatch.setattr(checkup, "CHECKS", {"auto": lambda *a: [dict(f) for f in now]})
    told = tmp_path / "report.json"
    jsonstate.write(told, checkup.run(cfg))
    now.append(late)
    cli.cmd_checkup(cfg, cli.build_parser().parse_args(["checkup", "--mark-told", str(told)]))   # no exit 1
    assert [f["key"] for f in checkup.run(cfg)["findings"]] == [late["key"]]
    jsonstate.write(told, {"checks": ["auto"], "findings": []})   # an "all good" report
    cli.cmd_checkup(cfg, cli.build_parser().parse_args(["checkup", "--mark-told", str(told)]))
    assert [f["key"] for f in checkup.run(cfg)["findings"]] == [late["key"]]   # and v01 is still told


def test_a_checkup_with_nothing_wrong_isnt_headed_as_an_error(stream):
    cfg, sdir = stream
    look = {t: notify.dm_embed("checkup", "x", tone=t) for t in ("", "good", "quiet")}
    assert ["Error" in look[t]["title"] for t in ("", "good", "quiet")] == [True, False, False]
    assert len({e["color"] for e in look.values()}) == 3
    assert "Error" in notify.dm_embed("failure", "x", tone="good")["title"]   # only a checkup has a tone
    cfg["notify"]["quiet_hours"] = ""
    args = cli.build_parser().parse_args(["alert", "send", "--tone", "good", "all good"])
    cli.cmd_alert(cfg, args)
    files = list(Path(alerts.outbox(cfg)).glob("*.json"))
    payloads, _, _ = alerts._payloads(files, cfg["notify"], {"sent": {}}, datetime.now(UTC), ZoneInfo("UTC"))
    assert "All good" in payloads[0]["embed"]["title"]

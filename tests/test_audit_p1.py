"""The Astra audit's part-one fixes (findings checked REAL in reports/astra-audit-2026-12-13):
one test per fix that has a seam, offline and monkeypatched."""
import json
import logging
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests

from clippa import (
    actions,
    alerts,
    analytics,
    archive,
    blinds,
    cardsync,
    cast,
    catalog,
    chat,
    cli,
    costs,
    notify,
    review,
)
from clippa.bleep import Bleeper
from clippa.errors import ClipperError

BC = {"mode": "bleep", "pad_s": 0.05, "tone_hz": 1000, "tone_level": 0.3, "patterns": ["example"]}


# ---------- bleep (#49, #50) ----------

def test_a_curly_possessive_is_bleeped_like_a_straight_one():
    b = Bleeper(BC)
    assert b.hit("example's") and b.hit("example’s") and b.hit("Example’s,")
    assert not b.hit("examples")


def test_a_word_running_into_the_cut_is_bleeped():
    b = Bleeper(BC)
    words = [{"word": "example", "start": 8.8, "end": 10.3}, {"word": "fine", "start": 10.4, "end": 10.6}]
    assert b.intervals(words, 10.0, 20.0, 10.0) == [(0.0, pytest.approx(0.35))]
    assert b.intervals([{"word": "example", "start": 8.0, "end": 9.0}], 10.0, 20.0, 10.0) == []   # over before it


# ---------- analytics (#51, #54) ----------

class FakeYA:
    def __init__(self):
        self.asked = []

    def reports(self):
        return self

    def query(self, **kw):
        self.asked.append(kw)
        return self

    def execute(self, num_retries=0):
        return {"rows": [[5]], "columnHeaders": [{"name": "views"}]}


def test_d7_starts_on_the_pacific_day_youtube_reports_by():
    ya = FakeYA()
    data = {"v1": {"publish_at": "2026-11-01T04:00:00+00:00"}}   # 8 PM Oct 31 in Los Angeles
    analytics.fill_d7(data, {"v1": {}}, ya, datetime(2026, 11, 20, tzinfo=UTC))
    assert ya.asked[0]["startDate"] == "2026-10-31" and ya.asked[0]["endDate"] == "2026-11-06"


def test_zero_seven_day_views_are_not_shown_as_lifetime(defaults, monkeypatch, capsys):
    monkeypatch.setattr(analytics, "load", lambda cfg: {
        "a": {"views": 900, "d7": {"views": 0, "averageViewPercentage": 1.0}, "kind": "short", "title": "zero"},
        "b": {"views": 50, "d7": {"views": 10, "averageViewPercentage": 1.0}, "kind": "short", "title": "ten"}})
    analytics.show(defaults)
    out = capsys.readouterr().out.splitlines()
    assert "ten" in out[0] and out[1].lstrip().startswith("0 views (7 d)")


# ---------- catalog and chat (#6, #7, #11, #73, #75, #79, #80) ----------

def test_a_stream_that_isnt_there_finds_nothing(defaults, tmp_path, monkeypatch):
    defaults["paths"]["streams"] = tmp_path
    monkeypatch.setattr(catalog, "stream_named", lambda cfg, text, whole=False: (None, text))
    monkeypatch.setattr(actions, "resolve", lambda *a, **k: pytest.fail("resolved in another stream"))
    assert catalog.find_item(defaults, "c03 kick-999") == (None, [])


def test_hold_all_pending_keeps_the_restriction():
    _tool, args = chat.match("hold all pending from kick-1", datetime.now(UTC))
    assert args == {"verb": "hold", "stream": "kick-1", "pending": True}


def test_a_bulk_card_for_pending_leaves_decided_items_out(defaults, monkeypatch):
    rows = [{"ref": f"kick-1/{k}", "stream": "kick-1", "kind": "short", "decision": d, "hold": False,
             "uploaded": False, "scheduled": None, "short": k}
            for k, d in (("s01", "pending"), ("s02", "approved"))]
    monkeypatch.setattr(catalog, "_bulk_rows", lambda cfg, args: (rows, [], "items", "kick-1"))
    monkeypatch.setattr(catalog, "short_line", lambda cfg, r, *a: r["short"])
    monkeypatch.setattr(catalog, "stream_label", lambda cfg, s: s)
    monkeypatch.setattr(catalog, "snapshot", lambda r: {})
    plan = catalog._bulk_prepare(defaults, {"verb": "hold", "stream": "kick-1", "pending": True})
    assert plan.args["refs"] == ["kick-1/s01"]


def test_a_decision_keeps_its_undo_when_the_replan_fails(defaults, tmp_path, monkeypatch):
    from clippa.warroom import review as wr

    item = actions.Item(tmp_path / "kick-1", "c03_x", {})
    remembered = []
    monkeypatch.setattr(catalog, "recheck", lambda cfg, card: (item, {}, ""))
    monkeypatch.setattr(wr, "_before", lambda cfg, it: {"decision": "pending"})
    monkeypatch.setattr(wr, "remember", lambda cfg, action, label, done: remembered.append(action))
    monkeypatch.setattr(actions, "decide", lambda *a, **k: {"decision": "approved"})

    def replan(*a, **k):
        raise ClipperError("schedule.json is locked")
    monkeypatch.setattr(actions, "replan", replan)
    with pytest.raises(ClipperError):
        catalog.apply(defaults, {"tool": "approve", "ref": item.ref, "args": {"verb": "approve"}})
    assert remembered == ["approve"]


def test_a_call_past_midnight_leaves_the_new_days_budget_alone(monkeypatch):
    monkeypatch.setattr(chat, "_BUDGET", {"day": "2026-12-14", "spent": 0.1, "held": 0.05})
    chat._settle(0.5, 0.4, "2026-12-13")
    assert chat._BUDGET == {"day": "2026-12-14", "spent": 0.1, "held": 0.05}
    chat._settle(0.05, 0.02, "2026-12-14")
    assert chat._BUDGET["held"] == 0.0 and chat._BUDGET["spent"] == pytest.approx(0.12)


def test_an_answer_after_a_clear_stays_out_of_the_new_chat():
    c = {"messages": [], "topics": [{"id": "t2"}]}
    assert chat.late(c, {"id": "t1"}, "late answer", None, 0.01) is None
    assert c["messages"] == []


def test_a_title_keeps_words_that_look_like_a_stream():
    shows = catalog.ShowNames({"kino": frozenset({"kino"})}, {})
    now = datetime.now(UTC)
    assert chat.match("retitle c03 From Kino With Love", now, shows) == \
        ("retitle", {"item": "c03", "title": "From Kino With Love"})
    assert chat.match("reject c03 from kino it drags", now, shows) == \
        ("reject", {"item": "c03", "reason": "from kino it drags"})
    assert chat.match("approve c03 from the kino one", now, shows)[1]["item"] == "c03 from kino"


def test_the_story_estimate_is_of_the_newest_ten(defaults, tmp_path):
    path = tmp_path / "costs.jsonl"
    defaults["paths"]["costs"] = path
    rows = [{"ts": "2026-01-01T00:00:00", "stream": "story-old", "usd": 10.0}]
    rows += [{"ts": f"2026-02-{i + 1:02d}T00:00:00", "stream": f"story-{i}", "usd": 0.2} for i in range(10)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert catalog._story_estimate(defaults).startswith("~$0.20 in models (the last 10 stories)")


# ---------- costs, compare, cli (#86, #88, #62, #94) ----------

def test_a_backfill_counts_only_what_it_wrote(defaults, tmp_path, monkeypatch):
    defaults["paths"]["costs"] = tmp_path / "costs.jsonl"
    src = tmp_path / "x.json"
    src.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(costs, "_sources", lambda cfg: [("s1", "meta", "kick-1", src, 0.5)])
    monkeypatch.setattr(costs, "record", lambda path, rec: False)
    assert costs.backfill(defaults) == 0
    assert costs.backfill(defaults, dry_run=True) == 1


def test_an_alert_that_isnt_queued_is_an_error(defaults, monkeypatch, capsys):
    monkeypatch.setattr(alerts, "send", lambda *a, **k: False)
    with pytest.raises(ClipperError, match="couldn't write"):
        cli.cmd_alert(defaults, type("A", (), {"what": "test"})())
    assert "queued" not in capsys.readouterr().out


def test_no_vision_dry_run_prices_no_calls(defaults, tmp_path, monkeypatch, capsys):
    from clippa import review_check

    monkeypatch.setattr(cli, "stream_dir", lambda cfg, s: tmp_path)
    monkeypatch.setattr(review_check, "estimate", lambda *a, **k: pytest.fail("priced vision calls"))
    args = type("A", (), {"action": "check", "stream": "kick-1", "dry_run": True, "items": None,
                          "force": False, "no_vision": True})()
    cli.cmd_review(defaults, args)
    assert capsys.readouterr().out.startswith("0 vision calls")


# ---------- alerts' webhook (#64) ----------

def test_a_webhook_error_is_logged(defaults, monkeypatch, caplog):
    class Resp:
        def raise_for_status(self):
            raise requests.HTTPError("429 Too Many Requests")
    monkeypatch.setattr(alerts.config, "getenv", lambda name: "https://discord.example/hook")
    monkeypatch.setattr(alerts.requests, "post", lambda *a, **k: Resp())
    monkeypatch.setattr(alerts, "send", lambda *a, **k: True)
    a = alerts.Alerts(defaults)
    with caplog.at_level(logging.WARNING):
        a("is live", level=logging.INFO, kind=None)
    assert "429" in caplog.text


# ---------- cardsync (#61) ----------

def test_a_deleted_card_with_a_new_thumbnail_is_not_retried(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    (sdir / "discord.json").write_text(json.dumps({"thread_id": "9", "messages": {"c03": {"id": 5, "thumb": 1.0}}}),
                                       encoding="utf-8")
    row = {"short": "c03", "thumbnail": Path("t.jpg"), "thumb_mtime": 2.0}
    monkeypatch.setattr(review, "sync", lambda *a, **k: None)
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir: {"c03": row})
    monkeypatch.setattr(notify, "card", lambda r: ({"title": "x"}, []))
    calls = []

    def api(method, path, payload):
        calls.append(path)
        raise ClipperError("Discord 404 Unknown Message")
    cardsync.refresh_stream(defaults, sdir, api=api)
    cardsync.refresh_stream(defaults, sdir, api=api)
    assert len(calls) == 1


# ---------- blinds (#23, #24, #25, #27) ----------

def blind(**kw):
    return {"source": "s", "kind": "blind", "status": "waiting", "ours": False, "revealed": None, "private": False, "sensitive": [],
            "clue_model": "m", "title": "", "text": "", "fields": [], "clues": [], **kw}


def test_a_blind_the_clue_pass_refused_or_private_stays_out_of_discord(defaults):
    assert blinds.alertable(defaults, blind())
    assert not blinds.alertable(defaults, blind(clue_model="refused"))
    assert not blinds.discord_ok(defaults, blind(private=True))
    assert not blinds.discord_ok(defaults, blind(sensitive=["minor"]))


def insert(db, bid, **kw):
    cols = {"id": bid, "source": "s", "kind": "blind", "title": "t", "url": "u", "published": "2026-11-01T00:00:00",
            "day": "2026-11-01", "seen_at": "x", "text": "old", "status": "waiting", "guesses": "[]",
            "history": "[]", **kw}
    db.execute(f"INSERT INTO blinds ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


@pytest.fixture
def db(defaults, tmp_path):
    defaults["paths"]["news"] = tmp_path / "news"   # never the checkout's
    con = blinds.connect(defaults)
    yield con
    con.close()


def test_an_edited_blind_is_read_again(db, monkeypatch):
    src = {"name": "s", "kind": "rss"}
    monkeypatch.setattr(blinds, "classify", lambda src, title: "blind")
    monkeypatch.setattr(blinds, "blind_id", lambda src, kind, e: "s-1")
    insert(db, "s-1", clued_at="2026-11-01", clue_model="m")
    e = {"title": "Blind", "published": "2026-11-01T00:00:00", "url": "u", "uid": "1", "html": "<p>new text</p>"}
    assert blinds.store(db, src, [e]) == (0, 1)
    r = db.execute("SELECT status, clued_at FROM blinds WHERE id = 's-1'").fetchone()
    assert (r["status"], r["clued_at"]) == ("unread", None)
    assert db.execute(f"SELECT COUNT(*) FROM blinds WHERE {blinds.TO_READ}").fetchone()[0] == 1


def test_a_twin_paired_after_the_reveal_gets_it(db):
    insert(db, "a", revealed="Pat Example", reveal_id="r1", revealed_at="2026-11-02")
    insert(db, "b", source="t", published="2026-11-01T01:00:00")
    batch = [db.execute("SELECT * FROM blinds WHERE id = 'b'").fetchone()]
    pool = {"a": db.execute("SELECT * FROM blinds WHERE id = 'a'").fetchone()}
    assert blinds.apply_pairs(db, batch, pool, [{"i": 1, "id": "a", "why": "same"}]) == 1
    r = db.execute("SELECT revealed, reveal_id FROM blinds WHERE id = 'b'").fetchone()
    assert (r["revealed"], r["reveal_id"]) == ("Pat Example", "r1")


# ---------- cast (#70, #71) ----------

def test_not_usable_with_no_reason_is_still_flagged(defaults, tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"jpg")

    class Model:
        def json_call(self, *a, **k):
            return {"label": "neutral", "usable": False, "why": ""}, {}
    out = cast.label_photo(defaults, p, Model())
    assert out["flag"] == "not usable"
    assert not cast.sure({"auto_keep": 0.5, "auto_keep_sources": ["stream"]}, 0.9, {"source": "stream", **out})


def test_a_grab_with_nobody_to_add_writes_its_marker(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "kick-1"
    sdir.mkdir()
    (sdir / "faces.json").write_text(json.dumps({"groups": {"g1": {"name": "Andy"}}}), encoding="utf-8")
    defaults["thumbnail"]["photos"] = str(tmp_path / "photos")
    monkeypatch.setattr(cast, "people", lambda cfg: {})
    monkeypatch.setattr(cast, "count", lambda data: 999)   # everyone has enough
    assert cast.grab(defaults, sdir, None, 3, needed=True) == 0
    assert (sdir / "cast_grab.json").exists()


# ---------- archive (#15, #41, #42, #95, #96) ----------

def test_speaker_turns_are_written_before_words(defaults, tmp_path, monkeypatch):
    done = []
    monkeypatch.setattr(archive.transcribe, "write_diarization", lambda *a: done.append("diarization"))

    def write(*a):
        raise OSError("share gone")
    monkeypatch.setattr(archive.transcribe, "write", write)
    with pytest.raises(OSError):
        archive._write_transcript(defaults, tmp_path, {}, {"segments": [], "dur": 1.0, "diarization": {}},
                                  0.0, {}, None)
    assert done == []   # an empty diarization is none
    with pytest.raises(OSError):
        archive._write_transcript(defaults, tmp_path, {}, {"segments": [], "dur": 1.0, "diarization": {"turns": [1]}},
                                  0.0, {}, None)
    assert done == ["diarization"]


def test_a_limited_link_check_takes_only_checkable_sources(defaults, tmp_path, monkeypatch):
    defaults["paths"]["archive"] = tmp_path
    d = tmp_path / "oc"
    archive.save_catalog(d, {i: {"id": i, "source": s, "url": f"https://x/{i}", "title": i}
                             for i, s in (("k1", "kick"), ("k2", "kick"), ("y1", "youtube"))})
    seen = []
    monkeypatch.setattr(archive, "check_youtube", lambda url, session: seen.append(url) or ("alive", "ok"))
    archive.check_links(defaults, "oc", None, False, 1)
    assert seen == ["https://x/y1"]


def test_a_stopped_batch_counts_the_jobs_that_were_running(defaults, tmp_path, monkeypatch):
    defaults["archive"]["stop_after_failures"] = 1
    first_failed = threading.Event()

    def item(cfg, idir, it, gpu, retry_on):
        if it["id"] == "a":
            first_failed.set()
            raise RuntimeError("bot check")
        first_failed.wait(5)
        time.sleep(0.2)
        return {"est_usd": 0.5, "signed_in": False, "duration_s": 60.0}
    monkeypatch.setattr(archive, "transcribe_item", item)
    todo = [{"id": i, "title": i, "duration_s": 60.0} for i in ("a", "b")]
    assert archive._transcribe_all(defaults, tmp_path, "oc", todo, "L4", 2) == (1, 1)


def test_an_info_without_a_timestamp_keeps_the_date():
    assert archive.info_date({"timestamp": 0, "upload_date": "20240131"}, None) == "2024-01-31"
    assert archive.info_date({}, "2023-05-01") == "2023-05-01"
    assert archive.info_date({"release_timestamp": 86400}, "x") == "1970-01-02"


def test_a_transcribe_run_where_everything_failed_is_an_error(defaults, tmp_path, monkeypatch):
    defaults["paths"]["archive"] = tmp_path
    archive.save_catalog(tmp_path / "oc", {"a": {"id": "a", "source": "odysee", "title": "a", "duration_s": 60.0}})
    monkeypatch.setattr(archive, "transcribe_estimate", lambda *a: "")
    monkeypatch.setattr(archive, "_transcribe_all", lambda *a, **k: (0, 1))
    with pytest.raises(ClipperError, match="all 1 failed"):
        archive.run_transcribe(defaults, "oc", None, False, "L4", 1, False)


# ---------- the bot (#20, #57) ----------

def test_bot_pages_fit_discords_message_total():
    pytest.importorskip("discord")
    from clippa import bot

    groups = bot.message_groups(["x" * 3900] * 3 + ["y" * 100] * 12)
    assert all(sum(map(len, g)) <= 5800 and len(g) <= 10 for g in groups)
    assert sum(map(len, groups)) == 15


def test_a_dm_discord_refuses_for_good_is_dropped_but_a_rate_limit_is_not():
    pytest.importorskip("discord")
    from clippa import bot

    assert bot.refused_for_good(400) and bot.refused_for_good(403)
    assert not bot.refused_for_good(429) and not bot.refused_for_good(503)

"""The latent findings of audit part 2 (reports/astra-audit-2026-12-13): offline, under tmp_path."""
from __future__ import annotations

import json
import sqlite3
import tomllib

import pytest

from clippa import costs, jsonstate, llm
from clippa.errors import ClipperError


class FakeResponse:
    def __init__(self, data: dict, status: int = 200):
        self.status_code, self.ok, self._data = status, status < 400, data
        self.headers: dict = {}
        self.text = str(data)

    def json(self) -> dict:
        return self._data


def _answer() -> dict:
    return {"id": "r1", "model": "x", "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


# ---------- llm ----------

def test_a_provider_named_price_prices_only_that_provider():   # 27
    prices = {"openai:gpt-x": (1.0, 2.0), "claude-sonnet-5-5": (3.0, 15.0)}
    assert llm.price_of(prices, "openai:gpt-x-mini") == (1.0, 2.0)
    assert llm.price_of(prices, "local:gpt-x-mini") is None
    assert llm.price_of(prices, "claude-sonnet-5-5-20260601") == (3.0, 15.0)


def test_a_workspace_string_client_builds():   # 57
    assert llm.LLM("ws").workspace_id == "ws"


@pytest.fixture
def compat(defaults, monkeypatch):
    import requests

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    monkeypatch.setattr(costs, "llm_call", lambda *a, **k: None)
    sent: list[dict] = []

    def post(url, json, headers, timeout):
        sent.append(json)
        return FakeResponse(_answer())
    monkeypatch.setattr(requests, "post", post)
    return llm.LLM(defaults), sent


def test_the_openrouter_output_cap_clamps_what_is_asked(compat, monkeypatch):   # 58
    claude, sent = compat
    monkeypatch.setattr(llm, "max_output", lambda model: 1000)
    claude._compat("openrouter:vendor/m", [{"role": "user", "content": "hi"}], "", 4000)
    assert sent[-1]["max_tokens"] == 1000
    claude._compat("openrouter:vendor/m", [{"role": "user", "content": "hi"}], "high", 4000)
    assert sent[-1]["max_tokens"] == 1000


def test_a_retry_asked_for_on_the_last_try_is_an_error(compat, monkeypatch):   # 59
    claude, sent = compat
    monkeypatch.setattr(claude, "_handle_compat_status", lambda *a, **k: True)
    with pytest.raises(RuntimeError, match="HTTP 200"):
        claude._compat("openrouter:vendor/m", [{"role": "user", "content": "hi"}], "", 100)
    assert len(sent) == llm.ATTEMPTS


def test_a_bad_key_header_is_not_quoted(compat, monkeypatch):   # 28
    import requests

    claude, _ = compat

    def post(url, json, headers, timeout):
        raise requests.exceptions.InvalidHeader(f"Invalid header value {headers['Authorization']!r}")
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(RuntimeError) as e:
        claude._compat("openrouter:vendor/m", [{"role": "user", "content": "hi"}], "", 100, timeout_s=5)
    assert "sk-or-test-key" not in str(e.value) and "InvalidHeader" in str(e.value)


# ---------- investigate ----------

def test_an_unpriced_model_is_refused_with_a_budget(defaults):   # 26
    from clippa import investigate

    defaults["investigate"]["budget_usd"] = 1.0
    with pytest.raises(ClipperError, match="no price"):
        investigate.llm_setup(defaults, "local:unpriced-model")


def test_a_check_keeps_a_hand_edit_made_while_it_ran(defaults, tmp_path, monkeypatch):   # 24
    from clippa import investigate

    defaults["paths"]["archive"] = tmp_path / "archive"
    monkeypatch.setattr(investigate, "dossier", lambda data: "")
    d = investigate.inv_dir(defaults, "subj")
    d.mkdir(parents=True)
    base = {"subject": "subj", "made_at": "2026-12-01T00:00:00", "leads": [{"id": "L01", "keep": True}]}
    data = json.loads(json.dumps(base))
    jsonstate.write(d / "leads.json", {**base, "leads": [{"id": "L01", "keep": False, "notes": "by hand"}]})
    data["leads"][0]["coverage"] = {"label": "fresh"}
    investigate.save_leads(defaults, "subj", data, investigate.CHECK_FIELDS)
    [lead] = jsonstate.load(d / "leads.json")["leads"]
    assert lead == {"id": "L01", "keep": False, "notes": "by hand", "coverage": {"label": "fresh"}}
    # a newer leads run replaced the file: nothing of the old one goes in
    jsonstate.write(d / "leads.json", {**base, "made_at": "2026-12-02T00:00:00", "leads": [{"id": "L01"}]})
    investigate.save_leads(defaults, "subj", data, investigate.CHECK_FIELDS)
    assert jsonstate.load(d / "leads.json")["leads"] == [{"id": "L01"}]


# ---------- pick ----------

def test_new_picks_go_in_under_the_lock_and_keep_their_own_id(tmp_path):   # 6, 62
    from clippa import pick

    stale = {"pass_a": [{"id": "w01"}], "pass_b": {"picks": [{"id": "w01", "n": 1}]}}
    # a retake trimmed w01 while the model picked
    jsonstate.write(tmp_path / "candidates.json",
                    {"pass_a": [{"id": "w01", "trim": True}], "pass_b": {"picks": [{"id": "w01", "n": 1}]}})
    found = [{"in_s": 1.0, "out_s": 20.0, "heat": 0, "title": "x", "hook": "h", "why": "w",
              "id": "w01", "status": "rejected"}]
    [pid] = pick.save_picks(tmp_path, stale, found, {"model": "m", "prompt_version": "v1"}, "about")
    out = jsonstate.load(tmp_path / "candidates.json")
    assert out["pass_a"][0] == {"id": "w01", "trim": True}
    assert pid != "w01" and out["pass_a"][-1]["id"] == pid and out["pass_a"][-1]["status"] == "kept"
    assert stale == out


# ---------- music ----------

def test_overlapping_speakers_count_once():   # 76
    from clippa import music

    words = [{"start": 0.0, "end": 4.0}, {"start": 1.0, "end": 3.0, "speaker": "B"}, {"start": 6.0, "end": 8.0}]
    assert music.talk_share(words, 0.0, 10.0) == 0.6


def test_an_unreadable_music_json_holds_every_upload(tmp_path):   # 9
    from clippa import music

    (tmp_path / "music.json").write_text("{not json", encoding="utf-8")
    held = music.held_songs(tmp_path, {"block_upload": True}, {"c01": tmp_path / "c01.mp4"})
    assert list(held) == ["c01"] and "can't be read" in held["c01"]


def test_the_music_tile_makes_its_folder(defaults, tmp_path):   # 108
    from clippa import music_tile

    defaults["paths"]["music_settings"] = tmp_path / "sub" / "music_settings.json"
    assert music_tile.allow(defaults, "", add=["ref1"], who="t") == ["ref1"]


# ---------- doc ----------

def test_paths_fold_case_only_where_the_system_does(monkeypatch):   # 84
    from clippa import doc_resolve

    monkeypatch.setattr(doc_resolve.sys, "platform", "linux")
    assert doc_resolve.same("/A/b.mov") != doc_resolve.same("/a/b.mov")
    monkeypatch.setattr(doc_resolve.sys, "platform", "win32")
    assert doc_resolve.same("C:\\A\\b.mov") == doc_resolve.same("c:/a/b.mov")


def test_a_build_resolve_didnt_save_is_an_error(monkeypatch):   # 20
    from test_doc_resolve import Project, Resolve, a_build

    from clippa import doc_resolve

    monkeypatch.setattr(Resolve, "SaveProject", lambda self: False)
    with pytest.raises(ClipperError, match="didn't save"):
        doc_resolve.build(Resolve(Project()), a_build())


def test_a_track_resolve_wont_add_is_an_error():   # 82
    from clippa import doc_resolve

    class Stuck:
        def GetTrackCount(self, kind):
            return 1

        def AddTrack(self, *a):
            return False

    with pytest.raises(ClipperError, match="refused to add a video track"):
        doc_resolve.add_tracks(Stuck(), "t")


# ---------- preshow, media ----------

def test_one_broken_preshow_feed_doesnt_stop_the_others(monkeypatch, defaults):   # 31
    from clippa import preshow

    shows = [("a", {"preshow": {"youtube_channel": "UCa", "title_pattern": "Pre"}, "kick": {"user_agent": ""}}),
             ("b", {"preshow": {"youtube_channel": "UCb", "title_pattern": "Pre", "max_age_hours": 48},
                    "kick": {"user_agent": ""}})]
    monkeypatch.setattr(preshow, "watched", lambda cfg: shows)

    def feed(channel, ua):
        if channel == "UCa":
            raise ClipperError("both failed")
        return [{"video_id": "v1", "title": "Pre-show", "published": "", "url": "u"}]
    monkeypatch.setattr(preshow, "feed", feed)
    monkeypatch.setattr(preshow, "grabbed", lambda cfg, vid: False)
    monkeypatch.setattr(preshow, "published_at", lambda e: None)   # 32: unknown date is not new
    assert preshow.new_entries(defaults) == []


def test_a_failed_date_lookup_is_none(monkeypatch):   # 32
    from types import SimpleNamespace

    from clippa import preshow

    monkeypatch.setattr(preshow.ytdl, "run", lambda *a, **k: SimpleNamespace(stdout="NA\n", returncode=0))
    e = {"published": "", "url": "u"}
    assert preshow.published_at(e) is None and e["published"] == ""


def test_source_file_skips_an_unfinished_kick_download(tmp_path):   # 36
    from clippa import media

    (tmp_path / "source.ts").write_bytes(b"x")
    (tmp_path / "source.ts.ytdl").write_bytes(b"x")
    (tmp_path / "source.ts.skipped").write_text("3", encoding="utf-8")
    with pytest.raises(ClipperError):
        media.source_file(tmp_path)
    (tmp_path / "source.ts.ytdl").unlink()
    assert media.source_file(tmp_path).name == "source.ts"


# ---------- news ----------

def test_a_lowercase_watch_term_is_kept(defaults):   # 46
    from clippa import news

    defaults["news"]["watch"] = {"lowercase handle": []}
    defaults["news"]["auto_watch"] = False
    assert "lowercase handle" in news.watchlist(defaults)


def test_write_toml_quotes_keys_that_need_it(tmp_path):   # 48
    from clippa import news

    data = {"scoring": {"stream_context": "x", "a.b": 1, "with space": True}}
    news.write_toml(tmp_path / "c.toml", data)
    assert tomllib.loads((tmp_path / "c.toml").read_text(encoding="utf-8")) == data


def test_a_copy_that_names_someone_is_judged_not_copied():   # 45
    from clippa import news

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE items (url TEXT PRIMARY KEY, dup_of TEXT, matched TEXT, rating TEXT, story INT)")
    db.execute("INSERT INTO items VALUES ('a', NULL, '[]', '', NULL)")
    db.execute("INSERT INTO items VALUES ('b', 'a', '[\"Jer\"]', NULL, NULL)")
    news.copy_verdicts(db)
    assert tuple(db.execute("SELECT dup_of, rating FROM items WHERE url = 'b'").fetchone()) == (None, None)


def test_a_context_note_that_didnt_go_in_stays_queued(defaults, tmp_path, monkeypatch):   # 47
    from clippa import news

    defaults["paths"]["news"] = tmp_path / "news"
    (tmp_path / "news").mkdir()
    sdir = tmp_path / "s1"
    sdir.mkdir()
    jsonstate.write(sdir / "meta.json", {"started_at": "2026-12-10T20:00:00+00:00", "channel": ""})
    monkeypatch.setattr("clippa.config.show_of_channel", lambda cfg, ch: "")
    jsonstate.write(defaults["paths"]["news"] / "context.json",
                    {"pending": [{"show": "", "text": "note", "at": "2026-12-10T10:00:00+00:00", "used": ""}]})
    monkeypatch.setattr(news, "now", lambda: news.datetime(2026, 12, 11, tzinfo=news.UTC))

    def refuse(cfg, sdir, text):
        raise ClipperError("set elsewhere")
    monkeypatch.setattr(news, "add_stream_context", refuse)
    with pytest.raises(ClipperError):
        news.apply_pending(defaults, sdir)
    assert jsonstate.load(defaults["paths"]["news"] / "context.json")["pending"][0]["used"] == ""


# ---------- meta, draw, modalmon, doctor, budget ----------

def test_a_meta_checkpoint_is_dropped_for_another_cut_or_model(tmp_path):   # 49
    from clippa import meta

    mc = {"prompt_version": "v1", "model": "m1"}
    assets = [{"id": "c01", "parts": [(1.0, 2.0, 0.0)]}]
    ckpt, saved = meta.checkpoint(tmp_path, mc, assets)
    saved["gen"] = {"assets": []}
    ckpt.parent.mkdir(parents=True)
    jsonstate.write(ckpt, saved)
    assert meta.checkpoint(tmp_path, mc, assets)[1]["gen"] == {"assets": []}
    assert meta.checkpoint(tmp_path, {**mc, "model": "m2"}, assets)[1]["gen"] is None
    assert meta.checkpoint(tmp_path, mc, [{"id": "c01", "parts": [(1.0, 3.0, 0.0)]}])[1]["gen"] is None


def test_a_thumbnail_over_max_bytes_is_an_error(tmp_path):   # 94
    from PIL import Image

    from clippa import draw

    with pytest.raises(ClipperError, match="over the"):
        draw.save(Image.new("RGB", (64, 64), "red"), tmp_path / "t.jpg", 10)


def test_backfill_tells_a_music_run_from_a_transcription(defaults, tmp_path):   # 98
    from clippa import modalmon

    runs = tmp_path / "modal_runs.jsonl"
    defaults["paths"]["modal_runs"] = runs
    defaults["paths"]["streams"] = tmp_path / "streams"
    defaults["paths"]["archive"] = tmp_path / "archive"
    (tmp_path / "archive").mkdir()
    sdir = tmp_path / "streams" / "s1"
    sdir.mkdir(parents=True)
    (sdir / "transcript.json").write_text('{"modal": {"gpu": "L4", "est_usd": 0.1}, "segments": []}',
                                          encoding="utf-8")
    modalmon.append(runs, {"run": "r", "kind": "music", "what": "s1", "event": "end"})
    modalmon.backfill(defaults)
    assert [(r["kind"], r["what"]) for r in modalmon.read_runs(runs)] == [("music", "s1"), ("stream", "s1")]


def test_the_vaapi_encoder_test_uploads_its_frames(monkeypatch):   # 102
    from types import SimpleNamespace

    from clippa import doctor

    seen = []
    monkeypatch.setattr(doctor, "run", lambda args: seen.append(args) or SimpleNamespace(returncode=0, stderr=""))
    doctor.encoder_works("h264_vaapi")
    assert "-vaapi_device" in seen[0] and "format=nv12,hwupload" in seen[0]


def test_the_budget_cache_is_per_key(defaults, monkeypatch):   # 29
    from clippa import openrouter_budget as ob

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-aaaaaaaaaaaaaaaa111")
    one = ob._cache_key(defaults)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-aaaaaaaaaaaaaaaa222")
    assert ob._cache_key(defaults) != one and "aaaaaaaa111" not in one


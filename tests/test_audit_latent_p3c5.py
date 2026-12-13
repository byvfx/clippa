"""Latent fixes from the 2026-12-13 audit, part 3 (91-129) and part 5 (deploy/)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from clippa import (
    jsonstate,
    rumble,
    serve,
    services,
    setup,
    signals,
    songs,
    speakers,
    streams,
    xpost,
)
from clippa.errors import ClipperError

# ---------- rumble: 102, 103, 104 ----------

def test_rumble_undo_clears_review_copy(defaults, tmp_path):
    defaults["paths"]["streams"] = tmp_path / "streams"
    sdir = tmp_path / "streams" / "kick-1"
    sdir.mkdir(parents=True)
    jsonstate.write(sdir / "review.json", {"s01": {"fields": {"Rumble": "uploaded", "Rumble URL": "https://r/x"}}})
    e = {"key": "kick-1/s01", "stream": "kick-1"}
    assert rumble.done_in_kitsu(defaults, e) == "https://r/x"
    rumble.forget_in_review(defaults, e, {"Rumble": "", "Rumble URL": ""})
    assert rumble.done_in_kitsu(defaults, e) is None


def test_rumble_prepare_keeps_an_uploaded_mark(defaults, tmp_path):
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    done = {"status": "uploaded", "url": "https://r/x"}
    jsonstate.write(tmp_path / "schedule.json",
                    {"entries": [{"key": "a/s01", "platforms": {"rumble": done}}]})
    rumble.save_platform(defaults, {"a/s01": {"status": "ready", "folder": "f"}}, keep_uploaded=True)
    assert jsonstate.load(tmp_path / "schedule.json")["entries"][0]["platforms"]["rumble"] == done
    rumble.save_platform(defaults, {"a/s01": {"status": "ready", "folder": "f"}})   # undo: on purpose
    assert jsonstate.load(tmp_path / "schedule.json")["entries"][0]["platforms"]["rumble"]["status"] == "ready"


def test_rumble_credit_survives_the_length_cap(defaults, tmp_path, monkeypatch):
    video = tmp_path / "streams" / "kick-1" / "segments" / "s01.mp4"
    (video.parent.parent / "metadata" / "segments").mkdir(parents=True)
    jsonstate.write(video.parent.parent / "metadata" / "segments" / "s01.json", {"credit": "Credit: Somebody"})
    monkeypatch.setattr(rumble.youtube, "metadata", lambda e, cfg: {
        "description": "x" * 6000, "title": "T", "review_key": "s01", "stream_dir": video.parent.parent})
    monkeypatch.setattr(rumble.schedule, "video", lambda cfg, e: video)
    defaults["rumble"].update(footer="", max_description_chars=5000)
    desc = rumble.text_for({"key": "kick-1/s01"}, defaults)["description"]
    assert desc.endswith("Credit: Somebody") and len(desc.encode()) <= 5000


# ---------- xpost: 105 ----------

def test_x_post_counts_x_weight():
    text = xpost.post_text("😀" * 200, ["#a"], 280, 3)
    assert xpost.x_len(text) <= 280 and text.endswith("…")


# ---------- songs: 108 ----------

def test_songs_add_refuses_a_claim_learned_meanwhile(defaults, tmp_path, monkeypatch):
    defaults["paths"]["music_refs"] = tmp_path / "refs"
    src = tmp_path / "v.mp4"
    src.write_bytes(b"x")
    monkeypatch.setattr(songs, "_clip", lambda s, a, d, dest: dest.write_bytes(b"flac"))
    monkeypatch.setattr(songs.fp, "decode", lambda p: None)
    monkeypatch.setattr(songs.fp, "prints", lambda x: np.zeros(30, dtype=np.uint32))
    claim = {"claim": "vid|c1"}
    songs.add(defaults, src, 0, 10, origin="claim", source=claim)
    with pytest.raises(ClipperError, match="already learned as r0001"):
        songs.add(defaults, src, 0, 10, origin="claim", source=claim)
    assert len(jsonstate.load(tmp_path / "refs" / "refs.json")["refs"]) == 1
    assert not list((tmp_path / "refs").glob("new-*"))


# ---------- speakers: 109, 110, 111 ----------

def diarized(sdir: Path, turns):
    jsonstate.write(sdir / "diarization.json", {"model": "m", "turns": turns,
                                                "embeddings": {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]}})


def test_speakers_hand_names_dropped_by_a_new_diarization(defaults, tmp_path):
    defaults["paths"]["voices"] = tmp_path / "voices"
    sdir = tmp_path / "s"
    sdir.mkdir()
    diarized(sdir, [[0, 60, "SPEAKER_00"], [60, 120, "SPEAKER_01"]])
    speakers.apply(sdir, defaults)
    speakers.set_names(sdir, {"SPEAKER_01": "Andy"})
    assert speakers.apply(sdir, defaults)["SPEAKER_01"]["name"] == "Andy"   # same diarization: kept
    diarized(sdir, [[0, 50, "SPEAKER_01"], [50, 120, "SPEAKER_00"]])        # renumbered
    assert "name" not in speakers.apply(sdir, defaults)["SPEAKER_01"]


def test_speakers_apply_writes_words_whole(defaults, tmp_path):
    defaults["paths"]["voices"] = tmp_path / "voices"
    sdir = tmp_path / "s"
    sdir.mkdir()
    diarized(sdir, [[0, 60, "SPEAKER_00"]])
    (sdir / "words.jsonl").write_text(json.dumps({"word": "hi", "start": 1.0, "end": 1.5}) + "\n", encoding="utf-8")
    speakers.apply(sdir, defaults)
    assert json.loads((sdir / "words.jsonl").read_text(encoding="utf-8"))["speaker"] == "SPEAKER_00"
    assert not list(sdir.glob("*.tmp")) and not (sdir / "words.jsonl.lock").exists()


def test_speakers_enroll_keeps_other_voices(defaults, tmp_path):
    defaults["paths"]["voices"] = tmp_path / "voices"
    sdir = tmp_path / "s"
    sdir.mkdir()
    diarized(sdir, [[0, 60, "SPEAKER_00"]])
    speakers.apply(sdir, defaults)
    speakers.set_names(sdir, {"SPEAKER_00": "Andy"})
    speakers.voices_path(defaults).parent.mkdir(parents=True)
    jsonstate.write(speakers.voices_path(defaults), {"model": "m", "voices": {"PPP": [[0.0, 1.0]]}})
    speakers.enroll(sdir, defaults, ["SPEAKER_00"])
    assert set(jsonstate.load(speakers.voices_path(defaults))["voices"]) == {"PPP", "Andy"}


# ---------- signals: 113 ----------

def test_old_chat_part_covers_nothing(tmp_path):
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    (tmp_path / "chat_parts").mkdir()
    (tmp_path / "chat_parts" / f"{int(t0.timestamp()) - 2000}.jsonl").write_text("", encoding="utf-8")
    _, covered = signals.load_chat(tmp_path, {"started_at": t0.isoformat()}, 3000)
    assert not covered.any()


# ---------- setup: 116, 117, 118 ----------

def test_toml_set_finds_a_commented_header(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[paths]   # mine\nstreams = \"a\"\n", encoding="utf-8")
    setup.toml_set(p, "paths", "streams", "b")
    text = p.read_text(encoding="utf-8")
    assert text.count("[paths]") == 1 and 'streams = "b"' in text


def test_bad_discord_token_keeps_the_old_file(defaults, tmp_path, monkeypatch):
    path = tmp_path / "secrets" / "discord.txt"
    path.parent.mkdir()
    path.write_text("old.to.ken\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(setup, "check_key", lambda name, cfg: (seen.append(cfg["paths"]["discord_token"]),
                                                               (False, "refused"))[1])
    setup.save_discord_token(defaults, path, "new.to.ken")
    assert path.read_text(encoding="utf-8") == "old.to.ken\n"
    assert seen[0].name == "discord.txt.new" and seen[0].read_text(encoding="utf-8") == "new.to.ken\n"
    monkeypatch.setattr(setup, "check_key", lambda name, cfg: (True, "Discord bot x"))
    setup.save_discord_token(defaults, path, "good.to.ken")
    assert path.read_text(encoding="utf-8") == "good.to.ken\n" and not seen[0].exists()


def test_setup_check_catches_missing_role_packages(defaults, monkeypatch):
    monkeypatch.setattr(setup.doctor, "main", lambda cfg, offline, role: 0)
    monkeypatch.setattr(setup, "installed", lambda e: False)
    assert setup.step_check(defaults, {"roles": ["worker"], "extras": ["modal"], "done": {}}, setup.Ask(None)) == 1


# ---------- serve 120, services 122/123, streams 126 ----------

def test_has_upload_wants_a_youtube_upload(tmp_path):
    p = tmp_path / "schedule.json"
    assert not serve.has_youtube_upload(p)
    jsonstate.write(p, {"entries": [{"key": "a", "platforms": {"rumble": {"status": "uploaded"}}}]})
    assert not serve.has_youtube_upload(p)
    jsonstate.write(p, {"entries": [{"key": "a", "status": "uploaded", "video_id": "v"}]})
    assert serve.has_youtube_upload(p)


def test_worker_stop_off_windows_fails(defaults, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    assert services.run_task("worker", "status", defaults) == 0
    assert services.run_task("worker", "stop", defaults) == 1


def test_heartbeat_with_a_bad_time_is_unknown(defaults, tmp_path):
    defaults["paths"]["streams"] = tmp_path
    (tmp_path / ".record").mkdir()
    jsonstate.write(tmp_path / ".record" / "status.json", {"at": "soon", "channels": {"kino": "x recording"}})
    rec = services.recorder(defaults)
    assert rec["error"] and not rec["live"]
    with pytest.raises(ClipperError, match="can't tell"):
        services.record_status(defaults)


def test_prune_stops_without_a_schedule(defaults, tmp_path):
    defaults["paths"]["schedule"] = tmp_path / "schedule.json"
    with pytest.raises(ClipperError, match="prune needs the schedule"):
        streams._schedule(defaults)
    assert streams._schedule(defaults, strict=False) == {}

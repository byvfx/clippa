"""#509: a message in an old stream's Discord thread is out of sight in the app, so the review
channel gets a one-line link to it, and the war room's retake card links the message."""
import time

import pytest

from clippa import actions, jsonstate, notify, retake, review
from clippa.warroom import data

DAY = 86400


def snowflake(at: float) -> str:
    return str((int(at * 1000) - notify.DISCORD_EPOCH_MS) << 22)


class FakeDiscord:
    """The stream's thread (made `age` seconds ago, maybe archived) under a review channel."""

    def __init__(self, age: float, archived: bool = False, review_kind: int = 0):
        self.thread = {"id": snowflake(time.time() - age), "name": "Kino Casino 2026-10-07", "type": 11,
                       "thread_metadata": {"archived": archived}}
        self.review_kind, self.posts, self.n = review_kind, [], 0

    def __call__(self, method, path, payload=None, files=None):
        if method == "GET" and path == f"/channels/{self.thread['id']}":
            return self.thread
        if method == "GET":
            return {"id": path.rsplit("/", 1)[1], "type": self.review_kind}
        if method == "POST":
            self.n += 1
            self.posts.append((path.split("/")[2], (payload or {}).get("content")))
            return {"id": f"m{self.n}"}
        return {}


def test_snowflake_time_round_trips():
    at = 1_765_000_000.0
    assert notify.snowflake_s(snowflake(at)) == pytest.approx(at, abs=0.001)


def test_old_thread():
    now = time.time()
    assert notify.old_thread({"id": snowflake(now - 2 * DAY)}, 24, now) is True
    assert notify.old_thread({"id": snowflake(now - 3600)}, 24, now) is False
    assert notify.old_thread({"id": snowflake(now - 3600), "thread_metadata": {"archived": True}}, 24, now) is True
    assert notify.old_thread(None, 24, now) is False   # a thread made just now
    assert notify.old_thread({"id": snowflake(now - 9 * DAY)}, 0, now) is False   # 0 = never
    assert notify.old_thread({}, 24, now) is False


@pytest.fixture
def stream(defaults, tmp_path, monkeypatch):
    sdir = tmp_path / "streams" / "kick-1"
    sdir.mkdir(parents=True)
    defaults["paths"]["streams"] = sdir.parent
    dc = defaults["discord"]
    dc.update(enabled=True, review_channel_id="R1", guild_id="G1", token_env="NO_SUCH_TOKEN_ENV")
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: {})
    return defaults, sdir


def post_in(stream, monkeypatch, api, text="🔁 **Retake plan** `kick-1/v06`: start later\n> the note"):
    cfg, sdir = stream
    monkeypatch.setattr(notify, "Rest", lambda cfg: api)
    jsonstate.write(sdir / "discord.json", {"channel_id": "R1", "thread_id": api.thread["id"], "messages": {}})
    return retake.discord_message(cfg, sdir, text)


def test_a_message_in_an_old_thread_is_pointed_to_from_the_review_channel(stream, monkeypatch):
    api = FakeDiscord(age=60 * DAY)
    link = post_in(stream, monkeypatch, api)
    tid = api.thread["id"]
    assert link == f"https://discord.com/channels/G1/{tid}/m1"
    (where, text), (where2, pointer) = api.posts
    assert where == tid and where2 == "R1"
    assert pointer.startswith("🔁 **Retake plan** `kick-1/v06`: start later\n")
    assert "> the note" not in pointer   # the first line only
    assert "Kino Casino 2026-10-07" in pointer and link in pointer


def test_an_archived_thread_is_pointed_to_however_new(stream, monkeypatch):
    api = FakeDiscord(age=3600, archived=True)
    post_in(stream, monkeypatch, api)
    assert [w for w, _ in api.posts] == [api.thread["id"], "R1"]


def test_a_recent_thread_gets_no_pointer(stream, monkeypatch):
    api = FakeDiscord(age=3600)
    assert post_in(stream, monkeypatch, api).endswith("/m1")
    assert [w for w, _ in api.posts] == [api.thread["id"]]


def test_a_forum_gets_no_pointer_and_0_hours_means_never(stream, monkeypatch):
    api = FakeDiscord(age=60 * DAY, review_kind=15)   # a forum post moves to the top by itself
    post_in(stream, monkeypatch, api)
    assert len(api.posts) == 1
    stream[0]["discord"]["old_thread_hours"] = 0
    api = FakeDiscord(age=60 * DAY)
    post_in(stream, monkeypatch, api)
    assert len(api.posts) == 1


def test_a_failed_pointer_leaves_the_message_posted(stream, monkeypatch):
    from clippa.errors import ClipperError

    class Refuses(FakeDiscord):
        def __call__(self, method, path, payload=None, files=None):
            if method == "POST" and path == "/channels/R1/messages":
                raise ClipperError("Discord POST: 403 Missing Access")
            return super().__call__(method, path, payload, files)

    api = Refuses(age=60 * DAY)
    assert post_in(stream, monkeypatch, api).endswith("/m1")

    class Offline(FakeDiscord):   # requests' own errors aren't ClipperError
        def __call__(self, method, path, payload=None, files=None):
            if method == "GET" and path == "/channels/R1":
                import requests
                raise requests.ConnectionError("reset")
            return super().__call__(method, path, payload, files)

    assert post_in(stream, monkeypatch, Offline(age=60 * DAY)).endswith("/m1")
    stream[0]["discord"]["old_thread_hours"] = "a day"   # a bad value: no pointer, no error
    assert post_in(stream, monkeypatch, FakeDiscord(age=60 * DAY)).endswith("/m1")


def test_short_line_cuts_at_a_word_and_closes_what_it_left_open():
    assert notify.short_line("one\ntwo") == "one"
    got = notify.short_line("🔁 **Retake** `kick-1/v06 " + "word " * 100 + "`", limit=60)
    assert len(got) <= 64 and got.endswith("…`") and got.count("**") == 2
    assert notify.short_line("**bold " + "x " * 50 + "**", limit=20).endswith("…**")


def test_new_cards_in_an_old_thread_are_pointed_to_once(stream, monkeypatch, tmp_path):
    cfg, sdir = stream
    api = FakeDiscord(age=60 * DAY)
    monkeypatch.setattr(notify, "Rest", lambda cfg: api)
    jsonstate.write(sdir / "discord.json", {"channel_id": "R1", "thread_id": api.thread["id"], "messages": {}})
    rows = {k: {"key": k, "short": f"kick-1/{k.split('_')[0]}", "revision": 2, "kind": "short",
                "episode_url": "", "duration_s": 30, "thumbnail": None, "thumb_mtime": 0}
            for k in ("v06_w11", "v07_w12")}
    monkeypatch.setattr(actions, "describe", lambda cfg, sdir, *a, **k: rows)
    monkeypatch.setattr(review, "sync", lambda *a, **k: None)
    clip = tmp_path / "p.mp4"
    clip.write_bytes(b"x")
    monkeypatch.setattr(notify, "discord_preview", lambda r, dc: (clip, False))
    monkeypatch.setattr(notify, "card", lambda r: ({}, []))
    assert notify.post(sdir, cfg, force=True) == 2
    pointers = [t for w, t in api.posts if w == "R1"]
    assert len(pointers) == 1 and "`kick-1/v06`, `kick-1/v07`" in pointers[0]
    assert pointers[0].endswith(f"/channels/G1/{api.thread['id']}/m1")

    api.posts.clear()   # a retake's card: its note's first line is the pointer's
    notify.post(sdir, cfg, keys=["v06"], force=True, note="🔁 **Retake** `kick-1/v06`: start later\nNot done: x")
    assert [t.split("\n")[0] for w, t in api.posts if w == "R1"] == ["🔁 **Retake** `kick-1/v06`: start later"]


def test_a_waiting_plan_keeps_its_discord_link(stream, monkeypatch):
    cfg, sdir = stream
    monkeypatch.setattr(retake, "_kitsu_note", lambda *a: None)
    monkeypatch.setattr(retake, "discord_message", lambda *a, **k: "https://discord.com/channels/G1/T/m9")
    h = {"comment_id": "n1", "comment": "start later", "at": "2026-12-05T00:00:00+00:00",
         "plan": {"summary": "Start 3 s later."}, "words": [], "result": "proposed"}
    retake.record(sdir, "v06_w11", h)
    retake.propose(cfg, sdir, "v06_w11", h)
    (got,) = jsonstate.read(sdir / "retakes.json", {})["v06_w11"]
    assert got["discord_url"] == "https://discord.com/channels/G1/T/m9"

    def down(*a, **k):
        raise RuntimeError("Discord is down")
    monkeypatch.setattr(retake, "discord_message", down)   # the next round didn't reach Discord:
    retake.propose(cfg, sdir, "v06_w11", got)               # no link to the last round's message
    (got,) = jsonstate.read(sdir / "retakes.json", {})["v06_w11"]
    assert got["discord_url"] == ""


def test_the_war_room_links_a_plan_or_the_newest_applied_retakes_card(stream):
    cfg, _ = stream
    dstate = {"thread_id": "T1", "messages": {"v06_w11": {"id": "m5", "revision": 5}}}
    plan = {"result": "proposed", "discord_url": "https://discord.com/channels/G1/T1/m2"}
    assert data.retake_link(cfg, dstate, "v06_w11", plan, newest=True) == plan["discord_url"]
    applied = {"result": "applied", "revision": 5}
    # Discord was off when it went to Kitsu: the card there is the one before (Copilot on #523)
    assert data.retake_link(cfg, dstate, "v06_w11", {**applied, "revision": 6}, newest=True) == ""
    assert data.retake_link(cfg, dstate, "v06_w11", applied, newest=True) == "https://discord.com/channels/G1/T1/m5"
    assert data.retake_link(cfg, dstate, "v06_w11", applied, newest=False) == ""   # its card was replaced since
    pending = {"result": "applied", "publish": "pending"}   # not published yet (no revision): m5 is an old one
    assert data.retake_link(cfg, dstate, "v06_w11", pending, newest=True) == ""
    assert data.retake_link(cfg, {}, "v06_w11", applied, newest=True) == ""
    assert data.retake_link(cfg, dstate, "v06_w11", {"result": "cancelled"}, newest=True) == ""
    cfg["discord"]["guild_id"] = ""
    assert data.retake_link(cfg, dstate, "v06_w11", applied, newest=True) == ""


def test_the_war_room_links_with_the_streams_own_guild(stream):
    cfg, sdir = stream   # a show or stream override of [discord] guild_id (Copilot on #523)
    cfg["discord"]["guild_id"] = ""
    (sdir / "config.toml").write_text('[discord]\nguild_id = "G2"\n', encoding="utf-8")
    jsonstate.write(sdir / "discord.json", {"thread_id": "T1", "messages": {"v06_w11": {"id": "m5", "revision": 5}}})
    jsonstate.write(sdir / "retakes.json", {"v06_w11": [{"comment_id": "n1", "comment": "c", "at": "2026-12-05",
                                                         "result": "applied", "revision": 5, "plan": {}}]})
    (got,) = data.all_retakes(cfg)
    assert got["discord_url"] == "https://discord.com/channels/G2/T1/m5"

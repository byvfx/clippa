"""Discord review bot (`clippa bot`): answers the buttons on review cards (clippa/
notify.py) and a few slash commands, for [discord] allowed_user_ids only.

    buttons   Approve, Reject…, Changes…, Hold / release, Reopen, Pin time…, Retitle…,
              Thumbnail text… ("…" opens a form), and Re-split on a segment over
              [segments] split_over_s (its own row; a webhook message cannot carry it).
              Each writes to Kitsu through clippa/actions.py, then (with [discord] replan)
              reruns `clippa schedule`, and updates the card; Thumbnail text also swaps
              in the re-rendered .jpg. Retitle… edits the YouTube title, description,
              hashtags, tags and playlist in one form. Re-split leaves a Kitsu comment
              and does not run the segments model. The bot also sets a presence line
              (On watch, Watching {show}, N in review, Waiting on you, Quiet board).
    /status   decision counts per stream and what's scheduled
    /pending  items waiting on a decision (all=True: every item), with Kitsu links
    /item     show one item's card with its buttons (preview=True attaches the preview)
    /schedule upcoming releases from schedule.json (replan=True reruns the schedule first)
    /post     post a stream's review cards (what `clippa review notify` does)

Every [discord] refresh_minutes the bot also re-reads Kitsu for streams with posted cards
and edits cards whose status, hold, pin, title or schedule changed outside Discord
(clippa/cardsync.py). Every minute it DMs the notifications other processes queued
(clippa/alerts.py), and every few minutes it posts the stories `clippa news check`
found and asks you about the gossip blinds `clippa blinds check` stored (#111: a digest a
day and alerts of their own, each with I think it's…, No idea and Not ours). It logs to
paths.bot_log as well as the console, only one bot runs per streams folder (a lock file),
and it writes a heartbeat (clippa/daemon.py) that the war room's
Health panel and `clippa services status` read. deploy/hub runs it as a container.

Everything that isn't Discord is `clippa serve` (clippa/serve.py): the war room, the
hourly replan and upload, pre-show grabs, retakes and the daily jobs. The bot asks it over
its API ([serve] url) to replan after a decision ([discord] replan) and to start a retake
after "Changes": when serve isn't up, the decision is still in Kitsu and serve's next
hourly run picks it up.

There is no bulk approve: every release needs its own Approve. Slash commands are
registered on [discord] guild_id only. The bot needs no privileged intents.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import re
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from . import (
    actions,
    alerts,
    blinds,
    cardsync,
    config,
    daemon,
    digest,
    news,
    notify,
    review,
    schedule,
    serve,
)
from .errors import ClipperError
from .timefmt import length

log = logging.getLogger("clippa.bot")

FORMS = {  # action: (modal title, field label, required, max length, multiline)
    "reject": ("Reject", "Why? (becomes a scoring example)", True, 1000, True),
    "changes": ("Request changes", "What should change?", True, 1000, True),
    "pin": ("Pin release time", "YYYY-MM-DD HH:MM, or a date; empty unpins", False, 16, False),
    "thumbtext": ("Thumbnail text", "2-4 words on the thumbnail", True, 40, False),
    "rtchange": ("Change the retake plan", "What should it do instead?", True, 1000, True),
    "rtanswer": ("Answer the retake plan", "Your answer", True, 1000, True),   # #540: the plan asks
    "rtfix": ("Make it a retake instead", "What should change?", True, 1000, True),   # #306: after a reject
}
RETAKE_ANSWERS = {"rtapply": "apply", "rtchange": "change", "rtcancel": "cancel",   # #306: a plan's buttons
                  "rtanswer": "change",   # #540: an answer to the plan's question plans it again with it
                  "rtundo": "undo"}   # and a retake card's Undo
NEWS_POST_S = 300  # how often the bot posts what `clippa news check` (a serve job) found
BLINDS_POST_S = 300  # ...and asks about the blinds `clippa blinds check` (a serve job) stored


class UserError(Exception):
    def __init__(self, msg: str, partly_done: bool = False):
        super().__init__(msg)
        self.partly_done = partly_done   # actions.PartlyDone: something did change


def plan_question(cfg: dict, ref: str) -> str:
    """#540: the waiting plan's question, for the Answer form ("" when there is none or it can't be read)."""
    from . import retake

    ref, _, tag = ref.partition("~")
    try:
        item = actions.resolve(cfg, ref)
    except ClipperError:
        return ""
    h = retake.waiting(item.stream_dir, item.key)
    if not h or (tag and tag != retake.plan_tag(h)):   # an older round's message: its answer is refused anyway
        return ""
    return ((h.get("plan") or {}).get("question") or "").strip()


def _activity(line: str):
    """A custom status. Bots cannot set the name, avatar or about line from here."""
    activity = getattr(discord, "CustomActivity", None)
    if activity is not None:
        return activity(name=line)
    return discord.Activity(type=discord.ActivityType.custom, name=line, state=line)


def _dm_kwargs(message) -> dict:
    """A queued DM: a string from older callers, or {content, embed} from alerts.pending."""
    if isinstance(message, str):
        return {"content": message}
    kwargs = {}
    if message.get("content"):
        kwargs["content"] = message["content"]
    if message.get("embed"):
        kwargs["embed"] = discord.Embed.from_dict(message["embed"])
    return kwargs or {"content": ""}


def refused_for_good(status: int) -> bool:
    """A Discord HTTP status that a resend won't change: a 4xx but 429 (rate limited)."""
    return 400 <= status < 500 and status != 429


def chunks(lines: list[str], size: int = 3900) -> list[str]:
    out, cur = [], ""
    for line in lines:
        if len(cur) + len(line) + 1 > size:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    return out + ([cur] if cur else [])


def message_groups(pages: list[str], total: int = 5800, most: int = 10) -> list[list[str]]:
    """Pages grouped into messages Discord takes: at most 10 embeds in one, and 6000 characters
    for all of their text together (5800 here, room for a title)."""
    groups: list[list[str]] = []
    cur: list[str] = []
    n = 0
    for p in pages:
        if cur and (len(cur) == most or n + len(p) > total):
            groups.append(cur)
            cur, n = [], 0
        cur.append(p)
        n += len(p)
    return groups + ([cur] if cur else [])


class CardButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"clipp(?:er|a):(?P<action>[a-z]+):(?P<ref>\S+)"):  # clipper: on cards sent before #286
    """Every card button, also on cards posted before the bot (re)started."""

    def __init__(self, action: str, ref: str, label: str | None = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, row: int | None = None):
        super().__init__(discord.ui.Button(label=label or action, style=style, row=row,
                                           custom_id=f"clippa:{action}:{ref}"))
        self.action, self.ref = action, ref

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["ref"])

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await interaction.client.check(interaction)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_button(interaction, self.action, self.ref)


# The Retitle… button's form: (Kitsu column, actions.describe key, label, max length,
# multiline). Only fields you change are written. A value longer than Discord allows
# (4000) is left out of the form; edit it in Kitsu or with `clippa review`.
DETAILS = [("YouTube title", "title", "YouTube title", 100, False),
           ("YouTube description", "description", "Description (hashtags go below it)", 4000, True),
           ("Hashtags", "hashtags", "Hashtags (closing the description)", 500, False),
           ("Tags", "tags", "Tags, comma-separated (about 500 chars)", 4000, True),
           ("Playlist", "playlist", "Playlist", 150, False)]


def same_text(a: str, b: str) -> bool:
    """A form field left as it was: the same words, and the same blank lines between them.
    Discord may re-wrap text (so line breaks and spaces inside a paragraph don't count), but a
    blank line added or taken out is an edit, a second one too."""
    def words(t: str) -> list[str]:  # "" for each blank line: split() never yields one
        lines = (t or "").replace("\r\n", "\n").strip().split("\n")
        return [w for line in lines for w in (line.split() or [""])]
    return words(a) == words(b)


class Details(discord.ui.Modal):
    def __init__(self, bot: Bot, ref: str, row: dict):
        super().__init__(title="YouTube title and details", timeout=900)
        self.bot, self.ref, self.fields = bot, ref, []
        for col, key, label, max_len, multiline in DETAILS:
            shown = row.get(key) or ""
            if len(shown) > max_len:
                continue
            if col == "YouTube title" and row.get("uploaded"):   # edit_meta renames the live video
                label = "YouTube title (renames the live video)"
            field = discord.ui.TextInput(
                label=label, required=False, max_length=max_len, default=shown or None,
                style=discord.TextStyle.paragraph if multiline else discord.TextStyle.short)
            self.add_item(field)
            self.fields.append((col, field, shown))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        changes = {col: f.value for col, f, shown in self.fields if not same_text(f.value, shown)}
        await self.bot.apply(interaction, "details", self.ref, changes)


class Form(discord.ui.Modal):
    def __init__(self, bot: Bot, action: str, ref: str, default: str = "", placeholder: str = ""):
        title, label, required, max_len, multiline = FORMS[action]
        super().__init__(title=title, timeout=900)
        self.bot, self.action, self.ref = bot, action, ref
        self.field = discord.ui.TextInput(
            label=label, required=required, max_length=max_len, default=default[:max_len] or None,
            placeholder=placeholder[:100] or None,   # Discord's limit
            style=discord.TextStyle.paragraph if multiline else discord.TextStyle.short)
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.bot.apply(interaction, self.action, self.ref, self.field.value)


class BlindGuess(discord.ui.Modal):
    """I think it's…: a name, and why if you like."""

    def __init__(self, bot: Bot, bid: str):
        super().__init__(title="Who do you think it is?", timeout=900)
        self.bot, self.bid = bot, bid
        self.name = discord.ui.TextInput(label="Name", max_length=120)
        self.why = discord.ui.TextInput(label="Why (optional)", required=False, max_length=500,
                                        style=discord.TextStyle.paragraph,
                                        placeholder="he said he was in Vegas that week")
        self.add_item(self.name)
        self.add_item(self.why)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.bot.blind_answer(interaction, self.bid, name=self.name.value, why=self.why.value)


def blind_view(bid: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CardButton("blindguess", bid, "I think it's…", discord.ButtonStyle.primary))
    view.add_item(CardButton("blindnone", bid, "No idea"))
    view.add_item(CardButton("blindnot", bid, "Not ours"))
    return view


def view_for(components: list[dict]) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for i, row in enumerate(components):
        for c in row["components"]:
            if c["style"] == 5:
                view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label=c["label"],
                                                url=c["url"], row=i))
            else:
                _, action, ref = c["custom_id"].split(":", 2)
                view.add_item(CardButton(action, ref, c["label"], discord.ButtonStyle(c["style"]), i))
    return view


def first_allowed(dc: dict) -> int:
    """The first of [discord] allowed_user_ids as written (0 for none): who gets the DMs when
    [notify] user_id is empty. notify.user_ids is a set, which has no first."""
    ids = dc["allowed_user_ids"]
    ids = ids.replace(",", " ").split() if isinstance(ids, str) else list(ids)
    return int(ids[0]) if ids else 0


class Bot(discord.Client):

    def __init__(self, cfg: dict):
        super().__init__(intents=discord.Intents(guilds=True))
        self.cfg = cfg
        dc = cfg["discord"]
        self.allowed = notify.user_ids(dc)
        self.guild_id = int(dc["guild_id"]) if dc["guild_id"] else None
        self.tree = app_commands.CommandTree(self)
        self.lock = asyncio.Lock()  # one Kitsu job at a time
        self.started_at = datetime.now(UTC).isoformat(timespec="seconds")
        self._presence = ""
        self.public_warned: set[int] = set()  # #blinds channels found public, warned about this run
        self.offline_since: float | None = None  # when the gateway dropped (monotonic); None = connected
        register_commands(self)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(CardButton)
        guild = discord.Object(id=self.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        if self.cfg["discord"]["refresh_minutes"] > 0:
            self.loop.create_task(self.refresh_cards())
        if self.cfg["news"]["check_minutes"] > 0:
            self.loop.create_task(self.news_loop())
        if self.cfg["blinds"]["check_minutes"] > 0 and self.cfg["blinds"]["alert"] != "off":
            self.loop.create_task(self.blinds_loop())
        if self.cfg["notify"]["enabled"]:
            self.loop.create_task(self.notify_loop())
        self.loop.create_task(self.beat_loop())

    async def on_disconnect(self) -> None:
        if self.offline_since is None:
            self.offline_since = time.monotonic()
            log.info("disconnected from Discord; discord.py reconnects by itself")

    async def on_connect(self) -> None:
        self.offline_since = None

    async def on_resumed(self) -> None:
        self.offline_since = None

    async def on_ready(self) -> None:
        self.offline_since = None
        log.info(f"clippa bot ready as {self.user} in guild {self.guild_id}; "
                 f"{len(self.allowed)} allowed user(s)")
        await self.refresh_presence()

    async def refresh_presence(self) -> None:
        """Night Watch status line. Name, avatar and about stay in the Developer Portal."""
        try:
            line = await asyncio.to_thread(notify.presence_for, self.cfg)
            if line == self._presence:
                return
            await self.change_presence(activity=_activity(line))
            self._presence = line
            log.info("presence: %s", line)
        except Exception:  # a presence failure must not stop the heartbeat
            log.warning("presence not updated", exc_info=True)

    async def refresh_cards(self) -> None:
        """Edit cards whose Kitsu state changed outside Discord, every refresh_minutes."""
        await self.wait_until_ready()
        await asyncio.sleep(30)
        every = self.cfg["discord"]["refresh_minutes"] * 60
        while not self.is_closed():
            edited = 0
            down: set[str] = set()   # "Kitsu not reachable at <host>" lines: said once a pass, not per stream
            try:
                for d in await asyncio.to_thread(cardsync.stream_dirs, self.cfg):
                    try:  # one stream at a time, so buttons don't wait on the whole pass
                        edited += await self.blocking(cardsync.refresh_stream, self.cfg, d)
                    except UserError as e:
                        if not str(e).startswith(review.UNREACHABLE):
                            log.warning(f"card refresh {d.name}: {e}")
                        elif str(e) not in down:   # a show with its own Kitsu still gets its pass
                            down.add(str(e))
                            log.warning(f"card refresh: {e}; trying again in {every // 60} min")
            except (Exception, SystemExit):
                log.exception("card refresh failed")
            if edited:
                log.info(f"card refresh: {edited} card(s) updated")
            await asyncio.sleep(every)

    async def beat_loop(self) -> None:
        """The heartbeat `clippa services status`, the war room's Health panel and the checkup's
        services check read. None while the gateway is down: discord.py's retries keep the process
        alive, so a bot that can't get back would otherwise look up; after daemon.HEARTBEAT_S it
        reads as down (a drop of a minute or two doesn't)."""
        await self.wait_until_ready()
        while not self.is_closed():
            if self.offline_since is None:
                await asyncio.to_thread(daemon.beat, self.cfg, "bot", self.started_at,
                                        user=str(self.user), guild=self.guild_id)
                await self.refresh_presence()
            await asyncio.sleep(daemon.BEAT_S)

    async def news_loop(self) -> None:
        """Post the stories `clippa news check` (a serve job) found, every few minutes."""
        await self.wait_until_ready()
        await asyncio.sleep(90)  # after serve's first check
        while not self.is_closed():
            if news.watchlist(self.cfg):
                try:
                    await self.post_news()
                except (Exception, SystemExit):
                    log.exception("news: posting failed")
            await asyncio.sleep(NEWS_POST_S)

    async def blinds_loop(self) -> None:
        """Ask about the blinds `clippa blinds check` (a serve job) stored, every few minutes."""
        await self.wait_until_ready()
        await asyncio.sleep(120)  # after serve's first check
        while not self.is_closed():
            try:
                await self.post_blinds()
            except (Exception, SystemExit):
                log.exception("blinds: posting failed")
            await asyncio.sleep(BLINDS_POST_S)

    async def blinds_channel(self) -> discord.TextChannel:
        """[blinds] channel_id; else the text channel named [blinds] channel, made if missing and
        seen only by the bot and the allowed users. One that @everyone can see is used, with a
        warning (a DM once per cooldown): these are guesses about real people."""
        bc = self.cfg["blinds"]
        if bc["channel_id"]:
            channel = self.get_channel(int(bc["channel_id"])) or await self.fetch_channel(int(bc["channel_id"]))
        else:
            name = str(bc["channel"]).strip().lstrip("#").lower()
            if not name:
                raise ClipperError("set [blinds] channel (a name) or channel_id")
            guild = self.get_guild(self.guild_id) or await self.fetch_guild(self.guild_id)
            channel = discord.utils.get(guild.text_channels, name=name) or await self.private_channel(guild, name)
        if not isinstance(channel, discord.TextChannel):
            raise ClipperError("[blinds] channel_id: use a text channel (a digest is a thread in it)")
        if channel.permissions_for(channel.guild.default_role).view_channel and channel.id not in self.public_warned:
            self.public_warned.add(channel.id)  # once per run in the log; the DM has its cooldown
            log.warning(f"blinds: everyone in the server can see #{channel.name}")
            await asyncio.to_thread(alerts.send, self.cfg, "failure",
                                    f"Everyone in the server can see #{channel.name}, where the bot asks about "
                                    "gossip blinds. Make it private (only you and the bot).", key="blinds:public")
        return channel

    async def private_channel(self, guild: discord.Guild, name: str) -> discord.TextChannel:
        """Hidden from @everyone; the bot and the allowed users see it. Only permissions the
        bot's invite gave it can be granted here (wiki Discord-app)."""
        see = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                          send_messages_in_threads=True)
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            create_public_threads=True, send_messages_in_threads=True,
                                                            read_message_history=True),
                      **{discord.Object(id=u, type=discord.Member): see for u in self.allowed}}
        try:
            channel = await guild.create_text_channel(
                name, overwrites=overwrites, reason="clippa blinds",
                topic="Gossip blind items (clippa blinds): who do you think each one is about? Research for "
                      "you alone, never published.")
        except discord.Forbidden:
            raise ClipperError(f"couldn't make #{name}: give the bot Manage Channels, or make a private channel "
                               "by hand and set [blinds] channel_id") from None
        except discord.HTTPException as e:  # e.g. an allowed user id that isn't on the server
            raise ClipperError(f"couldn't make #{name} ({e.text or e.status}): check [discord] allowed_user_ids, "
                               "or make a private channel by hand and set [blinds] channel_id") from None
        log.info(f"blinds: made #{name} (private)")
        return channel

    async def post_blinds(self) -> None:
        """Alerts of their own first, then the day's digest once it is due: a message in the
        channel, and in its thread one message per blind."""
        cfg, quiet = self.cfg, discord.AllowedMentions.none()  # outside text: never a ping
        own = await asyncio.to_thread(blinds.own_alerts, cfg)
        if own:
            channel = await self.blinds_channel()
            for b in own:
                msg = await channel.send(blinds.alert_text(b), view=blind_view(b["id"]), allowed_mentions=quiet)
                await asyncio.to_thread(blinds.mark_alerted, cfg, b["id"], f"{channel.id}/{msg.id}")
            log.info(f"blinds: {len(own)} alert(s)")
        await self.post_reveals()
        day = await asyncio.to_thread(blinds.digest_due, cfg)  # after: a bad digest_at stops only the digest
        if not day:
            return
        channel = await self.blinds_channel()
        todo, more = await asyncio.to_thread(blinds.start_digest, cfg, day)
        if not todo:  # nothing new today: no digest
            return
        try:
            head = await channel.send(blinds.digest_head(day, len(todo), more), allowed_mentions=quiet)
        except discord.HTTPException:   # nothing of it went out: the day isn't used up
            await asyncio.to_thread(blinds.undo_digest, cfg, day)
            raise
        try:
            where = await head.create_thread(name=f"Blinds {day}", auto_archive_duration=10080)
        except discord.HTTPException as e:  # no Create Public Threads: the channel itself
            log.warning(f"blinds: no thread for the digest ({e.text or e.status}); posting in #{channel.name}")
            where = channel
        for n, b in enumerate(todo, 1):
            await where.send(blinds.alert_text(b, n), view=blind_view(b["id"]), allowed_mentions=quiet)
            await asyncio.to_thread(blinds.mark_digested, cfg, b["id"], day, str(where.id))
        log.info(f"blinds: digest {day}, {len(todo)} blind(s)")

    async def post_reveals(self) -> None:
        """A blind you answered was revealed: who the source says, and how your guess did, as a
        reply to its alert, in its digest's thread, or (asked in the war room) in the channel."""
        cfg, quiet = self.cfg, discord.AllowedMentions.none()
        todo = await asyncio.to_thread(blinds.reveal_follow_ups, cfg)
        if not todo:
            return
        channel = await self.blinds_channel()
        for b in todo:
            text, where = blinds.reveal_text(b), b["where"]
            try:
                if "reply" in where:
                    cid, mid = (int(x) for x in where["reply"].split("/"))
                    at = self.get_channel(cid) or await self.fetch_channel(cid)
                    await at.get_partial_message(mid).reply(text, allowed_mentions=quiet, mention_author=False)
                elif "thread" in where:
                    tid = int(where["thread"])
                    await (self.get_channel(tid) or await self.fetch_channel(tid)).send(text, allowed_mentions=quiet)
                else:
                    await channel.send(text, allowed_mentions=quiet)
            except discord.HTTPException as e:  # its alert or thread is gone: the channel has it
                log.warning(f"blinds: reveal of {b['id']} not where it was asked ({e.text or e.status}); in the channel")
                try:
                    await channel.send(text, allowed_mentions=quiet)
                except discord.HTTPException as e2:  # tried again next pass; the digest still goes
                    log.warning(f"blinds: reveal of {b['id']} not posted ({e2.text or e2.status})")
                    continue
            await asyncio.to_thread(blinds.mark_told, cfg, b["id"], b)

        log.info(f"blinds: {len(todo)} reveal follow-up(s)")

    async def blind_answer(self, interaction: discord.Interaction, bid: str, name: str = "", why: str = "",
                           none: bool = False, not_ours: bool = False) -> None:
        """Answer through blinds.answer, as the war room and the CLI do, then end the message
        with the answer (the buttons stay: a new answer replaces it)."""
        who = self.who(interaction)
        try:
            b = await asyncio.to_thread(blinds.answer, self.cfg, bid, name, why, none, not_ours, who=who)
        except ClipperError as e:
            await interaction.response.send_message(f"Nothing changed: {e}", ephemeral=True)
            return
        log.info(f"{who}: blind {bid} {b['status']}")
        await interaction.response.edit_message(
            content=blinds.answered_text(interaction.message.content if interaction.message else "", b),
            allowed_mentions=discord.AllowedMentions.none())

    async def notify_loop(self) -> None:
        """DM the queued notifications (#22, clippa/alerts.py) every minute."""
        await self.wait_until_ready()
        nc = self.cfg["notify"]
        uid = int(nc["user_id"] or first_allowed(self.cfg["discord"]))
        if not uid:
            log.warning("notify: no [notify] user_id or [discord] allowed_user_ids; no DMs")
            return
        link = ""  # the war room's tailnet URL for the DMs; serve knows it (and may not be up yet)
        share_down = 0.0
        while not self.is_closed():
            try:
                if not link and self.cfg["warroom"]["tailnet"]:
                    link = await asyncio.to_thread(serve.tailnet_link, self.cfg)
                msgs, files, st = await asyncio.to_thread(alerts.pending, self.cfg, link, digest.text)
                if msgs:
                    user = self.get_user(uid) or await self.fetch_user(uid)
                    for m in msgs:
                        try:
                            await user.send(**_dm_kwargs(m))
                        except discord.HTTPException as e:
                            if not refused_for_good(e.status):   # 429, 5xx: the whole batch next pass
                                raise
                            # Discord won't ever take this one: drop it, or the ones sent before
                            # it go out again every minute
                            log.warning(f"notify: Discord refused a DM ({e.status} {e.text}); dropped: {str(m)[:200]}")
                    log.info(f"notify: sent {len(files)} notification(s) in {len(msgs)} DM(s)")
                if files:  # sent, or skipped (kind off, cooldown): either way handled
                    await asyncio.to_thread(alerts.done, self.cfg, files, st)
                share_down = 0.0
            except OSError as e:  # the outbox lives on the streams share: say so directly
                log.warning(f"notify: {e}")
                if time.monotonic() - share_down > nc["cooldown_hours"] * 3600:
                    share_down = time.monotonic()
                    try:
                        user = self.get_user(uid) or await self.fetch_user(uid)
                        embed = notify.dm_embed(
                            "failure", f"The Clippa bot can't read the streams share: {e}",
                            title="Streams share")
                        await user.send(embed=discord.Embed.from_dict(embed))
                    except Exception:
                        log.exception("notify: DM failed")
            except (Exception, SystemExit):  # SystemExit would stop the event loop, and the bot
                log.exception("notify pass failed")
            await asyncio.sleep(60)

    async def news_channel(self):
        """[news] channel_id; else the text channel named [news] channel, made if missing; else
        the review channel. In a forum, one "News" post kept for it."""
        nc, dc = self.cfg["news"], self.cfg["discord"]
        name = str(nc["channel"]).strip().lstrip("#").lower()
        if not nc["channel_id"] and name:
            return await self.named_channel(name, "Headlines about the shows' people (clippa news): "
                                                  "Dismiss what isn't news, Tonight's context for the next stream")
        cid = int(nc["channel_id"] or dc["review_channel_id"] or 0)
        if not cid:
            raise ClipperError("set [news] channel (a name), channel_id or [discord] review_channel_id")
        channel = self.get_channel(cid) or await self.fetch_channel(cid)
        if not isinstance(channel, discord.ForumChannel):
            return channel
        path = news.home(self.cfg) / "discord.json"
        state = await asyncio.to_thread(news.jsonstate.read, path, {})
        if state.get("channel_id") == str(cid) and state.get("thread_id"):
            with contextlib.suppress(discord.NotFound):
                return self.get_channel(int(state["thread_id"])) or await self.fetch_channel(int(state["thread_id"]))
        made = await channel.create_thread(name="News", content="📰 Headlines about the shows' people "
                                           "(`clippa news`). Dismiss what isn't news; Tonight's context "
                                           "adds a story to the show's next stream.")
        await asyncio.to_thread(news.jsonstate.write, path, {"channel_id": str(cid), "thread_id": str(made.thread.id)})
        return made.thread

    async def named_channel(self, name: str, topic: str) -> discord.TextChannel:
        """The guild's text channel called name, made (with topic) if there is none."""
        guild = self.get_guild(self.guild_id) or await self.fetch_guild(self.guild_id)
        channel = discord.utils.get(guild.text_channels, name=name)
        if channel:
            return channel
        try:
            channel = await guild.create_text_channel(name, topic=topic[:1024], reason="clippa news")
        except discord.Forbidden:
            raise ClipperError(f"couldn't make #{name}: give the bot Manage Channels, or make the channel "
                               "by hand") from None
        log.info(f"news: made #{name}")
        return channel

    async def post_news(self) -> None:
        cfg = self.cfg
        todo = await asyncio.to_thread(news.unposted, cfg)
        due = await asyncio.to_thread(news.due_suggestions, cfg) if cfg["news"]["preshow_minutes"] > 0 else []
        if not todo and not due:
            return
        channel = await self.news_channel()
        quiet = discord.AllowedMentions.none()  # headlines are outside text: never a ping
        for s in todo:
            view = discord.ui.View(timeout=None)
            view.add_item(CardButton("newsctx", str(s["id"]), "Tonight's context", discord.ButtonStyle.primary))
            view.add_item(CardButton("newsdismiss", str(s["id"]), "Dismiss"))
            msg = await channel.send(news.post_text(cfg, s), view=view, allowed_mentions=quiet)
            await asyncio.to_thread(news.mark, cfg, s["id"], posted_at=news.iso(news.now()), message_id=str(msg.id))
        for d in due:
            # The button carries the suggestion's number; its stories are kept with it.
            n = await asyncio.to_thread(news.mark_suggested, cfg, d["slot"], d["show"], d["stories"])
            view = discord.ui.View(timeout=None)
            view.add_item(CardButton("newsctx", f"s{n}", f"Context for {d['show_name']}"[:80],
                                     discord.ButtonStyle.primary))
            start = datetime.fromisoformat(d["start"])
            text = (f"🗞️ **{d['show_name']}** usually starts <t:{int(start.timestamp())}:R>. In the news today "
                    "about its people:\n" + "\n".join(f"- #{i} {h}" for i, h in zip(d["stories"], d["headlines"])))
            await channel.send(text[:1990], view=view, allowed_mentions=quiet)
        log.info(f"news: posted {len(todo)} story(ies), {len(due)} pre-show suggestion(s)")

    async def news_button(self, interaction: discord.Interaction, action: str, ref: str) -> None:
        """newsdismiss <id>; newsctx <id> (a story) or s<n> (a pre-show suggestion) shows the
        context text exactly as it would be queued, with an Add button (newsadd <show>.<id> or
        s<n>) that queues it for the show's next stream."""
        cfg, quiet = self.cfg, discord.AllowedMentions.none()
        show = ""
        try:
            if re.fullmatch(r"s\d+", ref):   # a suggestion; a show key may start with s too (studio.42)
                show, ids = await asyncio.to_thread(news.suggestion, cfg, int(ref[1:]))
            else:
                show, _, ids_text = ref.rpartition(".")
                ids = [int(x) for x in ids_text.split("-")]
        except ValueError:
            await interaction.response.send_message(f"Bad news button {ref}", ephemeral=True)
            return
        except ClipperError as e:
            await interaction.response.send_message(f"Nothing changed: {e}", ephemeral=True)
            return
        show = "" if show == "-" else show
        who = self.who(interaction)
        try:
            if action == "newsdismiss":
                await asyncio.to_thread(news.dismiss, cfg, ids)
                log.info(f"{who}: news dismiss {ids}")
                await interaction.response.edit_message(
                    content=f"~~{interaction.message.content[:1900]}~~\nDismissed by {interaction.user.name}.",
                    view=None, allowed_mentions=quiet)
            elif action == "newsctx":
                found = await asyncio.to_thread(news.stories, cfg, 3, ids)
                found.sort(key=lambda s: ids.index(s["id"]))
                text, used = news.context_block(found)  # what Add queues, whole (at most CONTEXT_MAX)
                show = show or (await asyncio.to_thread(news.story_show, cfg, found[0]) if found else "")
                view = discord.ui.View(timeout=None)
                add_ref = ref if re.fullmatch(r"s\d+", ref) else f"{show or '-'}.{'-'.join(map(str, used))}"
                view.add_item(CardButton("newsadd", add_ref, "Add it", discord.ButtonStyle.success))
                await interaction.response.send_message(
                    f"For {news.show_names(cfg).get(show, show) or 'which show? (`clippa news context --show`)'}'s "
                    f"next stream, [scoring] stream_context gets:\n> {text}"[:2000],
                    view=view if show and used else None, ephemeral=True, allowed_mentions=quiet)
            elif action == "newsadd":
                e = await asyncio.to_thread(news.set_context, cfg, ids, show, who)
                log.info(f"{who}: news context {e['stories']} for {e['show']}")
                await interaction.response.edit_message(
                    content=f"Added to {news.show_names(cfg).get(e['show'], e['show'])}'s next stream: "
                            f"the worker puts it in that stream's config.toml before scoring.", view=None)
        except ClipperError as e:
            if interaction.response.is_done():
                await interaction.followup.send(f"Nothing changed: {e}", ephemeral=True)
            else:
                await interaction.response.send_message(f"Nothing changed: {e}", ephemeral=True)

    async def check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.allowed and interaction.guild_id == self.guild_id:
            return True
        msg = "You're not on this bot's allowlist."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        log.warning(f"refused {interaction.user} ({interaction.user.id})")
        return False

    async def blocking(self, fn, *args, **kwargs):
        """Run Clippa code (sync, may print or raise ClipperError) off the event loop."""
        def run():
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    return fn(*args, **kwargs)
            except (ClipperError, SystemExit) as e:
                raise UserError(str(e), isinstance(e, actions.PartlyDone)) from None
            finally:
                if out.getvalue().strip():
                    log.info(out.getvalue().rstrip())
        async with self.lock:
            return await asyncio.to_thread(run)

    def who(self, interaction: discord.Interaction) -> str:
        return f"Discord @{interaction.user.name}"

    # ---------- buttons ----------

    async def on_button(self, interaction: discord.Interaction, action: str, ref: str) -> None:
        if action.startswith("news"):
            await self.news_button(interaction, action, ref)
            return
        if action == "blindguess":
            await interaction.response.send_modal(BlindGuess(self, ref))
            return
        if action in ("blindnone", "blindnot"):
            await self.blind_answer(interaction, ref, none=action == "blindnone", not_ours=action == "blindnot")
            return
        if action == "retitle":
            try:
                item = actions.resolve(self.cfg, ref)
                row = actions.describe(self.cfg, item.stream_dir, links=False)[item.key]   # files only: 3 s to open the form
            except (ClipperError, KeyError) as e:
                await interaction.response.send_message(f"Can't edit {ref}: {e}", ephemeral=True)
                return
            await interaction.response.send_modal(Details(self, ref, row))
            return
        if action in FORMS:
            default = ""
            if action in ("pin", "thumbtext", "rtfix"):
                try:
                    item = actions.resolve(self.cfg, ref)
                    row = actions.describe(self.cfg, item.stream_dir, links=False)[item.key]   # no Kitsu read
                    default = row[{"pin": "publish_at", "thumbtext": "thumb_text", "rtfix": "comment"}[action]]
                except (ClipperError, KeyError):
                    pass
            await interaction.response.send_modal(Form(self, action, ref, default,   # Form cuts it to the field's length
                                                       plan_question(self.cfg, ref) if action == "rtanswer" else ""))
            return
        await interaction.response.defer()
        await self.apply(interaction, action, ref, "")

    def do(self, action: str, ref: str, text, who: str) -> tuple[dict, str]:
        """text: what the form said; for "details", {Kitsu column: new value}."""
        if action == "resplit":
            try:
                item = actions.resolve(self.cfg, ref)
            except ClipperError:
                # Not a review item: the notice button. Record the ask, no model call.
                return {"unreviewed": True, "short": ref}, actions.ask_resplit(self.cfg, ref, who)
            return actions.resplit(self.cfg, item, who), ""
        item = actions.resolve(self.cfg, ref)
        if action == "details":  # the bot's name for an edit; its form gives {column: value}
            row = actions.decide(self.cfg, item, "edit", who, values=text)
        else:  # hold flips (on=None), as the card's one Hold button does
            row = actions.decide(self.cfg, item, action, who, text=text)
        row, note = actions.replan(self.cfg, item, action, row, via=serve.replan)
        return row, f"; {note}" if note else ""

    async def apply(self, interaction: discord.Interaction, action: str, ref: str, text) -> None:
        who = self.who(interaction)
        log.info(f"{who}: {action} {ref} {text!r}")
        if action in RETAKE_ANSWERS:   # ref~tag: the plan the message shows (retake.plan_tag)
            ref, _, tag = ref.partition("~")
            await self.retake_answer(interaction, RETAKE_ANSWERS[action], ref, text, who, tag)
            return
        offered = action == "rtfix"   # #306: the reject's offer, on a message of its own
        if offered:
            action = "changes"
        try:
            row, note = await self.blocking(self.do, action, ref, text, who)
        except UserError as e:   # #10: a YouTube rename that went through isn't "nothing changed"
            await interaction.followup.send(f"{'Only partly done' if e.partly_done else 'Nothing changed'}: {e}",
                                            ephemeral=True)
            return
        if row.get("unreviewed"):
            await interaction.followup.send(note, ephemeral=True)
            return
        embed, comps = notify.card(row)
        if interaction.message and not offered:
            kwargs = {}
            thumb = action == "thumbtext" and row["thumbnail"] is not None
            if thumb:  # the re-rendered .jpg in place of the old one, preview kept
                kwargs["attachments"] = [
                    *(a for a in interaction.message.attachments
                      if not a.filename.lower().endswith(".jpg")),
                    discord.File(row["thumbnail"])]
            # the buttons too: remember_row signs embed and buttons, so a card whose buttons
            # changed (a resplit, a YouTube link) must show them or no pass would ever fix it
            await interaction.edit_original_response(embed=discord.Embed.from_dict(embed),
                                                     view=view_for(comps), **kwargs)
            with contextlib.suppress(Exception):  # so the next refresh pass skips this card

                cardsync.remember_row(row, interaction.message.id, thumb)
        verb = actions.done_word(action, row)   # #499: the same words as the war room and chat
        if action == "details":
            verb = "Changed the " + ", ".join(c.replace("YouTube ", "") for c in text).lower()
        if action == "changes" and self.cfg["retake"]["auto"]:
            try:
                await asyncio.to_thread(serve.start_retake, self.cfg)
                note += "; Clippa is working on it and will post the new version here"
            except ClipperError as e:
                note += f"; retake not started ({e}); serve's next check will"
        if action == "reject" and row.get("retake_offer"):   # #306: a reason that reads like a fix
            view = discord.ui.View(timeout=None)
            view.add_item(CardButton("rtfix", row["short"], label="Make it a retake instead",
                                     style=discord.ButtonStyle.primary))
            await interaction.followup.send(f"{verb} in Kitsu: `{row['short']}`{note}. The reason reads like "
                                            "something a retake could fix: make it one instead?",
                                            view=view, ephemeral=True)
            return
        await interaction.followup.send(f"{verb} in Kitsu: `{row['short']}`{note}.", ephemeral=True)


    async def retake_answer(self, interaction: discord.Interaction, verb: str, ref: str, text: str,
                            who: str, tag: str = "") -> None:
        """#306: Apply / Change it / Cancel on a retake plan's message. The buttons go once it is
        answered, and the message says by whom."""
        def answer() -> dict:
            item = actions.resolve(self.cfg, ref)
            if verb == "undo":
                return actions.retake_undo(self.cfg, item, who)
            return actions.retake_answer(self.cfg, item, verb, who, text, tag)
        try:
            await self.blocking(answer)
        except (UserError, ClipperError) as e:
            await interaction.followup.send(f"Nothing changed: {e}", ephemeral=True)
            return
        done = {"apply": "Applied", "change": "Asked for changes", "cancel": "Cancelled", "undo": "Undo asked"}[verb]
        if verb == "undo":   # a review card: its other buttons stay; this one goes
            note = "; Clippa is putting it back and will post the new version here"
            try:
                await asyncio.to_thread(serve.start_retake, self.cfg)
            except ClipperError as e:
                note = f"; not started ({e}); serve's next check will"
            await interaction.followup.send(f"Undoing the last retake of `{ref}`{note}.", ephemeral=False)
            return
        if interaction.message:
            with contextlib.suppress(discord.HTTPException):
                await interaction.edit_original_response(
                    content=f"{interaction.message.content}\n**{done}** by {who}"
                            + (f": {text[:300]}" if verb == "change" else ""), view=None)
        note = ""
        if verb != "cancel":
            try:
                await asyncio.to_thread(serve.start_retake, self.cfg)
                note = ("; Clippa is making it and will post the new version here" if verb == "apply"
                        else "; Clippa is planning it again and will post the new plan here")
            except ClipperError as e:
                note = f"; not started ({e}); serve's next check will"
        await interaction.followup.send(f"{done} the retake plan for `{ref}`{note}.", ephemeral=True)


def register_commands(bot: Bot) -> None:  # noqa: C901
    tree, cfg = bot.tree, bot.cfg

    async def streams(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=d.name, value=d.name)
                for d in reversed(actions.review_dirs(cfg)) if current in d.name][:25]

    async def guard(interaction: discord.Interaction) -> bool:
        return await bot.check(interaction)
    tree.interaction_check = guard

    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        if not isinstance(error, app_commands.CheckFailure):  # refusals are answered in check()
            raise error
    tree.on_error = on_error

    async def fail(interaction: discord.Interaction, e: Exception) -> None:
        await interaction.followup.send(f"Error: {e}", ephemeral=True)

    @tree.command(description="Decision counts per stream, and what's scheduled")
    async def status(interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        try:
            s = await bot.blocking(actions.status, cfg, True)
        except UserError as e:
            return await fail(interaction, e)
        lines = []
        for st in s["streams"]:
            c = st["counts"]
            parts = [f"{c[k]} {k.replace('_', ' ')}" for k in
                     ("pending", "changes_requested", "approved", "rejected") if c.get(k)]
            held = f", {st['held']} held" if st["held"] else ""
            lines.append(f"[{st['date']}]({st['episode_url']}) `{st['stream']}`: "
                         f"{', '.join(parts) or 'empty'}{held}")
        nxt = s["next"]
        lines.append(f"\n**Schedule:** {s['next_7_days']} releases in the next 7 days, "
                     f"{s['uploaded']} uploaded"
                     + (f"\nNext: {nxt['publish_at'][:16].replace('T', ' ')} · {nxt['title']}"
                        if nxt else ""))
        await interaction.followup.send(embed=discord.Embed(
            title="Clippa status", description="\n".join(lines)[:4096], color=notify.COLORS["accent"]))

    @tree.command(description="Items waiting on a decision, with Kitsu links")
    @app_commands.describe(stream="only this stream", all="every item, decided or not")
    @app_commands.autocomplete(stream=streams)
    async def pending(interaction: discord.Interaction, stream: str | None = None, all: bool = False):
        await interaction.response.defer(thinking=True)
        try:
            rows = await bot.blocking(actions.list_items, cfg, stream, all, True)
        except UserError as e:
            return await fail(interaction, e)
        if not rows:
            return await interaction.followup.send("Nothing waiting for review.")
        lines = [f"`{r['short']}` {length(r['duration_s'])} "
                 f"[{r['title'][:80]}]({r['kitsu_url']}) · {actions.decision_text(r)}"
                 for r in rows]
        for i, group in enumerate(message_groups(chunks(lines))):
            await interaction.followup.send(embeds=[
                discord.Embed(title=f"{len(rows)} items" if i + j == 0 else None,
                              description=p, color=notify.COLORS["accent"])
                for j, p in enumerate(group)])

    @tree.command(description="Show one item's card and buttons")
    @app_commands.describe(item="e.g. c03 or kick-131151926/s02", preview="attach the preview video")
    async def item(interaction: discord.Interaction, item: str, preview: bool = False):
        await interaction.response.defer(thinking=True)

        def load():
            it = actions.resolve(cfg, item)
            row = actions.refresh(cfg, it)
            dc = config.for_stream(cfg, it.stream_dir)["discord"]   # its show's preview size, as its card had
            files = [notify.discord_preview(row, dc)[0]] if preview else []
            return row, files + ([row["thumbnail"]] if row["thumbnail"] else [])
        try:
            row, files = await bot.blocking(load)
        except UserError as e:
            return await fail(interaction, e)
        embed, comps = notify.card(row)
        await interaction.followup.send(embed=discord.Embed.from_dict(embed), view=view_for(comps),
                                        files=[discord.File(f) for f in files])

    @tree.command(name="schedule", description="Upcoming releases from schedule.json")
    @app_commands.describe(days="how far ahead", replan="rerun clippa schedule first (syncs Kitsu)")
    async def schedule_cmd(interaction: discord.Interaction, days: int = 7, replan: bool = False):
        await interaction.response.defer(thinking=True)
        try:
            if replan:
                await bot.blocking(serve.replan, cfg, True)
            entries = await bot.blocking(schedule.upcoming, cfg, days)
        except UserError as e:
            return await fail(interaction, e)
        zone = config.base(cfg)["schedule"]["timezone"]
        tz = ZoneInfo(zone)
        lines = [f"`{datetime.fromisoformat(e['publish_at']).astimezone(tz):%a %m-%d %H:%M}` "
                 f"{e['kind']} · {e['title'][:80]}"
                 + (" · uploaded" if e.get("status") == "uploaded" else "")
                 + (" · pinned" if e.get("source") == "pinned" else "") for e in entries]
        for i, group in enumerate(message_groups(chunks(lines or ["Nothing scheduled."]))):
            await interaction.followup.send(embeds=[
                discord.Embed(title=f"Next {days} days ({zone})" if i + j == 0 else None,
                              description=p, color=notify.COLORS["accent"]) for j, p in enumerate(group)])

    @tree.command(description="Post a stream's review cards to the review channel")
    @app_commands.describe(stream="stream id", force="repost items already posted")
    @app_commands.autocomplete(stream=streams)
    async def post(interaction: discord.Interaction, stream: str, force: bool = False):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            n = await bot.blocking(notify.post, actions.stream_dir(cfg, stream), cfg, None, force)
        except UserError as e:
            return await fail(interaction, e)
        await interaction.followup.send(f"Posted {n} cards for `{stream}`.", ephemeral=True)


def run(cfg: dict) -> None:
    dc = cfg["discord"]
    if not notify.user_ids(dc):
        raise ClipperError("set [discord] allowed_user_ids (your Discord user id) in clipper.toml")
    if not dc["guild_id"]:
        raise ClipperError("set [discord] guild_id (your server's id) in clipper.toml")
    daemon.setup_logging(cfg["paths"]["bot_log"])
    try:
        lock = daemon.single_instance(cfg, "bot")
    except ClipperError as e:
        log.error(str(e))
        raise
    log.info(f"clippa bot starting (pid {os.getpid()}); card refresh every "
             f"{dc['refresh_minutes']} min; clippa serve at {serve.url(cfg)}")
    try:
        Bot(cfg).run(notify.token(cfg), log_handler=None)
    except BaseException as e:
        if not isinstance(e, KeyboardInterrupt):
            log.exception("clippa bot stopped")
        raise
    finally:
        lock.close()
    log.info("clippa bot stopped")

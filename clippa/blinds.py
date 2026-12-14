"""`clippa blinds` (#111, steps 1 and 2): collect gossip blind items, read their clues, pair
twins, and pick what the bot asks you about in Discord.

    clippa blinds check [--backfill DAYS] [--no-clues] [--dry-run]
                                    fetch each source, store new blinds and reveals, read the
                                    clues of what is unread, pair twins across sources
    clippa blinds list [--days 14] [--status S] [--source NAME] [--all] [--json]
    clippa blinds show <blind> [--json]
    clippa blinds guess "<text>" [--no-clues]   a blind from anywhere else, by hand
    clippa blinds answer <blind> "<name>" [--why "..."] | --none | --not-ours
    clippa blinds sources          each source: last fetch, error, how many stored

A blind is a gossip item with the name left out and clues left in. The user is asked first
who it is about (here, in the war room or in Discord), and only then does clippa investigate
(step 3); reveals score both guesses (step 4).

Sources are [[blinds.sources]] entries, none by default: name, feed, kind (the parser:
"blogger", "wordpress", "rss"), and the title patterns that pick blinds (`blind`) and reveals
(`reveal`) out of the feed; anything else in the feed is skipped. A Blogger blog numbers its
blinds afresh each day ("Blind Item #16"), so such a blind's id is its source, date and number.
`--backfill DAYS` pages back through a feed (Blogger's start-index, WordPress's paged).

The clue pass ([blinds] clues_model, prompts/blinds_clues_<v>.md) reads each unread blind
and returns its clues (each typed, weighted by [blinds] weights), the claim, the fields it
points at, whether it could be about someone this install follows (`clippa people` and
the news watchlist), and flags for a sensitive claim or a private person. It never guesses
a name: the user's guess comes first and must be their own. Tags (source, field, sensitive,
private, ours) are what [blinds] hide filters on. Twins from different sources within
pair_days are paired (prompts/blinds_pair_<v>.md) so they are asked, and later answered, as
one event.

Alerts (step 2): serve runs `blinds check` every [blinds] check_minutes; the bot posts what
own_alerts and start_digest pick ([blinds] alert: a digest a day at digest_at, an alert of its
own for each or for the ones that could be ours) and answers through answer(). Private-person,
hidden and (unless sensitive_alerts) sensitive blinds are never posted, nor old ones.

Everything is in [paths] news/blinds/blinds.sqlite. The blind's text is kept (it is short
and it is the input); linked articles are never fetched, and nothing here is ever published.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import news
from .errors import ClipperError

KINDS = ("blogger", "wordpress", "rss")
CLUE_TYPES = ("profession", "platform", "fame", "relationship", "when", "where", "event", "hint", "other")
SENSITIVE = ("crime", "health", "sexuality", "abuse", "minors")
STATUSES = ("unread", "waiting", "answered", "no_idea", "not_ours", "reveal")
TEXT_MAX = 6000
PAGE = 150            # Blogger's largest page
CLUE_BATCH = 10
MAX_TRIES = 3         # a blind the clue pass refuses or skips this often is asked about without clues
PAIR_POOL = 60
A = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"

SCHEMA = """
CREATE TABLE IF NOT EXISTS blinds (id TEXT PRIMARY KEY, source TEXT, kind TEXT, title TEXT, url TEXT,
    published TEXT, day TEXT, seen_at TEXT, text TEXT, edited_at TEXT, status TEXT,
    clues TEXT, claim TEXT, fields TEXT, ours INTEGER, sensitive TEXT, private INTEGER, clued_at TEXT,
    clue_model TEXT, clue_tries INTEGER DEFAULT 0, pair TEXT, pair_why TEXT, guesses TEXT, history TEXT, claim_token TEXT, claimed_at TEXT,
    paired_at TEXT, alerted_at TEXT, alert_msg TEXT, digest_day TEXT);
CREATE INDEX IF NOT EXISTS blinds_status ON blinds(status);
CREATE INDEX IF NOT EXISTS blinds_published ON blinds(published);
CREATE TABLE IF NOT EXISTS sources (name TEXT PRIMARY KEY, etag TEXT, modified TEXT, fetched_at TEXT,
    error TEXT, items INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS digests (day TEXT PRIMARY KEY, posted_at TEXT, thread TEXT, blinds INTEGER DEFAULT 0);
"""
ADDED = ("paired_at", "alerted_at", "alert_msg", "digest_day",  # columns a store from before them lacks
         "revealed", "reveal_id", "revealed_at", "reveal_of", "reveal_score",  # step 4's: added by connect()
         "reveal_told")  # when the bot told you the reveal of a blind you had answered

CLUES_SCHEMA = {
    "type": "object",
    "properties": {"blinds": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "i": {"type": "integer"},
            "clues": {"type": "array", "items": {
                "type": "object",
                "properties": {"type": {"type": "string", "enum": list(CLUE_TYPES)}, "text": {"type": "string"}},
                "required": ["type", "text"], "additionalProperties": False}},
            "claim": {"type": "string"},
            "fields": {"type": "array", "items": {"type": "string"}},
            "could_be_ours": {"type": "boolean"},
            "sensitive": {"type": "array", "items": {"type": "string", "enum": list(SENSITIVE)}},
            "private": {"type": "boolean"},
        },
        "required": ["i", "clues", "claim", "fields", "could_be_ours", "sensitive", "private"],
        "additionalProperties": False}}},
    "required": ["blinds"],
    "additionalProperties": False,
}

PAIR_SCHEMA = {
    "type": "object",
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object",
        "properties": {"i": {"type": "integer"}, "id": {"type": "string"}, "why": {"type": "string"}},
        "required": ["i", "id", "why"], "additionalProperties": False}}},
    "required": ["pairs"],
    "additionalProperties": False,
}


# ---------- storage ----------

def home(cfg: dict) -> Path:
    d = news.home(cfg) / "blinds"
    d.mkdir(parents=True, exist_ok=True)
    return d


def store_path(cfg: dict) -> Path:
    """Where blinds.sqlite is, without creating its folder (backup reads it, may find none)."""
    return Path(cfg["paths"]["news"]) / "blinds" / "blinds.sqlite"


def snapshot(cfg: dict, dest: Path) -> tuple[Path, str] | None:
    """A consistent copy of the store, taken with SQLite's backup API (safe while serve writes)
    and checked with integrity_check -> (copy, problem), problem "" when the check passed. When
    SQLite can't read the store at all, the copy is the raw file. A damaged copy is still
    returned: for a repair, it beats none. None when there is no store yet."""
    src = store_path(cfg)
    if not src.is_file():
        return None
    out = dest / "blinds.sqlite"
    out.unlink(missing_ok=True)
    try:
        a = sqlite3.connect(src, timeout=30)
        try:
            b = sqlite3.connect(out)
            try:
                a.backup(b)
                ok = b.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                b.close()
        finally:
            a.close()
    except sqlite3.OperationalError as e:
        out.unlink(missing_ok=True)
        if re.search(r"locked|busy", str(e), re.I):   # a long write by serve: next time, not a torn raw copy
            raise BlindsBusy(str(e)) from None
        shutil.copy2(src, out)
        return out, f"SQLite couldn't read it ({e}); the raw file is copied"
    except sqlite3.DatabaseError as e:   # not a database, malformed: the raw file beats nothing for a repair
        out.unlink(missing_ok=True)
        shutil.copy2(src, out)
        return out, f"SQLite couldn't read it ({e}); the raw file is copied"
    return out, "" if ok == "ok" else f"integrity_check: {ok}"


class BlindsBusy(ClipperError):
    """The store stayed locked past the timeout: left out of this backup, nothing wrong with it."""


def connect(cfg: dict) -> sqlite3.Connection:
    db = sqlite3.connect(home(cfg) / "blinds.sqlite", timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    have = {r["name"] for r in db.execute("PRAGMA table_info(blinds)")}
    for col in (c for c in ADDED if c not in have):
        db.execute(f"ALTER TABLE blinds ADD COLUMN {col} TEXT")
    db.commit()
    return db


def as_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("clues", "fields", "sensitive", "guesses", "history"):
        d[k] = json.loads(d[k]) if d.get(k) else []
    d["ours"], d["private"] = bool(d["ours"]), bool(d["private"])
    for k in ("claim_token", "claimed_at", "clue_tries", "paired_at", "alerted_at", "alert_msg", "digest_day"):
        d.pop(k, None)
    return d


def get(db: sqlite3.Connection, bid: str) -> dict:
    row = db.execute("SELECT * FROM blinds WHERE id = ?", (bid,)).fetchone()
    if row is None:
        hits = db.execute("SELECT id FROM blinds WHERE id LIKE ? ORDER BY id LIMIT 3", (f"%{bid}%",)).fetchall()
        more = f" (did you mean {', '.join(h['id'] for h in hits)}?)" if hits else ""
        raise ClipperError(f"no blind {bid!r}{more}")
    return as_dict(row)


# ---------- sources ----------

def source_list(cfg: dict) -> list[dict]:
    """The configured sources, checked: a name, a feed, a known kind, patterns that compile."""
    out = []
    for s in cfg["blinds"]["sources"]:
        name, feed, kind = s.get("name", ""), s.get("feed", ""), s.get("kind", "rss")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name or ""):
            raise ClipperError(f"[[blinds.sources]] name {name!r}: lowercase letters, digits, - and _ (it starts each id)")
        if name == "hand":
            raise ClipperError("[[blinds.sources]] name 'hand' is kept for blinds pasted by hand")
        if not feed.startswith(("http://", "https://")):
            raise ClipperError(f"[[blinds.sources]] {name}: feed must be a URL")
        if kind not in KINDS:
            raise ClipperError(f"[[blinds.sources]] {name}: kind must be one of {', '.join(KINDS)}")
        try:
            blind, reveal = re.compile(s.get("blind") or "(?i)blind"), re.compile(s.get("reveal") or "(?i)reveal")
        except re.error as e:
            raise ClipperError(f"[[blinds.sources]] {name}: bad pattern ({e})") from None
        out.append({"name": name, "feed": feed, "kind": kind, "blind": blind, "reveal": reveal})
    if len({s["name"] for s in out}) != len(out):
        raise ClipperError("[[blinds.sources]]: two sources share a name")
    return out


def page_url(feed: str, kind: str, page: int) -> str:
    """The feed's page-th page, 0 first. Blogger newest-published first at its largest page size
    with start-index, all set here over any in the feed's own query (Blogger ignores max-results without a
    start-index: 25 posts, then the second page would skip the rest); WordPress by paged; an
    rss source has only its one page."""
    parts = urlsplit(feed)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if kind == "blogger":
        query = [(k, v) for k, v in query if k not in ("max-results", "start-index")]
        query = [(k, v) for k, v in query if k != "orderby"]
        query += [("orderby", "published"), ("max-results", str(PAGE)), ("start-index", str(1 + PAGE * page))]
    elif page and kind == "wordpress":
        query = [(k, v) for k, v in query if k != "paged"] + [("paged", str(page + 1))]
    elif page:
        raise ClipperError("an rss source has no pages to go back through")
    return urlunsplit(parts._replace(query=urlencode(query)))


def pages(src: dict, since: datetime | None, max_pages: int, etag: str | None = None,
          modified: str | None = None):
    """(page, entries, etag, modified) per fetched page: the first only, or with since back to
    then (at most max_pages). The first page is fetched with etag/modified, so an unchanged
    feed yields nothing, and paging stops at a page wholly older than since, or with nothing
    not seen on an earlier one (a feed past its end may repeat its last page)."""
    seen: set[str] = set()
    for page in range(max_pages if since else 1):
        body, et, mod = news.fetch(page_url(src["feed"], src["kind"], page),
                                   *((etag, modified) if page == 0 else (None, None)))
        if body is None:
            return
        items = entries(body)
        uids = {e["uid"] or e["url"] for e in items}
        if page and not uids - seen:
            return
        seen |= uids
        yield page, items, et, mod
        # Past the start once a whole page is older (robust to a post edited out of order).
        newest = max((w for w in (news.when(e["published"]) for e in items) if w), default="")
        if not since or not items or src["kind"] == "rss" or (newest and newest < news.iso(since)):
            return


def entries(body: bytes) -> list[dict]:
    """RSS 2.0 or Atom -> [{uid, url, title, published (as written), html}], full content kept."""
    root = ET.fromstring(body)
    out = []
    for it in root.iter("item"):
        out.append({"uid": (it.findtext("guid") or it.findtext("link") or "").strip(),
                    "url": (it.findtext("link") or "").strip(),
                    "title": news.clean(it.findtext("title"), 300),
                    "published": (it.findtext("pubDate") or "").strip(),
                    "html": it.findtext(CONTENT) or it.findtext("description") or ""})
    for e in root.iter(f"{A}entry"):
        link = next((x.get("href") for x in e.findall(f"{A}link") if x.get("rel", "alternate") == "alternate"), "")
        content = e.find(f"{A}content")
        summary = e.find(f"{A}summary")
        out.append({"uid": (e.findtext(f"{A}id") or link or "").strip(), "url": (link or "").strip(),
                    "title": news.clean(e.findtext(f"{A}title"), 300),
                    "published": (e.findtext(f"{A}published") or e.findtext(f"{A}updated") or "").strip(),
                    "html": "".join(content.itertext()) if content is not None
                    else "".join(summary.itertext()) if summary is not None else ""})
    return [x for x in out if x["title"] and (x["uid"] or x["url"])]


def text_of(html_text: str) -> str:
    """The post's words: tags out, entities read, paragraphs kept as line breaks."""
    t = re.sub(r"(?i)<\s*(br|/p|/div|/li)\b[^>]*>", "\n", html_text or "")
    t = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(t)))
    lines = [" ".join(x.split()) for x in t.splitlines()]
    return "\n".join(x for x in lines if x).strip()[:TEXT_MAX]


def day_of(published: str) -> str:
    """The post's own calendar day, as the source wrote it (Blogger's numbering restarts on it)."""
    m = re.match(r"\d{4}-\d{2}-\d{2}", published or "")
    if m:
        return m.group(0)
    iso_t = news.when(published)
    return iso_t[:10] if iso_t else news.now().date().isoformat()


def classify(src: dict, title: str) -> str | None:
    """"reveal", "blind" or None (anything else in the feed). Reveals first: "Blind Items
    Revealed" matches both."""
    if src["reveal"].search(title):
        return "reveal"
    if src["blind"].search(title):
        return "blind"
    return None


def blind_id(src: dict, kind: str, e: dict) -> str:
    """Blogger: source-day-b16 / -r4 (numbers restart each day, blinds and reveals apart);
    else the source and a hash of the entry's id."""
    m = re.search(r"#\s*(\d+)", e["title"])
    if src["kind"] == "blogger" and m:
        return f"{src['name']}-{day_of(e['published'])}-{kind[0]}{int(m.group(1))}"
    return f"{src['name']}-{hashlib.sha1((e['uid'] or e['url']).encode()).hexdigest()[:10]}"


def store(db: sqlite3.Connection, src: dict, items: list[dict], since: datetime | None = None) -> tuple[int, int]:
    """New blinds and reveals from one source -> (new, edited). An entry seen before whose text
    changed is updated (an answer added to a blind later is how some sources reveal); the text it
    had goes into its history, in the same statement, so a concurrent answer's entry isn't lost."""
    t, new, edited = news.iso(news.now()), 0, 0
    for e in items:
        kind = classify(src, e["title"])
        if kind is None:
            continue
        published = news.when(e["published"]) or t
        if since and datetime.fromisoformat(published) < since:
            continue
        bid, text = blind_id(src, kind, e), text_of(e["html"])
        if not text:
            continue
        before = edited

        # OR IGNORE: a check by hand and serve's can store the same post at once.
        if db.execute("INSERT OR IGNORE INTO blinds (id, source, kind, title, url, published, day, seen_at, text, "
                      "status, guesses, history) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]')",
                      (bid, src["name"], kind, e["title"], e["url"], published, day_of(e["published"]), t, text,
                       "reveal" if kind == "reveal" else "unread")).rowcount:
            new += 1
        elif db.execute("UPDATE blinds SET history = json_insert(COALESCE(history, '[]'), '$[#]', "
                        "json_object('at', ?, 'what', 'edited', 'text', text)), text = ?, edited_at = ? "
                        "WHERE id = ? AND text != ?", (t, text, t, bid, text)).rowcount:
            edited += 1
            # A blind's new text is read again (clues, private, sensitive) before Discord sees it:
            # its old reading was of the old text. One already asked about isn't asked again.
            db.execute("UPDATE blinds SET clued_at = NULL, clue_tries = 0, "
                       "status = CASE WHEN status = 'waiting' THEN 'unread' ELSE status END "
                       "WHERE id = ? AND kind = 'blind'", (bid,))
            if kind == "reveal":  # a corrected reveal is matched again; the answer it gave stays in history
                db.execute("UPDATE blinds SET reveal_of = NULL, reveal_score = NULL WHERE id = ?", (bid,))
                db.execute("UPDATE blinds SET history = json_insert(COALESCE(history, '[]'), '$[#]', "
                           "json_object('at', ?, 'what', 'unrevealed', 'reveal', ?, 'was', revealed)), "
                           "revealed = NULL, reveal_id = NULL, revealed_at = NULL, reveal_told = NULL WHERE reveal_id = ?", (t, bid, bid))
        # A post retitled into the other kind (a blind's title now says "Revealed"): only Blogger's
        # ids carry the kind, so elsewhere it is the same row, which takes the new kind and title
        retitled = db.execute("UPDATE blinds SET kind = ?, title = ?, "
                              "status = CASE WHEN ? = 'reveal' THEN 'reveal' "
                              "WHEN status = 'reveal' THEN 'unread' ELSE status END "
                              "WHERE id = ? AND kind != ?", (kind, e["title"], kind, bid, kind)).rowcount
        edited += 1 if retitled and edited == before else 0
    return new, edited


def fetch_source(db: sqlite3.Connection, src: dict, backfill_days: float = 0, max_pages: int = 20,
                 say=print) -> tuple[int, int]:
    """One source's feed (with ETag), or with backfill_days its pages back to then."""
    since = news.now() - timedelta(days=backfill_days) if backfill_days else None
    row = db.execute("SELECT * FROM sources WHERE name = ?", (src["name"],)).fetchone()
    new = edited = 0
    try:
        tags = (row["etag"], row["modified"]) if row and not since else (None, None)
        for page, items, etag, modified in pages(src, since, max_pages, *tags):
            n, ed = store(db, src, items, since)
            new, edited = new + n, edited + ed
            if page == 0:
                db.execute("INSERT INTO sources (name, etag, modified) VALUES (?, ?, ?) ON CONFLICT(name) DO "
                           "UPDATE SET etag = excluded.etag, modified = excluded.modified", (src["name"], etag, modified))
            db.commit()  # before the next page is fetched: no write lock held over the network
        error = ""
    except Exception as e:  # noqa: BLE001  one source down never stops the others
        error = f"{type(e).__name__}: {e}"[:300]
        say(f"  {src['name']}: {error}")
    count = db.execute("SELECT COUNT(*) FROM blinds WHERE source = ?", (src["name"],)).fetchone()[0]
    db.execute("INSERT INTO sources (name, fetched_at, error, items) VALUES (?, ?, ?, ?) ON CONFLICT(name) DO "
               "UPDATE SET fetched_at = excluded.fetched_at, error = excluded.error, items = excluded.items",
               (src["name"], news.iso(news.now()), error, count))
    db.commit()
    return new, edited


# ---------- the clue pass ----------

def followed(cfg: dict) -> list[str]:
    """Who this install follows, by name: `clippa people` and the news watchlist."""
    from . import people

    out: dict[str, str] = {}
    try:
        for rec in people.load(cfg).values():
            out.setdefault(rec["name"].lower(), rec["name"])
    except (OSError, ValueError):  # a machine without the share
        pass
    for w in news.watchlist(cfg).values():
        out.setdefault(w.name.lower(), w.name)
    return sorted(out.values(), key=str.lower)


def weights(cfg: dict) -> dict[str, float]:
    """[blinds] weights over the defaults (a section's table replaces the whole default)."""
    from .config import DEFAULTS

    return {**DEFAULTS["blinds"]["weights"], **cfg["blinds"]["weights"]}


def clues_request(rows: list, names: list[str]) -> str:
    who = "\n".join(f"- {n}" for n in names) or "(nobody: could_be_ours is always false)"
    items = "\n\n".join(f"[{i}] {r['title']} ({r['source']}, {r['day']})\n{r['text']}" for i, r in enumerate(rows, 1))
    return f"<followed>\n{who}\n</followed>\n\n<blinds>\n{items}\n</blinds>"


def apply_clues(db: sqlite3.Connection, rows: list, out: dict, w: dict[str, float], model: str) -> list[str]:
    """The clue pass's answer for rows -> the ids it covered (a blind it left out stays unread)."""
    t, done = news.iso(news.now()), []
    by_i = {b["i"]: b for b in out.get("blinds", []) if isinstance(b.get("i"), int)}
    for i, r in enumerate(rows, 1):
        b = by_i.get(i)
        if b is None:
            continue
        clues = [{"type": c["type"], "text": c["text"].strip(), "weight": w.get(c["type"], 1.0)}
                 for c in b.get("clues", []) if c.get("type") in CLUE_TYPES and (c.get("text") or "").strip()]
        db.execute("UPDATE blinds SET clues = ?, claim = ?, fields = ?, ours = ?, sensitive = ?, private = ?, "
                   "clued_at = ?, clue_model = ?, status = CASE WHEN status = 'unread' THEN 'waiting' ELSE status END "
                   "WHERE id = ?",
                   (json.dumps(clues), (b.get("claim") or "").strip()[:500],
                    json.dumps(sorted({f.strip().lower() for f in b.get("fields", []) if f.strip()})[:6]),
                    int(bool(b.get("could_be_ours"))),
                    json.dumps(sorted({s for s in b.get("sensitive", []) if s in SENSITIVE})),
                    int(bool(b.get("private"))), t, model, r["id"]))
        done.append(r["id"])
    return done


# Blinds whose clues are still to read: unread, or answered before the clue pass got to them (not
# ones you said aren't ours). The clue pass and the dry run's price both use it.
TO_READ = "kind = 'blind' AND clued_at IS NULL AND status IN ('unread', 'answered', 'no_idea')"


def claim_unread(db: sqlite3.Connection, limit: int, only: list[str] | None = None,
                 skip: set[str] | None = None) -> tuple[str, list]:
    """Claim up to limit blinds still to read for this pass (a claim over half an hour old was
    left by a pass that died), so a check by hand while serve's runs reads other ones. `only`
    keeps to those ids; `skip` leaves out ones this check has already tried."""
    token, t = f"{os.getpid()}-{time.monotonic_ns()}", news.now()
    db.execute("UPDATE blinds SET claim_token = NULL WHERE claim_token IS NOT NULL AND claimed_at < ?",
               (news.iso(t - timedelta(minutes=30)),))
    db.execute(f"UPDATE blinds SET claim_token = ?, claimed_at = ? WHERE id IN (SELECT id FROM blinds WHERE {TO_READ} "
               "AND claim_token IS NULL AND (? IS NULL OR id IN (SELECT value FROM json_each(?))) "
               "AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY published DESC LIMIT ?)",
               (token, news.iso(t), None if only is None else 1, json.dumps(only or []), json.dumps(sorted(skip or ())),
                limit))
    db.commit()
    return token, db.execute("SELECT * FROM blinds WHERE claim_token = ? ORDER BY published DESC", (token,)).fetchall()


def read_clues(cfg: dict, db: sqlite3.Connection, claude=None, say=print, only: list[str] | None = None,
               tried: set[str] | None = None) -> list[str]:
    """The clue pass over blinds still to read, newest first, at most [blinds] max_clues a pass.
    Returns the ids it read; every id it asked about is added to `tried`, which later passes of
    the same check leave out (a refusal waits for the next check)."""
    bc = cfg["blinds"]
    token, todo = claim_unread(db, bc["max_clues"], only, tried)
    if tried is not None:
        tried.update(r["id"] for r in todo)
    if not todo:
        return []
    try:
        from .prompts import Prompts

        if claude is None:
            from .llm import Claude, preflight

            claude = Claude(cfg)
            preflight(claude, bc["clues_model"])
        system, names, w, done = Prompts(cfg).get("blinds_clues"), followed(cfg), weights(cfg), []

        def ask(rows: list) -> list[str] | None:
            out, _meta = claude.json_call(bc["clues_model"], system, clues_request(rows, names), CLUES_SCHEMA,
                                          bc["clues_effort"])
            if out is None:
                return None
            got = apply_clues(db, rows, out, w, bc["clues_model"])
            db.commit()
            return got

        for b in range(0, len(todo), CLUE_BATCH):
            batch = todo[b:b + CLUE_BATCH]
            got = ask(batch)
            if got is None and len(batch) > 1:  # one blind it won't read refuses the call: ask one by one
                say(f"  the clue pass refused a batch of {len(batch)}; asking one at a time")
                got = [i for r in batch for i in (ask([r]) or [])]
            done += got or []
            missed(db, [r for r in batch if r["id"] not in set(got or [])], say)
        say(f"read the clues of {len(done)} blind(s)" + (f", ${claude.cost:.3f}" if getattr(claude, "cost", 0) else ""))
        return done
    finally:
        db.execute("UPDATE blinds SET claim_token = NULL WHERE claim_token = ?", (token,))
        db.commit()


def missed(db: sqlite3.Connection, rows: list, say=print) -> None:
    """Blinds the clue pass refused or left out: tried again next check, and after MAX_TRIES
    asked about with no clues (so one it won't read doesn't come back every check)."""
    t = news.iso(news.now())
    for r in rows:
        tries = (r["clue_tries"] or 0) + 1
        if tries < MAX_TRIES:
            db.execute("UPDATE blinds SET clue_tries = ? WHERE id = ?", (tries, r["id"]))
            continue
        db.execute("UPDATE blinds SET clue_tries = ?, clues = '[]', claim = ?, clued_at = ?, clue_model = 'refused', "
                   "status = CASE WHEN status = 'unread' THEN 'waiting' ELSE status END WHERE id = ?",
                   (tries, "(the clue pass wouldn't read this one)", t, r["id"]))
        say(f"  {r['id']}: not read after {tries} tries; it waits for you without clues")
    db.commit()


# ---------- pairing ----------

def pair_request(new: list, pool: list) -> str:
    def line(r) -> str:
        gist = r["text"][:400] if r["clue_model"] == "refused" else r["claim"] or r["text"][:400]  # not the placeholder
        return f"{gist} | clues: " + "; ".join(c["text"] for c in json.loads(r["clues"] or "[]"))

    a = "\n".join(f"[{i}] ({r['source']}, {r['day']}) {line(r)}" for i, r in enumerate(new, 1))
    b = "\n".join(f"<{r['id']}> ({r['source']}, {r['day']}) {line(r)}" for r in pool)
    return f"<new>\n{a}\n</new>\n\n<other_sources>\n{b}\n</other_sources>"


def pair(cfg: dict, db: sqlite3.Connection, claude=None, say=print) -> int:
    """Pair each clued blind not yet compared (paired_at unset) with an unpaired twin from another
    source published within pair_days of it (feed sources only: a blind pasted by hand isn't
    paired). A batch is marked compared once its call returns, so one that fails (an error
    stops the check) is asked again next check. With one feed source there is nothing to compare: all are marked."""
    bc = cfg["blinds"]
    days = timedelta(days=bc["pair_days"])
    todo = "kind = 'blind' AND source != 'hand' AND clued_at IS NOT NULL AND pair IS NULL AND paired_at IS NULL"
    if db.execute("SELECT COUNT(DISTINCT source) FROM blinds WHERE kind = 'blind' AND source != 'hand'").fetchone()[0] < 2:
        db.execute(f"UPDATE blinds SET paired_at = ? WHERE {todo}", (news.iso(news.now()),))
        db.commit()
        return 0
    from .prompts import Prompts

    system, made = None, 0
    for (sid,) in db.execute(f"SELECT DISTINCT source FROM blinds WHERE {todo} ORDER BY source").fetchall():
        new = db.execute(f"SELECT * FROM blinds WHERE {todo} AND source = ? ORDER BY published", (sid,)).fetchall()
        for b in range(0, len(new), CLUE_BATCH):
            batch = new[b:b + CLUE_BATCH]
            lo = news.iso(datetime.fromisoformat(batch[0]["published"]) - days)
            hi = news.iso(datetime.fromisoformat(batch[-1]["published"]) + days)
            pool = db.execute("SELECT * FROM blinds WHERE source NOT IN (?, 'hand') AND kind = 'blind' AND pair IS NULL "
                              "AND clued_at IS NOT NULL AND published BETWEEN ? AND ? ORDER BY published DESC LIMIT ?",
                              (sid, lo, hi, PAIR_POOL)).fetchall()
            if pool:
                if claude is None:
                    from .llm import Claude, preflight

                    claude = Claude(cfg)
                    preflight(claude, bc["clues_model"])
                system = system or Prompts(cfg).get("blinds_pair")
                out, _meta = claude.json_call(bc["clues_model"], system, pair_request(batch, pool), PAIR_SCHEMA,
                                              bc["clues_effort"])
                made += apply_pairs(db, batch, {r["id"]: r for r in pool}, (out or {}).get("pairs", []), days)
            db.executemany("UPDATE blinds SET paired_at = ? WHERE id = ?",
                           [(news.iso(news.now()), r["id"]) for r in batch])
            db.commit()
    if made:
        say(f"paired {made} blind(s) with a twin from another source")
    return made


def apply_pairs(db: sqlite3.Connection, batch: list, pool: dict, pairs: list[dict],
                within: timedelta | None = None) -> int:
    """Each pair links a new blind and a pool blind as one event, "e-" + the older id, when they
    were published within `within` of each other. A blind already paired (by an earlier pair in
    this list, or by another check meanwhile) keeps its first twin: the update only takes two
    unpaired blinds, so two checks can't make a group of three."""
    made = 0
    for p in pairs:
        i, other = p.get("i"), p.get("id", "")
        if not isinstance(i, int) or not 1 <= i <= len(batch) or other not in pool:
            continue
        mine = batch[i - 1]
        a, b = datetime.fromisoformat(mine["published"]), datetime.fromisoformat(pool[other]["published"])
        if within is not None and abs(a - b) > within:
            continue
        older = min((a, mine["id"]), (b, other))[1]
        cur = db.execute("UPDATE blinds SET pair = ?, pair_why = ? WHERE id IN (?, ?) AND pair IS NULL AND "
                         "(SELECT COUNT(*) FROM blinds WHERE id IN (?, ?) AND pair IS NULL) = 2",
                         (f"e-{older}", (p.get("why") or "")[:300], mine["id"], other, mine["id"], other))
        if cur.rowcount == 2:
            made += 1
            _share_reveal(db, mine["id"], other)
    return made


def _share_reveal(db: sqlite3.Connection, x: str, y: str) -> None:
    """A twin paired after one half's reveal was matched gets that reveal too (match_reveals only
    copies it to twins paired by then)."""
    for src, dst in ((x, y), (y, x)):
        r = db.execute("SELECT revealed, reveal_id, revealed_at FROM blinds WHERE id = ?", (src,)).fetchone()
        if r and r["revealed"] is not None:
            db.execute("UPDATE blinds SET revealed = ?, reveal_id = ?, revealed_at = ?, "
                       "history = json_insert(COALESCE(history, '[]'), '$[#]', "
                       "json_object('at', ?, 'what', 'revealed', 'reveal', ?)) WHERE id = ? AND revealed IS NULL",
                       (r["revealed"], r["reveal_id"], r["revealed_at"], news.iso(news.now()), r["reveal_id"], dst))


# ---------- reveals (step 4) ----------
# A reveal post quotes the blind it answers and adds one line with the answer:
#     November 7, 2026            <- the day the blind was posted
#     The reality star with ...   <- the blind's text, as posted
#     Name One/Name Two           <- the answer
# It is matched to a stored blind in code, by how much of the blind's wording it repeats.

MATCH_MIN = 0.6      # share of the blind's word 3-grams the reveal repeats
MATCH_MARGIN = 0.3   # and that far ahead of the next-best blind, or it is left unmatched
MATCH_DAYS = 1       # the date line may be a day off the blind's own day (time zones)
DATE_LINE = re.compile(r"^[A-Z][a-z]+ \d{1,2}, [\d ]{4,6}$")   # "October 6, 22026" too: a typo'd date


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _grams(words: list[str], n: int = 3) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def split_reveal(text: str) -> tuple[str, str, str]:
    """A reveal post -> (the blind's day, ISO, or "" when the date line is missing or garbled;
    the quoted blind; the answer line)."""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    day = ""
    if lines and DATE_LINE.match(lines[0]):
        try:
            day = datetime.strptime(lines[0], "%B %d, %Y").date().isoformat()
        except ValueError:
            pass
        lines = lines[1:]
    if len(lines) < 2:
        return day, "\n".join(lines), ""
    return day, "\n".join(lines[:-1]), lines[-1]


def revealed_names(answer: str) -> list[str]:
    """ "A Name/B Name (and a note)" -> ["A Name", "B Name"]."""
    bare = re.sub(r"\(.*?\)", "", answer)
    return [n.strip(" .,;") for n in bare.split("/") if n.strip(" .,;")]


def best_blind(quoted: str, cands: list, grams: dict) -> tuple[str, float, float]:
    """(id, score, next-best score) of the stored blind the quoted text repeats most."""
    rg = _grams(_words(quoted))
    scored = []
    for b in cands:
        g = grams.setdefault(b["id"], _grams(_words(b["text"])))
        scored.append((len(g & rg) / len(g) if g else 0.0, b["id"]))
    scored.sort(reverse=True)
    if not scored:
        return "", 0.0, 0.0
    return scored[0][1], scored[0][0], scored[1][0] if len(scored) > 1 else 0.0


def _candidates(db: sqlite3.Connection, r: sqlite3.Row, day: str) -> list:
    if not day:   # no usable date line: the source's blinds from the year before it (kept bounded: nothing is forgotten)
        since = news.iso(_when(r["published"]) - timedelta(days=366))
        return db.execute("SELECT id, text FROM blinds WHERE kind = 'blind' AND source = ? AND published <= ? "
                          "AND published >= ?", (r["source"], r["published"], since)).fetchall()
    d = datetime.fromisoformat(day)
    lo, hi = ((d + timedelta(days=k)).date().isoformat() for k in (-MATCH_DAYS, MATCH_DAYS))
    return db.execute("SELECT id, text FROM blinds WHERE kind = 'blind' AND source = ? AND day BETWEEN ? AND ?",
                      (r["source"], lo, hi)).fetchall()


def match_reveals(db: sqlite3.Connection, say=print) -> int:
    """Link each unmatched reveal to the blind it answers, and that blind (and its twin) to the
    answer. Code only, no model call. A reveal left unmatched (its blind is older than the store,
    say) is tried again on the next check, so a backfill can still link it."""
    todo = db.execute("SELECT * FROM blinds WHERE kind = 'reveal' AND reveal_of IS NULL").fetchall()
    grams: dict = {}
    made = 0
    for r in todo:
        if len(r["text"]) >= TEXT_MAX:  # cut at TEXT_MAX: its last line may not be the answer
            continue
        day, quoted, answer = split_reveal(r["text"])
        if not answer:
            continue
        bid, score, second = best_blind(quoted, _candidates(db, r, day), grams)
        if not bid or score < MATCH_MIN or score - second < MATCH_MARGIN:
            continue
        b = get(db, bid)
        db.execute("UPDATE blinds SET reveal_of = ?, reveal_score = ? WHERE id = ?", (bid, f"{score:.2f}", r["id"]))
        ids = [bid] + ([x["id"] for x in db.execute("SELECT id FROM blinds WHERE pair = ? AND id != ?",
                                                     (b["pair"], bid))] if b["pair"] else [])
        for i in ids:  # a twin is answered by either source's reveal; the first reveal stays
            db.execute("UPDATE blinds SET revealed = ?, reveal_id = ?, revealed_at = ?, "
                       "history = json_insert(COALESCE(history, '[]'), '$[#]', "
                       "json_object('at', ?, 'what', 'revealed', 'reveal', ?)) WHERE id = ? AND revealed IS NULL",
                       (answer, r["id"], r["published"], news.iso(news.now()), r["id"], i))
        made += 1
    db.commit()
    if made:
        say(f"  {made} reveal{'s' if made != 1 else ''} matched to {'their blinds' if made != 1 else 'its blind'}")
    return made


def _when(iso: str) -> datetime:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=news.now().tzinfo)


def answer_at_reveal(b: dict) -> tuple[str, dict | None]:
    """Your answer as it stood when the reveal was posted: ("answered", the guess), ("no_idea" or
    "not_ours", None), or ("", None) when you hadn't answered yet. A guess changed after the reveal
    doesn't replace the one you made before it (the history keeps the replaced ones)."""
    cut = _when(b["revealed_at"]) if b.get("revealed_at") else None
    before = [h for h in b["history"] if h.get("what") in ("answered", "no_idea", "not_ours")
              and (cut is None or _when(h["at"]) < cut)]
    if not before:
        return "", None
    last = before[-1]
    if last["what"] != "answered":
        return last["what"], None
    pool = [g for h in b["history"] if h.get("what") == "replaced" for g in h.get("guesses", [])] + b["guesses"]
    return "answered", next((g for g in reversed(pool) if g.get("at") == last["at"]), None)


def _fits(guess: str, theirs: list[list[str]]) -> bool:
    """One word fits a revealed name only as its last word (a surname): "Example" fits "Pat
    Example", "Pat" doesn't. More words fit when all of them are in one revealed name."""
    w = _words(guess)
    if not w:
        return False
    if len(w) == 1:
        return any(t and t[-1] == w[0] for t in theirs)
    return any(set(w) <= set(t) for t in theirs)


def grade(b: dict, people_map: dict | None = None) -> str:
    """Your guess against the source's reveal: "right", "wrong", "late" (your only named guess
    came after the reveal was posted, so it isn't counted), or "" (not revealed, or no name
    guessed). The guess scored is the one you had when the reveal was posted. It is right when it,
    or the full name or an alias of the People record it matched, fits a revealed name."""
    if not b.get("revealed"):
        return ""
    status, g = answer_at_reveal(b)
    if status == "answered" and g:
        mine = [g.get("name") or "", g.get("as_written") or ""]
        rec = (people_map or {}).get(g.get("person") or "")
        if rec:
            mine += [re.sub(r"\(.*?\)", "", n) for n in [rec.get("name") or "", *rec.get("aliases", [])]]
        theirs = [_words(n) for n in revealed_names(b["revealed"])]
        return "right" if any(_fits(m, theirs) for m in mine) else "wrong"
    return "late" if not status and b["guesses"] else ""


def _people_map(cfg: dict) -> dict | None:
    """The people records for grading, or None where they can't be read (a machine without the
    share): a guess is then graded on its own words."""
    from . import people

    try:
        return people.load(cfg)
    except (OSError, ValueError):
        return None


def scorecard(cfg: dict, match: bool = True, say=print) -> dict:
    """How the reveals stand: matched or not (and why not), and your guesses on revealed blinds."""
    db = connect(cfg)
    try:
        if match:
            match_reveals(db, say)
        oldest = {r["source"]: r["day"] for r in db.execute(
            "SELECT source, MIN(day) AS day FROM blinds WHERE kind = 'blind' GROUP BY source")}
        reveals = db.execute("SELECT source, text, reveal_of FROM blinds WHERE kind = 'reveal'").fetchall()
        rows = [as_dict(r) for r in db.execute("SELECT * FROM blinds WHERE kind = 'blind' AND revealed IS NOT NULL "
                                               "ORDER BY published DESC")]
    finally:
        db.close()
    older = 0
    for r in reveals:
        d = split_reveal(r["text"])[0]
        older += bool(not r["reveal_of"] and d and r["source"] in oldest and d < oldest[r["source"]])
    pm = _people_map(cfg)
    if pm is None:
        say("people.json couldn't be read: guesses are graded on their own words, without aliases")
    graded = []
    for b in rows:   # the guess shown is the one scored: yours when the reveal was posted
        at, g = answer_at_reveal(b)
        now = b["guesses"][0]["name"] if b["guesses"] else ""
        graded.append({"id": b["id"], "day": b["day"], "status": b["status"], "at_reveal": at,
                       "guess": g["name"] if g else now, "now": now, "revealed": b["revealed"], "grade": grade(b, pm)})
    count = {k: sum(1 for x in graded if x["grade"] == k) for k in ("right", "wrong", "late")}
    matched = sum(1 for r in reveals if r["reveal_of"])
    return {"reveals": len(reveals), "matched": matched, "unmatched_older": older,
            "unmatched_other": len(reveals) - matched - older, "revealed_blinds": len(rows),
            "no_idea": sum(1 for x in graded if x["at_reveal"] == "no_idea"), **count, "graded": graded}


def scorecard_text(sc: dict) -> list[str]:
    out = [f"{sc['reveals']} reveals: {sc['matched']} matched to a stored blind, "
           f"{sc['unmatched_older']} for blinds older than the store (a backfill can bring them in), "
           f"{sc['unmatched_other']} not matched",
           f"{sc['revealed_blinds']} revealed blinds. Your guesses: {sc['right']} right, {sc['wrong']} wrong"
           + (f", {sc['late']} after the reveal (not counted)" if sc["late"] else "")
           + (f"; no idea on {sc['no_idea']}" if sc["no_idea"] else "")]
    judged = sc["right"] + sc["wrong"]
    if judged:
        out.append(f"hit rate {sc['right'] / judged:.0%} of {judged} (\"right\" means it matches the source's reveal)")
    for x in sc["graded"]:
        if x["grade"]:
            out.append(f"  {x['id']:<26} {x['grade']:<6} you: {x['guess']}"
                       + (f" (now {x['now']})" if x["now"] and x["now"] != x["guess"] else "")
                       + f"  revealed: {x['revealed']}")
    return out


# ---------- check ----------

def check(cfg: dict, backfill_days: float = 0, clues: bool = True, claude=None, say=print) -> dict:
    """Fetch every source, read the clues of what is unread (at most max_clues, or with a
    backfill all of them), pair twins. Returns counts."""
    srcs = source_list(cfg)
    if not srcs:
        say("no sources: add [[blinds.sources]] entries to clipper.toml (clipper.example.toml has two)")
    db = connect(cfg)
    try:
        new = edited = 0
        for src in srcs:
            n, ed = fetch_source(db, src, backfill_days, cfg["blinds"]["backfill_pages"], say)
            say(f"  {src['name']}: {n} new" + (f", {ed} edited" if ed else ""))
            new, edited = new + n, edited + ed
        revealed = match_reveals(db, say)  # before prune: a blind its reveal answers is kept
        prune(cfg, db)
        read, paired, tried = [], 0, set()
        if clues and cfg["blinds"]["clues_model"]:
            while True:  # max_clues a pass; a backfill reads everything it brought in, past refusals
                before = len(tried)
                read += read_clues(cfg, db, claude, say, tried=tried)
                if not backfill_days or len(tried) == before:
                    break
            paired = pair(cfg, db, claude, say)
        return {"new": new, "edited": edited, "read": len(read), "paired": paired, "revealed": revealed}
    finally:
        db.close()


def prune(cfg: dict, db: sqlite3.Connection) -> int:
    """keep_days 0 (the default): forget nothing, the store is research to keep. Otherwise forget
    what is older, except what the user engaged with (answered, no idea), reveals and the blinds
    they answered: the ground truth the scorecard is built on. Their text can't be fetched again
    once a source takes a post down."""
    if cfg["blinds"]["keep_days"] <= 0:
        return 0
    cut = news.iso(news.now() - timedelta(days=cfg["blinds"]["keep_days"]))
    n = db.execute("DELETE FROM blinds WHERE published < ? AND status NOT IN ('answered', 'no_idea', 'reveal') "
                   "AND revealed IS NULL", (cut,)).rowcount
    if n:  # a twin left on its own is unpaired
        db.execute("UPDATE blinds SET pair = NULL, pair_why = NULL WHERE pair IS NOT NULL AND pair IN "
                   "(SELECT pair FROM blinds WHERE pair IS NOT NULL GROUP BY pair HAVING COUNT(*) = 1)")
    db.commit()
    return n


def estimate(cfg: dict, backfill_days: float = 0, say=print) -> list[str]:
    """--dry-run: fetch (nothing stored) and price the clue pass for what would be new."""
    from .llm import estimate_lines, tokens
    from .prompts import Prompts

    srcs = source_list(cfg)
    db = connect(cfg)
    try:
        texts, since = [], news.now() - timedelta(days=backfill_days) if backfill_days else None
        for src in srcs:
            for page, items, _, _ in pages(src, since, cfg["blinds"]["backfill_pages"]):
                fresh = [e for e in items if classify(src, e["title"]) == "blind"
                         and (not since or (news.when(e["published"]) or news.iso(news.now())) >= news.iso(since))
                         and not db.execute("SELECT 1 FROM blinds WHERE id = ?", (blind_id(src, "blind", e),)).fetchone()]
                texts += [text_of(e["html"]) for e in fresh]
                say(f"  {src['name']} page {page + 1}: {len(items)} entries, {len(fresh)} new blinds")
        texts += [r["text"] for r in db.execute(f"SELECT text FROM blinds WHERE {TO_READ}")]
        calls = -(-len(texts) // CLUE_BATCH)
        system = tokens(Prompts(cfg).get("blinds_clues")) + tokens("\n".join(followed(cfg)))
        tin = calls * system + sum(tokens(t) + 30 for t in texts)
        tout = len(texts) * 220
        note = "" if backfill_days or len(texts) <= cfg["blinds"]["max_clues"] else (
            f" (one check reads {cfg['blinds']['max_clues']}, [blinds] max_clues; --backfill reads them all)")
        return [f"{len(texts)} blinds to read{note}:", *estimate_lines(cfg, [("clues", cfg["blinds"]["clues_model"],
                                                                         calls, tin, tout)])]
    finally:
        db.close()


# ---------- by hand ----------

def add_by_hand(cfg: dict, text: str, clues: bool = True, claude=None, say=print) -> str:
    """A blind pasted from anywhere else -> its id (hand-<day>-<n>); its clues read now."""
    text = text_of(text.replace("\n", "<br>"))
    if not text:
        raise ClipperError("an empty blind")
    db = connect(cfg)
    try:
        day, t = news.now().date().isoformat(), news.iso(news.now())
        taken = {r["id"] for r in db.execute("SELECT id FROM blinds WHERE source = 'hand' AND day = ?", (day,))}
        n = 1
        while True:  # the next free number; again if another paste took it meanwhile
            while f"hand-{day}-{n}" in taken:
                n += 1
            bid = f"hand-{day}-{n}"
            if db.execute("INSERT OR IGNORE INTO blinds (id, source, kind, title, url, published, day, seen_at, text, "
                          "status, guesses, history) VALUES (?, 'hand', 'blind', 'By hand', '', ?, ?, ?, ?, 'unread', "
                          "'[]', '[]')", (bid, t, day, t, text)).rowcount:
                break
            taken.add(bid)
        db.commit()
        if clues and cfg["blinds"]["clues_model"]:
            read_clues(cfg, db, claude, say, only=[bid])
        return bid
    finally:
        db.close()


# ---------- the user's answer ----------

def answer(cfg: dict, bid: str, name: str = "", why: str = "", none: bool = False, not_ours: bool = False,
           who: str = "") -> dict:
    """The user's guess (a name, optionally why), No idea, or Not ours. Discord, the war room and
    the CLI all answer through this. A name is matched to `clippa people` (its id kept); one
    nobody answers to is kept as written. A new answer replaces the last one until a result is in
    (step 3), and the replaced one stays in the history."""
    from . import people

    if sum((bool(name.strip()), none, not_ours)) != 1:
        raise ClipperError("answer with a name, --none or --not-ours (one of them)")
    db = connect(cfg)
    try:
        db.execute("BEGIN IMMEDIATE")  # two answers at once: the second reads the first, and keeps it in history
        b = get(db, bid)
        if b["kind"] == "reveal":
            raise ClipperError(f"{bid} is a reveal, not a blind")
        t = news.iso(news.now())
        history = b["history"]
        if b["guesses"]:
            history.append({"at": t, "what": "replaced", "guesses": b["guesses"]})
        guesses, status = [], "no_idea" if none else "not_ours" if not_ours else "answered"
        if name.strip():
            try:
                found = people.find(cfg, name.strip())
            except ClipperError as e:  # two records answer to it: keep the name as written
                found, note = None, str(e)
            else:
                note = ""
            guesses = [{"name": found[1]["name"] if found else name.strip(), "person": found[0] if found else "",
                        "as_written": name.strip(), "why": why.strip(), "who": who, "at": t,
                        **({"note": note} if note else {})}]
        history.append({"at": t, "what": status, "who": who})
        db.execute("UPDATE blinds SET guesses = ?, status = ?, history = ? WHERE id = ?",
                   (json.dumps(guesses), status, json.dumps(history), b["id"]))
        db.commit()
        return get(db, b["id"])
    finally:
        db.close()


# ---------- reading ----------

def tags(b: dict) -> list[str]:
    """What [blinds] hide filters on."""
    out = [f"source:{b['source']}", f"kind:{b['kind']}", *(f"field:{f}" for f in b["fields"]),
           *(f"sensitive:{s}" for s in b["sensitive"])]
    if b["sensitive"]:
        out.append("sensitive")
    if b["private"]:
        out.append("private")
    if b["ours"]:
        out.append("ours")
    return out


def hidden(cfg: dict, b: dict) -> bool:
    hide = {h.lower() for h in cfg["blinds"]["hide"]}
    return bool(hide & {t.lower() for t in tags(b)})


def listing(cfg: dict, days: float = 14, status: str = "", source: str = "", everything: bool = False) -> list[dict]:
    """Blinds newest first: the last `days`, by status and source; hidden, not-ours and reveals
    only with everything (or when asked for by status)."""
    if status and status not in STATUSES:
        raise ClipperError(f"status is one of {', '.join(STATUSES)}")
    db = connect(cfg)
    try:
        q, args = "SELECT * FROM blinds WHERE published > ?", [news.iso(news.now() - timedelta(days=days))]
        if status:
            q, args = q + " AND status = ?", [*args, status]
        elif not everything:
            q += " AND status NOT IN ('not_ours', 'reveal')"
        if source:
            q, args = q + " AND source = ?", [*args, source]
        rows = [as_dict(r) for r in db.execute(q + " ORDER BY published DESC, id", args)]
    finally:
        db.close()
    for r in rows:
        r["tags"], r["hidden"] = tags(r), hidden(cfg, r)
    return [r for r in rows if everything or status or not r["hidden"]]


def one(cfg: dict, bid: str) -> dict:
    db = connect(cfg)
    try:
        b = get(db, bid)
        if b["pair"]:
            b["twin"] = next((as_dict(r) for r in db.execute("SELECT * FROM blinds WHERE pair = ? AND id != ?",
                                                              (b["pair"], b["id"]))), None)
    finally:
        db.close()
    b["tags"], b["hidden"] = tags(b), hidden(cfg, b)
    if b.get("revealed"):
        b["grade"] = grade(b, _people_map(cfg))
        _, g = answer_at_reveal(b)
        b["scored_guess"] = g["name"] if g else ""
    return b


def twins(cfg: dict, pairs: set[str]) -> dict[str, list[str]]:
    """The ids in each of these pairs, from the whole store (a list's source and date filters
    leave out the other half)."""
    if not pairs:
        return {}
    db = connect(cfg)
    try:
        out: dict[str, list[str]] = {}
        for r in db.execute("SELECT id, pair FROM blinds WHERE pair IN (SELECT value FROM json_each(?)) ORDER BY id",
                            (json.dumps(sorted(pairs)),)):
            out.setdefault(r["pair"], []).append(r["id"])
        return out
    finally:
        db.close()


def mark_of(b: dict) -> str:
    return ("*" if b["ours"] else " ") + ("!" if b["sensitive"] else " ") + ("p" if b["private"] else " ")


def line(b: dict) -> str:
    gist = b["claim"] or b["text"].replace("\n", " ")
    guess = f"  -> {b['guesses'][0]['name']}" if b["guesses"] else ""
    # revealed, not who: the list shouldn't spoil a blind you haven't guessed (`show` names them)
    told = "  [revealed]" if b.get("revealed") else ""
    return f"{b['id']:<26} {mark_of(b)} {b['status']:<9} {gist[:90]}{guess}{told}"


def show_text(b: dict) -> str:
    out = [f"{b['id']}  ({b['source']}, {b['day']}, {b['status']})", b["url"] or "", "", b["text"], ""]
    if b["clues"]:
        out += ["clues:", *(f"  {c['type']:<12} {c['weight']:>3g}  {c['text']}" for c in b["clues"])]
    if b["claim"]:
        out.append(f"claim: {b['claim']}")
    out.append("tags: " + ", ".join(b["tags"]) + ("  (hidden by [blinds] hide)" if b["hidden"] else ""))
    if b.get("twin"):
        out.append(f"twin: {b['twin']['id']} ({b['pair_why']})")
    for g in b["guesses"]:
        out.append(f"your guess: {g['name']}" + (f" ({g['person']})" if g["person"] else " (not in clippa people)")
                   + (f", because {g['why']}" if g["why"] else "") + (f"  [{g['note']}]" if g.get("note") else ""))
    if b.get("revealed"):
        out.append(f"revealed ({b['source']}, {b['reveal_id']}, the source's word): {b['revealed']}")
        if b.get("grade"):
            now = b["guesses"][0]["name"] if b["guesses"] else ""
            out.append(f"your guess was {b['grade']}" + (" (made after the reveal, not counted)"
                                                        if b["grade"] == "late" else "")
                       + (f" (scored: {b['scored_guess']}, your guess when it was revealed)"
                          if b.get("scored_guess") and b["scored_guess"] != now else ""))
    if b["kind"] == "reveal":
        out.append(f"answers: {b['reveal_of']} (match {b['reveal_score']})" if b.get("reveal_of")
                   else "answers: no stored blind yet (its blind may be older than the store)")
    return "\n".join(x for x in out if x is not None)


def sources_report(cfg: dict) -> list[dict]:
    db = connect(cfg)
    try:
        rows = {r["name"]: dict(r) for r in db.execute("SELECT * FROM sources")}
    finally:
        db.close()
    return [{"name": s["name"], "feed": s["feed"], "kind": s["kind"], **{k: rows.get(s["name"], {}).get(k)
                                                                          for k in ("fetched_at", "error", "items")}}
            for s in source_list(cfg)]


# ---------- alerts (the bot posts them in Discord) ----------

ALERTS = ("digest", "all", "ours", "off")
ALERT_DAYS = 2      # only blinds published this recently are alerted: a backfill's old ones stay in the war room
DIGEST_MAX = 40     # blinds in one digest; the oldest past it are left to the war room
MD = re.compile(r"([\\*_~`|\[\]()<])")  # what makes bold, spoilers, code or a link of outside text


def alertable(cfg: dict, b: dict) -> bool:
    """Waiting for a guess, not about a private person, not hidden by [blinds] hide, and not
    sensitive unless [blinds] sensitive_alerts."""
    return (b["kind"] == "blind" and b["status"] == "waiting" and not b.get("revealed")  # a guess now is late
            and discord_ok(cfg, b))


def discord_ok(cfg: dict, b: dict) -> bool:
    """Whether a blind may be shown in Discord at all: not about a private person, not hidden by
    [blinds] hide, not sensitive unless [blinds] sensitive_alerts, and read by the clue pass (one it
    refused was never judged on any of those)."""
    return (not b["private"] and not hidden(cfg, b) and b.get("clue_model") != "refused"
            and (cfg["blinds"]["sensitive_alerts"] or not b["sensitive"]))


def _published(b: dict) -> datetime:
    try:
        t = datetime.fromisoformat(b["published"] or "")
    except ValueError:
        return datetime.min.replace(tzinfo=news.now().tzinfo)
    return t if t.tzinfo else t.replace(tzinfo=news.now().tzinfo)


def _fresh(cfg: dict, db: sqlite3.Connection, where: str) -> list[dict]:
    """Alertable blinds published in the last ALERT_DAYS, oldest first. Stored times keep their
    feed's offset, so the SQL cut is a day wide and the exact one is made on the parsed times."""
    cut = news.now() - timedelta(days=ALERT_DAYS)
    rows = [as_dict(r) for r in db.execute("SELECT * FROM blinds WHERE kind = 'blind' AND status = 'waiting' "
                                           f"AND revealed IS NULL AND published > ? AND {where}", (news.iso(cut - timedelta(days=1)),))]
    rows = sorted((b for b in rows if _published(b) > cut), key=lambda b: (_published(b), b["id"]))
    return [b for b in rows if alertable(cfg, b)]


ASKED = {  # the other half of a pair was really posted: an alert's message, a digest's day (no "twin:"/"left:")
    "alerted_at": "alerted_at IS NOT NULL AND alert_msg IS NOT 'twin'",
    "digest_day": "digest_day IS NOT NULL AND digest_day NOT LIKE '%:%'",
}


def _twin_taken(db: sqlite3.Connection, b: dict, column: str) -> bool:
    """A pair is asked once: its other half was already posted (an alert, or in a digest), or
    already answered (a guess, No idea, Not ours) wherever that was."""
    return bool(b["pair"]) and db.execute(
        f"SELECT 1 FROM blinds WHERE pair = ? AND id != ? AND (({ASKED[column]}) "
        "OR status IN ('answered', 'no_idea', 'not_ours'))", (b["pair"], b["id"])).fetchone() is not None


def _with_twin(cfg: dict, db: sqlite3.Connection, b: dict) -> dict:
    """The twin shown with it, only when it could be posted itself: waiting, published in the
    last ALERT_DAYS, not a private person, not hidden, not sensitive without sensitive_alerts."""
    if b["pair"]:
        cut = news.now() - timedelta(days=ALERT_DAYS)
        t = next((as_dict(r) for r in db.execute("SELECT * FROM blinds WHERE pair = ? AND id != ?",
                                                  (b["pair"], b["id"]))), None)
        if t and alertable(cfg, t) and _published(t) > cut:
            b["twin"] = t
    return b


def own_alerts(cfg: dict) -> list[dict]:
    """The blinds that get an alert of their own, oldest first: with alert = "all" every one,
    with "digest" or "ours" those that could be about someone this install follows. A blind
    whose twin was posted or answered is marked and skipped (a pair is asked once); one whose
    twin is in this same batch is only skipped, so it can still go if the twin's post fails."""
    mode = cfg["blinds"]["alert"]
    if mode not in ("all", "digest", "ours"):
        return []
    db = connect(cfg)
    try:
        out, pairs = [], set()
        for b in _fresh(cfg, db, "alerted_at IS NULL" + ("" if mode == "all" else " AND ours = 1")):
            if b["pair"] in pairs:
                continue
            if _twin_taken(db, b, "alerted_at"):
                db.execute("UPDATE blinds SET alerted_at = ?, alert_msg = 'twin' WHERE id = ?",
                           (news.iso(news.now()), b["id"]))
                continue
            pairs.add(b["pair"] or b["id"])
            out.append(_with_twin(cfg, db, b))
        db.commit()
        return out
    finally:
        db.close()


def mark_alerted(cfg: dict, bid: str, where: str) -> None:
    """Its alert was posted (where: "<channel id>/<message id>")."""
    db = connect(cfg)
    try:
        db.execute("UPDATE blinds SET alerted_at = ?, alert_msg = ? WHERE id = ?", (news.iso(news.now()), where, bid))
        db.commit()
    finally:
        db.close()


def digest_time(cfg: dict) -> tuple[int, int]:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(cfg["blinds"]["digest_at"]).strip())
    if not m:
        raise ClipperError(f"[blinds] digest_at {cfg['blinds']['digest_at']!r}: use HH:MM, like \"20:00\"")
    return int(m[1]), int(m[2])


def digest_due(cfg: dict, now: datetime | None = None) -> str:
    """Today's date ([schedule] timezone) once it is past [blinds] digest_at and today's digest
    hasn't been started; else ""."""
    from zoneinfo import ZoneInfo

    if cfg["blinds"]["alert"] != "digest":
        return ""
    local = (now or news.now()).astimezone(ZoneInfo(cfg["schedule"]["timezone"]))
    if (local.hour, local.minute) < digest_time(cfg):
        return ""
    day = local.date().isoformat()
    db = connect(cfg)
    try:
        return "" if db.execute("SELECT 1 FROM digests WHERE day = ?", (day,)).fetchone() else day
    finally:
        db.close()


def start_digest(cfg: dict, day: str) -> tuple[list[dict], int]:
    """Claim the day's digest (once: a second caller gets nothing) -> (its blinds, oldest first,
    at most DIGEST_MAX; how many older ones were left out). Every blind not in a digest yet is in
    it, the ones with an alert of their own too; the ones left out are marked as in it."""
    db = connect(cfg)
    try:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("INSERT OR IGNORE INTO digests (day, posted_at) VALUES (?, ?)",
                      (day, news.iso(news.now()))).rowcount == 0:
            db.rollback()
            return [], 0
        out, pairs = [], set()
        for b in _fresh(cfg, db, "digest_day IS NULL"):
            if b["pair"] in pairs:  # its twin is in this one: it waits, in case that post fails
                continue
            if _twin_taken(db, b, "digest_day"):
                db.execute("UPDATE blinds SET digest_day = ? WHERE id = ?", (f"twin:{day}", b["id"]))
                continue
            pairs.add(b["pair"] or b["id"])
            out.append(b)
        left = out[:-DIGEST_MAX] if len(out) > DIGEST_MAX else []
        for b in left:  # the oldest: the war room has them
            db.execute("UPDATE blinds SET digest_day = ? WHERE id = ?", (f"left:{day}", b["id"]))
        kept = [_with_twin(cfg, db, b) for b in out[len(left):]]
        db.execute("UPDATE digests SET blinds = ? WHERE day = ?", (len(kept), day))
        db.commit()
        return kept, len(left)
    finally:
        db.close()


def undo_digest(cfg: dict, day: str) -> None:
    """The day's digest couldn't be posted at all (its first message failed): the claim goes, and
    the blinds start_digest set aside for it, so the next pass posts it again."""
    db = connect(cfg)
    try:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM blinds WHERE digest_day = ?", (day,)).fetchone() is None:
            db.execute("UPDATE blinds SET digest_day = NULL WHERE digest_day IN (?, ?)", (f"left:{day}", f"twin:{day}"))
            db.execute("DELETE FROM digests WHERE day = ?", (day,))
        db.commit()
    finally:
        db.close()


def mark_digested(cfg: dict, bid: str, day: str, thread: str = "") -> None:
    """A blind was posted in the day's digest (thread: the digest's thread id, kept on the day)."""
    db = connect(cfg)
    try:
        db.execute("UPDATE blinds SET digest_day = ? WHERE id = ?", (day, bid))
        if thread:
            db.execute("UPDATE digests SET thread = ? WHERE day = ?", (thread, day))
        db.commit()
    finally:
        db.close()


def md(text: str) -> str:
    """Outside text shown as text in Discord: no markdown, no links made from it."""
    return MD.sub(r"\\\1", text)


def alert_text(b: dict, n: int = 0, limit: int = 1900) -> str:
    """A blind as the bot posts it: the blind, its clues and tags, never a guess of Clippa's."""
    src = b["source"].upper() if len(b["source"]) <= 5 else b["source"].title()
    title = md(b["title"] or "Blind")
    link = f"[{title}](<{b['url']}>)" if re.match(r"https?://", b["url"] or "") else title
    head = (f"**{n}.** " if n else "👀 **Could be someone you follow.** " if b["ours"] else "") \
        + f"{src}: {link} · {b['day']}"
    clues = [f"- {md(c['text'])} *({c['type']})*" for c in b["clues"][:8]]
    tail = ["**Clues**", *clues] if clues else []
    if b.get("twin"):
        t = b["twin"]
        tail.append(f"Twin ({t['source']}, {t['day']}): " + md(" ".join(t["text"].split())[:300]))
    shown = [t for t in b.get("tags") or tags(b) if t.startswith(("sensitive:", "field:"))]
    if shown:
        tail.append("Tags: " + ", ".join(shown))
    if b["guesses"]:
        tail.append(answer_line(b))
    room = max(limit - len(head) - sum(len(x) + 1 for x in tail) - 20, 200)
    body = " ".join(b["text"].split()) if len(b["text"]) > room else b["text"].strip()
    if len(body) > room:
        body = body[:room].rsplit(" ", 1)[0] + "…"
    quoted = "\n".join("> " + md(x) for x in body.splitlines() if x.strip())
    return "\n".join([head, quoted, *tail])[:1990]


def answer_line(b: dict) -> str:
    """The line an answered alert ends with."""
    if b["status"] == "no_idea":
        return "→ No idea."
    if b["status"] == "not_ours":
        return "→ Not ours: nothing more is spent on it."
    if not b["guesses"]:
        return ""
    g = b["guesses"][0]
    why = f", because {md(' '.join(g['why'].split()))}" if g["why"] else ""  # one line: the next answer replaces it
    return f"→ Your guess: **{md(g['name'])}**{why}"


def answered_text(content: str, b: dict, limit: int = 2000) -> str:
    """An alert's text with its answer line (the last answer's, replaced) at the end; the blind's
    text gives way when the two don't fit in one message."""
    line = answer_line(b)[:limit // 2]
    lines = content.split("\n")
    end = next((i for i, x in enumerate(lines) if x.startswith("→ ")), len(lines))
    kept = "\n".join(lines[:end])  # the old answer is everything from its arrow on
    room = limit - len(line) - 1
    if len(kept) > room:
        kept = kept[:room - 1].rstrip() + "…"
    return f"{kept}\n{line}" if line else kept


GRADE_SAYS = {"right": "your guess was **right**", "wrong": "your guess was **wrong**",
              "late": "your guess came after the reveal, so it isn't counted"}


def reveal_follow_ups(cfg: dict) -> list[dict]:
    """Blinds you answered (a guess or No idea) whose reveal you haven't been told yet, oldest
    reveal first, each with its grade and where to say it: a reply to its alert, else in its
    digest's thread, else the channel (`where`: {"reply": "<channel>/<message>"} or {"thread": id}
    or {}). One you never answered isn't followed up: the answer stays out of Discord."""
    db = connect(cfg)
    try:
        raw = db.execute("SELECT * FROM blinds WHERE kind = 'blind' AND revealed IS NOT NULL AND reveal_told IS NULL "
                         "AND status IN ('answered', 'no_idea') ORDER BY revealed_at, id").fetchall()
        threads = {r["day"]: r["thread"] for r in db.execute("SELECT day, thread FROM digests WHERE thread IS NOT NULL")}
    finally:
        db.close()
    pm, out = _people_map(cfg), []
    for r in raw:
        b = as_dict(r)  # it drops the alert columns: where comes from the row
        if not discord_ok(cfg, b):   # answered in the war room only: its reveal stays there too
            continue
        b["grade"] = grade(b, pm)
        b["at_reveal"], g = answer_at_reveal(b)
        b["scored_guess"] = g["name"] if g else ""
        msg, day = r["alert_msg"] or "", r["digest_day"] or ""
        b["where"] = ({"reply": msg} if re.fullmatch(r"\d+/\d+", msg)
                      else {"thread": threads[day]} if day in threads else {})
        out.append(b)
    return out


def reveal_text(b: dict) -> str:
    """The follow-up: who the source says it is, and how your answer did, as it was scored: your
    answer when the reveal was posted; a name given only after it is said to be uncounted."""
    src = b["source"].upper() if len(b["source"]) <= 5 else b["source"].title()
    again = any(h.get("what") == "unrevealed" for h in b["history"])  # the source corrected its reveal
    head = f"🔓 **Revealed{' (corrected)' if again else ''}:** {src} {md(b['title'] or b['id'])} · {b['day']}"
    said = f"The source says: **{md(' '.join((b['revealed'] or '').split())[:300])}**"
    now = b["guesses"][0]["name"] if b["guesses"] else ""
    at = b.get("at_reveal", "")
    if at == "answered" and b["scored_guess"]:
        how = GRADE_SAYS.get(b["grade"], "")
        return f"{head}\n{said}\nYou said **{md(b['scored_guess'])}**" + (f": {how}." if how else ".")
    line = {"no_idea": "You had no idea when it was revealed", "not_ours": "You had marked it Not ours"}.get(at, "")
    if now and b["status"] == "answered":
        later = f"You said **{md(now)}** after the reveal, so it isn't counted."
        return f"{head}\n{said}\n" + (f"{line}. {later}" if line else later)
    return f"{head}\n{said}\n{line or 'You had no idea'}."


def mark_told(cfg: dict, bid: str, posted: dict | None = None) -> None:
    """Its reveal was posted in Discord (or can't be: it is not asked again). posted: the row
    as it was posted; a reveal corrected while that post went out is left untold, to go next."""
    db = connect(cfg)
    try:
        where, args = "id = ?", [bid]
        if posted is not None:
            where += " AND reveal_id IS ? AND revealed IS ?"
            args += [posted.get("reveal_id"), posted.get("revealed")]
        db.execute(f"UPDATE blinds SET reveal_told = ? WHERE {where}", (news.iso(news.now()), *args))
        db.commit()
    finally:
        db.close()


def digest_head(day: str, n: int, more: int) -> str:
    d = datetime.fromisoformat(day)
    text = f"🕶️ **Blinds, {d:%a %b} {d.day}:** {n} new, waiting for your guess. Who do you think each one is about?"
    if more:
        text += f" ({more} older ones are in the war room's Blinds window.)"
    return text

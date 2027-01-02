"""Clippa command line: one subcommand per pipeline stage."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path

from . import buildinfo, config, jsonstate
from .config import stream_dir
from .errors import KEY_REJECTED, ClipperError, did_you_mean, key_rejected

STREAM_HELP = "stream id under paths.streams (or latest, latest:<show>, a unique start of an id), or a stream dir"


class Parser(argparse.ArgumentParser):
    """A mistyped command or stage name gets a suggestion, not all 51 choices (#205). Subparsers
    inherit this class."""

    def _check_value(self, action, value):
        if action.choices is None or value in action.choices:
            return
        names = [str(c) for c in action.choices]
        hint = (did_you_mean(value, names)
                or (f"choose from {', '.join(names)}" if len(names) <= 10 else "see --help"))
        raise argparse.ArgumentError(action, f"invalid choice: {value!r}; {hint}")


class Version(argparse.Action):
    """--version: the text is worked out when the flag is given, not when the parser is built:
    on a checkout it runs `git describe`, which every other command shouldn't wait for."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, ns, values, option_string=None):
        print(f"clippa {buildinfo.version()}")
        parser.exit()


class Items(argparse.Action):
    """--items s02,c03 (or repeated, or space-separated where nargs allows): one list."""

    def __call__(self, parser, ns, values, option_string=None):
        got = getattr(ns, self.dest) or []
        values = values if isinstance(values, list) else [values]
        names = [x.strip() for v in values for x in v.split(",") if x.strip()]
        if not names:   # `--items ","`: no names, which a command would read as "every item"
            raise argparse.ArgumentError(self, f"{', '.join(map(repr, values))} names no items")
        setattr(ns, self.dest, got + names)


def positive(value: str) -> int:
    """--limit N: 0 or less would read as no limit at all (a whole catalog paid for)."""
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {n}")
    return n


def add_stream(p, optional: bool = False, help: str = STREAM_HELP) -> None:
    p.add_argument("stream", nargs="?" if optional else None, help=help)


def add_subject(p, optional: bool = False) -> None:
    p.add_argument("subject", nargs="?" if optional else None,
                   help="the archive subject: the short name given to `clippa archive add`")


def add_slug(p, optional: bool = False) -> None:
    p.add_argument("slug", nargs="?" if optional else None,
                   help="the story's slug, as `clippa story status` lists them")


def add_items(p, help: str, old: tuple[str, ...] = (), many: bool = False) -> None:
    """The one flag that picks items. Spellings it replaced (--ids, --keys, ...) still work,
    unlisted: scripts, notes and an older NAS image may still pass them."""
    nargs = "+" if many else None
    p.add_argument("--items", action=Items, nargs=nargs, metavar="ITEMS", help=help)
    for flag in old:
        p.add_argument(flag, dest="items", action=Items, nargs=nargs, help=argparse.SUPPRESS)


def time_arg(s: str) -> float:
    """Every time flag reads the same way: H:MM:SS, H:MM, 4h13m or seconds."""
    from .timefmt import parse_time

    try:
        return parse_time(s)
    except (ClipperError, ValueError) as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def refuse(args: argparse.Namespace, mode: str, *others: str) -> None:
    """Refuse `others` next to the mode flag `mode`, for combinations argparse's exclusive
    groups can't express (--photo with --teaser-photo is fine, neither with --shorts)."""
    given = [o for o in others if getattr(args, o.lstrip("-").replace("-", "_")) not in (None, False)]
    if given:
        raise ClipperError(f"{mode} doesn't combine with {', '.join(given)}")


_HOSTNAME = re.compile(r"[a-z0-9.-]+", re.I)


def _fetch_host(url: str) -> str:
    """The host a fetch url names, or "" when it names no plain hostname: a path, a UNC share and
    a `file:` url can all come back from a "host" match, and this is the only string of a url a
    message carries (that message is logged, said in a chat and stored in run.json)."""
    s = url.strip()
    m = (re.match(r"[a-z][\w+.-]*://(?:[^/@]*@)?([^/:?#]+)", s, re.I) if "://" in s
         else re.match(r"(?:[^/@]*@)?([^/:?#]+)", s))
    host = (m.group(1) if m else "").lower()
    return host if _HOSTNAME.fullmatch(host) else ""


def _site(host: str) -> str:
    """A host as a person knows the site: Twitch, YouTube, or the host itself."""
    for name, site in (("twitch.tv", "Twitch"), ("youtube.com", "YouTube"), ("youtu.be", "YouTube")):
        if host == name or host.endswith("." + name):
            return site
    return host


def _stream_for_vod(cfg: dict, url: str) -> Path | None:
    """The stream folder a Kick VOD url names, found from the url alone: a repair needs no
    metadata, and the API is the one part of `kick.resolve` that fails for a VOD whose source
    is still here (it left the channel's recent list, or it is throttled)."""
    from . import kick

    # a link (a symlink, or on Windows a junction) is not a stream folder, so a repair can't
    # rewrite source.ts and drop audio.wav through it
    from .media import is_link

    _, vid = kick.parse_url(url)  # a url that names no VOD raises here, as it does for resolve
    want = kick.canonical_vod_url(url)
    root = Path(cfg["paths"]["streams"])
    try:
        entries = list(root.iterdir())
    except OSError:  # no streams folder (or it can't be listed) is no match, not a crash
        return None
    folders = []
    for d in sorted(entries):
        try:
            # a link here is not a stream folder: a repair would rewrite source.ts through it and
            # out of the streams tree, so only a real folder is a candidate (is_relative_to is the
            # backstop for one that resolves out of the tree without being a link at all)
            if not is_link(d) and d.is_dir():
                folders.append(d)
        except OSError:  # one entry the share won't stat doesn't hide the folders after it
            continue
    found = []
    for d in folders:
        try:
            meta = jsonstate.read(d / "meta.json", {})
        except (OSError, ValueError):  # one unreadable meta.json doesn't hide the others
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("video_uuid") == vid:
            found.append(d)
        elif want and kick.canonical_vod_url(meta.get("url")) == want:
            # #444 review: a v7 url is resolved by its start time, so meta's video_uuid is the
            # video's own uuid and not the one the url names; the url it was fetched from (the one
            # transcribe's printed command carries) is the identity then. Never the raw url.
            found.append(d)
    real = []
    try:
        inside = root.resolve()
    except (OSError, RuntimeError):  # a share that won't resolve, or a link loop, names none either
        return None
    for d in found:  # a folder that resolves out of the streams tree is not one of ours
        try:
            if d.resolve().is_relative_to(inside):
                real.append(d)
        except (OSError, RuntimeError):  # a link loop, or a path that can't be read
            continue
    found = real
    if len(found) > 1:  # repairing the wrong copy of a video is worse than not repairing any
        raise ClipperError(f"{', '.join(d.name for d in found)}: more than one folder holds this "
                           f"video; move the extra copy away and try again")
    return found[0] if found else None


def _fetch_file(cfg: dict, args: argparse.Namespace) -> bool:
    """#434: `clippa fetch <path>...` imports videos already on disk (files, or folders of them).
    True when args.url named files; for a url, args.url is left as that one url."""
    from . import local

    urls = args.url if isinstance(args.url, list) else [args.url]
    # the file flags: a Namespace built elsewhere (a tool, a test) may leave them out
    link, move, title, started, run, yes, chat = (getattr(args, k, None) for k in
                                                  ("link", "move", "title", "started", "run", "yes", "chat"))
    paths = [u for u in urls if local.is_path(u)]
    if not paths:
        if link or move or title or started or run or yes or chat:
            raise ClipperError("--link, --move, --title, --started, --chat, --run and --yes are for files on "
                               "disk, not a url")
        if len(urls) > 1:
            raise ClipperError("fetch: one url at a time (several are for files on disk)")
        args.url = urls[0]
        return False
    if len(paths) < len(urls):
        missing = next(u for u in urls if u not in paths)
        raise ClipperError(f"{missing}: no such file (a url is fetched on its own, not with files)")
    if args.fixup or args.no_video or args.no_chat:
        raise ClipperError("--fixup, --no-video and --no-chat are for urls; a file is imported as it is")
    if yes and not run:
        raise ClipperError("--yes goes with --run: it says yes to running the imports")
    msgs = None
    if chat:  # read before the import, so a log it can't use stops it with nothing done
        from . import chatfile

        if len(paths) > 1 or Path(paths[0]).is_dir():
            raise ClipperError("--chat is for one video file; fetch the others on their own")
        if not Path(chat).is_file():
            raise ClipperError(f"--chat {chat}: no such file")
        msgs, fmt = chatfile.parse(Path(chat))
        print(f"{Path(chat).name}: {len(msgs)} chat messages ({fmt})")
    dirs, failed = local.fetch_all(cfg, paths, "link" if link else "move" if move else "copy",
                                   title=title or "", started=started or "",
                                   chat=(Path(chat), msgs) if chat else None)
    if run and dirs:
        _run_imported(cfg, args, dirs, yes)
    if failed:
        raise ClipperError(f"{len(failed)} not imported ({', '.join(failed)}); "
                           + ("the rest are in" if dirs else "none were"))
    return True


def _run_imported(cfg: dict, args: argparse.Namespace, dirs: list[Path], yes: bool) -> None:
    """`fetch <path> --run`: `clippa run` each imported stream with stages left, once the cost
    estimate is shown and said yes to (--yes says it)."""
    from . import costs, worker

    paid = [d for d in dirs if worker.waiting(cfg, d)]
    # done without Kitsu, which is set up now: only the review is left, and it costs nothing
    review = [d for d in dirs if d not in paid and worker.review_due(cfg, d)]
    todo = [d for d in dirs if d in paid or d in review]
    if not todo:
        print("nothing left to run: every stage of these is done")
        return
    if review:
        print(f"{len(review)} to send to review (Kitsu is set up now): {', '.join(d.name for d in review)}")
    if paid:
        hours = sum(jsonstate.read_or(d / "meta.json", {}).get("duration_s") or 0 for d in paid) / 3600
        rate = costs.usd_per_hour(cfg)
        what = f"{len(paid)} stream{'s' * (len(paid) > 1)}, {hours:.1f} h of video"
        print(f"run {what}: " + (f"about ${rate[0] * hours:.2f} (${rate[0]:.2f} an hour, the last "
                                 f"{rate[1]} streams' average)" if rate else
                                 "no cost history to estimate from yet; the model calls and transcription "
                                 "cost money"))
    if paid and not yes:
        if not sys.stdin.isatty():
            raise ClipperError("--run asks before spending; add --yes to run without asking")
        if input("run them? [y/N]: ").strip().lower() not in ("y", "yes"):
            print("not run; `clippa run <stream>` runs one")
            return
    worker.setup_logging()
    failed = []
    for d in todo:
        try:
            if not worker.run_stream(cfg, d, config_path(args)):
                failed.append(d.name)
        except (worker.Busy, ClipperError, OSError, ValueError) as e:  # (a broken config.toml is a
            # ValueError): one stream's trouble doesn't stop the others
            print(f"{d.name}: {e}")
            failed.append(d.name)
    if failed:
        raise ClipperError(f"run: {', '.join(failed)} stopped; `clippa worker --status` or its run.json says why")


def cmd_fetch(cfg: dict, args: argparse.Namespace) -> None:
    from . import kick
    from .media import refuse_link_stream

    if _fetch_file(cfg, args):
        return
    host = _fetch_host(args.url)
    if args.fixup and host != "kick.com" and not host.endswith(".kick.com"):
        # a url that names no plain hostname is "that url": nothing it holds is read back
        tail = (f"{_site(host)} sources are not repaired this way" if host
                else "that url is not repaired this way")
        raise ClipperError("--fixup is for Kick sources (the remux is an mpegts copy); " + tail)
    if re.match(r"(?:https?://)?(?:www\.|m\.)?twitch\.tv/", args.url):
        from . import twitch

        twitch.fetch(cfg, args.url, args.no_video, args.no_chat)
        return
    if re.match(r"(?:https?://)?(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/", args.url):
        from . import ytvod

        ytvod.fetch(cfg, args.url, args.no_video, args.no_chat)
        return
    try:
        meta = kick.resolve(args.url, cfg)
    except ClipperError:
        # --fixup repairs the source.ts already on disk, so it needs no metadata: the API is the
        # one part that fails for a VOD whose source is still here, and without this fallback the
        # command transcribe's refusal prints can't run on the stream it refused.
        d = _stream_for_vod(cfg, args.url) if args.fixup else None
        if d is None:
            raise
        print(f"{d.name}: Kick's api couldn't resolve this video; "
              f"repairing the source already here")
        kick.fixup(d, cfg, api_down=True)
        return
    d = cfg["paths"]["streams"] / meta["stream_id"]
    refuse_link_stream(cfg, d)  # before mkdir takes a link for a folder and every write goes through it
    # before mkdir and the chat: a VOD Kick has no address for is refused with nothing left behind
    address = (kick.vod_address(meta["stream_id"], meta["channel_id"], meta["started_at"], cfg)
               if not args.no_video and kick.needs_download(d) else None)
    old = jsonstate.read(d / "meta.json", {})   # after the lookup: a download ending meanwhile has written its tally
    meta["source"] = address or old.get("source") or ""
    d.mkdir(parents=True, exist_ok=True)
    # a rerun (for the chat, say) keeps what the first download found, as long as that video stays
    if (d / "source.ts").exists():
        meta.update({key: old[key] for key in ("skipped_fragments", "timeline_overlap_s") if key in old})
    jsonstate.write(d / "meta.json", meta)
    print(f"{meta['stream_id']}: {meta['title']} ({meta['duration_s'] / 3600:.2f} h)")
    if not args.no_chat:
        try:
            kick.fetch_chat(d, meta, cfg)
        except ClipperError:
            if not args.fixup:
                raise
            # #444 review: the command the refusal prints carries no --no-chat, and a 429 or a dead
            # chat endpoint would otherwise raise before the repair ran. The chat is not what is
            # being repaired, so it is said and passed over.
            print(f"{d.name}: the chat couldn't be fetched; repairing the source anyway", flush=True)
    if not args.no_video:
        kick.fetch_video(d, meta, cfg, args.fixup)
    elif args.fixup:  # --no-video with --fixup: repair the source.ts already here, no download
        kick.fixup(d, cfg)


def cmd_record(cfg: dict, args: argparse.Namespace) -> None:
    from . import record

    if args.action == "status":
        from . import services

        return services.record_status(cfg)
    record.setup_logging()
    if args.action == "finalize":
        record.finalize(stream_dir(cfg, args.stream), cfg)
        return
    rc = config.base(cfg)["record"]   # the recorder watches every show's channels
    chans = record.channel_list(rc)
    if args.action == "now":
        known = {c["slug"]: c for c in chans}
        chans = [known.get(args.channel) or {**rc, "slug": args.channel}]
        if args.max_s:
            chans[0]["end_grace_s"] = 0
    elif args.channel:
        chans = [c for c in chans if c["slug"] in args.channel]
    if not chans:
        raise ClipperError("record: no channels; set [record] channels in clipper.toml")
    once = args.action == "now"
    record.Watcher(cfg, chans, max_s=getattr(args, "max_s", None), once=once).run(until_done=once)


def cmd_preshow(cfg: dict, args: argparse.Namespace) -> None:
    from . import preshow

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.action == "list":
        preshow.show_list(cfg)
    elif args.action == "check":
        got = preshow.check(cfg)
        print(f"{len(got)} new: {', '.join(d.name for d in got)}" if got else "nothing new")
        if args.run:
            preshow.run_pending(cfg, config_path(args))
    else:
        keys = [k for k, _ in preshow.watched(cfg)]
        key = cfg["show"]["key"] or (keys[0] if len(keys) == 1 else "")
        if not key:
            raise ClipperError(f"preshow fetch: say which show with --show ({', '.join(cfg['shows'])})")
        window = None
        if args.start or args.end or args.about:
            from .timefmt import parse_time

            window = {"start_s": parse_time(args.start) if args.start else 0.0,
                      "end_s": parse_time(args.end) if args.end else None, "about": args.about}
        d = preshow.fetch(cfg, args.url, key, window)
        print(f"{d.name}: grabbed; the worker runs it, or: clippa run {d.name}")


def cmd_narrate(cfg: dict, args: argparse.Namespace) -> None:
    from . import narrate

    nc = narrate.settings(cfg)
    if args.action == "voice":
        narrate.voice(Path(args.take), nc, args.voice_id or "", Path(args.out) if args.out else None)
    elif args.action == "speak":
        src = Path(args.script)
        ext = narrate.ext(nc["output_format"])
        overrides = {k: v for k, v in (("stability", args.stability), ("style", args.style),
                                       ("speed", args.speed)) if v is not None}
        narrate.speak(src.read_text(encoding="utf-8").strip(), nc,
                      Path(args.out) if args.out else src.with_suffix(f".read.{ext}"), args.voice_id or "",
                      overrides)
    elif args.add:
        narrate.add_voice(nc, args.add, args.name)
    else:
        narrate.voices(nc, args.search or "", args.accent or "", args.gender or "", args.age or "")


def cmd_perform(cfg: dict, args: argparse.Namespace) -> None:
    from . import perform

    pc = dict(cfg["perform"], sync_key_file=cfg["paths"]["sync_key"])
    if args.action == "lipsync":
        if args.deploy:
            return perform.deploy_lipsync()
        if not args.target:
            raise ClipperError("clippa perform lipsync <dir or video> [--engine ...], or --deploy")
        chosen = args.engine or pc["lipsync_engine"]
        for engine in (["latentsync", "sync"] if chosen == "both" else [chosen]):
            perform.lipsync(Path(args.target), pc, engine, Path(args.audio) if args.audio else None)
    elif args.action == "prepare":
        perform.prepare(Path(args.recording), Path(args.read), pc, args.take, Path(args.out) if args.out else None)
    elif args.action == "status":
        perform.status(Path(args.dir))
    else:
        perform.stitch(Path(args.dir), pc)


def cmd_archive(cfg: dict, args: argparse.Namespace) -> None:
    from . import archive

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.action == "add":
        archive.add(cfg, args.subject, args.url, args.match)
    elif args.action == "video":
        ac = cfg["archive"]
        archive.run_videos(cfg, args.subject, args.items, args.limit, args.oldest,
                           args.parallel or ac["video_parallel"], args.dry_run)
    elif args.action == "posts":
        archive.save_posts(cfg, args.subject, args.url)
    elif args.action == "speakers":
        archive.relabel(cfg, args.subject)
    elif args.action == "transcribe":
        ac = cfg["archive"]
        ac["diarize"] = ac["diarize"] or args.diarize
        archive.run_transcribe(cfg, args.subject, args.limit, args.oldest, args.gpu or ac["gpu"],
                               args.parallel or ac["parallel"], args.dry_run)
    elif args.action == "check":
        archive.check_links(cfg, args.subject, args.items, args.all, args.limit)
    elif args.action == "links":
        archive.list_links(cfg, args.subject, args.status)
    elif args.action == "index":
        from . import archive_index

        archive_index.build(cfg, args.subject, args.rebuild)
    elif args.action == "search":
        from . import archive_index

        archive_index.search(cfg, args.subject, args.query, args.limit, args.since, args.before,
                             args.by, args.years)
    elif args.action == "ask":
        from . import archive_index

        archive_index.ask(cfg, args.subject, args.question, args.since, args.before, args.limit)
    elif args.action == "fixup":
        archive.fixup_item(cfg, args.subject, args.item, args.force)
    else:
        archive.status(cfg, args.subject)


def cmd_modal(cfg: dict, args: argparse.Namespace) -> None:
    from . import modalmon

    if args.backfill:
        modalmon.backfill(cfg)
    else:
        modalmon.print_status(cfg)


def cmd_people(cfg: dict, args: argparse.Namespace) -> None:
    from . import people

    a = args.action
    if a == "list":
        return people.show_list(cfg)
    if a == "show":
        return people.show_person(cfg, args.name)
    if a == "import":
        return people.import_all(cfg, args.dry_run)
    if a == "merge":
        return people.show_person(cfg, people.merge_people(cfg, args.keep, args.other))
    pid = people.set_person(cfg, args.name, args.new_name, args.alias, args.unalias, args.channel,
                            args.unchannel, args.subject, args.cast, args.notes)
    people.show_person(cfg, pid)


def cmd_cast(cfg: dict, args: argparse.Namespace) -> None:
    from . import cast

    a = args.action
    if a == "list":
        return cast.show_list(cfg)
    if a in ("keep", "drop"):
        return cast.set_status(cfg, args.person, args.ids, a)
    if a == "label":
        return cast.set_label(cfg, args.person, args.id, args.label)
    if a == "set":
        return cast.set_info(cfg, args.person, args.alias, args.channel)
    sdir = stream_dir(cfg, args.stream) if a == "grab" else None
    # a grab's stream's show may set its own [cast] (label_model, target); the rest have no stream
    ccfg = config.for_stream(cfg, sdir) if sdir else cfg
    claude = None
    if ccfg["cast"]["label_model"] and not args.no_label:
        from .llm import Claude

        claude = Claude(ccfg)
    if a == "add":
        cast.add_file(cfg, args.person, args.src, claude)
    elif a == "grab":
        print(f"{cast.grab(ccfg, sdir, args.person, args.n, claude, needed=args.needed)} new photo(s)")
    elif a == "auto":
        print(f"{cast.auto(cfg, claude)} new photo(s)")
    elif a == "find":
        print(f"{cast.find(cfg, args.person, args.source or list(cast.SOURCES), claude)} new photo(s)")
    if claude and claude.cost:
        print(f"labels: ${claude.cost:.3f}")
    return None


def cmd_broll(cfg: dict, args: argparse.Namespace) -> None:
    from . import broll

    a = args.action
    if a == "list":
        return broll.show_list(cfg, args.tag or "", args.source or "", args.status or "", args.json)
    if a in ("keep", "drop"):
        return broll.set_status(cfg, args.ids, a)
    if a == "find":
        print(f"{broll.find(cfg, args.query, args.source or list(cfg['broll']['sources']), args.n)} clip(s) added")
    elif a == "add":
        broll.add(cfg, args.target, args.start, args.end, args.tag or [], args.credit or "", args.licence)
    return None


def cmd_clipart(cfg: dict, args: argparse.Namespace) -> None:
    from . import clipart

    a = args.action
    if a == "list":
        return clipart.show_list(cfg, args.tag or "", args.source or "", args.status or "", args.json)
    if a in ("keep", "drop"):
        return clipart.set_status(cfg, args.ids, a)
    if a == "find":
        print(f"{clipart.find(cfg, args.query, args.source or list(cfg['clipart']['sources']), args.n)} picture(s) added")
    elif a == "add":
        clipart.add(cfg, args.target, args.tag or [], args.credit or "", args.licence)
    return None


def cmd_doc(cfg: dict, args: argparse.Namespace) -> None:
    from . import doc

    a = args.action
    if a == "new":
        doc.new(cfg, args.slug, args.title or "")
    elif a == "voice":
        doc.voice(cfg, args.slug, args.dry_run)
    elif a == "build":
        doc.build(cfg, args.slug, args.dry_run)
    elif a == "master":
        doc.master(cfg, args.slug, args.file, args.timeline or "", not args.no_leak)
    elif a == "leak":
        doc.leak(cfg, args.slug, args.file, args.dry_run)
    elif a == "kit":
        doc.kit(cfg, args.slug)


def cmd_news(cfg: dict, args: argparse.Namespace) -> None:
    from . import news

    a = args.news_cmd
    if a == "check":
        ids = news.check(cfg, judge=bool(cfg["news"]["judge_model"]) and not args.no_judge)
        print(f"{len(ids)} story(ies) to post" + (f": {', '.join(map(str, ids))}" if ids else ""))
    elif a == "list":
        news.show_list(cfg, args.days, args.person or "", args.all)
    elif a == "search":
        for x in news.search(cfg, args.query, args.days):
            print(f"{(x['published'] or '')[:16]} {x['source']}: {x['title']}\n    {x['url']}")
    elif a == "feeds":
        for f in news.feeds(cfg):
            print(f"{f['name']}: {f['items']} item(s), fetched {f['fetched_at'] or 'never'}"
                  + (f", {f['error']}" if f["error"] else ""))
    elif a == "watch":
        if not news.watchlist(cfg):
            print("nothing to watch: add terms to [news] watch (or turn on [news] auto_watch)")
        for w in sorted(news.watchlist(cfg).values(), key=lambda w: w.name.lower()):
            print(f"{w.name}: {', '.join(w.terms)}" + (f" [{', '.join(w.shows)}]" if w.shows else "")
                  + (" (Google News)" if w.search and cfg["news"]["google_news"] else ""))
    elif a == "dismiss":
        news.dismiss(cfg, args.ids)
        print(f"dismissed {', '.join(map(str, args.ids))}")
    elif a == "context":
        e = news.set_context(cfg, args.ids, args.context_show or "", who="cli")
        print(f"for {e['show']}'s next stream: {e['text']}")


def cmd_blinds(cfg: dict, args: argparse.Namespace) -> None:
    from . import blinds

    a = args.action
    if a == "check":
        if args.dry_run:
            print("\n".join(blinds.estimate(cfg, args.backfill or 0)))
            return
        n = blinds.check(cfg, args.backfill or 0, clues=not args.no_clues)
        print(f"{n['new']} new, {n['read']} read" + (f", {n['edited']} edited" if n["edited"] else "")
              + (f", {n['paired']} paired" if n["paired"] else "")
              + (f", {n['revealed']} revealed" if n["revealed"] else ""))
    elif a == "list":
        rows = blinds.listing(cfg, args.days, args.status or "", args.source or "", args.all)
        if args.json:
            print_json(rows)
            return
        for b in rows:
            print(blinds.line(b))
        print(f"{len(rows)} blind(s); * could be someone you follow, ! sensitive, p a private person")
    elif a == "show":
        b = blinds.one(cfg, args.blind)
        if args.json:
            print_json(b)
        else:
            print(blinds.show_text(b))
    elif a == "guess":
        bid = blinds.add_by_hand(cfg, args.text, clues=not args.no_clues)
        print(blinds.show_text(blinds.one(cfg, bid)))
    elif a == "answer":
        b = blinds.answer(cfg, args.blind, args.name or "", args.why or "", args.none, args.not_ours, who="cli")
        print(f"{b['id']}: {b['status']}" + (f", your guess {b['guesses'][0]['name']}" if b["guesses"] else ""))
    elif a == "sources":
        for s in blinds.sources_report(cfg):
            print(f"{s['name']} ({s['kind']}): {s['items'] or 0} stored, fetched {s['fetched_at'] or 'never'}"
                  + (f", {s['error']}" if s["error"] else ""))
    elif a == "reveals":
        sc = blinds.scorecard(cfg, say=lambda m: print(m, file=sys.stderr) if args.json else print(m))
        if args.json:
            print_json(sc)
            return
        print("\n".join(blinds.scorecard_text(sc)))


def cmd_compare(cfg: dict, args: argparse.Namespace) -> None:
    from . import compare

    if args.action == "list":
        compare.list_reports(stream_dir(cfg, args.stream))
        return
    compare.compare_score(stream_dir(cfg, args.stream), cfg, args.model, args.which, args.budget, args.dry_run,
                          args.model_b, args.effort, args.prompt_version, args.repeat)


def cmd_models(cfg: dict, args: argparse.Namespace) -> None:
    from . import models

    if args.action == "list":
        models.list_tests(cfg)
        return
    if args.action == "gold":
        from . import gold

        if args.gold_action == "propose":
            gold.propose(cfg, args.streams)
        elif args.gold_action == "confirm":
            gold.confirm(cfg, jsonstate.load(Path(args.file)))
        else:
            gold.run(cfg, args.model, args.effort, args.prompt_version, args.budget, args.dry_run)
        return
    models.test_model(cfg, args.model, args.effort, args.budget, not args.no_long, args.dry_run)


def cmd_costs(cfg: dict, args: argparse.Namespace) -> None:
    from . import costs

    if args.backfill:
        costs.backfill(cfg, args.dry_run)
        return
    if args.providers:
        from . import usage

        if args.json:
            print(json.dumps(usage.status(cfg), indent=2))
        else:
            usage.print_status(cfg)
        return
    rep = costs.report(cfg, args.month or "")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        costs.print_report(rep)


def cmd_transcribe(cfg: dict, args: argparse.Namespace) -> None:
    from . import transcribe

    if args.deploy:
        return transcribe.deploy()
    if not args.stream:
        raise ClipperError("clippa transcribe <stream>, or --deploy")
    sdir = stream_dir(cfg, args.stream)
    scfg = config.for_stream(cfg, sdir)
    if (sdir / "words.jsonl").exists() and not args.force:  # #75: a GPU or Modal job already paid for
        raise ClipperError(f"{sdir.name} is transcribed already (words.jsonl); --force to do it again")
    transcribe.run(sdir, scfg["transcribe"], cfg["paths"]["modal_runs"])
    if (sdir / "diarization.json").exists():
        from . import speakers
        speakers.apply(sdir, scfg)


def cmd_speakers(cfg: dict, args: argparse.Namespace) -> None:
    from . import speakers, transcribe

    sdir = stream_dir(cfg, args.stream)
    scfg = config.for_stream(cfg, sdir)
    from . import archive

    if archive.is_item(cfg, sdir):  # an archive item: its subject's voices, never the base show's
        scfg = archive.item_cfg(scfg, sdir)
    if args.diarize:
        transcribe.diarize(sdir, scfg["transcribe"], cfg["paths"]["modal_runs"])
    elif not (sdir / "diarization.json").exists():
        raise ClipperError(f"no diarization.json in {sdir}: clippa speakers {args.stream} --diarize")
    if args.name:
        names = dict(n.split("=", 1) for n in args.name if "=" in n)
        if len(names) != len(args.name):
            raise ClipperError("--name takes SPEAKER_xx=Name")
        speakers.apply(sdir, scfg)  # speakers.json must exist before naming
        speakers.set_names(sdir, names)
    found = speakers.apply(sdir, scfg)
    if args.enroll:
        speakers.enroll(sdir, scfg, [k for k, v in names.items() if v] if args.name else
                        [k for k, v in found.items() if v.get("by") == "hand"])
    speakers.show(sdir, scfg, found)


def cmd_faces(cfg: dict, args: argparse.Namespace) -> None:
    from . import faces

    if not args.stream:
        if args.forget:
            print(f"forgot {args.forget} ({faces.forget(cfg, args.forget)} sample(s))")
        if args.enroll_photos:
            return faces.enroll_photos(cfg)
        if not args.forget:
            raise ClipperError("clippa faces <stream>, --enroll-photos or --forget Name")
        return None
    sdir = stream_dir(cfg, args.stream)
    scfg = config.for_stream(cfg, sdir)  # its show's [thumbnail] photos and [paths] faces
    if args.forget:
        print(f"forgot {args.forget} ({faces.forget(scfg, args.forget)} sample(s))")
    if args.enroll_photos:
        faces.enroll_photos(scfg)
    if args.box or args.at or args.person:
        return _face_box(sdir, scfg, args)
    if args.rescan or not (sdir / "faces.json").exists():
        faces.scan(sdir, scfg)
    names = {}
    if args.name:
        names = dict(n.split("=", 1) for n in args.name if "=" in n)
        if len(names) != len(args.name):
            raise ClipperError("--name takes F03=Name")
        faces.set_names(sdir, names)
    found = faces.apply(sdir, scfg)
    if args.enroll:
        faces.enroll(sdir, scfg, [k for k, v in names.items() if v] if args.name else
                     [k for k, v in found.items() if v.get("by") == "hand"])
        found = faces.apply(sdir, scfg)  # the new samples may name other groups
    faces.show(sdir, scfg, found)


def _face_box(sdir: Path, cfg: dict, args: argparse.Namespace) -> None:
    """clippa faces <stream> --at T --box x,y,w,h [--person Name]."""
    import tempfile

    from . import faces
    from .media import source_file
    from .timefmt import parse_time

    if not (args.box and args.at):
        raise ClipperError("a face by hand takes --at <stream time> and --box x,y,w,h")
    try:
        box = [float(v) for v in args.box.split(",")]
    except ValueError:
        box = []
    if len(box) != 4 or not all(0 <= v <= 1 for v in box) or box[2] <= 0 or box[3] <= 0:
        raise ClipperError("--box takes x,y,width,height as fractions of the frame (0-1)")
    with tempfile.TemporaryDirectory(prefix="clipper-face-") as tmp:
        try:
            t = parse_time(args.at)
        except ValueError as e:
            raise ClipperError(str(e)) from None
        frame = faces.grab(source_file(sdir), t, Path(tmp) / "frame.jpg")
        found = faces.pick(frame, box, cfg)
    who = f"looks like {found['closest']} ({found['match']:.2f})" if found["closest"] else "nobody known yet"
    print(f"face at {found['box']}, {found['px']} px: {who}")
    if args.person:
        n = faces.enroll_pick(sdir, cfg, args.person, found["embedding"])
        print(f"enrolled {args.person} ({n} sample(s)); {sdir.name}'s groups named again")


def cmd_signals(cfg: dict, args: argparse.Namespace) -> None:
    from . import signals

    sdir = stream_dir(cfg, args.stream)
    scfg = config.for_stream(cfg, sdir)
    signals.run(sdir, config.for_length(scfg, config.stream_hours(sdir))["signals"])


def cmd_score(cfg: dict, args: argparse.Namespace) -> None:
    from . import scoring

    scoring.run(stream_dir(cfg, args.stream), cfg, dry_run=args.dry_run, force=args.force)


def cmd_segments(cfg: dict, args: argparse.Namespace) -> None:
    from . import segments

    if args.backtest:
        from . import segscore

        if args.score:
            raise ClipperError("--score scores a stream now; --backtest scores past ones as of their start")
        segscore.backtest(cfg, stream=Path(args.stream).name if args.stream else "", transcript=args.transcript,
                          force=args.force, dry_run=args.dry_run)
        return
    if args.transcript:
        raise ClipperError("--transcript goes with --backtest ([segments] score_transcript sets it for a stream)")
    if not args.stream:
        raise ClipperError("segments: name a stream (or --backtest for every past one)")
    segments.run(stream_dir(cfg, args.stream), cfg, force=args.force, dry_run=args.dry_run, score_now=args.score)


def cmd_music(cfg: dict, args: argparse.Namespace) -> None:
    from . import music

    if args.deploy:
        if args.stream:
            raise ClipperError("--deploy deploys the Modal app; run the stream after it")
        music.deploy()
        return
    if not args.stream:
        raise ClipperError("music: name a stream (or --deploy)")
    d = stream_dir(cfg, args.stream)
    music.run(d, config.for_stream(cfg, d), force=args.force, dry_run=args.dry_run)


def cmd_cut(cfg: dict, args: argparse.Namespace) -> None:
    from . import cut

    d = stream_dir(cfg, args.stream)
    what = args.what or ["segments", "compilations", "picks"]
    bad = set(what) - {"segments", "compilations", "picks"}
    if bad:
        raise ClipperError(f"cut: unknown {sorted(bad)}; use segments, compilations, picks")
    if config.for_stream(cfg, d)["cut"]["backend"] == "nas" and {"segments", "compilations"} & set(what):
        # the copies run beside the source; picks re-encode a few minutes each, so stay here
        # --ids, not --items: the NAS image may be older than this checkout (both spellings work)
        cut.on_nas(d, cfg, [w for w in what if w != "picks"] + (["--ids", ",".join(args.items)] if args.items else []))
        what = [w for w in what if w == "picks"]
    if "segments" in what:
        cut.cut_segments(d, cfg, args.items)
    if "compilations" in what:
        cut.cut_compilations(d, cfg)
    if "picks" in what:
        cut.cut_picks(d, cfg, args.items, force=args.force)


def cmd_meta(cfg: dict, args: argparse.Namespace) -> None:
    from . import meta

    d = stream_dir(cfg, args.stream)
    if args.captions_only:
        refuse(args, "--captions-only", "--dry-run")
        meta.captions_only(d, cfg)
    else:
        meta.run(d, cfg, missing=args.missing, dry_run=args.dry_run)


def cmd_thumbs(cfg: dict, args: argparse.Namespace) -> None:
    from . import thumbs

    if args.photo is not None or args.teaser_photo is not None:
        refuse(args, "--photo/--teaser-photo", "--shorts", "--compose-only", "--missing", "--force", "--dry-run")
        if not args.items:
            raise ClipperError("--photo/--teaser-photo need --items")
        changed = thumbs.set_photos(stream_dir(cfg, args.stream), cfg, args.items,
                                    photo=args.photo, teaser_photo=args.teaser_photo,
                                    kitsu=not args.no_kitsu)
        print(f"{len(changed)} changed: {', '.join(changed)}" if changed else "nothing to change")
        return
    if args.shorts:
        refuse(args, "--shorts", "--items", "--compose-only", "--missing", "--force", "--dry-run")
        n = thumbs.shorts_only(stream_dir(cfg, args.stream), cfg, kitsu=not args.no_kitsu)
        print(f"{n} Short covers")
        return
    if args.dry_run:
        refuse(args, "--dry-run", "--compose-only")
    thumbs.run(stream_dir(cfg, args.stream), cfg, ids=args.items,
               force=args.force, compose_only=args.compose_only, kitsu=not args.no_kitsu,
               missing=args.missing, dry_run=args.dry_run)


def cmd_pick(cfg: dict, args: argparse.Namespace) -> None:
    from . import pick

    d = stream_dir(cfg, args.stream)
    if args.find:
        pick.find(d, cfg, args.find, args.clock)
        return
    pick.run(d, cfg, about=args.about, start=args.start, end=args.end, at=args.at,
             clock_use=args.clock, dry_run=args.dry_run, make=not args.no_run,
             notify=not args.no_notify, allow_overlap=args.allow_overlap)


def cmd_shorts(cfg: dict, args: argparse.Namespace) -> None:
    from . import shorts

    if args.save_example:
        if args.at is None:
            raise ClipperError("--save-example needs --at <time into the stream>")
        shorts.save_example(stream_dir(cfg, args.stream), cfg, args.save_example, args.at)
        return
    shorts.run(stream_dir(cfg, args.stream), cfg, ids=args.items,
               layout=args.layout, force=args.force, rescene=args.rescene, check=args.check,
               tight=args.tighten)


def stop_on_sigterm() -> None:
    """SIGTERM ends this command like Ctrl-C does, so its `with` and `finally` blocks run and
    the locks it holds are let go (#515). Main thread only; elsewhere the default stays."""
    import signal

    def stop(signum, frame):
        raise SystemExit(128 + signum)
    try:
        signal.signal(signal.SIGTERM, stop)
    except ValueError:
        pass


def cmd_retake(cfg: dict, args: argparse.Namespace) -> None:
    from . import retake

    items = args.items or [None]
    if args.comment and (not args.items or len(items) != 1):   # no item: the comment would be dropped
        raise ClipperError("--comment needs exactly one item in --items")
    stop_on_sigterm()   # a stopped run lets go of .retake.lock (#515)
    for n, item in enumerate(items):  # one Kitsu sync is enough
        retake.run(cfg, args.stream, item=item, comment=args.comment, dry_run=args.dry_run,
                   sync=not args.no_sync and n == 0)


def cmd_review(cfg: dict, args: argparse.Namespace) -> None:
    from . import actions, notify, review

    if args.action == "check":
        from . import review_check

        d = stream_dir(cfg, args.stream)
        if args.dry_run:
            # --no-vision: the run makes no vision calls
            n, usd = (0, 0.0) if args.no_vision else review_check.estimate(d, cfg, keys=args.items, force=args.force)
            print(f"{n} vision calls, about ${usd:.2f}"
                  + ("" if n else " (--no-vision)" if args.no_vision else " (nothing to look at again)"))
            return
        if args.json:
            with to_stderr():
                found = review_check.run(d, cfg, keys=args.items, force=args.force, vision=not args.no_vision,
                                         kitsu=True)
            print_json(found)
        else:
            found = review_check.run(d, cfg, keys=args.items, force=args.force, vision=not args.no_vision,
                                     kitsu=True)
            print("\n".join(review_check.lines(found)))
        return
    if args.action == "auto":
        from . import review_auto

        tz = config.base(cfg)["schedule"]["timezone"]
        if args.json:
            with to_stderr():
                found = review_auto.run(cfg, args.stream, apply=not args.dry_run)
            print_json(found)
        else:
            found = review_auto.run(cfg, args.stream, apply=not args.dry_run)
            print("\n".join(review_auto.lines(found, tz)))
        return
    if args.action in ("publish", "sync", "notify"):
        d = stream_dir(cfg, args.stream)
        if args.action == "publish":
            notify.publish_and_post(d, cfg, force=args.force, only=args.only, post_cards=not args.no_notify)
        elif args.action == "sync":
            review.sync(d, cfg)
        else:
            notify.post(d, cfg, keys=args.items, force=args.force)
        return
    if args.action == "status":
        print("\n".join(actions.status_lines(actions.status(cfg, sync=args.sync))))
        return
    if args.action == "invite":
        ids, added = notify.invite(cfg, args.user_id)
        print(f"{args.user_id} {'added' if added else 'was already there'}: [discord] allowed_user_ids = {ids}"
              + ("; restart the bot (clippa services restart bot) for it to count" if added else ""))
        return
    if args.action == "list":
        if args.json:
            with to_stderr():   # a sync's notes (thumbnail text, ...): stdout is the JSON alone
                rows = actions.list_items(cfg, args.stream, everything=args.all, sync=not args.no_sync)
            print_json(rows)
        else:
            actions.print_rows(actions.list_items(cfg, args.stream, everything=args.all,
                                                  sync=not args.no_sync))
        return
    item = actions.resolve(cfg, args.item)
    text = " ".join(getattr(args, "text", None) or [])
    if getattr(args, "file", None):  # multi-line text, e.g. a description
        text = (sys.stdin.read() if args.file == "-"
                else Path(args.file).read_text(encoding="utf-8-sig"))
    who = "Clippa CLI"
    on = (not args.off) if args.action == "hold" else None
    if args.action == "pin" and args.clear:
        text = ""
    actions.print_rows([actions.decide(cfg, item, args.action, who, text=text, on=on)])


def cmd_schedule(cfg: dict, args: argparse.Namespace) -> None:
    from . import schedule

    if args.list_only:
        if args.json:
            print_json(schedule.upcoming(cfg, args.days))
        else:
            schedule.show(cfg, args.days)
        return
    if args.json:
        raise ClipperError("schedule: --json goes with --list")
    schedule.run(cfg, sync_first=not args.no_sync, write_kitsu=not args.no_kitsu,
                 dry_run=args.dry_run, reshuffle=args.reshuffle, kitsu_all=args.kitsu_all)


def cmd_upload(cfg: dict, args: argparse.Namespace) -> None:
    from . import youtube

    if args.next is not None:  # --next 0 is not "no --next": it must never fall through to an upload
        if args.next < 1:
            raise ClipperError("upload: --next takes 1 or more")
        youtube.next_up(cfg, args.next)
        return
    if args.attach:
        youtube.attach(cfg, args.attach[0], args.attach[1], dry_run=args.dry_run)
        return
    if args.related is not None:
        youtube.related(cfg, args.related)
        return
    youtube.run(cfg, sign_in=args.sign_in, dry_run=args.dry_run, limit=args.limit,
                thumbnails_only=args.thumbnails, playlists_only=args.playlists,
                links_only=args.links, captions_only=args.captions)


def cmd_rumble(cfg: dict, args: argparse.Namespace) -> None:
    from . import rumble

    if args.url and not args.done:
        raise ClipperError("--url goes with --done ITEM")
    if args.done or args.undo:
        refuse(args, "--done/--undo", "--items", "--open", "--dry-run")
        rumble.mark_done(cfg, args.done or args.undo, args.url or "", undo=bool(args.undo))
    elif args.status:
        refuse(args, "--status", "--items", "--open", "--dry-run")
        rumble.status(cfg, args.stream)
    else:
        rumble.run(cfg, args.stream, args.items,
                   open_after=args.open, dry_run=args.dry_run)


def cmd_tiktok(cfg: dict, args: argparse.Namespace) -> None:
    from . import tiktok

    if args.resend and not args.items:
        raise ClipperError("--resend goes with --items")
    if args.sign_in:
        tiktok.sign_in(cfg)
        print(f"signed in to TikTok as {tiktok.whoami(cfg)}")
    if args.items:
        tiktok.send(cfg, args.items, args.stream, dry_run=args.dry_run, resend=args.resend)
    elif args.auto:
        tiktok.auto(cfg, dry_run=args.dry_run)
    elif args.caption:
        ref = args.caption if "/" in args.caption or not args.stream else f"{args.stream}/{args.caption}"
        if args.dry_run:
            print(f"would post {ref}'s TikTok caption to Discord again (--dry-run: nothing posted)")
        else:
            tiktok.repost_caption(cfg, ref)
    elif not args.sign_in:
        tiktok.status(cfg, args.stream, check=not args.dry_run)


def cmd_x(cfg: dict, args: argparse.Namespace) -> None:
    from . import xpost

    if args.sign_in:
        xpost.sign_in(cfg)
        print(f"signed in to X as @{xpost.whoami(cfg)}")
    if args.items:
        xpost.post(cfg, args.items, args.stream, dry_run=args.dry_run)
    elif args.mark:
        if args.dry_run:
            raise ClipperError("--mark writes the record, so it has no --dry-run")
        xpost.mark(cfg, *args.mark)

    elif args.issue:
        xpost.post_issue(cfg, None if args.issue == "latest" else args.issue, dry_run=args.dry_run)
    elif args.auto:
        xpost.auto(cfg, dry_run=args.dry_run)
    elif not args.sign_in:
        xpost.status(cfg, args.stream)


def cmd_receipts(cfg: dict, args: argparse.Namespace) -> None:
    from . import receipts

    d = stream_dir(cfg, args.stream)
    if args.action == "find":
        receipts.find(d, cfg, args.items)
    elif args.action == "script":
        receipts.script(d, cfg)
    elif args.action == "cut":
        receipts.cut(d, cfg)
    elif args.action == "upload":
        receipts.upload(d, cfg, args.again)
    else:
        receipts.show(d)


def cmd_investigate(cfg: dict, args: argparse.Namespace) -> None:
    from . import costs, investigate

    costs.set_context(f"investigate {args.action}", f"investigate-{args.subject}")
    a = args.action
    if a == "facts":
        investigate.run_facts(cfg, args.subject, args.since, args.before, args.limit, args.new, args.dry_run)
    elif a == "leads":
        investigate.run_leads(cfg, args.subject, args.about, args.since, args.before, args.max, args.confirm)
    elif a == "confirm":
        investigate.run_confirm(cfg, args.subject, args.lead)
    elif a == "check" and args.trail:
        investigate.show_trail(cfg, args.subject, args.lead)
    elif a == "check":
        investigate.run_check(cfg, args.subject, args.lead)
    elif a == "show":
        investigate.show_lead(cfg, args.subject, args.lead)
    elif a == "post":
        investigate.post_discord(cfg, args.subject, args.new_thread)
    elif a == "run":
        investigate.run_all(cfg, args.subject, args.since, args.before, args.about, args.max)
    else:
        investigate.show_list(cfg, args.subject)


def cmd_story(cfg: dict, args: argparse.Namespace) -> None:
    from . import costs, story

    a = args.action
    if a in ("new", "run"):
        over = {k: v for k, v in (("max_videos", args.max_videos), ("max_hours", args.max_hours)) if v is not None}
        cfg = {**cfg, "story": {**cfg["story"], **over}}
    if a == "new":
        if args.days is not None and args.since:
            raise ClipperError("--days or --since, not both")
        slug = story.new(cfg, args.brief, args.slug, args.days, args.since, args.before, args.person, args.url)
        costs.set_context("story new", f"story-{slug}")
        story.run(cfg, slug, dry_run=args.dry_run)
        return
    if a == "status":
        story.status(cfg, args.slug)
        return
    costs.set_context(f"story {a}", f"story-{args.slug}")
    if a == "run":
        story.run(cfg, args.slug, args.start, args.dry_run)
    elif a == "add":
        story.add(cfg, args.slug, args.urls)
    elif a == "trail":
        story.trail(cfg, args.slug)
    elif a == "plan":
        from . import story_edit

        story_edit.plan(cfg, args.slug, args.force)
    elif a == "cut":
        from . import story_edit

        story_edit.cut(cfg, args.slug, args.force, review=not args.no_review)
    else:
        story.show(cfg, args.slug)


def cmd_weekly(cfg: dict, args: argparse.Namespace) -> None:
    from . import weekly

    if args.discord:
        from . import notify

        if any([args.headline, args.gather, args.draft, args.render, args.only, args.write, args.format]):
            raise ClipperError("--discord posts the pages already rendered; build the issue first, "
                               "then run --discord on its own (with --week for an older issue)")

        notify.post_issue(cfg, args.week)
        return
    weekly.run(cfg, day=args.week, headline=args.headline or "", gather_only=args.gather,
               redraft=args.draft, render_only=args.render, only=args.only or "", write=args.write or "",
               fmt=args.format or "")


def config_path(args: argparse.Namespace) -> str:
    return str(config.find(args.config).resolve())


def near_stage(names, stages) -> str:
    """The end of an unknown-stage error: the nearest stage to each bad name, or all of them (#205)."""
    hints = [f"{n}: {h}" for n in sorted(names) if (h := did_you_mean(n, stages))]
    return "; ".join(hints) if hints else f"stages: {', '.join(stages)}"


def run_stages(cfg: dict, args: argparse.Namespace) -> list[str] | None:
    """The stages --only or --from asks for; None: the stream's defaults."""
    from . import stages as stage_table
    from . import worker

    if not (args.only or args.from_):
        return None
    if args.from_ and args.from_ not in worker.STAGES:  # #77 L14
        raise ClipperError(f"run: unknown stage {args.from_!r}; {near_stage([args.from_], worker.STAGES)}")
    if args.only and args.from_:
        raise ClipperError("run: --only or --from, not both")
    stages = args.only.split(",") if args.only else stage_table.from_stage(args.from_, cfg["worker"])
    bad = set(stages) - set(worker.STAGES)
    if bad:
        raise ClipperError(f"run: unknown stage {sorted(bad)}; {near_stage(bad, worker.STAGES)}")
    return stages


def cmd_run(cfg: dict, args: argparse.Namespace) -> None:
    from . import worker

    worker.setup_logging()
    try:
        ok = worker.run_stream(cfg, stream_dir(cfg, args.stream), config_path(args), run_stages(cfg, args),
                               force=args.force or bool(args.from_))
    except worker.Busy as e:
        raise ClipperError(str(e)) from e
    if not ok:
        raise SystemExit(1)


def cmd_worker(cfg: dict, args: argparse.Namespace) -> None:
    from . import worker

    worker.setup_logging()
    if args.status:
        worker.status(cfg)
    else:
        worker.watch(cfg, config_path(args), once=args.once)


def cmd_shows(cfg: dict, args: argparse.Namespace) -> None:
    from .review import project_name

    by_show: dict[str, list[str]] = {}
    no_show: dict[str, list[str]] = {}  # by channel
    streams = cfg["paths"]["streams"]
    for meta in sorted(streams.glob("*/meta.json")) if streams.is_dir() else []:
        ch = config.stream_channel(meta.parent)
        key = config.show_of_channel(cfg, ch)
        (by_show.setdefault(key, []) if key else no_show.setdefault(ch, [])).append(meta.parent.name)
    rows = []
    for key, show in cfg["shows"].items():
        sc = config.for_show(cfg, key)
        rows.append({"show": key, "show_name": sc["meta"]["show_name"], "channels": show["channels"],
                     "kitsu": project_name(sc), "streams": by_show.pop(key, [])})
    # streams whose channel no show has: show "" and the channel
    rows += [{"show": "", "show_name": "", "channels": [ch] if ch else [], "kitsu": "", "streams": ids}
             for ch, ids in no_show.items()]
    if args.json:
        print_json(rows)
        return
    for r in rows:
        if r["show"]:
            print(f"{r['show']:12} {r['show_name'] or '(no show_name)':24} "
                  f"channels {', '.join(r['channels']) or '-'}; Kitsu {r['kitsu']!r}; "
                  f"{len(r['streams'])} streams")
        else:
            label = f"(none: {r['channels'][0] if r['channels'] else '?'})"
            print(f"{label:12} {len(r['streams'])} streams: {', '.join(r['streams'])}")


def cmd_completion(cfg: dict, args: argparse.Namespace) -> None:
    from . import completion

    text = completion.script(args.shell, build_parser(), list(config.base(cfg)["shows"]))
    sys.stdout.flush()
    sys.stdout.buffer.write(text.encode("utf-8"))  # bytes: \n stays \n on Windows, which bash needs
    sys.stdout.buffer.flush()


def cmd_analytics(cfg: dict, args: argparse.Namespace) -> None:
    from . import analytics

    if args.lift:
        from . import lift

        other = [f for f, on in (("--report", args.report), ("--list", args.list_only), ("--sign-in", args.sign_in),
                                 ("--refresh", args.refresh), ("--month", args.month)) if on]
        if other:
            raise ClipperError(f"--lift is a report of its own; leave out {', '.join(other)}")
        show = args.lift_show or args.show
        if show and show not in config.base(cfg)["shows"]:
            raise ClipperError(f"no [shows.{show}] in the config; shows: {', '.join(config.base(cfg)['shows'])}")
        groups = lift.table(lift.rows(cfg), show=show, kind=args.kind)
        print_json(groups) if args.json else print(lift.markdown(groups))
        return
    if args.json or args.kind or args.lift_show:
        raise ClipperError("--show, --kind and --json go with --lift")
    if args.report:
        if args.refresh:
            analytics.run(cfg)
        rep = analytics.report(cfg, args.month or "", lift=True)
        print(analytics.report_markdown(rep))
        print(f"-> {analytics.write_report(cfg, rep)}")
    else:
        analytics.show(cfg) if args.list_only else analytics.run(cfg, sign_in=args.sign_in)


def cmd_claims(cfg: dict, args: argparse.Namespace) -> None:
    from . import claims

    if args.action == "import":
        print(claims.import_report(claims.import_file(cfg, args.file)))
        print(f"-> {claims.store_path(cfg)}")
        return
    rows = claims.todo(cfg, args.kind or "")
    print_json(rows) if args.json else print(claims.todo_report(rows, which=args.kind or ""))


def cmd_songs(cfg: dict, args: argparse.Namespace) -> None:
    from . import songs

    if args.action == "learn":
        print(songs.learn_report(songs.learn(cfg, dry_run=args.dry_run), dry_run=args.dry_run))
        return
    if args.action == "add":
        if args.end <= args.start:
            raise ClipperError("songs add: --end must be after --start")
        src = args.source
        if not src.is_file():   # a stream: its source video
            from .media import source_file

            src = source_file(config.stream_dir(cfg, str(args.source)))
        ref = songs.add(cfg, src, args.start, args.end - args.start, title=args.title, artist=args.artist)
        print(f"added {ref['id']} {songs.name(ref)}, {ref['dur']:.0f} s ({ref['prints']} prints)")
        return
    if args.action == "remove":
        ref = songs.remove(cfg, args.id)
        print(f"removed {ref['id']} {songs.name(ref)}")
        return
    rs = songs.refs(cfg)
    print_json(rs) if args.json else print(songs.list_report(rs))


def cmd_warroom(cfg: dict, args: argparse.Namespace) -> None:
    from . import warroom

    if args.tailnet:
        warroom.tailnet(cfg, args.tailnet)
        return
    warroom.run(cfg, port=args.port, open_browser=args.open)


def cmd_alert(cfg: dict, args: argparse.Namespace) -> None:
    from . import alerts, digest

    if args.what == "test":
        if not alerts.send(cfg, "test", "Test from `clippa alert test`: Clippa's DMs reach you."):
            raise ClipperError(f"alert test: couldn't write to {alerts.outbox(cfg)} (the log says why)")
        print(f"queued in {alerts.outbox(cfg)}; the bot DMs it within a minute "
              f"(not during quiet hours {cfg['notify']['quiet_hours'] or 'none'})")
    elif args.what == "send":
        # stdin as bytes: a pipe cut mid-character mustn't lose the whole message
        text = (sys.stdin.buffer.read().decode("utf-8", "replace") if args.text in (None, "-")
                else args.text).strip()
        if not text:
            raise ClipperError("alert send: no text (give it, or '-' to read stdin)")
        if args.kind not in alerts.ICON:
            raise ClipperError(f"alert send: --kind {args.kind!r} isn't one of {', '.join(sorted(alerts.ICON))}")
        if len(text) > 1900:
            print(f"note: {len(text)} characters; Discord takes 1900, the rest is cut", file=sys.stderr)
            text = text[:1899].rstrip() + "…"
        if not alerts.send(cfg, args.kind, text, key=f"{args.kind}-send:{time.time_ns()}", tone=args.tone):
            raise ClipperError(f"alert send: couldn't write to {alerts.outbox(cfg)} (the log says why)")
        on = args.kind in cfg["notify"]["kinds"] or args.kind == "test"
        print("queued; the bot DMs it within a minute (not during quiet hours)" if on
              else f"queued, but [notify] kinds has no {args.kind!r}: the bot won't send it")
    else:
        text = digest.text(cfg)
        print(text)
        if args.send:
            if not alerts.send(cfg, "digest", text, key=f"digest-now:{time.time():.0f}"):
                raise ClipperError(f"alert digest: couldn't write to {alerts.outbox(cfg)} (the log says why)")
            print("\nqueued; the bot DMs it within a minute")


def to_stderr():
    """For --json: whatever runs inside prints to stderr, so stdout holds the document alone."""
    import contextlib

    return contextlib.redirect_stdout(sys.stderr)


def print_json(obj) -> None:
    """--json output: paths and datetimes as strings, non-ASCII titles as they are."""
    print(json.dumps(obj, indent=1, default=str, ensure_ascii=False))


def short_json(value, width: int = 90) -> str:
    text = json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= width else text[:width - 3] + "..."


def cmd_config(cfg: dict, args: argparse.Namespace) -> None:
    if args.action == "diff":
        rows = config.diff(cfg, args.show_key or (cfg["show"]["key"] if cfg.get("_pinned") else ""))
        if args.json:
            print_json([{"layer": la, "name": n, "default": d, "value": v} for la, n, d, v in rows])
            return
        if not rows:
            print("nothing differs from clippa/defaults.toml")
        layer = None
        for la, name, default, value in rows:
            if la != layer:
                print(la)
                layer = la
            print(f"  {name:<36} {short_json(value)}    (default {short_json(default)})")
        return
    sdir = config.find_stream(cfg, args.for_stream) if args.for_stream else None
    e = config.explain(cfg, args.name, sdir)
    show = f"show {e['show']}" if e["show"] else "base config, no show"
    where = f"stream {sdir.name}, {show}" if sdir else show
    print(f"{e['name']} = {json.dumps(e['value'], default=str)}    ({where})")
    for i, (layer, value) in enumerate(e["layers"]):
        last = i == len(e["layers"]) - 1
        print(f"  {'->' if last else '  '} {layer:<28} {json.dumps(value, default=str)}")


def cmd_codereview(cfg: dict, args: argparse.Namespace) -> None:
    from . import codereview

    codereview.run(cfg, args.base, args.head, args.pr, args.repo or "", args.dry_run)


def cmd_agent_config(cfg: dict, args: argparse.Namespace) -> None:
    from . import agent

    resolved = agent.resolve(cfg, args.role)
    print(json.dumps(resolved) if args.json else "\n".join(f"{k}={v}" for k, v in resolved.items()))


def cmd_doctor(cfg: dict, args: argparse.Namespace) -> None:
    from . import doctor

    raise SystemExit(doctor.main(cfg, offline=args.offline, role=args.role))


def cmd_keys(cfg: dict, args: argparse.Namespace) -> None:
    from . import keys

    names = [k.name for k in keys.specs(cfg)]
    if isinstance(args.check, str):
        match = [n for n in names if n.lower() == args.check.lower()]
        if not match:
            raise ClipperError(f"keys --check: no key {args.check!r} ({', '.join(names)})"
                               + (" " + did_you_mean(args.check, names) if did_you_mean(args.check, names) else ""))
        args.check = match[0]
    report = keys.status(cfg, run_checks=args.check, remember=False)  # the war room keeps its own answers
    print(json.dumps(report, indent=1) if args.json else "\n".join(keys.lines(report)))
    if any((r["last"] or {}).get("ok") is False for r in report["keys"]):
        raise SystemExit(1)


def cmd_cookies(cfg: dict, args: argparse.Namespace) -> None:
    from . import wiki, ytdl

    spec = args.browser or ytdl.browser(cfg)
    if not spec:
        raise ClipperError("no browser profile: set [youtube] cookies_from_browser or pass --browser; "
                           + wiki.page("Archives", "keeping-the-nas-hubs-cookies-fresh"))
    out = (config.base(cfg)["_dir"] / Path(args.to).expanduser() if args.to   # --show: a show's has no _dir
           else cfg["paths"]["youtube_cookies"])  # as [paths]
    n = ytdl.export_browser_cookies(spec, out)
    print(f"{n} YouTube cookies from {spec} -> {out}")


def cmd_setup(cfg: dict, args: argparse.Namespace) -> None:
    from . import setup

    raise SystemExit(setup.main(args.config, step=args.step, answers=args.answers, check_only=args.check,
                                print_sync=args.sync_args, offline=args.offline))


def cmd_services(cfg: dict, args: argparse.Namespace) -> None:
    from . import services

    if args.action == "status" and args.force:
        raise ClipperError("--force goes with stop/restart recorder")
    if args.action != "status" and not args.which:
        raise ClipperError(f"services {args.action}: say which: bot, worker, all (bot and worker) or recorder")
    status = services.run(cfg, args.action, args.which or "all", force=args.force)
    if status:
        raise ClipperError("", status=status)


def cmd_status(cfg: dict, args: argparse.Namespace) -> None:
    from . import status

    if args.json:
        import contextlib

        with contextlib.redirect_stdout(sys.stderr):  # a sync's notes; stdout is the JSON alone
            s = status.collect(cfg, days=args.days, sync=args.sync, everything=args.all)
        print(json.dumps(s, indent=1, ensure_ascii=False, default=str))
        return
    print("\n".join(status.render(status.collect(cfg, days=args.days, sync=args.sync,
                                                 everything=args.all), cfg)))


def cmd_checkup(cfg: dict, args: argparse.Namespace) -> None:
    from zoneinfo import ZoneInfo

    from . import checkup

    if args.mark_told:   # 0 once it is written: findings aren't this run's news
        report = jsonstate.load(Path(args.mark_told))
        checkup.run(cfg, only=report["checks"], mark=True, told={f["key"] for f in report["findings"]})
        return
    report = checkup.run(cfg, only=args.only, mark=args.mark, fix=args.fix)
    if args.json:
        print(json.dumps(report, indent=1, ensure_ascii=False))
    else:
        print("\n".join(checkup.lines(report, ZoneInfo(cfg["schedule"]["timezone"]))))
    if args.alert:
        for f in checkup.alert(cfg, report):
            print(f"DM queued: {f['text']}", file=sys.stderr if args.json else sys.stdout)
    if args.fix:  # serve's job: findings are the nightly report's; only a repair that broke fails it
        raise SystemExit(1 if any((f.get("repair") or {}).get("state") == "failed"
                                  for f in report["findings"]) else 0)
    raise SystemExit(1 if report["findings"] else 0)


def cmd_audit(cfg: dict, args: argparse.Namespace) -> None:
    from zoneinfo import ZoneInfo

    from . import audit

    if args.keep_deep:
        print(audit.keep_deep(cfg, Path(args.keep_deep)))
    elif args.brief:
        print(audit.brief(cfg, args.weeks) or "no weekly digests saved yet (clippa audit --save)")
    else:
        tz = ZoneInfo(cfg["schedule"]["timezone"])
        snap = audit.collect(cfg)
        print(audit.text(snap, tz, limit=0 if args.all else audit.TOP))
        if args.save:
            audit.save(cfg, snap, tz)


def cmd_serve(cfg: dict, args: argparse.Namespace) -> None:
    from . import serve

    serve.run(cfg, port=args.port)


def cmd_bot(cfg: dict, args: argparse.Namespace) -> None:
    from . import bot

    bot.run(cfg)


def cmd_streams(cfg: dict, args: argparse.Namespace) -> None:
    from . import streams

    if args.action == "list":
        s = streams.listing(cfg, everything=args.all, older_than_days=args.older_than)
        print(json.dumps(s, indent=1, default=str) if args.json else "\n".join(streams.listing_lines(s)))
    else:
        print("\n".join(streams.prune(cfg, older_than_days=args.older_than, cuts=args.cuts,
                                      only=args.only, yes=args.yes,
                                      while_free_below=args.while_free_below)))


def cmd_backup(cfg: dict, args: argparse.Namespace) -> None:
    from . import backup

    print("\n".join(backup.run(cfg, to=args.to, with_secrets=args.with_secrets or None, dry_run=args.dry_run)))


COMMAND_GROUPS = [
    ('Pipeline (in run order)', ['fetch', 'preshow', 'transcribe', 'speakers', 'faces', 'signals', 'score', 'segments', 'music', 'cut', 'meta', 'thumbs', 'shorts', 'pick', 'run']),
    ('Review and publish', ['review', 'retake', 'schedule', 'upload', 'rumble', 'tiktok', 'x', 'analytics', 'claims', 'songs']),
    ('Services (long-running)', ['services', 'status', 'checkup', 'audit', 'record', 'worker', 'serve', 'bot', 'warroom', 'alert']),
    ('Extras', ['weekly', 'cast', 'broll', 'clipart', 'doc', 'people', 'news', 'blinds', 'receipts', 'archive', 'investigate', 'story', 'narrate', 'perform', 'modal',
                'costs', 'compare', 'models']),
    ('Setup and checks', ['setup', 'doctor', 'keys', 'config', 'agent-config', 'shows', 'streams', 'backup', 'completion', 'cookies', 'codereview']),
]


def command_list() -> str:
    """`clippa -h`'s list of commands by group (argparse prints one flat list)."""
    return "\n\n".join(f"{title}:\n  " + " ".join(names) for title, names in COMMAND_GROUPS)


def add_pipeline(sub) -> None:
    """Pipeline: a stream from recording to review, in run order."""
    p = sub.add_parser("fetch", help="resolve a Kick, Twitch or YouTube VOD url, pull chat and video; "
                                     "or import a video file already on disk")
    p.add_argument("url", nargs="+", help="the VOD url (kick.com/<channel>/videos/<id>, twitch.tv/videos/<id>, "
                                          "youtube.com/watch?v=<id>), or video files or folders of them "
                                          "(#434; `clippa --show <key> fetch <file>` sets their show)")
    how = p.add_mutually_exclusive_group()
    how.add_argument("--link", action="store_true", help="a file: hardlink it into the stream folder "
                                                         "instead of copying (same drive only)")
    how.add_argument("--move", action="store_true", help="a file: move it into the stream folder")
    p.add_argument("--title", help="a file: its title (default: the file name)")
    p.add_argument("--started", metavar="WHEN", help="a file: when it was streamed, e.g. 2026-11-24T20:00 "
                                                     "(default: the video's own date, else the file's)")
    p.add_argument("--chat", metavar="FILE", help="a file: its chat log (TwitchDownloader or chat-downloader "
                                                  "JSON, yt-dlp's live_chat.json, a clippa chat.jsonl)")
    p.add_argument("--run", action="store_true", help="files: then `clippa run` each one, once you say yes "
                                                      "to the cost estimate")
    p.add_argument("--yes", action="store_true", help="with --run: run without asking")
    p.add_argument("--no-video", action="store_true", help="chat and meta only; no video download")
    p.add_argument("--no-chat", action="store_true", help="video and meta only; no chat replay")
    p.add_argument("--fixup", action="store_true",
                   help="remux a Kick source video with fresh timestamps, for a stream transcribe "
                        "flagged as jumping back; it rewrites the whole file, so not for a whim")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("preshow", help="grab a show's pre-show from its YouTube channel, as one whole video")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_preshow)
    r = rsub.add_parser("check", help="grab new uploads matching [preshow] title_pattern (the bot does this)")
    r.add_argument("--run", action="store_true", help="then run the pipeline on grabbed pre-shows not done yet")
    rsub.add_parser("list", help="recent pre-shows in the feeds, and which are grabbed")
    r = rsub.add_parser("fetch", help="grab one video by url, any age; --from/--to/--about: a one-off, "
                                      "one long segment out of that stretch")
    r.add_argument("url", help="the YouTube video url, any age")
    r.add_argument("--from", dest="start", metavar="TIME", help="one-off: the stretch starts about here (1:30:00)")
    r.add_argument("--to", dest="end", metavar="TIME", help="one-off: ...and ends about here (default: the end)")
    r.add_argument("--about", default="", help="one-off: what the stretch is (the model finds the exact bounds)")

    p = sub.add_parser("transcribe", help="WhisperX -> words.jsonl")
    add_stream(p, optional=True)
    p.add_argument("--deploy", action="store_true",
                   help="deploy the Modal app for [transcribe] backend = \"modal\"")
    p.add_argument("--force", action="store_true", help="transcribe again over an existing words.jsonl")
    p.set_defaults(fn=cmd_transcribe)

    p = sub.add_parser("speakers", help="name the diarized speakers (enrolled voices), fill words.jsonl speaker")
    add_stream(p)
    p.add_argument("--diarize", action="store_true",
                   help="diarize first (a stream transcribed without [transcribe] diarize; one GPU call)")
    p.add_argument("--name", action="append", metavar="SPEAKER_xx=Name",
                   help="name a speaker by hand (repeatable; SPEAKER_xx= clears)")
    p.add_argument("--enroll", action="store_true",
                   help="keep the named voices (these --name ones, else every hand-named one) for the show")
    p.set_defaults(fn=cmd_speakers)

    p = sub.add_parser("faces", help="who is on screen: group the keyframes' faces, name them -> faces.json")
    add_stream(p, optional=True)
    p.add_argument("--rescan", action="store_true", help="scan the keyframes again (the first run always scans)")
    p.add_argument("--name", action="append", metavar="F03=Name",
                   help="name a group by hand (repeatable; F03= clears); see faces/F03.jpg")
    p.add_argument("--enroll", action="store_true",
                   help="keep the named faces (these --name ones, else every hand-named one) for every show")
    p.add_argument("--enroll-photos", action="store_true", help="add the [thumbnail] photos portraits to the known faces")
    p.add_argument("--at", metavar="H:MM:SS", help="with --box: the stream time of the frame")
    p.add_argument("--box", metavar="X,Y,W,H", help="a face by hand: its box in the source frame, 0-1")
    p.add_argument("--person", metavar="NAME", help="with --box: keep that face as NAME's")
    p.add_argument("--forget", metavar="NAME", help="drop NAME from the known faces")
    p.set_defaults(fn=cmd_faces)

    p = sub.add_parser("signals", help="chat + loudness heat curve -> windows.json")
    add_stream(p)
    p.set_defaults(fn=cmd_signals)

    p = sub.add_parser("score", help="Claude Pass A + Pass B -> candidates.json")
    add_stream(p)
    p.add_argument("--dry-run", action="store_true", help="write Pass A requests, no API calls")
    p.add_argument("--force", action="store_true", help="score again although candidates.json exists (pays Pass A again)")
    p.set_defaults(fn=cmd_score)

    p = sub.add_parser("segments", help="split the stream into topic segments -> segments.json")
    add_stream(p, optional=True, help="the stream (optional with --backtest: every past one)")
    p.add_argument("--force", action="store_true",
                   help="re-split instead of reusing segments.json (with --backtest: score again)")
    p.add_argument("--score", action="store_true",
                   help="score the cut segments now, again if they have a score (#258; [segments] score)")
    p.add_argument("--backtest", action="store_true",
                   help="score past streams' segments as of each stream's start -> segment_scores_backtest.json")
    p.add_argument("--transcript", action="store_true", help="with --backtest: send each segment's transcript too")
    p.add_argument("--dry-run", action="store_true", help="print the estimate (what a run would send, times "
                                                          "[llm] prices); call nothing")
    p.set_defaults(fn=cmd_segments)

    p = sub.add_parser("music", help="find the music in what will be published, and its fix -> music.json (#396)")
    add_stream(p, optional=True, help="the stream (not with --deploy)")
    p.add_argument("--force", action="store_true", help="score the music again instead of reusing music/scores.json")
    p.add_argument("--dry-run", action="store_true", help="say how much audio it would read and what that costs; "
                                                          "call nothing")
    p.add_argument("--deploy", action="store_true", help="deploy (or update) the clippa-music Modal app")
    p.set_defaults(fn=cmd_music)

    p = sub.add_parser("cut", help="cut segments, topic compilations and Pass B picks")
    add_stream(p)
    p.add_argument("what", nargs="*", help="segments, compilations and/or picks (default: all)")
    add_items(p, "only these segments or picks, e.g. s03,s07 or t03", old=("--ids",))
    p.add_argument("--force", action="store_true", help="re-cut picks whose in/out points haven't changed")
    p.set_defaults(fn=cmd_cut)

    p = sub.add_parser("meta", help="upload metadata (SEO title, description, chapters, tags) + SRT")
    add_stream(p)
    p.add_argument("--captions-only", action="store_true",
                   help="rewrite .srt and re-mask metadata text, no model calls")
    p.add_argument("--missing", action="store_true",
                   help="only videos with no draft yet; existing drafts stay as they are")
    p.add_argument("--dry-run", action="store_true", help="print the estimate (what a run would send, times "
                                                          "[llm] prices); call nothing")
    p.set_defaults(fn=cmd_meta)

    p = sub.add_parser("thumbs", help="thumbnails: pick a frame, write the text -> <video>.jpg")
    add_stream(p)
    add_items(p, "only these videos, e.g. t20,s02,comp-<topic>", old=("--ids",))
    p.add_argument("--force", action="store_true", help="pick again even if the video is unchanged")
    p.add_argument("--compose-only", action="store_true",
                   help="re-render from thumbnails.json (brand or hand edits), no model calls")
    p.add_argument("--no-kitsu", action="store_true", help="don't attach them in Kitsu")
    p.add_argument("--missing", action="store_true",
                   help="only videos with no thumbnail yet; leave the others' covers alone")
    p.add_argument("--dry-run", action="store_true", help="print the estimate (the picks a run would make, "
                                                          "frames as images, times [llm] prices); call nothing")
    p.add_argument("--shorts", action="store_true",
                   help="only the Shorts' 9:16 covers, from their clips' choices (no model calls)")
    p.add_argument("--photo", metavar="PERSON",
                   help="enquirer: use [thumbnail] photos/<PERSON> as the --items covers' face "
                        "(\"\" = back to the frame); re-renders, no model calls")
    p.add_argument("--teaser-photo", metavar="PERSON",
                   help="enquirer: show that photo beside the --items videos' teasers on the other covers")
    p.set_defaults(fn=cmd_thumbs)

    p = sub.add_parser("shorts", help="vertical Shorts of the picks: layout crop, captions, loudness -> shorts/")
    add_stream(p)
    add_items(p, "only these picks, e.g. t33,w19 or v01", old=("--ids",))
    p.add_argument("--layout", help="use this layout (from [shorts] layouts) for the chosen picks")
    p.add_argument("--force", action="store_true", help="re-render even if unchanged (keeps layouts)")
    p.add_argument("--rescene", action="store_true",
                   help="label scene layouts again where the model chose them; re-render what changes")
    p.add_argument("--check", action="store_true",
                   help="print each Short's scene layouts (labels frames again), render nothing")
    t = p.add_mutually_exclusive_group()
    t.add_argument("--no-tighten", dest="tighten", action="store_false", default=None,
                   help="keep these Shorts' pauses from now on, re-rendering any that were tightened "
                        "([edit] tighten)")
    t.add_argument("--tighten", dest="tighten", action="store_true", default=None,
                   help="undo --no-tighten for these Shorts")
    p.add_argument("--save-example", metavar="LAYOUT",
                   help="save the stream's frame at --at as LAYOUT's reference screenshot (scene matching)")
    p.add_argument("--at", type=time_arg, metavar="TIME",
                   help="with --save-example: time into the recording (H:MM:SS, H:MM or seconds)")
    p.set_defaults(fn=cmd_shorts)

    p = sub.add_parser("pick", help="Shorts from a stretch you name: find, cut, render, send to review")
    add_stream(p)
    p.add_argument("--from", dest="start", metavar="TIME", help="start, e.g. 4:05:00 or 4:05 (H:MM)")
    p.add_argument("--to", dest="end", metavar="TIME", help="end, e.g. 4:25:00")
    p.add_argument("--at", metavar="TIME", help="a [pick] span_s stretch around this time")
    p.add_argument("--about", default="", help="what to look for (without a time: located "
                                               "in the stream summary first)")
    p.add_argument("--find", metavar="TEXT", help="list transcript lines with TEXT, no model calls")
    p.add_argument("--clock", choices=["stream", "video"], default="stream",
                   help="times as Kick's VOD shows them (default) or the recording's own")
    p.add_argument("--dry-run", action="store_true", help="show the moments found, save nothing")
    p.add_argument("--no-run", action="store_true", help="only add the picks to candidates.json")
    p.add_argument("--no-notify", action="store_true", help="don't post review cards to Discord")
    p.add_argument("--allow-overlap", action="store_true",
                   help="keep moments that overlap an existing pick")
    p.set_defaults(fn=cmd_pick)

    from .stages import NAMES as STAGE_NAMES
    p = sub.add_parser("run", help="run every pipeline stage not done yet: transcribe ... review publish",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog="stages, in run order: " + ", ".join(STAGE_NAMES[:8]) + ",\n"
                              + ", ".join(STAGE_NAMES[8:]) + ".\n"
                              "clips, clips_meta, clips_thumbs and clips_review are the fast lane's early cut,\n"
                              "metadata, covers and review publish of the picks, what the Shorts need first;\n"
                              "cut, meta, thumbs and review are the same stages for the segments and\n"
                              "compilations ([worker] fast_lane). --only and --from choose stages, not what\n"
                              "they redo: a stage keeps the paid work it finds (drafts, covers, unchanged\n"
                              "cuts). To redo covers or drafts run the stage itself:\n"
                              "clippa thumbs STREAM --items IDS --force, clippa meta STREAM.")
    add_stream(p)
    p.add_argument("--only", metavar="STAGES", help="just these stages, comma-separated (the list below); "
                                                    "done ones need --force")
    p.add_argument("--from", dest="from_", choices=STAGE_NAMES, metavar="STAGE",
                   help="run this stage and every one after it again, done or not "
                        "(score, cut and clips get --force)")
    p.add_argument("--force", action="store_true", help="rerun stages even if done")
    p.set_defaults(fn=cmd_run)


def add_review(sub) -> None:
    """Review and publish."""
    p = sub.add_parser("review", help="Kitsu review: publish, sync, and per-item decisions")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_review)
    r = rsub.add_parser("publish", help="upload previews to Kitsu (and post to Discord)")
    add_stream(r)
    r.add_argument("--force", action="store_true", help="publish new revisions even if unchanged")
    r.add_argument("--no-notify", action="store_true", help="don't post to Discord")
    r.add_argument("--only", action="append", choices=["segments", "picks", "shorts", "compilations"],
                   help="publish only these kinds of [review] include (repeatable), e.g. --only shorts")
    r = rsub.add_parser("sync", help="read Kitsu decisions and columns into review.json")
    add_stream(r)
    r = rsub.add_parser("notify", help="post a stream's review cards to Discord")
    add_stream(r)
    add_items(r, "only these items, e.g. c01,s02", old=("--keys",))
    r.add_argument("--force", action="store_true", help="repost items already posted")
    r = rsub.add_parser("check", help="pre-flight checks: text, a Short's webcam panels, the cover, "
                                      "the subject (#259); findings in checks.json")
    add_stream(r)
    add_items(r, "only these items, e.g. v04,s02")
    r.add_argument("--force", action="store_true", help="check again items whose inputs haven't changed")
    r.add_argument("--no-vision", action="store_true", help="no vision call on the covers ([review] check_model)")
    r.add_argument("--dry-run", action="store_true", help="say how many vision calls it would make and their cost")
    r.add_argument("--json", action="store_true", help="the findings as JSON, {key: [finding]}")
    r = rsub.add_parser("auto", help="approve items nobody acted on in the grace window, checks clean "
                                     "([review] auto_approve, #259); serve runs it every 10 min")
    r.add_argument("stream", nargs="?", help="only this stream")
    r.add_argument("--dry-run", action="store_true", help="say what would approve itself and when; change nothing")
    r.add_argument("--json", action="store_true", help="{stream: [{key, state, why, at}]} for the open items")
    r = rsub.add_parser("status", help="decision counts per stream, and what's scheduled")
    # Reads review.json unless asked: a sync writes it and can post to Kitsu, not for a status.
    r.add_argument("--sync", action="store_true", help="read Kitsu first")
    r = rsub.add_parser("invite", help="let a Discord user review: their id goes on [discord] allowed_user_ids "
                                       "in clipper.toml (then restart the bot)")
    r.add_argument("user_id", help="their Discord user id (Developer Mode on, right-click the person, Copy User ID)")
    r = rsub.add_parser("list", help="items waiting for a decision, with Kitsu links and previews")
    r.add_argument("stream", nargs="?", help="only this stream")
    r.add_argument("--all", action="store_true", help="every item, decided or not")
    r.add_argument("--no-sync", action="store_true", help="use review.json as is")
    r.add_argument("--json", action="store_true", help="the rows as JSON")
    item_help = "item: kick-131151926/c03_t01, or c03 / s02 when only one stream has it"
    for name, help_, text_help in [
            ("approve", "approve an item", "optional comment"),
            ("reject", "reject an item", "the reason (required; feeds scoring examples)"),
            ("changes", "ask for changes (Kitsu retake)", "what to change"),
            ("reopen", "back to waiting for approval", None),
            ("hold", "keep an item out of the schedule", None),
            ("pin", "pin a release time (Kitsu Publish at)", "YYYY-MM-DD HH:MM or YYYY-MM-DD"),
            ("retitle", "change the YouTube title (a video that's up is renamed on YouTube too)",
             "the new title"),
            ("thumbtext", "change the words on the YouTube thumbnail", "2-4 words"),
            ("description", "change the YouTube description (without its hashtag line)",
             "the new description (or --file)"),
            ("hashtags", "change the hashtags closing the description", "#MyShow #Drama (# optional)"),
            ("tags", "change the YouTube tags", "comma-separated tags (about 500 chars in all)"),
            ("playlist", "change the YouTube playlist", "playlist name")]:
        r = rsub.add_parser(name, help=help_)
        r.add_argument("item", help=item_help)
        if text_help:
            r.add_argument("text", nargs="*", help=text_help)
    rsub.choices["hold"].add_argument("--off", action="store_true", help="release the hold")
    rsub.choices["pin"].add_argument("--clear", action="store_true", help="unpin")
    for name in ("description", "hashtags", "tags", "playlist"):
        rsub.choices[name].add_argument("--file", help="read the text from this file (- for stdin)")

    p = sub.add_parser("retake", help="act on retake notes: re-cut / re-thumbnail, republish for review")
    p.add_argument("stream", nargs="?", help="only this stream (default: every stream)")
    add_items(p, "only these items, e.g. c03 or kick-131151926/s02", old=("--item",))
    p.add_argument("--comment", help="with one --items item: use this note instead of the one in Kitsu")
    p.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    p.add_argument("--no-sync", action="store_true", help="use review.json as is")
    p.set_defaults(fn=cmd_retake)

    p = sub.add_parser("schedule", help="approved items -> release slots -> schedule.json")
    p.add_argument("--no-sync", action="store_true", help="use review.json as is, skip Kitsu sync")
    p.add_argument("--no-kitsu", action="store_true", help="don't write Scheduled back to Kitsu")
    p.add_argument("--kitsu-all", action="store_true",
                   help="check every item's Scheduled in Kitsu, not only the changed slots")
    p.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    p.add_argument("--reshuffle", action="store_true",
                   help="re-place automatic entries not yet uploaded (pinned/uploaded stay)")
    p.add_argument("--list", dest="list_only", action="store_true",
                   help="list upcoming schedule.json entries, no replan")
    p.add_argument("--days", type=int, default=7, help="with --list: how far ahead (default 7)")
    p.add_argument("--json", action="store_true", help="with --list: the entries as JSON")
    p.set_defaults(fn=cmd_schedule)

    p = sub.add_parser("upload", help="upload due schedule.json entries to YouTube (private + publishAt)")
    p.add_argument("--dry-run", action="store_true", help="show what would upload, upload nothing")
    p.add_argument("--limit", type=int, help="upload (or with --playlists, add) at most this many this run")
    p.add_argument("--max", dest="limit", type=int, help=argparse.SUPPRESS)  # old spelling
    m = p.add_mutually_exclusive_group()  # one job per run; plain `upload` is the scheduled uploads
    m.add_argument("--sign-in", action="store_true", help="one-time YouTube sign-in in your browser")
    m.add_argument("--thumbnails", action="store_true",
                   help="only set thumbnails on uploaded videos that lack one (after channel verification)")
    m.add_argument("--playlists", action="store_true",
                   help="only add uploaded videos to playlists they're missing from, e.g. their show's "
                        "([youtube] show_playlist); 50 quota units each, --limit N to spread it out")
    m.add_argument("--links", action="store_true",
                   help="only add, fix or drop source links (clip -> segment, segment -> compilation) "
                        "on uploaded videos; every upload run does this too ([youtube] source_links)")
    m.add_argument("--captions", action="store_true",
                   help="only retry captions that failed to go up (400 quota units each, 3 tries); "
                        "every upload run does this too, from the day's spare quota")
    m.add_argument("--next", type=int, metavar="N",
                   help="list the next N videos to upload, with their files (for uploading in Studio)")
    m.add_argument("--attach", nargs=2, metavar=("ITEM", "LINK"),
                   help="a video you uploaded in Studio is ITEM (e.g. kick-132380636/s12): set its "
                        "details, thumbnail, captions, playlist, Kitsu link; record it as uploaded")
    m.add_argument("--related", nargs="*", metavar="ITEM",
                   help="list uploaded Shorts whose segment is out, to set its related video in Studio "
                        "(the API can't); with ITEMs (keys or Short links), record them as set")
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("rumble", help="ready-to-upload Rumble folders for scheduled items; mark them done")
    p.add_argument("stream", nargs="?", help="stream id (default: every scheduled item)")
    add_items(p, "only these, e.g. s02,c03 or a full schedule key")
    p.add_argument("--open", action="store_true", help="open the folder and Rumble's upload page")
    p.add_argument("--dry-run", action="store_true", help="show what would be prepared, write nothing")
    m = p.add_mutually_exclusive_group()
    m.add_argument("--status", action="store_true", help="Rumble status of scheduled items")
    m.add_argument("--done", metavar="ITEM", help="mark ITEM uploaded to Rumble (with --url)")
    m.add_argument("--undo", metavar="ITEM", help="clear ITEM's uploaded mark")
    p.add_argument("--url", help="with --done: the video's Rumble link")
    p.set_defaults(fn=cmd_rumble)

    p = sub.add_parser("tiktok", help="send scheduled Shorts to the TikTok app's drafts; post from the phone")
    p.add_argument("stream", nargs="?", help="stream id, for short --items like s02 (default: any)")
    m = p.add_mutually_exclusive_group()  # none of them: the status of sent drafts
    add_items(m, "send these as drafts, e.g. t20,v01_t20 or a full schedule key")
    m.add_argument("--auto", action="store_true",
                   help="send the next unsent Shorts in YouTube-schedule order, up to max_per_24h")
    m.add_argument("--caption", metavar="ITEM", help="post a sent draft's caption to Discord again")
    p.add_argument("--resend", action="store_true",
                   help="with --items: send again drafts that expired unposted in the app")
    p.add_argument("--sign-in", action="store_true", help="one-time TikTok sign-in in your browser (then "
                                                         "carries on with --items/--auto if given)")
    p.add_argument("--dry-run", action="store_true",
                   help="show files and captions, send nothing; with no mode, list drafts without asking TikTok")
    p.set_defaults(fn=cmd_tiktok)

    p = sub.add_parser("x", help="post scheduled Shorts to X as native video")
    p.add_argument("stream", nargs="?", help="stream id, for short --items like s02 (default: any)")
    m = p.add_mutually_exclusive_group()  # none of them: what was posted
    add_items(m, "post these, e.g. t20,v01_t20 or a full schedule key")
    m.add_argument("--auto", action="store_true",
                   help="post the Shorts live on YouTube and not on X yet, up to max_per_24h")
    m.add_argument("--issue", nargs="?", const="latest", metavar="DAY",
                   help="post a weekly issue's pages as a thread (any day of its week, YYYY-MM-DD; "
                        "default the newest issue)")
    m.add_argument("--mark", nargs=2, metavar=("KEY", "STATUS"),
                   help="after a hand check of a post that got no answer (\"unknown\"): posted[:URL] or failed; "
                        "KEY weekly/<day> for a weekly issue's post (posted:URL)")
    p.add_argument("--sign-in", action="store_true", help="one-time X sign-in in your browser (then "
                                                         "carries on with --items/--auto/--issue if given)")
    p.add_argument("--dry-run", action="store_true", help="show files and text, post nothing")
    p.set_defaults(fn=cmd_x)

    p = sub.add_parser("analytics", help="YouTube stats of uploads -> analytics.json (feeds scoring)")
    p.add_argument("--sign-in", action="store_true", help="once: grant read-only YouTube Analytics")
    p.add_argument("--list", dest="list_only", action="store_true", help="print analytics.json, best first")
    p.add_argument("--report", action="store_true",
                   help="the month's report -> reports/analytics/<month>.md + .csv")
    p.add_argument("--month", help="with --report: YYYY-MM (default: this month)")
    p.add_argument("--refresh", action="store_true", help="with --report: refresh analytics.json first")
    p.add_argument("--lift", action="store_true",
                   help="what predicts views: score, chat heat and topic history against 7-day views (no model)")
    p.add_argument("--show", dest="lift_show", metavar="KEY", help="with --lift: one show")
    p.add_argument("--kind", choices=["short", "clip", "segment", "compilation"], help="with --lift: one kind")
    p.add_argument("--json", action="store_true", help="with --lift: print JSON")
    p.set_defaults(fn=cmd_analytics)

    p = sub.add_parser("claims", help="YouTube claims on the uploads: import Studio's, list what is still claimed")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_claims)
    r = rsub.add_parser("import", help="read a claims file (Studio's claim data as JSON, or a CSV) into claims.json")
    r.add_argument("file", type=Path, help="the .json or .csv file")
    r = rsub.add_parser("todo", help="uploads still claimed, blocked first, each claim's time and its Studio link")
    r.add_argument("--kind", choices=["music", "clip"], help="only music, or only film/TV/video clips")
    r.add_argument("--json", action="store_true", help="print JSON")

    p = sub.add_parser("songs", help="the song library the music check names songs from: learn from claims, add by hand")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_songs)
    r = rsub.add_parser("list", help="the songs and their references")
    r.add_argument("--json", action="store_true", help="print JSON")
    r = rsub.add_parser("learn", help="a reference from each music claim on record (clippa claims import), read "
                                      "from the uploaded video at the claim's times")
    r.add_argument("--dry-run", action="store_true", help="say what would be learned, read nothing")
    r = rsub.add_parser("add", help="keep a stretch of a file or a stream as a song")
    r.add_argument("source", type=Path, help="an audio or video file, or a stream id (its source video)")
    r.add_argument("--start", type=time_arg, required=True, help="where the music starts (H:MM:SS or seconds)")
    r.add_argument("--end", type=time_arg, required=True, help="where it ends")
    r.add_argument("--title", default="", help="the song")
    r.add_argument("--artist", default="", help="who it's by")
    r = rsub.add_parser("remove", help="drop a reference by its id (r0007)")
    r.add_argument("id", help="the reference's id, from clippa songs list")


def add_services(sub) -> None:
    """Services: long-running."""
    p = sub.add_parser("record", help="record live streams with real-time chat (NAS service)")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_record)
    r = rsub.add_parser("watch", help="watch [record] channels; record each stream they go live with")
    r.add_argument("--channel", action="append", help="only this channel (repeatable)")
    r = rsub.add_parser("now", help="record one channel's current (or next) stream, then exit")
    r.add_argument("channel", help="Kick channel slug")
    r.add_argument("--max-s", type=float, help="stop after this many seconds and finalize")
    rsub.add_parser("status", help="what the recorder is doing, from its heartbeat on the share "
                                   "(exit 3 while recording)")
    r = rsub.add_parser("finalize", help="join an interrupted recording's parts and write its files")
    add_stream(r)

    p = sub.add_parser("services", help="status, stop or restart serve, the bot, the worker and the NAS recorder")
    p.add_argument("action", nargs="?", choices=["status", "stop", "restart"], default="status",
                   help="status (default), stop or restart")
    p.add_argument("which", nargs="?", choices=["serve", "bot", "worker", "recorder", "all"],
                   help="default for status: everything; stop/restart need one (all = worker, serve "
                        "and bot; the recorder is only ever named)")
    p.add_argument("--force", action="store_true",
                   help="restart or stop the recorder even while it's recording (starts a new part)")
    p.set_defaults(fn=cmd_services)

    p = sub.add_parser("status", help="one screen: what needs you, services and recorder, the worker's streams, "
                                      "review counts, the next releases, this month's spend (reads files; runs nothing)")
    p.add_argument("--days", type=int, default=2, help="releases this far ahead (default 2)")
    p.add_argument("--sync", action="store_true", help="read Kitsu's decisions first (slower)")
    p.add_argument("--all", action="store_true",
                   help="every stream, not just the last week's and the unfinished ones")
    p.add_argument("--json", action="store_true", help="the same as JSON (the Claude container reads it)")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("checkup", help="what the alerts don't catch: stuck streams, quiet services, late uploads, "
                                       "title slips (reads files; exit 1 on findings)")
    p.add_argument("--only", action="append",
                   choices=("services", "streams", "schedule", "lint", "auto", "housekeeping", "tools", "signins",
                            "logs", "approvals"),
                   help="just this check (repeatable)")
    p.add_argument("--json", action="store_true", help="the report as JSON (the nightly Claude run reads it)")
    p.add_argument("--mark", action="store_true",
                   help="remember these findings, so the next run says which are new (the scheduled run)")
    p.add_argument("--mark-told", metavar="REPORT",
                   help="remember only the findings in this saved --json report, once it was sent; prints nothing "
                        "(the nightly run)")
    p.add_argument("--fix", action="store_true",
                   help="run the repairs [checkup] fix lists, log the others as would-fix (serve's checkup "
                        "job); exit 1 only when a repair failed")
    p.add_argument("--alert", action="store_true",
                   help="DM a sign-in that is gone, once, when it first shows (serve's checkup job)")
    p.set_defaults(fn=cmd_checkup)

    p = sub.add_parser("audit", help="how the week went: runs, uploads, spend, backups, what is parked "
                                     "(no model); --brief feeds the monthly deep audit")
    p.add_argument("--all", action="store_true", help="every thing to do, not just the top three")
    p.add_argument("--save", action="store_true", help="keep this week for the monthly deep audit (the scheduled run)")
    p.add_argument("--brief", action="store_true", help="the saved weeks side by side, repeat problems first")
    p.add_argument("--weeks", type=int, metavar="N", help="with --brief: how many weeks (default [audit] deep_weeks)")
    p.add_argument("--keep-deep", metavar="FILE", help="keep FILE as this month's deep audit (the scheduled run)")
    p.set_defaults(fn=cmd_audit)

    p = sub.add_parser("worker", help="GPU machine: `clippa run` each finished recording")
    p.add_argument("--once", action="store_true", help="one pass, then exit")
    p.add_argument("--status", action="store_true", help="run state of each recording")
    p.set_defaults(fn=cmd_worker)

    p = sub.add_parser("serve", help="the always-on process: war room, hourly uploads, pre-shows, retakes, daily jobs")
    p.add_argument("--port", type=int, help="the war room's port; default [warroom] port (8765)")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("bot", help="Discord review bot: buttons on review cards, slash commands, DMs")
    p.set_defaults(fn=cmd_bot)

    p = sub.add_parser("warroom", help="the dashboard alone (clippa serve runs it with the jobs)")
    p.add_argument("--port", type=int, help="default [warroom] port (8765)")
    p.add_argument("--open", action="store_true", help="open it in the browser")
    p.add_argument("--tailnet", choices=("on", "off", "status"),
                   help="serve it on this machine's tailnet over HTTPS (tailscale serve), for the phone")
    p.set_defaults(fn=cmd_warroom)

    p = sub.add_parser("alert", help="notifications (Discord DMs from the bot): test one, see the digest, send one")
    p.add_argument("what", choices=("test", "digest", "send"),
                   help="test: DM yourself a test alert; digest: print today's; send: DM this text")
    p.add_argument("text", nargs="?", help="send: the message ('-' or none reads stdin)")
    p.add_argument("--kind", default="checkup", help="send: its kind in [notify] kinds (default checkup)")
    p.add_argument("--tone", default="", choices=("good", "quiet"),
                   help="send: a checkup that found nothing (good) or nothing new (quiet), not marked as an error")
    p.add_argument("--send", action="store_true", help="digest: DM it now too")
    p.set_defaults(fn=cmd_alert)


def add_extras(sub) -> None:
    """Extras: side projects and reports."""
    p = sub.add_parser("weekly", help="the week's streams -> a ten-page tabloid issue (weekly/<saturday>/)")
    p.add_argument("--week", help="any day of the wanted Sun-Sat week, YYYY-MM-DD (default: this week)")
    p.add_argument("--headline", help="editor's note for the draft: the cover story, e.g. \"Ethan Klein\"")
    p.add_argument("--gather", action="store_true", help="only rebuild week.json and stats.json")
    p.add_argument("--draft", action="store_true", help="draft issue.json again (the old one is kept as a backup)")
    p.add_argument("--render", action="store_true", help="only render the pages from issue.json")
    p.add_argument("--only", help="render only these pages, e.g. 01,07")
    p.add_argument("--format", help="tiktok (1080x1440), youtube (1080x1080 in youtube/) or both, comma-separated; "
                                    "default [weekly] formats")
    p.add_argument("--write", nargs="?", const="03,04,05", metavar="PAGES",
                   help="write the articles again with the writer prompt (03 cover story, 04, 05; default all three)")
    p.add_argument("--discord", action="store_true",
                   help="post the issue's pages to [discord] weekly_channel (made if missing), to save on a "
                        "phone; the newest issue, or --week's")
    p.set_defaults(fn=cmd_weekly)

    p = sub.add_parser("receipts", help="old clips of the archive subject for a stream's stories, "
                                        "one video uploaded private (#48)")
    p.add_argument("action", choices=["find", "list", "script", "cut", "upload"],
                   help="find: the stories and their receipts (a model call); list: what find found; "
                        "script: the voice-over (a model call); cut: the video; upload: to YouTube, private")
    add_stream(p)
    add_items(p, "find: only these segments, e.g. s02,s05 (default: by topic/figure)", old=("--segments",))
    p.add_argument("--again", action="store_true", help="upload: a second copy even if one is up")
    p.set_defaults(fn=cmd_receipts)

    p = sub.add_parser("archive", help="back catalogs (YouTube, Odysee, heinetwork.tv): list, transcribe on Modal")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_archive)
    r = rsub.add_parser("add", help="list a channel's long-form videos into a subject's catalog")
    r.add_argument("subject", help="a short name for the person, e.g. jane: their folder is paths.archive/<subject>")
    r.add_argument("url", nargs="+", help="YouTube channel/tab, Odysee channel or https://www.heinetwork.tv "
                                          "(members only: [paths] hei_cookies)")
    r.add_argument("--match", help="only items whose title matches this regex, e.g. 'On Cinema|Decker'")
    r = rsub.add_parser("video", help="keep catalog items' videos and captions (YouTube, heinetwork.tv)")
    add_subject(r)
    add_items(r, "just these items (default: every one not kept yet)", many=True)
    r.add_argument("--limit", type=positive, help="at most this many items")
    r.add_argument("--oldest", action="store_true", help="oldest first (default newest first)")
    r.add_argument("--parallel", type=int, help="downloads at once (default [archive] video_parallel)")
    r.add_argument("--dry-run", action="store_true", help="say how many hours and roughly how many GB")
    r = rsub.add_parser("speakers", help="name every item's speakers again from the enrolled voices; talk per name")
    add_subject(r)
    r = rsub.add_parser("posts", help="save a public Google Sheet of the subject's posts (posts.json)")
    add_subject(r)
    r.add_argument("url", help="the sheet's link")
    r = rsub.add_parser("transcribe", help="transcribe catalog items not done yet, on Modal")
    add_subject(r)
    r.add_argument("--limit", type=positive, help="at most this many items")
    r.add_argument("--oldest", action="store_true", help="oldest first (default newest first)")
    r.add_argument("--gpu", help="Modal GPU (default [archive] gpu)")
    r.add_argument("--parallel", type=int, help="items at once (default [archive] parallel)")
    r.add_argument("--dry-run", action="store_true", help="say how many hours and the estimated cost")
    r.add_argument("--diarize", action="store_true", help="speaker turns too (default [archive] diarize)")
    r = rsub.add_parser("status", help="items, hours transcribed, errors, cost, link checks")
    add_subject(r, optional=True)
    r = rsub.add_parser("fixup", help="repair an item whose source's timeline jumps back (#446): remux the "
                        "copy set aside, so the next `archive transcribe` finishes it")
    add_subject(r)
    r.add_argument("item", help="the item's id (its folder under the subject, named in its error)")
    r.add_argument("--force", action="store_true", help="repair even while a show is live")
    r = rsub.add_parser("check", help="are the source links still up? (no downloads, no cost)")
    add_subject(r)
    add_items(r, "just these items (default: not checked in [archive] link_recheck_days)",
              old=("--ids",), many=True)
    r.add_argument("--all", action="store_true", help="every item, however recently checked")
    r.add_argument("--limit", type=positive, help="at most this many items")
    r = rsub.add_parser("links", help="items by link status (default: every link not alive)")
    add_subject(r)
    r.add_argument("--status", choices=["dead", "restricted", "alive", "all"],
                   help="only links in this state (default: every one not alive)")
    r = rsub.add_parser("index", help="build the subject's keyword index (index.sqlite; no cost)")
    add_subject(r)
    r.add_argument("--rebuild", action="store_true", help="start the index over")
    r = rsub.add_parser("search", help="search the transcripts: hits with date, link at the moment")
    add_subject(r)
    r.add_argument("query", help='FTS5: costco dog | "costco dog" | costco OR walmart | coff*')
    r.add_argument("--limit", type=int, default=20, help="hits shown (default 20)")
    r.add_argument("--since", help="items dated on or after YYYY[-MM-DD]")
    r.add_argument("--before", help="items dated before YYYY[-MM-DD]")
    r.add_argument("--by", choices=["rank", "date", "oldest"], default="rank",
                   help="best match (default), newest first, or oldest first")
    r.add_argument("--years", action="store_true", help="matching windows per year, not hits")
    r = rsub.add_parser("ask", help="plain question: a cheap model searches the index, picks the fits")
    add_subject(r)
    r.add_argument("question", help="e.g. 'the subject saying they would never take a sponsor'")
    r.add_argument("--since", help="items dated on or after YYYY[-MM-DD]")
    r.add_argument("--before", help="items dated before YYYY[-MM-DD]")
    r.add_argument("--limit", type=int, default=15, help="options shown")

    p = sub.add_parser("investigate", help="an archive subject's own videos -> facts -> leads nobody has "
                                           "picked up (#108; research only, never uploaded)")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_investigate)

    def span(r) -> None:
        r.add_argument("--since", help="items dated on or after YYYY[-MM-DD]")
        r.add_argument("--before", help="items dated before YYYY[-MM-DD]")

    r = rsub.add_parser("facts", help="read items for checkable facts, quotes verified (cached per item)")
    add_subject(r)
    span(r)
    r.add_argument("--limit", type=int, help="at most this many items, newest first")
    r.add_argument("--new", action="store_true", help="only items newer than the newest one read")
    r.add_argument("--dry-run", action="store_true", help="say how many items and hours and the estimated cost")
    r = rsub.add_parser("leads", help="candidate threads in code, then the leads model writes them up")
    add_subject(r)
    r.add_argument("--about", help='narrow to a focus, e.g. "lawsuit" or a name')
    span(r)
    r.add_argument("--max", type=int, help="leads kept (default [investigate] max_leads)")
    r.add_argument("--confirm", action="store_true", help="then test each lead against more of the archive")
    r = rsub.add_parser("confirm", help="test the leads against more of the archive (archive ask)")
    add_subject(r)
    r.add_argument("--lead", help="just this lead, e.g. L03")
    r = rsub.add_parser("check", help="is anyone else on it? YouTube, web, Reddit, our streams, his own titles")
    add_subject(r)
    r.add_argument("--lead", help="just this lead, e.g. L03")
    r.add_argument("--trail", action="store_true", help="print the last check's searches and results")
    r = rsub.add_parser("list", help="the leads: kind, confidence, coverage, receipts")
    add_subject(r)
    r = rsub.add_parser("show", help="one lead's story and timeline with quotes and links")
    add_subject(r)
    r.add_argument("lead", help="e.g. L03")
    r = rsub.add_parser("post", help="post the kept leads to [investigate] discord_channel: a thread per "
                                     "leads run, edited in place after check or confirm")
    add_subject(r)
    r.add_argument("--new-thread", action="store_true", help="a fresh thread even if this run has one")
    r = rsub.add_parser("run", help="facts (--new unless --since) -> leads -> check; prints the total cost")
    add_subject(r)
    span(r)
    r.add_argument("--about", help="narrow the leads to a focus")
    r.add_argument("--max", type=int, help="leads kept")

    p = sub.add_parser("story", help="a news brief -> the swarm -> transcripts -> the moments -> a dossier; "
                                     "then plan and cut a video of it for review (#84)")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_story)

    def limits(r) -> None:
        r.add_argument("--max-videos", type=int, help="videos to transcribe (default [story] max_videos)")
        r.add_argument("--max-hours", type=float, help="hours of audio to transcribe (default [story] max_hours)")
        r.add_argument("--dry-run", action="store_true", help="stop after triage: the list and the Modal estimate")

    r = rsub.add_parser("new", help="start a story from a brief and run every step")
    r.add_argument("brief", help='e.g. "the streamer banned from Kick after the call"')
    r.add_argument("--slug", help="the story's name (default: from the brief's words)")
    r.add_argument("--days", type=int, help="the window: the last N days (default [story] days)")
    r.add_argument("--since", help="the window starts YYYY-MM-DD")
    r.add_argument("--before", help="the window ends before YYYY-MM-DD")
    r.add_argument("--person", action="append", default=[], help="someone the brief doesn't name, by name or "
                   "nickname in streamers.json or [story] people (repeatable)")
    r.add_argument("--url", action="append", default=[], help="a video to transcribe whatever triage says "
                   "(YouTube, Kick VOD, Odysee; repeatable)")
    limits(r)
    r = rsub.add_parser("run", help="the steps not done yet (swarm, triage, ingest, find, dossier)")
    add_slug(r)
    r.add_argument("--from", dest="start", choices=["swarm", "triage", "ingest", "find", "dossier"],
                   help="rerun this step and every one after it")
    limits(r)
    r = rsub.add_parser("add", help="videos to transcribe whatever triage says; then run --from triage")
    add_slug(r)
    r.add_argument("urls", nargs="+", help="video urls to transcribe")
    r = rsub.add_parser("status", help="each story's steps, transcripts, moments and model cost")
    add_slug(r, optional=True)
    r = rsub.add_parser("trail", help="the swarm's task tree: who found what, from which search")
    add_slug(r)
    r = rsub.add_parser("show", help="the dossier, re-rendered from dossier.json (keeps hand edits; no model call)")
    add_slug(r)
    r = rsub.add_parser("plan", help="the edit from the moments -> streams/story-<slug>/story.json (~$0.03; "
                                     "clippa --show <key> story plan ... picks the show)")
    add_slug(r)
    r.add_argument("--force", action="store_true", help="plan again (the old edit is kept as story.<time>.json)")
    r = rsub.add_parser("cut", help="render story.json, then meta, thumbs and the Kitsu card; "
                                    "approved, it goes out asap")
    add_slug(r)
    r.add_argument("--force", action="store_true", help="re-render every part and redo meta and thumbs")
    r.add_argument("--no-review", action="store_true", help="only the video: no meta, thumbs or Kitsu")

    p = sub.add_parser("narrate", help="re-voice a performance take with the ElevenLabs Voice Changer")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_narrate)
    r = rsub.add_parser("speak", help="script text file -> <script>.read.wav in [narrate] voice_id (perform to it)")
    r.add_argument("script", help="UTF-8 text; eleven_v3 tags like [sighs] [pause] allowed")
    r.add_argument("--voice-id", help="override [narrate] voice_id")
    r.add_argument("-o", "--out", help="output path")
    r.add_argument("--stability", type=float, help="0 creative | 0.5 natural | 1 steadiest (eleven_v3)")
    r.add_argument("--style", type=float, help="0-1 style exaggeration")
    r.add_argument("--speed", type=float, help="0.7-1.2")
    r = rsub.add_parser("voice", help="take (video or audio) -> <take>.voiced.mp4/.mp3 in [narrate] voice_id")
    r.add_argument("take", help="the take: a video or audio file")
    r.add_argument("--voice-id", help="override [narrate] voice_id")
    r.add_argument("-o", "--out", help="output path")
    r = rsub.add_parser("voices", help="list your voices and the shared library; --add one")
    r.add_argument("--search", help="only voices whose name or description has this")
    r.add_argument("--accent", help="e.g. british")
    r.add_argument("--gender", help="male | female | neutral")
    r.add_argument("--age", help="young | middle_aged | old")
    r.add_argument("--add", metavar="OWNER:VOICE_ID", help="add a library voice to your account")
    r.add_argument("--name", default="Mother Moo", help="name for --add")

    p = sub.add_parser("perform", help="lip-sync take to a read: find takes, cut at pauses, stitch the renders")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_perform)
    r = rsub.add_parser("prepare", help="find the takes, cut take N at the read's pauses -> DIR/pieceN.mp4")
    r.add_argument("recording", help="the phone/webcam video, the read playing out loud in it")
    r.add_argument("--read", required=True, help="the read the takes follow (clippa narrate speak)")
    r.add_argument("--take", type=int, default=1, help="which take (default 1)")
    r.add_argument("--out", help="output folder (default <recording>.perform)")
    r = rsub.add_parser("status", help="which pieces are rendered")
    r.add_argument("dir", help="the prepare folder (<recording>.perform)")
    r = rsub.add_parser("stitch", help="renderN.mp4 at their read times + the read -> final.mp4")
    r.add_argument("dir", help="the prepare folder (<recording>.perform)")
    r = rsub.add_parser("lipsync", help="redraw the mouth to match the read (LatentSync on Modal, or Sync)")
    r.add_argument("target", nargs="?", help="a perform dir (uses final.mp4 + its read) or a video")
    r.add_argument("--engine", choices=["latentsync", "sync", "both"],
                   help="default [perform] lipsync_engine")
    r.add_argument("--audio", help="the audio to sync to (default: the dir's read)")
    r.add_argument("--deploy", action="store_true", help="deploy the LatentSync Modal app")

    p = sub.add_parser("modal", help="Modal now: containers, runs, failures, this month's spend, archives")
    p.add_argument("--backfill", action="store_true",
                   help="add runs from before the run log (transcript.json cost records), once")
    p.set_defaults(fn=cmd_modal)

    p = sub.add_parser("cast", help="the cast library: a few good photos of each regular, from streams "
                                    "and the web, for covers and the weekly (#41)")
    csub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_cast)
    csub.add_parser("list", help="everyone: photos kept and new, who has fewer than [cast] min_photos")
    r = csub.add_parser("grab", help="the sharpest faces `clippa faces` named in a stream, as new photos")
    add_stream(r)
    r.add_argument("--person", help="only this person (default: everyone named)")
    r.add_argument("-n", type=int, default=4, help="photos tried per person (default 4)")
    r.add_argument("--needed", action="store_true", help="only people with fewer than [cast] target photos; "
                                                         "no faces.json is not an error (the worker's cast stage)")
    r.add_argument("--no-label", action="store_true", help="skip the label call")
    r = csub.add_parser("find", help="new photos from the web: Wikimedia Commons, the person's channels, "
                                     "image search ($BRAVE_API_KEY or [paths] brave_key)")
    r.add_argument("person", help="the person, by name (`clippa cast list`)")
    r.add_argument("--source", action="append", choices=["commons", "channels", "search"],
                   help="only these (repeatable; default all)")
    r.add_argument("--no-label", action="store_true", help="skip the label call")
    r = csub.add_parser("add", help="one photo from a file or a web address")
    r.add_argument("person", help="the person, by name (`clippa cast list`)")
    r.add_argument("src", metavar="FILE|URL", help="a photo file, or its web address")
    r.add_argument("--no-label", action="store_true", help="skip the label call")
    r = csub.add_parser("auto", help="a find from every source for everyone with fewer than [cast] target "
                                     "photos (serve runs it every [cast] auto_hours)")
    r.add_argument("--no-label", action="store_true", help="skip the label call")
    for act, what in (("keep", "keep these new photos"), ("drop", "delete these photos; their sources aren't fetched again")):
        r = csub.add_parser(act, help=what)
        r.add_argument("person", help="the person, by name (`clippa cast list`)")
        r.add_argument("ids", nargs="+", metavar="ID", help="the photos' ids")
    r = csub.add_parser("label", help="set a photo's label (see [cast] labels)")
    r.add_argument("person", help="the person, by name (`clippa cast list`)")
    r.add_argument("id", help="the photo's id")
    r.add_argument("label", help="one of [cast] labels")
    r = csub.add_parser("set", help="a person's other names and channels (YouTube, Kick) for find")
    r.add_argument("person", help="the person, by name (`clippa cast list`)")
    r.add_argument("--alias", action="append", help="another name (repeatable; replaces the list)")
    r.add_argument("--channel", action="append", metavar="URL", help="https://www.youtube.com/@name or "
                                                                     "https://kick.com/name (repeatable; replaces the list)")

    p = sub.add_parser("broll", help="free b-roll from public-domain archives (NASA, DVIDS, Prelinger films, "
                                     "Wikimedia Commons) and Pixabay's free stock video, with each clip's credit "
                                     "and licence (#229)")
    bsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_broll)
    broll_sources = ["nasa", "dvids", "prelinger", "commons", "pixabay"]  # broll.SOURCES (a test checks)
    r = bsub.add_parser("find", help="search the sources; new clips tagged with the search ([broll] per_source each)")
    r.add_argument("query", help='what to look for, e.g. "hurricane from orbit"')
    r.add_argument("--source", action="append", choices=broll_sources,
                   help="only these (repeatable; default [broll] sources)")
    r.add_argument("-n", type=int, help="most new clips from each source (default [broll] per_source)")
    r = bsub.add_parser("add", help="one clip: a source page's address, a library id (a part of a long one) "
                                    "or a video file")
    r.add_argument("target", metavar="URL|ID|FILE",
                   help="images.nasa.gov/details/..., dvidshub.net/video/..., archive.org/details/..., "
                        "pixabay.com/videos/..., a Commons File: page, "
                        "an id from `clippa broll list`, or a file (with --credit)")
    r.add_argument("--from", dest="start", type=time_arg, metavar="TIME", help="the part starts here (0:01:20)")
    r.add_argument("--to", dest="end", type=time_arg, metavar="TIME", help="...and ends here (default: the end)")
    r.add_argument("--tag", action="append", help="a tag (repeatable)")
    r.add_argument("--credit", help="a file: who made it, as a description will credit it")
    r.add_argument("--licence", default="public domain", help="a file: its licence (default: public domain)")
    r = bsub.add_parser("list", help="the library, newest first")
    r.add_argument("--tag", help="only clips with a tag containing this")
    r.add_argument("--source", choices=[*broll_sources, "file"],
                   help="only clips from this source")
    r.add_argument("--status", choices=["new", "kept", "long"], help="only clips in this state")
    r.add_argument("--json", action="store_true", help="as JSON, with each file's path (for Resolve)")
    for act, what in (("keep", "keep these new clips"), ("drop", "delete these clips; their sources aren't found again")):
        r = bsub.add_parser(act, help=what)
        r.add_argument("ids", nargs="+", metavar="ID", help="the clips' ids (clippa broll list)")

    p = sub.add_parser("clipart", help="free clip art, engravings, icons and emoji (Wikimedia Commons, The Met, the "
                                       "Cleveland Museum of Art, Iconify, Pixabay), with each file's credit and licence")
    asub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_clipart)
    art_sources = ["commons", "met", "cleveland", "iconify", "pixabay"]
    r = asub.add_parser("find", help="search the sources; new pictures tagged with the search ([clipart] per_source each)")
    r.add_argument("query", help='what to look for, e.g. "cow engraving"')
    r.add_argument("--source", action="append", choices=art_sources,
                   help="only these (repeatable; default [clipart] sources)")
    r.add_argument("-n", type=int, help="most new pictures from each source (default [clipart] per_source)")
    r = asub.add_parser("add", help="one picture (a source page's address or an Iconify name), or your own "
                                    "picture file or folder of them")
    r.add_argument("target", metavar="URL|SET:ICON|PATH",
                   help="a Commons File: page, metmuseum.org/art/collection/search/..., clevelandart.org/art/..., "
                        "a pixabay.com page, an Iconify name like fluent-emoji:cow-face, or a file or folder "
                        "(with --credit; a folder's subfolders too)")
    r.add_argument("--tag", action="append", help="a tag (repeatable)")
    r.add_argument("--credit", help="a file or folder: who made it, as a description would credit it")
    r.add_argument("--licence", default="public domain", help="a file or folder: its licence, e.g. CC0 "
                                                              "(default: public domain)")
    r = asub.add_parser("list", help="the library, newest first")
    r.add_argument("--tag", help="only pictures with a tag containing this")
    r.add_argument("--source", choices=[*art_sources, "file"], help="only pictures from this source")
    r.add_argument("--status", choices=["new", "kept"], help="only pictures in this state")
    r.add_argument("--json", action="store_true", help="as JSON, with each file's path")
    for act, what in (("keep", "keep these new pictures"),
                      ("drop", "delete these pictures; their sources aren't found again")):
        r = asub.add_parser(act, help=what)
        r.add_argument("ids", nargs="+", metavar="ID", help="the pictures' ids (clippa clipart list)")

    p = sub.add_parser("doc", help="a narrated mini-documentary: a hand-written plan -> narration -> a Resolve "
                                   "timeline -> a mastered render, a leak check and a publish kit")
    dsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_doc)
    r = dsub.add_parser("new", help="a piece's folder in [paths] documentaries, with a starter plan.toml and banned.txt")
    r.add_argument("slug", help="the piece's folder name: lower-case letters, digits and hyphens")
    r.add_argument("--title", help="the working title (default: the slug)")
    r = dsub.add_parser("voice", help="the narration: your own recording of a take (vo/read/), else bought from "
                                      "ElevenLabs once per take; compress it, time its words")
    r.add_argument("slug", help="the piece (its folder in [paths] documentaries)")
    r.add_argument("--dry-run", action="store_true",
                   help="check the plan, list the takes you recorded and say how many characters it would buy")
    r = dsub.add_parser("build", help="the plan in frames, then a new timeline version in the open Resolve project")
    r.add_argument("slug", help="the piece (its folder in [paths] documentaries)")
    r.add_argument("--dry-run", action="store_true", help="write work/build.json and stop: Resolve isn't touched")
    r = dsub.add_parser("master", help="render the timeline, bring its sound to [doc] lufs, run the leak check")
    r.add_argument("slug", help="the piece (its folder in [paths] documentaries)")
    r.add_argument("--file", type=Path, help="master this video instead of rendering from Resolve")
    r.add_argument("--timeline", help="the timeline to render (default: the last one built)")
    r.add_argument("--no-leak", action="store_true", help="skip the leak check (it transcribes on Modal)")
    r = dsub.add_parser("leak", help="transcribe a render on Modal and fail on anything banned.txt lists")
    r.add_argument("slug", help="the piece (its folder in [paths] documentaries)")
    r.add_argument("--file", type=Path, help="the video to check (default: the newest mastered render)")
    r.add_argument("--dry-run", action="store_true", help="say what the transcript would cost and stop")
    r = dsub.add_parser("kit", help="chapters from the section markers, description, credits and disclosures -> kit.md")
    r.add_argument("slug", help="the piece (its folder in [paths] documentaries)")

    p = sub.add_parser("people", help="one record per person: names, channels, archive subject, cast folder "
                                      "(story and investigate look people up here)")
    psub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_people)
    psub.add_parser("list", help="everyone, and which lists each record comes from")
    r = psub.add_parser("show", help="one person's record")
    r.add_argument("name", help="the person, by any of their names")
    r = psub.add_parser("set", help="change a person in people.json, or add one (channels: confirmed ones only)")
    r.add_argument("name", help="a name, alias or id")
    r.add_argument("--name", dest="new_name", help="rename (the old name stays an alias)")
    r.add_argument("--alias", action="append", default=[], help="another name, or Whisper's spelling (repeatable)")
    r.add_argument("--unalias", action="append", default=[],
                   help="drop an alias (one from streamers.json or the cast library comes back: fix it there)")
    r.add_argument("--channel", action="append", default=[], metavar="PLATFORM=ID",
                   help="youtube=@x, kick=x, twitch=x, rumble=URL, odysee=@x, x=handle, or a channel url (repeatable)")
    r.add_argument("--unchannel", action="append", default=[], metavar="PLATFORM=ID", help="drop a channel")
    r.add_argument("--subject", help="their archive subject (\"\" for none)")
    r.add_argument("--cast", help="their cast library folder (\"\" for none)")
    r.add_argument("--notes", help="free text kept with the record")
    r = psub.add_parser("import", help="write everyone from streamers.json, [story] people and the cast library "
                                       "into people.json")
    r.add_argument("--dry-run", action="store_true", help="say who and what clashes, write nothing")
    r = psub.add_parser("merge", help="two records of one person: the other's names, channels and links "
                                      "go to the first, and the other's record is removed")
    r.add_argument("keep", help="the record to keep (a name, alias or id)")
    r.add_argument("other", help="the record to fold into it")

    p = sub.add_parser("news", help="headlines about the shows' people: feeds, Reddit, Google News (#110)")
    nsub = p.add_subparsers(dest="news_cmd", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_news)
    r = nsub.add_parser("check", help="fetch what's due, match the watchlist, judge the matches "
                                      "(the bot runs it every [news] check_minutes)")
    r.add_argument("--no-judge", action="store_true", help="fetch and match only, no model call")
    r = nsub.add_parser("list", help="recent stories, newest first")
    r.add_argument("--days", type=float, default=3, help="how many days back (default 3)")
    r.add_argument("--person", help="only stories about this person")
    r.add_argument("--all", action="store_true", help="dismissed ones too")
    r = nsub.add_parser("search", help="Google News now for a query, and the stored headlines")
    r.add_argument("query", help='e.g. "Ethan Klein"')
    r.add_argument("--days", type=int, default=7, help="how many days back (default 7)")
    nsub.add_parser("feeds", help="each source: last fetch, items, error")
    nsub.add_parser("watch", help="who is watched, under which names, for which shows")
    r = nsub.add_parser("dismiss", help="never post these stories")
    r.add_argument("ids", nargs="+", type=int, metavar="STORY", help="story numbers, as `clippa news list` shows them")
    r = nsub.add_parser("context", help="these stories as the show's next stream_context")
    r.add_argument("ids", nargs="+", type=int, metavar="STORY", help="story numbers, as `clippa news list` shows them")
    r.add_argument("--show", dest="context_show", help="the show (default: the story's)")

    p = sub.add_parser("blinds", help="gossip blind items: you guess who first, then Clippa looks into it (#111)")
    bsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_blinds)
    r = bsub.add_parser("check", help="fetch each source, store new blinds and reveals, read the clues, pair twins")
    r.add_argument("--backfill", type=float, metavar="DAYS", help="page back through each feed this many days")
    r.add_argument("--no-clues", action="store_true", help="fetch and store only, no model call")
    r.add_argument("--dry-run", action="store_true", help="fetch, store nothing, and price the clue pass")
    r = bsub.add_parser("list", help="blinds, newest first")
    r.add_argument("--days", type=float, default=14, help="how many days back (default 14)")
    r.add_argument("--status", help="unread, waiting, answered, no_idea, not_ours or reveal")
    r.add_argument("--source", help="only this source")
    r.add_argument("--all", action="store_true", help="hidden, not-ours and reveals too")
    r.add_argument("--json", action="store_true", help="the rows as JSON")
    r = bsub.add_parser("show", help="one blind: its text, clues, tags, twin and your guess")
    r.add_argument("blind", help="its id, as `clippa blinds list` shows it")
    r.add_argument("--json", action="store_true", help="the blind as JSON")
    r = bsub.add_parser("guess", help="a blind from anywhere else, pasted as text; its clues read now")
    r.add_argument("text", help="the blind's text")
    r.add_argument("--no-clues", action="store_true", help="store it only, no model call")
    r = bsub.add_parser("answer", help="who you think it is about (or --none / --not-ours)")
    r.add_argument("blind", help="its id")
    r.add_argument("name", nargs="?", help="your guess")
    r.add_argument("--why", help="why you think so")
    r.add_argument("--none", action="store_true", help="no idea")
    r.add_argument("--not-ours", action="store_true", help="not one to look into")
    bsub.add_parser("sources", help="each source: last fetch, error, how many stored")
    r = bsub.add_parser("reveals", help="match reveals to their blinds (code, no model call) and score your guesses")
    r.add_argument("--json", action="store_true", help="the scorecard as JSON")

    p = sub.add_parser("costs", help="what Clippa spent this month: models, Modal, fixed costs (#50)")
    p.add_argument("--month", help="YYYY-MM (default: this month, UTC)")
    p.add_argument("--json", action="store_true", help="the report as JSON")
    p.add_argument("--backfill", action="store_true",
                   help="add model spend earlier runs recorded in their output files, once")
    p.add_argument("--dry-run", action="store_true", help="with --backfill: list, write nothing")
    p.add_argument("--providers", action="store_true",
                   help="this month by the Claude API's and OpenRouter's own count, next to our log")
    p.set_defaults(fn=cmd_costs)

    p = sub.add_parser("compare", help="another model on a stage that already ran, side by side with "
                                       "its output and the review decisions (#72)")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    q = rsub.add_parser("score", help="score a stream again with --model; candidates.json is left alone")
    add_stream(q)
    q.add_argument("--model", required=True,
                   help="the candidate, e.g. openai:gpt-5-mini, openrouter:google/gemini-3-flash, local:qwen3")
    q.add_argument("--pass", dest="which", choices=("a", "b", "ab"), default="a",
                   help="a: the candidate judges every window, Pass B stays (default); b: the candidate "
                        "ranks the stream's own Pass A results; ab: both")
    q.add_argument("--model-b", default="", help="with --pass ab: a different candidate for Pass B")
    q.add_argument("--effort", default="", help="the candidate's effort instead of [scoring] effort_a/_b; "
                                                "none = reasoning off (other providers)")
    q.add_argument("--prompt-version", default="",
                   help="try another prompt version (clippa/prompts/score_a_<v>.md ...) on the stream's own windows")
    q.add_argument("--repeat", action="store_true",
                   help="allow the stream's own model and prompt: what a rerun alone changes")
    q.add_argument("--budget", type=float, default=2.0, help="refuse when the estimate is over this many $ (2)")
    q.add_argument("--dry-run", action="store_true", help="print the estimate, call nothing")
    q.set_defaults(fn=cmd_compare)
    q = rsub.add_parser("list", help="every comparison on a stream, one table, best first")
    add_stream(q)
    q.set_defaults(fn=cmd_compare)

    p = sub.add_parser("models", help="can a model do Clippa's jobs? built-in checks, no stream needed (#72)")
    rsub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    q = rsub.add_parser("test", help="Pass A on made-up windows, JSON, vision, text, a long transcript; "
                                     "which stages it could take")
    q.add_argument("model", help="e.g. claude-haiku-5-5, openrouter:qwen/qwen3.8-flash, local:qwen3")
    q.add_argument("--effort", default="", help="instead of [scoring] effort_a; none = reasoning off "
                                                "(other providers)")
    q.add_argument("--no-long", action="store_true", help="skip the ~130k-token transcript (most of the cost)")
    q.add_argument("--budget", type=float, default=1.0, help="refuse when the estimate is over this many $ (1)")
    q.add_argument("--dry-run", action="store_true", help="print the estimate, call nothing")
    q.set_defaults(fn=cmd_models)
    q = rsub.add_parser("list", help="every saved test, newest first")
    q.set_defaults(fn=cmd_models)
    q = rsub.add_parser("gold", help="Pass A against windows a person labelled: propose them, then run a model")
    gsub = q.add_subparsers(dest="gold_action", required=True, metavar="<action>")
    g = gsub.add_parser("propose", help="windows from reviewed streams to label, into [paths] model_gold")
    g.add_argument("--streams", type=int, default=12, help="the newest this many reviewed streams (12)")
    g.set_defaults(fn=cmd_models)
    g = gsub.add_parser("confirm", help='set labels from a JSON file: {"<stream>_<id>": {"label": "keep"}}')
    g.add_argument("file", help="the labels JSON file")
    g.set_defaults(fn=cmd_models)
    g = gsub.add_parser("run", help="score the confirmed windows with a model; recall and precision per label")
    g.add_argument("model", help="model string: bare = Claude, or openai:..., gemini:..., local:...")
    g.add_argument("--effort", default="", help="instead of [scoring] effort_a; none = reasoning off")
    g.add_argument("--prompt-version", default="", help="instead of [scoring] prompt_version")
    g.add_argument("--budget", type=float, default=2.0, help="refuse when the estimate is over this many $ (2)")
    g.add_argument("--dry-run", action="store_true", help="print the estimate, call nothing")
    g.set_defaults(fn=cmd_models)


def add_setup(sub) -> None:
    """Setup and checks."""
    from .setup import STEPS
    p = sub.add_parser("setup", help="guided first run on a new machine: roles, folders, encoder, keys")
    p.add_argument("--step", choices=STEPS, help="do this step again")
    p.add_argument("--check", action="store_true", help="each step's checks, no questions")
    p.add_argument("--answers", metavar="FILE",
                   help="answers file (TOML): no questions, defaults for what it leaves out; never keys")
    p.add_argument("--offline", action="store_true", help="the final check skips the network")
    p.add_argument("--sync-args", action="store_true", help=argparse.SUPPRESS)  # for deploy/bootstrap
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("doctor", help="check this machine: ffmpeg, GPU, fonts, keys, Kitsu/Discord/NAS")
    p.add_argument("--offline", action="store_true", help="skip the network checks")
    p.add_argument("--role", choices=["all", "gpu", "serve", "bot", "nas", "agent", "claude", "control"],
                   default="all",
                   help="only what this machine runs (gpu worker, serve, bot, nas recorder, "
                        "agent on the NAS; claude is the same check)")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("agent-config", help="the [agent] model for a headless checkup or audit, translated for its CLI")
    p.add_argument("--role", required=True, choices=["checkup", "audit"], help="checkup or audit")
    p.add_argument("--json", action="store_true", help="one JSON object")
    p.set_defaults(fn=cmd_agent_config)

    p = sub.add_parser("keys", help="the API keys this machine has, where each comes from, and (--check) "
                                    "whether its provider still takes it; never a value")
    p.add_argument("--check", nargs="?", const=True, default=False, metavar="NAME",
                   help="ask each provider (one free request each), or only NAME (e.g. Anthropic); exit 1 on a rejected key")
    p.add_argument("--json", action="store_true", help="the report as JSON")
    p.set_defaults(fn=cmd_keys)

    p = sub.add_parser("config", help="settings: where a value comes from (default, clipper.toml, show, ...)")
    csub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    r = csub.add_parser("get", help="a setting's value and every layer that sets it, e.g. meta.model")
    r.add_argument("name", help="section.key, e.g. bleep.mode")
    r.add_argument("--stream", dest="for_stream", help="as this stream sees it (its show, its config.toml)")
    r = csub.add_parser("diff", help="every setting this install changes from clippa/defaults.toml, by layer")
    r.add_argument("show_key", nargs="?", metavar="show", help="only this show's overrides (base layers stay)")
    r.add_argument("--json", action="store_true", help="as JSON")
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("shows", help="list the [shows] profiles and which streams belong to each")
    p.add_argument("--json", action="store_true", help="as JSON")
    p.set_defaults(fn=cmd_shows)

    p = sub.add_parser("completion", help="a tab-completion script for bash or PowerShell, to load from your profile")
    p.add_argument("shell", choices=("bash", "powershell"), help="bash (Git Bash too) or powershell")
    p.set_defaults(fn=cmd_completion)

    p = sub.add_parser("streams", help="disk: what each stream folder takes, and pruning the source and audio "
                                       "of streams that are done with")
    ssub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    p.set_defaults(fn=cmd_streams)
    r = ssub.add_parser("list", help="size per stream (source, audio, cuts, previews), and whether prune would take it")
    r.add_argument("--all", action="store_true", help="small streams too (default: 1 GB and over, or prunable)")
    r.add_argument("--older-than", type=float, metavar="DAYS",
                   help="the age prune would use (default [streams] keep_source_days, else 30)")
    r.add_argument("--json", action="store_true", help="as JSON")
    r = ssub.add_parser("prune", help="remove source and audio of old streams whose items are all decided and "
                                      "none waits on an upload; keeps every JSON (says what, without --yes)")
    r.add_argument("--older-than", type=float, metavar="DAYS",
                   help="only streams older than this (default [streams] keep_source_days, else 30)")
    r.add_argument("--cuts", action="store_true",
                   help="also the segment and compilation videos and review previews of uploaded or rejected items")
    r.add_argument("--stream", dest="only", action="append", metavar="ID",
                   help="only this stream (repeatable); says why when it's left alone")
    r.add_argument("--while-free-below", type=float, metavar="PCT", default=0,
                   help="oldest first, and stop once the share has this percent free (serve passes "
                        "[streams] keep_free_pct)")
    r.add_argument("--yes", action="store_true", help="remove them (without it, only list what would go)")

    p = sub.add_parser("backup", help="a dated zip of the taste layer: config, schedule, faces, voices, layouts, "
                                      "cast photos, each stream's config and review state")
    p.add_argument("--to", metavar="DIR", help="where the zip goes (default [backup] folder)")
    p.add_argument("--with-secrets", action="store_true", help="secrets/ too")
    p.add_argument("--dry-run", action="store_true", help="what would go in, with sizes; nothing written")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("cookies", help="YouTube sign-in cookies for yt-dlp's signed-in retries")
    ksub = p.add_subparsers(dest="action", required=True, metavar="<action>")
    r = ksub.add_parser("export", help="copy a browser profile's YouTube cookies into [paths] youtube_cookies "
                                       "(the laptop task that keeps the NAS hub's file fresh)")
    r.add_argument("--browser", metavar="SPEC", help="yt-dlp browser spec (default: [youtube] cookies_from_browser)")
    r.add_argument("--to", metavar="FILE", help="where to write, relative to the config file's folder "
                                                "(default: [paths] youtube_cookies)")
    p.set_defaults(fn=cmd_cookies)

    p = sub.add_parser("codereview", help="a second reviewer for this branch: its code diff to one "
                                          "model call ([codereview] reviewer), bugs back")
    p.add_argument("--base", default="origin/main", help="what the branch is compared with (default origin/main)")
    p.add_argument("--head", default="HEAD", help="the commit reviewed (default HEAD)")
    p.add_argument("--pr", type=int, metavar="N",
                   help="post it on PR N and the issues it links (the review workflow; needs GITHUB_TOKEN)")
    p.add_argument("--repo", help="owner/name for --pr (default $GITHUB_REPOSITORY)")
    p.add_argument("--dry-run", action="store_true", help="what would be sent and its cost; no model call")
    p.set_defaults(fn=cmd_codereview)


def build_parser() -> argparse.ArgumentParser:
    ap = Parser(prog="clippa", epilog=command_list(), formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action=Version, help="show this copy's version and exit")
    ap.add_argument("--config", help="path to clipper.toml (default: $CLIPPER_CONFIG or ./clipper.toml)")
    ap.add_argument("--show", help="use this [shows.<key>] profile (default: the stream's, by Kick channel)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")
    for add in (add_pipeline, add_review, add_services, add_extras, add_setup):
        add(sub)
    return ap


def main() -> None:
    args = build_parser().parse_args()
    try:
        run_command(args)
    except ClipperError as e:
        if str(e):
            print(e, file=sys.stderr)
        raise SystemExit(e.status) from None
    except Exception as e:
        # A Claude call past the preflight (or in a stage without one) whose key is refused: the
        # same exit as KeyRejected, so the worker holds the stream instead of retrying it.
        if key_rejected(e):
            print(f"Claude API rejected the key (ANTHROPIC_API_KEY or [paths] anthropic_key): {e}",
                  file=sys.stderr)
            raise SystemExit(KEY_REJECTED) from None
        raise


def run_command(args: argparse.Namespace) -> None:
    cfg = config.load(args.config)
    if args.show:  # kept by every stage's for_stream, whatever the stream's channel (B4)
        cfg = config.pin_show(cfg, args.show)
    stream = getattr(args, "stream", None)
    if isinstance(stream, str) and stream and not Path(stream).is_dir():
        # latest, latest:<show> or a prefix becomes the id itself, so every stage and the cost log
        # see the real stream (#205); after --show, whose [paths] streams may be its own
        args.stream = config.find_stream(cfg, stream).name
    if not args.show and getattr(args, "stream", None):
        cfg = config.for_stream(cfg, stream_dir(cfg, args.stream))
    from . import costs  # what every model call this command makes is recorded under

    action = getattr(args, "action", None)
    stream = getattr(args, "stream", None)
    costs.set_context(args.cmd + (f" {action}" if isinstance(action, str) else ""),
                      Path(stream).name if isinstance(stream, str) else "")
    args.fn(cfg, args)


if __name__ == "__main__":
    main()

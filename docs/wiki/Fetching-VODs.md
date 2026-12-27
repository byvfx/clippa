# Fetching VODs

`clippa fetch <url>` turns a finished broadcast into a stream, whatever the platform; the
rest of the pipeline (`clippa run`) is the same.

| URL | Stream id | Video | Chat |
|---|---|---|---|
| `kick.com/<channel>/videos/<id>` | `kick-<livestream id>` | HLS, `[kick] max_height` | chat history |
| `twitch.tv/videos/<id>` | `twitch-<id>` | yt-dlp, `[twitch] max_height` | chat replay |
| `youtube.com/watch?v=<id>`, `youtu.be/<id>`, `youtube.com/live/<id>` | `youtube-<id>` | yt-dlp, `[youtube] fetch_max_height` | live-chat replay, if the video has one |

`--no-video` pulls the details and chat only; `--no-chat` the video only. A rerun keeps what
is already there.

## A file you already have

`clippa fetch <path>` takes a video already on disk (mp4, mkv, mov, m4v, ts, webm, flv, avi,
mpg, wmv) and makes it a stream: `local-<file name>-<hash>`, with the video as `source.<ext>`
and a `meta.json`. There's no chat unless you bring one (`--chat`, below), so picks lean on the
transcript and the audio. Give several
files, or a folder (every video directly in it, not its subfolders), and each becomes a stream of
its own; one that fails (or a folder with no videos) is reported and the others are still imported.

```bash
clippa --show kino fetch "D:/vods/Kino Night 12.mkv" --started 2026-11-24T20:00
clippa run local-kino-night-12-1c32e3

clippa --show kino fetch D:/vods/november --run   # every video in the folder, then run them
```

| Flag | What it does |
|---|---|
| `--show <key>` (before `fetch`) | the show it belongs to: its first channel goes in `meta.json`, so every later command uses that show's settings. Without it, the base config applies |
| `--link` / `--move` | hardlink or move the file into the stream folder instead of copying it. A hardlink needs the same drive as the streams folder |
| `--title` | the title (default: the file name); one file only |
| `--started` | when it was streamed, an ISO date or time, in the show's `[schedule] timezone` unless it says otherwise (default: the video's own creation date, else the file's); one file only |
| `--chat <log>` | its chat, from a log you have ([below](#a-chat-log-of-your-own)); one file only |
| `--run` | then `clippa run` each stream with stages left, once you say yes to the estimate: the hours of video times what the last 15 streams cost an hour (`costs.jsonl`). A stream run without Kitsu, now that it's set up, is sent to review without asking: that costs nothing |
| `--yes` | with `--run`: run without asking (needed where nothing can answer, like a scheduled task) |

Without `--started`, the import says which date it took and where from. A video's creation date
is often when it was saved or re-encoded rather than when it was streamed, and the date goes in
the credit line and the review episode's name: set `started_at` in the stream's `meta.json`
before `clippa run` if it's wrong. `meta.json`'s `started_from` records which it was (`given`,
`creation_time` or `mtime`).

The id's hash comes from the file's size and its first and last MiB, so fetching the same file
again, even renamed, says which stream it already is and does nothing, or puts the video back if
that stream's was deleted or pruned. A file already inside the streams folder is refused, except a
stopped import's own `source.<ext>`: if a `--move` was interrupted before the stream was finished
(no `meta.json` in its folder), fetching that file finishes it. A `--move` to another drive copies
through `source.<ext>.part` and removes the original only once the copy is whole.

The worker leaves imported files alone: run them by hand, or set `[worker] take_local = true` to
have it run them as it does recordings (a show's only, when there are shows: import with
`clippa --show <key>`).

The credit line at the end of each description names where the stream came from: `[meta] credit`
for Kick, `credit_twitch`, `credit_youtube`, and `credit_local` for a file ("Clipped from {show},
streamed {date}"). A file of no show gets none.

### A chat log of your own

Chat spikes are one of the strongest signals for picks, so a chat log for an imported video is
worth bringing: `clippa fetch <file> --chat <log>` writes it as the stream's `chat.jsonl`, the
rows a fetched VOD's chat has.

| Log | Where it comes from |
|---|---|
| TwitchDownloader JSON (`.json`, or `.json.gz`) | its chat download of a Twitch VOD. Leave out embedded images: they make the file hundreds of MB, read all at once. A trimmed download's chat is matched to the trimmed video |
| chat-downloader JSON or JSON lines | `chat_downloader <url> --output chat.json` (Twitch, YouTube) |
| yt-dlp `*.live_chat.json` | `yt-dlp --write-subs --sub-langs live_chat` on a YouTube stream |
| `chat.jsonl` | another stream's, or a recorder's (Kick) |

A message's time is its offset into the video where the log has one (TwitchDownloader, a
chat-downloader replay, yt-dlp). A log with clock times only (a chat-downloader live capture, a
Kick `chat.jsonl`) is placed by `meta.json`'s `started_at`, so it lines up only when that is when the
stream began: give `--started`, or the import says the chat leans on a date it guessed. A log with
no message inside the video is refused (the video is still imported), and messages outside it are
left out and counted.

The log is read before the video is imported, so one clippa can't read stops the import with
nothing done, and a new import's chat is in before the worker can see the stream (`take_local`). A
stream imported without a chat takes one later: fetch the same file again with `--chat` (refused
while a run holds the stream: try again once it's done). One that already has a `chat.jsonl` keeps it (the same log again changes nothing); remove
the file to put another in its place. If the stream has been run, `clippa run <stream> --from
signals` scores it again with the chat, which costs what scoring costs.

## Without Kitsu

With `[review] host` empty, `clippa run` skips the two review stages (`clips_review`, `review`)
and finishes with the clips, segments and Shorts in the stream's folder (`clips/`, `segments/`,
`shorts/`). `run.json` says why they were skipped. Once Kitsu is set up, `clippa run <stream>`
sends them to review; nothing else is redone. `clippa doctor` warns about the missing host instead of failing,
except for the roles that review through Kitsu (serve and the bot).

## Which show it belongs to

The stream's `channel` (a Twitch login, a YouTube handle without the `@`, a Kick slug) must be
in a show's `channels` list in `clipper.toml`, or the stream belongs to no show. Add it first
([Adding a show](Adding-a-show)).

## Notes

- **Kick subscriber-only VODs** can't be fetched: Kick gives no address to download one from, and
  clippa has no Kick sign-in. The fetch says so and leaves nothing behind. Ask the streamer for a copy and
  fetch the file ([A file you already have](#a-file-you-already-have)), or fetch their public
  YouTube copy if there is one. `--no-video` still pulls the VOD's chat.
- **Twitch chat** takes about 5 minutes for a 3-hour VOD: Twitch serves a minute or so of
  messages per request. A subscriber-only VOD needs the cookies of a signed-in browser as a
  Netscape `cookies.txt`; save it as `secrets/twitch_cookies.txt` (or set `[paths] twitch_cookies`); no file means
  none. `clippa doctor` checks it. Never commit it. The chat comes from Twitch's own web
  query, which Twitch can change (a burst of more than one page of messages in a single
  second keeps only its first page); a pull that stops says so and a rerun resumes.
- **YouTube** age and bot checks retry once signed in, as in [YouTube sign-in](YouTube-sign-in).
  A normal upload has no chat; the stream then has none, and the chat signals simply have
  nothing to score.
- Live recording is Kick only ([NAS recorder](NAS-recorder)).

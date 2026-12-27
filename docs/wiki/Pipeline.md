One stream in, a reviewed set of videos out:

```mermaid
flowchart TB
  subgraph find ["1. Find the moments"]
    direction LR
    rec["fetch / record"] --> sig["signals"] --> tr["transcribe"] --> sc["score"] --> seg["segments"] --> mu["music"]
  end
  subgraph make ["2. Make the videos"]
    direction LR
    fa["faces"] --> cut["cut"] --> me["meta"] --> th["thumbs"] --> sh["shorts"]
  end
  subgraph ship ["3. Ship"]
    direction LR
    rv{{"review<br/>Kitsu · Discord · war room"}} -->|approved| sch["schedule"] --> up["upload to YouTube"]
    rv -. "note" .-> rt["retake<br/>cut again or re-cover, back to review"]
  end
  find --> make --> ship
```

Everything is a `clippa <stage>` subcommand working on one stream's folder, `streams/<id>/`.
Stages are idempotent: `clippa run <id>` does every stage the stream still needs, and
`clippa run <id> --from cut` runs from a stage on again (`clippa run -h` lists the stages). Four
of them are the fast lane's early versions for the picks, what the Shorts need first: `clips`,
`clips_meta`, `clips_thumbs` and `clips_review` are `cut`, `meta`, `thumbs` and `review
publish` run on the picks alone, before the slow stages do the segments and compilations.
`--only` and `--from` choose stages, not what they redo: each keeps the paid work it finds
(drafts, covers, unchanged cuts), so to redo a cover or a draft run the stage itself,
`clippa thumbs <id> --items s03 --force` or `clippa meta <id>`.

## Stages

- **fetch / record**: a finished Kick, Twitch or YouTube VOD ([Fetching VODs](Fetching-VODs)), or a Kick stream as it happens ([NAS recorder](NAS-recorder)), with chat.
- **signals**: chat activity and loudness into a heat curve (the war room [draws it](War-room#heat)).
- **transcribe**: WhisperX (NVIDIA, or on [Modal](Transcribe-on-Modal)'s cloud GPUs) or
  mlx-whisper (Apple Silicon) to word timestamps; with `[transcribe] diarize`, speaker turns
  too, named per show by `clippa speakers` ([Speakers](Speakers)). Once a stream has names,
  the transcript the model stages read tags each turn (`[PPP] ...`, `[?]` for a voice nobody
  named, `[music]`), and the weekly credits a quote to whoever said it.
- **score**: Claude reads the transcript and heat curve and proposes moments and picks. A
  rerun pays every window again, so it refuses without `--force`.

A long stream gets more to choose from. Past `[schedule] budget_hours` (8 h), signals keeps more
chat windows (`[signals] top_n`) and Pass B may pick more (`[scoring] max_picks`), both times
hours / budget_hours: an 18 h stream gets 2.3x as many, and Pass B is told the stream's length.
A shorter stream keeps the numbers as set. This is the same scaling the
[release budget](Scheduling-and-uploads#staying-current) uses. More windows cost more in Pass A.
`[scoring] scale_with_length = false` keeps both flat.
- **segments**: Claude splits the stream into topic segments and compilations. The result is
  written to `segments.json` only when the stage finishes (after the split, the filters, any
  compilation calls and the optional score). A stop partway through, including an [OpenRouter spending limit](Model-providers#when-openrouter-stops-a-call),
  leaves no `segments.json` on a first run and does not rewrite one already there; there is
  no checkpoint, no cut and no temp file from that stop. Cuts are the next stage. A segment
  longer than `[segments] split_over_s` (0 or negative, off; a non-number is an error) is flagged
  for a re-split (`resplit` on the segment, skip reason `re-split`, a `RESPLIT` line in the stage
  log) instead of being dropped for length. With `[segments] score = true` (off by default) one
  more call scores each cut segment 1-10 as its own upload, from the segment and the show's
  record per topic; see [Segment scores](Pipeline#segment-scores).
- **music**: finds the music in what will go out and picks a fix for each stretch, before
  anything is cut (`music.json`; off by default, see [Music](Pipeline#music)).
- **faces**: who is on screen, by face, over every keyframe (CPU, `clippa faces`): groups named
  against known faces kept for every show ([Faces](Faces)). The worker runs it after the fast
  lane, before the slow cut.
- **cut**: segment cuts on keyframes with the video copied (the audio too where it is AAC stereo
  with nothing to bleep or fix; any other audio is encoded to AAC stereo, so the segments can be
  joined into compilations), re-encoded picks, bleeps; a few segments at once, on the NAS beside
  the source with `[cut] backend = "nas"` ([NAS recorder](NAS-recorder)).
- **meta**: titles, descriptions, tags, chapters and SRT captions.
- **thumbs**: tabloid-style [covers](Covers) (a 9:16 one for each Short), with photos from the
  [cast library](Cast-library) for people talked about but not on screen.
- **shorts**: vertical captioned Shorts. With `[shorts] window = "short"` each Short is the
  pick's scored hot-take moment (15-59 s here, under YouTube's 60 s Content ID block line),
  ending on a full sentence. Picks are also cut as horizontal clips; leave `"picks"` out of
  `[review] include` to post only their Shorts. Each show's screen layouts are measured once
  ([Adding a show](Adding-a-show)). With `[edit] tighten` on, the dead air goes too
  ([Tightening](#tightening)).
- **review**: every item goes to Kitsu and Discord. Approve, reject, hold, or leave a note
  asking for a change. Notes become retakes: a plan you apply, change or cancel, then the item
  is re-cut or re-thumbnailed and comes back for review ([Review](Review), [War room](War-room)).
- **schedule / upload**: approved items get release slots and go to YouTube as private videos
  with a publish time ([Scheduling and uploads](Scheduling-and-uploads)).

Elsewhere after review: [X posts](X-posts), [TikTok](TikTok) (by hand), and `clippa rumble`,
which prepares folders for Rumble's upload form (Rumble has no upload API): one per scheduled
item under `[paths] rumble`, with the video, its cover and `upload.txt` to paste from.
`clippa rumble <stream> --open` then opens the folder and the upload page; `clippa rumble --done
s02 --url <link>` marks an item uploaded, `--undo s02` clears the mark, and `--status` shows
what's ready or uploaded.

## Tightening

`[edit] tighten = true` (per show: `[shows.<key>.edit]`; off by default) cuts the dead air out of
each Short as `clippa shorts` renders it. A pause between two words longer than `max_gap_s`
(0.7 s) is cut down to `keep_gap_s` (0.25 s), or `keep_turn_s` (0.45 s) where the voice changes so
a reply keeps its beat. It only cuts where the audio is quiet too (under `silence_db`, -35 dB):
a laugh, a video playing or a reaction in a gap stays. No cut is under `min_cut_s`, none reaches
into a word or a bleep, and a Short never drops under `[shorts] min_s`. Captions and scene
changes move with the cuts.

The Kitsu "Tightened" column says what went ("3 pauses, 1.6 s"); the Short's sidecar lists each
cut with the words either side, and a retake is told where they were so a note's times still
land. To put one Short's pauses back:
`clippa shorts <stream> --items v03 --no-tighten` (`--tighten` undoes it), then
`clippa review publish <stream> --only shorts`. Tried on the test stream on 2026-11-09: about
1.5 s out of a 30-40 s Short at these settings.

## Music

Music in an upload brings Content ID claims: a song blocks it in some countries or takes its
money ([claims](YouTube-channel#claims) lists what is up). `clippa music <stream>`, the stage
after segments, finds the music before the cut (#396):

- It reads only what will go out: the segments to cut, the picks and their Shorts' windows (as
  the Shorts grow them, or a retake set them), each `[music] pad_s` (5 s) past its ends, and scores every half second for music with a music tagger (PANNs CNN14).
  Stretches over `threshold` (0.3), joined across gaps under `gap_s` (3 s) and at least `min_s`
  (4 s) long, are music. One with talk over more than `talk_share` (30%) of it is *under talk*.
- Each stretch is looked up in the [song library](Pipeline#the-song-library) (`[music] matcher =
  "local"`), and named when it's a song it knows.
- Each stretch gets a fix in `music.json`, from `[music] strip`: `off` (the default) only lists
  them; `all` gives every stretch its fix; `identified` only the songs the library named, the
  rest left in. A song the library learned from a claim gets `claimed` (`erase`; or `mute`,
  `replace`, `keep`), whatever else is set. Music in `[music] allow` (a library id like `"r0007"`,
  a title, or `"title - artist"`) is always left in. A stretch can hold several songs (a
  break's playlist): the stretch is what gets the fix, so one claimed song in it makes it `claimed`,
  and `allow` leaves it in only when every song in it is cleared. Otherwise music under talk gets `under_talk` (`erase`:
  keep the voices and drop the music, with Demucs splitting the two; or `mute`, `replace`,
  `keep`) and music alone gets `music_only` (`auto`: muted up to `mute_max_s`, 10 s, cut out when
  longer; or `cut`, `mute`, `replace`, `keep`). A cut over `cut_review_s` (60 s) is flagged to
  check by ear. Erase and replace need `separator = "demucs"` (else they mute); replace needs a
  `library` (else it erases).
- A stretch set by hand (`"state": "hand"` in `music.json`) wins: a rerun keeps it and drops
  what it found over it, even one saved while the stage runs. One set to erase or replace while
  `separator = "none"` gets no stems, and the report says so. The scores are kept in
  `music/scores.json`, so changing a setting and running again costs nothing (the source can be
  gone by then); `--force`, or a new source (a re-download, a `--fixup`), scores again. Erase and
  replace stretches get voice and music stems in `music/` (`<id>.<start ms>-<end ms>.voice.flac` and `.music.flac`, so a failed split leaves the old ones),
  split again when their files go missing. Gaps in a recording's timestamps are read as silence,
  so the times line up with the transcript.
- The cut applies the fixes, in the same pass as the `[bleep]` words, to segments, clips and
  Shorts (compilations are joined from the segments): `mute` silences the stretch, and `erase`
  plays its voice stem instead of the sound (muted where there are no stems). A Short drops a
  `cut` stretch, as it drops a pause (an edge inside a word moves out of it, onto whole frames;
  lyrics inside it leave the captions; the review card's Tightened line says "music, 14.0 s"),
  unless that would leave it under `[shorts] min_s` (then it's muted); segments and clips mute it until they
  can drop time (#309). `replace` erases until there is cleared music to lay under it (`[music] library`, later). Each
  video's sidecar (and a Short's entry in `shorts.json`) lists the fixes in it under `music`, in
  its own time. The cut doesn't rerun when `music.json` changes: the next `clippa cut` (or
  `clippa shorts`) cuts again a clip or Short whose fixes changed, and every segment. With `detector = "off"` nothing
  changes the sound, and with `strip = "off"` only stretches set by hand do.
- The war room shows each item's stretches, plays them fixed and as the stream had them, and
  sets a fix by hand, which cuts that video again ([War room](War-room#music)). Its Music tile
  sets `strip`, `under_talk`, `music_only`, `mute_max_s`, `claimed`, `block_upload`, `warn_s` and
  `allow` per show, kept in `[paths] music_settings` over this file's ([War room](War-room#music-settings)).
- The review check flags a known song left in a video (bad), and other music left in past
  `warn_s` (a warning); with `block_upload = true` (the default) the schedule holds a video with
  a song left in until its fix is cut or the song is cleared ([Review](Review#pre-flight-checks)).

### The song library

The music check names a stretch when it's a song Clippa has heard before (#396). The library is
`[paths] music_refs` (`music_refs/`, beside `claims/`, every show's): a short clip of each song
(`<id>.flac`) and what it is, in `refs.json`.

- `clippa songs learn` adds a reference for each music claim imported with
  [`clippa claims import`](YouTube-channel#claims), read from the uploaded video's own file at the
  claim's times (Studio gives them in the video's time). Each claim is learned once; released ones
  too, since a song once claimed is still a song. A claim whose video Clippa didn't upload, or
  whose file is gone, is skipped and listed. Studio's "composition" (a publisher's claim with no
  song title) becomes an unnamed song, one per claim. `--dry-run` lists what it would learn.
- `clippa songs add <file or stream> --start 1:02:03 --end 1:02:45 --title ... --artist ...` adds
  one by hand (a stream reads its source video). The war room's Music list does the same with
  **This is a song** and **Cleared** ([War room](War-room#music)). `clippa songs list` (`--json`) and
  `clippa songs remove r0007`.
- Matching is audio fingerprints on this machine's CPU, at no cost: the loudest points of the
  sound, in pairs, found again under talk and in another stream. A stretch matches when
  `[music] match_min` (20) of them line up; on the claims of 2026-11-23, two different songs
  scored under 10 and the same song from another stream 25 and up. It knows only the part of a
  song a reference holds (a claim covers 20 s to a few minutes of it), so each claim learned
  covers more. The matches are kept in `music/matches.json` and read the source again only for
  new stretches, or when the library changes.

`clippa doctor` says how many songs the library has, and warns when `strip = "identified"` would
find nothing to strip.

### Where it runs

It runs on a Modal GPU (`[music] run_on = "modal"`, an L4: about a cent an hour of picked audio,
plus a cold start; deploy once with `clippa music --deploy`), or on this machine
(`run_on = "local"`: `uv sync --extra music`, CUDA if there is one, else the CPU, much slower).
`[music] detector = "tagger"` turns it on (the worker runs it on every stream when `music` is in
`[worker] stages`, as it is by default); `clippa music <stream> --dry-run` says how much audio it
would read and what that costs. `clippa doctor` checks the settings and what `run_on` needs here,
and online that the Modal app is deployed.

## Shorts from a stretch you name

`clippa pick` is for when you watched the show and know where the good bits are:
`clippa pick <stream> --from 4:05:00 --to 4:25:00 --about "the Quartering bit"` (or
`--at 4:50:00`, or only `--about`, which searches the stream's summary first; `--find <word>`
lists transcript lines for free). Times are the Kick VOD's clock; `--clock video` reads them
as the recording's own. The moments found join the stream's picks (ids `h01`...) and go through
cut, meta, thumbs, Shorts and review like scored ones; `--dry-run` shows them without saving.
`--no-run` only adds them to `candidates.json`, `--no-notify` posts no review cards to Discord,
and `--allow-overlap` keeps a moment that overlaps an existing pick (dropped by default).

## The worker

`clippa worker` runs the pipeline for each recording as it finishes. Clips and Shorts come
first (`[worker] fast_lane`): once a stream is transcribed and scored, its picks and their
Shorts are cut, written up and sent to review (roughly an hour after an 8-hour show ends), and
only then does the worker cut the long segments and compilations, which take hours. A newer
stream's clips go ahead of an older stream's segments. `clippa worker --status` shows each
recording's stages. `clippa worker --once` makes one pass over the recordings, then exits.

## What reruns cost

> [!WARNING]
> Model calls cost money. Check what a rerun of `score`, `segments`, `meta` or `thumbs` costs
> on a long stream first ([Costs](Costs)).

`score` refuses a rerun without `--force` (`clippa run --from` passes it, to `music` too, which
otherwise keeps its scores), `cut` keeps picks
whose in/out points are unchanged, `thumbs` keeps a cover whose cut is unchanged, and
`weekly --render` never drafts.

To redo less than a whole stage:

- `clippa meta <stream> --missing` drafts only videos with no draft yet; `--captions-only`
  rewrites the `.srt` files and re-masks the metadata text with no model call.
- `clippa thumbs <stream> --missing` covers only videos without a cover; `--shorts` re-renders
  only the Shorts' 9:16 covers from their clips' choices (no model call); `--photo PERSON` with
  `--items` puts a `[thumbnail] photos` portrait on those covers ([Covers](Covers)); `--no-kitsu`
  doesn't attach them in Kitsu. `meta` and `thumbs` take `--dry-run` for the estimate.
- `clippa shorts <stream> --rescene` labels the scene layouts again where the model chose them
  and re-renders the Shorts that change; `--check` prints each Short's layouts and renders nothing.
- `clippa retake --no-sync` plans and runs the retakes from `review.json` as it is, without
  reading Kitsu first.

[Pre-shows](Pre-shows) and one-off YouTube videos take a shorter path: one whole video, no
clips or Shorts.

## Segment scores

Which of a stream's segments go out is decided by its budget, and the budget ranks segments by
chat heat, which barely tracks views ([what predicts views](Scheduling-and-uploads#what-predicts-views)).
A segment score is a model's guess instead (`clippa/segscore.py`, prompt `segment_score_v1`):
one call per stream sees every cut segment (title, summary, topic, kind, how much is someone
else's video) and the show's track record, the median and best 7-day views of its earlier
uploads on each topic, and scores each 1-10 against the show's typical upload, with one
sentence of why.

```bash
clippa segments <stream> --score --dry-run     # what it costs (a few cents on summaries)
clippa segments <stream> --score               # into segments.json: score, score_why
clippa segments --backtest --dry-run           # every past stream, as of its start
clippa segments --backtest [--transcript]      # -> segment_scores_backtest.json per stream
clippa analytics --lift --kind segment         # the bt / bt_tx rows: did it rank them right?
```

`[segments] score = true` scores each new stream after its split; `score_transcript` sends each
segment's transcript too (~100k tokens for an 8 h stream, about $0.40 on Opus). The backtest
scores past streams with the track record cut off at each stream's start, so nothing learned
later leaks in, and writes beside segments.json, never into it. A stream's own uploads are never
in its own record. Pre-shows and stories are one whole video and aren't scored. The model now
and then passes over a segment on a touchy subject: it is asked once more, and what it still
leaves out stays unscored.

The budget ranks a stream's segments by the score (#258 C): each segment's score plus half its
chat-heat percentile in the stream, so heat only breaks ties between equal scores, and a
segment the model passed over gets the stream's median. A stream without scores, or with a
segment cut after the score ran, is ranked by heat alone: one ranking never mixes the two. A
compilation takes its best segment's score. Kitsu's Score column on a segment shows it; editing
it there changes nothing (the score lives in segments.json). On this install `[segments] score`
is on since 2026-11-14 (the backtest: level with heat on Kino, clearly better on Channel 404).

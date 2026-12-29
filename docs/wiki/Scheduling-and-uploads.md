Approved items get release slots (`clippa schedule`, written to `schedule.json`) and go to
YouTube as private videos with a publish time (`clippa upload`), or stay private for you to
publish by hand with `[youtube] manual_publish`. Everything uploads to one YouTube channel;
bringing a new one up is [YouTube channel](YouTube-channel).

## Automatic uploads

> [!NOTE]
> Uploads are automatic: don't run `clippa upload` or `clippa review publish` by hand
> unless you mean to.

`clippa serve` replans and uploads every `[youtube] auto_upload_minutes` (the default 0 means
only by hand, and `clippa doctor` says so on a serve machine), at most `[youtube] max_per_24h` in any 24 hours, so hourly runs stay under the
channel's daily upload limit. Pre-shows and stories set to "asap" go out on the next run,
outside the release slots.

`clippa status` is the one screen for all of this: the services' heartbeats and the recorder,
the worker's streams, review counts, the next releases and the month's spend (`--days N` looks
further ahead; `--sync` reads Kitsu first).

### By hand

`clippa schedule` syncs review state from Kitsu (`--no-sync` uses `review.json` as it is),
replans, and writes each changed slot's Scheduled date back to Kitsu. `--no-kitsu` skips that
write; `--kitsu-all` checks every item's Scheduled in Kitsu, not only the changed slots. A rerun
keeps the slots already given; `--reshuffle` places every automatic entry not uploaded yet
afresh (pinned, pre-show and uploaded ones stay). `--dry-run` prints the plan and writes nothing,
and `--list` lists what's coming up without a replan (`--days N`, `--json`).

`clippa upload --dry-run` shows what would go up and `--limit N` caps a run.
`clippa upload --playlists` only adds uploaded videos to playlists they're missing from, such as
their show's (`[youtube] show_playlist`): 50 quota units each, so `--limit N` spreads a big
catch-up over days.

## Staying current

To stay current rather than build a backlog, `[schedule] stream_budget` caps each stream's
releases per kind (scaled by its length; the best Shorts by score, segments by their
[segment score](Pipeline#segment-scores) with chat heat breaking ties, or by heat where a
stream has no score, and compilations by their best segment) and `stale_days` lets go of whatever isn't out that many days after it could
first go. Items let go stay approved in Kitsu (war room filter "Not going out"); pin one with
"Publish at" to send it anyway. A `stream_budget` kind at 0 goes only when pinned. With
`compilation = 0`, new compilations aren't sent to review either: `clippa review publish <stream>
--only compilations` sends them (to pin one), and so does a budget over 0 in the stream's own
`config.toml` and a plain `clippa review publish`. One already in review stays there. A big night
can jump the queue with `[schedule] priority = true` in its stream config
([Configuration](Configuration)).

### Backfill

In a quiet week (only one show recording, say) most slots go empty. With `[schedule] backfill =
true`, slots still free after everything current go to items that were let go but scored well:
stale ones, and over-budget ones once their stream's window has closed (`stale_days`; with
`stale_days = 0` a window never closes, so over-budget items backfill at once). Shorts and
clips need a Kitsu Score of `backfill_min_short` (6) or more, segments a
[segment score](Pipeline#segment-scores) of `backfill_min_segment` (4) or more (a segment without
one stays out), and streams older than `backfill_max_age_days` (45) are left out. The best go
first, the newest stream breaking ties, the shows taking turns. They show in the schedule as
`backfill`, keep their slot on the next run while they still qualify, and give it up to anything
current that wants it before they're uploaded: the war room shows their slots as open, so a pin
can take one. Compilations are never backfilled, nor a segment whose compilation has a slot or
may still get one (its content is out, or will be; one with a segment rejected never will). An item backfill would still take stays under
"Not going out" in the war room, marked "waiting for a backfill slot". Nothing goes out before its Kick-first wait. These keys are read from
`[schedule]` only, not from a show's or a stream's own config.

In the [war room](War-room) the schedule shows the open slots of the next two weeks; drag an
item onto a slot to pin it.

## What predicts views

The budget is only as good as what it ranks by. `clippa analytics --lift` checks each ranker
against how the uploads did in their first 7 days (no model call; it reads `analytics.json`, so
run `clippa analytics` first if it's stale):

```bash
clippa analytics --lift                      # every show and kind
clippa analytics --lift --show kino --kind segment
clippa analytics --lift --json
```

The rankers are the Score column (Shorts and clips), the chat heat segments and compilations
are ranked by, the topic's track record (the median 7-day views of the show's earlier uploads
on the same topic, counting only those whose 7 days were over when the stream began), and the
[segment score](Pipeline#segment-scores): `model` from segments.json, `bt` and `bt_tx` from the
backtest (summaries, and with the transcript).
For each, per show and kind: how many uploads have a value, Spearman's rank correlation with
7-day views (+1 orders them exactly as views do, 0 is no relation, nothing under 5 values),
and, inside each stream with 4 or more, the views per upload of the uploads ranked above the
middle against those below it (uploads tied across the middle count in neither), with the
number of streams where the top half won. Median views per score follow the table. Each show
stands alone: Kino's uploads draw far more than Channel 404's, so a row pooling them would
mostly measure the show.

Only what went out has views, so a ranker is checked on what it let through, not on what the
budget dropped. `clippa analytics --report` ends with the same table, over every upload so far.

## Past the daily limit

Upload the file in Studio and `clippa upload --attach <item> <link>` fills in the rest (title,
description, tags, thumbnail, captions, playlist, Kitsu link). `clippa upload --next 5` lists
what goes out next with each file.

## Source links

Descriptions link to the longer video each one comes from (a clip to its segment at the clip's
offset, a segment to its compilation) once that video is public; every upload run adds the
link to videos already up when their longer video goes public (`[youtube] source_links`).

A Short's "related video" (the link under it to its segment) can only be set in Studio:
`clippa upload --related` lists the uploaded Shorts whose segment is out, with the Studio link
and the segment id to search for, and `clippa upload --related <keys or links>` records the
ones you set. The daily digest lists them too.

## Renaming a video that's up

A new title for an item that's already on YouTube renames the video there too, wherever it's
made: the [War room](War-room)'s item window or find and replace, the Discord bot's details
form, the [Clippa messenger](Clippa-messenger#renaming-a-video-thats-up), or
`clippa review retitle <item> <new title>`. The title gets the show name and bleeps as an
upload's does, the rest of the video's details stay as YouTube has them, and Kitsu's title
column changes after YouTube's, so a rename that fails changes neither. Undo renames it back.
A retake's planned title never goes to a video that's up: only a person's edit does.
51 quota units each (1 when YouTube has that title already), from the spare only: past it the
edit is refused with a line saying so. A video deleted in Studio gets the Kitsu change alone.
Its description, hashtags, tags and playlist stay Kitsu-only once it's up.

## Quota

Every YouTube API call is counted per Pacific day in `logs/youtube_quota.json`; the link
updates and retries of captions that failed to go up (`clippa upload --captions`) only spend
what is left after room for the day's remaining uploads (`[youtube] daily_quota`,
`upload_units`). Details in [YouTube channel](YouTube-channel), "API quota".

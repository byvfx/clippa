What bringing up a new channel showed (October 2026): it is held back in
ways the API reports badly, so do these before the first big upload run.

1. **Sign in** ([YouTube sign-in](YouTube-sign-in)): `clippa upload --sign-in` once, on the machine that uploads. The token
   lands in `secrets/youtube_token.json`. First set the Google Cloud project's OAuth app to
   **In production** (Google Auth Platform > Audience > Publish app; no verification
   needed, you click past the "unverified app" warning): while it is in **Testing**, Google
   expires the sign-in after 7 days and uploads stop with `invalid_grant`. Signing in again
   keeps the analytics scope, and `clippa doctor` (online) tests the sign-in by refreshing it.
2. **Verify the channel** at https://www.youtube.com/verify (phone). Without it custom
   thumbnails are refused (403); videos still go up, and `clippa upload --thumbnails` sets
   the covers afterwards. Verification can take more than one round: if Studio later
   refuses an upload, it may offer another verification link. Follow it. On this channel
   that second verification lifted the cap for Studio *and* the API: uploads went through
   again right away.
3. **Expect a small daily upload cap.** `uploadLimitExceeded` ("The user has exceeded the
   number of videos they may upload") is YouTube's limit on the *channel*, not the API
   quota (that one is `quotaExceeded`). Private uploads count too. The window looks
   rolling (about 24 h from each upload), and the API hit it at 8 uploads in 24 h on the
   new channel. It grows with the channel's history and verification; YouTube doesn't
   publish the number. Keep `[schedule] max_per_day`, `[youtube] max_per_run` and `max_per_24h` under it
   (`max_per_24h` counts every upload in the last 24 h, so hourly automatic runs stay under too).
   A refused upload leaves nothing behind on YouTube or in schedule.json, so it is safe to
   rerun later.
4. **Past the cap, upload in Studio** (it may still accept uploads when the API is
   refused): `clippa upload --next 5` lists what goes out next with each file; drag the
   file into Studio, set it Private, skip the details, then
   `clippa upload --attach <item> <link>` sets the title, description and tags, adds
   the thumbnail, captions, playlist and Kitsu link, and records the video as uploaded so
   Clippa never sends it twice.
5. **Publishing through the API** (`videos.update` to public) worked on this Cloud project
   before any API audit, so `[youtube] manual_publish` can be turned off once you trust
   the uploads. Before that, check the first private uploads for Content ID claims in
   Studio. The Data API can't see claims; it only shows region blocks.
6. **Playlists** are created on first use and their ids cached in
   `secrets/youtube_playlists.json`. If you delete one in Studio, the next add finds it gone,
   looks the name up again and makes a new one if needed. A playlist renamed in Studio keeps
   its id, so videos keep going into it. Playlist names come from each item's Kitsu
   "Playlist" column.
7. **Source links** (`[youtube] source_links`, on by default) add a line such as "Full
   segment: <link>" to a clip's or segment's description once its longer video is public.
   They are not in Kitsu. Each upload run edits at most `link_updates_per_run` (20)
   descriptions of videos already up (about 51 quota units each).
   `clippa upload --links --dry-run` shows what it would change. Change the wording per show
   with `clip_source` / `segment_source` in `[shows.<key>.youtube]`.
8. **API quota.** A Cloud project gets 10,000 Data API units a day, reset at midnight
   Pacific; uploads themselves have their own bucket (100 a day), but each upload's
   thumbnail (50), captions (400) and playlist adds (50 each) come out of the 10,000.
   Every call is counted in `logs/youtube_quota.json` and each upload run ends with the
   day's total. Source-link updates and caption retries (a captions upload that failed is
   tried again hourly, 3 times; `clippa upload --captions` alone) only spend what's left
   after `upload_units` (600) for each upload `max_per_24h` still allows that day. If Google
   raises your project's quota, set `[youtube] daily_quota` to match.

## Claims

Content ID claims (a song, a film or TV clip in an upload) are only in Studio: the YouTube Data
API can't see them, and Studio's claim data needs a signed-in browser. So they come into Clippa
as a file (#396):

- `clippa claims import <file>` reads one into `claims.json` in `[paths] claims` (`claims/`
  beside `schedule.json`) and keeps a copy of the file there. The file is either the JSON the
  Studio task writes, one entry per video
  (`[{"video_id": ..., "claims": [{"type": "AUDIO", "title": ..., "artist": ..., "label": ...,
  "start": 2625, "dur": 42, "policy": "MONETIZE"}], "err": null}]`), or a CSV with the header
  `video_id,type,title,artist,label,start,dur,policy` (all eight, any case or spacing; a file
  missing one is refused, since it would read as no claims), one row per claim (start and dur in
  seconds or M:SS, as Studio shows them, and both required; a row with no type says the video has
  no claims; in JSON, `"claims": []` does, and an entry read without a claims list is refused). A
  video named twice is one video, its claims together (an entry with `err` adds none of its own).
  Times are the video's own. A file speaks for the videos it names: a claim on record that one
  of them no longer has (Erase song, a trim, a dispute won) is marked released, and a video
  Studio couldn't read (`err`, say a 404) keeps the claims it had. Importing the same file
  again changes nothing.
- `clippa claims todo` lists the uploads still claimed, the ones blocked in some country first
  (policy `BLOCK`, or `MOSTLY_GLOBAL_BLOCK`: nearly everywhere), each claim with its time in the
  video, song or clip, policy, and the video's Studio copyright page. A video deleted on YouTube
  (`err` `VIDEO_STATUS_DELETED`) is left out, here and in the digest; its record stays.
  `--kind music` or `--kind clip`; `--json`. The chat has it as the `claims` read.
- The daily digest lists claims first seen (or back after a release) in the last day, and how
  many uploads are still claimed. The first import is the baseline: its claims were there
  already, so the digest doesn't list them as new.

`clippa songs learn` then adds each music claim's song to the
[song library](Pipeline#the-song-library), so the music check knows it in the next stream.

For a video that's up, the fix is Studio's own: **Erase song** removes the music and keeps the
voices (and the video's id and views); film and TV clips need a trim. The next import then
marks the claim released.

`[music] claims_from` says how claims arrive: `"file"` (the default: by hand), `"studio_pane"`
(a weekly Claude task in the desktop app's browser pane, signed in to Studio as the channel,
reads every upload's claims, writes the JSON above and imports it; `clippa doctor` warns when
its last import is over 8 days old), or `"off"` (the digest leaves claims out).

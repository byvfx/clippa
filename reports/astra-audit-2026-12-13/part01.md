# Part 1: 36 files

- .github/dependabot.yml
- .github/workflows/check.yml
- .github/workflows/release.yml
- .github/workflows/review.yml
- .github/workflows/wiki.yml
- clippa/__init__.py
- clippa/actions.py
- clippa/agent.py
- clippa/alerts.py
- clippa/analytics.py
- clippa/archive.py
- clippa/archive_index.py
- clippa/audioedit.py
- clippa/audit.py
- clippa/backup.py
- clippa/bleep.py
- clippa/blinds.py
- clippa/bot.py
- clippa/broll.py
- clippa/buildinfo.py
- clippa/cardsync.py
- clippa/cast.py
- clippa/catalog.py
- clippa/chat.py
- clippa/chatfile.py
- clippa/checkup.py
- clippa/claims.py
- clippa/cli.py
- clippa/clipart.py
- clippa/codereview.py
- clippa/compare.py
- clippa/completion.py
- clippa/config.py
- clippa/costs.py
- clippa/cut.py
- clippa/daemon.py

### 1. `upload --next 0` falls through to a real upload run
`clippa/cli.py:1042`

`--next` accepts any integer, including zero. `cmd_upload()` tests `if args.next` rather than whether the option was supplied. With `clippa upload --next 0`, it skips the listing branch and calls `youtube.run()` with `dry_run=False` and no limit, exactly as for a normal scheduled upload.

### 2. A backup can overwrite the last good backup even when rotation is explicitly suspended
`clippa/backup.py:201`

Backup names have only minute precision. Run a successful backup at 12:01:05, then another at 12:01:40 when the blinds store is busy or damaged. Both use the same target. `tmp.replace(target)` destroys the good ZIP before `hold` is consulted, and the second run nevertheless reports that it kept every older backup.

### 3. Choosing the config directory as the backup destination excludes nearly everything from the backup
`clippa/backup.py:98`

`plan()` excludes every file whose parents contain `dest.resolve()`. With the configuration in `/data` and `clippa backup --to /data`, that excludes the configuration, schedule, review state, photos and other files under `/data`. If a blinds snapshot exists, it is added separately, so the command can successfully write and rotate backups containing only that database.

### 4. An unreadable backup subtree silently produces an incomplete backup
`clippa/backup.py:50`

`os.walk()` ignores directory traversal errors by default. If the NAS refuses to enumerate a populated `faces/` or photos directory, the walker simply yields no files from it. The ZIP is still declared successful and normal retention can delete the previous ZIP that contained those files.

### 5. The documented headless agent entry point never runs the agent
`clippa/agent.py:380`

The module defines `main()` but ends without calling it. The documented `python -m clippa.agent run --json ... --prompt-file ...` imports the definitions and finishes successfully without reading the prompt, starting either model CLI or producing an audit/checkup result.

### 6. A chat command naming a nonexistent stream can resolve an item from a different stream
`clippa/catalog.py:313`

Suppose only `kick-123/c03_t01` exists. For `approve c03 from kick-999`, the local matcher supplies `c03 kick-999`. `find_item()` recognizes the stream only if its `review_state.json` exists. When it doesn't, it resolves `c03` globally and offers an approval card for `kick-123`, instead of refusing the nonexistent stream.

### 7. Bulk chat actions discard an explicit pending-only restriction
`clippa/chat.py:391`

`_bulk()` consumes `waiting`, `pending`, `left` and `open` without retaining the restriction. For `hold all pending from kino`, `_bulk_rows()` returns the show's entire stream and the hold predicate accepts every unheld item. Approved and rejected items can consequently be included on the hold card alongside the pending ones.

### 8. A blank bulk selector can select every review item
`clippa/catalog.py:639`

A tool input such as `{"verb":"approve","items":[""]}` passes the initial check because the list is nonempty. `names_of()` then removes the blank string, leaving no names, kind, stream or query. `_bulk_rows()` takes the unrestricted `_rows(cfg)` path. With at most 25 eligible items, the user gets a card to approve all of them rather than a request for item names.

### 9. A stale Kitsu status can overwrite a concurrent review decision
`clippa/actions.py:99`

For a column edit, `_comment()` reads the task's current status and passes that status to `add_comment()`. If the task is waiting for approval when the bot reads it, and a reviewer rejects it before the bot posts its hold or title-edit note, the note is posted with the old waiting-for-approval status. A metadata-only edit can undo the rejection. The bot's local lock does not serialize Kitsu edits made elsewhere.

### 10. The bot reports “Nothing changed” after a successful public YouTube rename
`clippa/bot.py:725`

If `youtube.retitle()` succeeds and the subsequent Kitsu write fails, `actions.edit_meta()` deliberately raises a `ClipperError` saying the video was renamed. `Bot.apply()` catches the resulting `UserError` and prefixes it with `Nothing changed:`. The user receives a contradictory failure confirmation even though the public title has changed.

### 11. Successful chat decisions can lose their undo records when replanning fails
`clippa/catalog.py:518`

The individual write path performs `actions.decide()` and then `actions.replan()` before calling `remember()`. A schedule failure after a successful Kitsu approval therefore skips the undo record. `chat.tap()` marks the card failed even though the approval stands. `_bulk_apply()` has the same ordering after making potentially many decisions.

### 12. The chat's stale-card check does not detect a new video revision
`clippa/catalog.py:48`

`actions.describe()` exposes `revision`, but `SNAPSHOT` excludes it. If a retake publishes a new revision with the same title, thumbnail words, waiting status, hold, pin and upload state, an approval card for the previous cut passes `recheck()` and approves the replacement. The cover-spend precheck also accepts a replacement that reused the original filename.

### 13. Two concurrent archive transcription runs can destroy each other's downloads
`clippa/archive.py:422`

Two runs can both select the same item because neither the `words.jsonl` test nor `transcribe_item()` claims the item. For a fresh Kick download, one run can reach `_drop_partial(src)` while the other is writing `source.ts`, removing that run's download. The two jobs also share the WAV, FLAC, marker and transcript filenames and can both incur Modal charges.

### 14. A transient NAS stat failure can cause deletion of a marked, complete archive source
`clippa/archive.py:1091`

`item_source()` first computes `have_download` using `_real_copy()`, which converts a stat error to `False`. It then separately calls `_unreadable()`. If the share recovers between those calls, `_unreadable()` returns `False` because the real file now stats successfully. With a `.refused` marker and no other copy, the code clears the marker, returns `fresh=True`, and `_drop_partial()` deletes the complete `source.ts` before attempting another download.

### 15. A completed archive transcript can permanently lose its diarization and speaker processing
`clippa/archive.py:500`

`transcribe.write()` creates the `words.jsonl` completion marker, and `_drop_download()` removes the temporary source, before `write_diarization()` and `speakers.apply()` run. If either later operation fails, the item gets an `error.txt`, but the next `archive transcribe` excludes it because `words.jsonl` already exists. Retrying the command never completes the failed work.

### 16. A failed cut can replace a good video while retaining its old sidecar
`clippa/cut.py:119`

`ffmpeg_cut()` replaces the destination before `copy_cut()` or `cut_picks()` checks synchronization and duration. If a forced recut produces an out-of-sync MP4, the check raises after the good MP4 has been replaced, leaving the previous JSON beside the bad file. A subsequent ordinary pick run can accept it as unchanged because the old sidecar still matches the requested times and music.

### 17. Changing the bleep policy does not invalidate existing pick videos
`clippa/cut.py:346`

Cut a pick with bleeping off, enable `[bleep] mode = "bleep"`, and run `clippa cut STREAM picks` again. `unchanged_pick()` compares the candidate ID, in/out times and music only. It preserves the unbleeped MP4 and even copies its old bleep count into the refreshed sidecar. Changes to the word patterns or padding have the same problem. Compilation override files are cached without the bleep settings as well.

### 18. The archive link checker loses updates from concurrent checks and bypasses `jsonstate`
`clippa/archive.py:1384`

Two processes checking different item IDs both load the whole `links.json` before contacting the sources. Each later writes its original snapshot plus its own results, so the last finisher loses the other process's checks. `save_json()` at lines 76–80 also uses the same `links.json.tmp` for both writers rather than the project's JSON state helpers, allowing one writer to rename the other's temporary file.

### 19. The bot deletes alerts it could not read
`clippa/alerts.py:233`

If `jsonstate.load(f)` fails with a transient NAS `OSError`, `_payloads()` skips the file. `pending()` nevertheless returns the entire original `files` list. `notify_loop()` calls `done()` even when there were no payloads, and `done()` unlinks the unread alert. An alert that could have been read on the next pass is lost without being delivered.

### 20. A failed Discord DM can cause an entire batch of already-delivered alerts to repeat
`clippa/bot.py:479`

If three payloads are pending and the third `user.send()` fails, the first two have already reached Discord, but `alerts.done()` is never called. Neither their outbox files nor their cooldown timestamps are committed. The next minute the bot sends the first two again; a persistently failing later payload can repeat this indefinitely.

### 21. A transient notification-state read error resets all saved cooldowns and digest history
`clippa/alerts.py:149`

`load_state()` treats an `OSError` exactly like a nonexistent state file. If the share briefly refuses a read and recovers before `save_state()`, `pending()` can write the empty replacement state back even with no outbox files. Previous cooldowns, the day's digest mark and other check timestamps are lost.

### 22. Notification DMs default to the lowest user ID instead of the first configured user
`clippa/bot.py:466`

The notification contract says that an unset `[notify] user_id` selects the first `[discord] allowed_user_ids` entry. With configured IDs `[900, 100]`, the bot uses `min(self.allowed)` and sends the notifications to `100`, not `900`.

### 23. Private, hidden and sensitive blinds can still generate Discord reveal posts
`clippa/blinds.py:1312`

`reveal_follow_ups()` selects every revealed blind in `answered` or `no_idea` status without applying the privacy, hide or sensitivity restrictions used for initial alerts. Answer a private blind in the war room and let its reveal arrive. `Bot.post_reveals()` posts the reveal and the user's guess to the Discord channel even though the blind was never eligible for Discord.

### 24. Refused clue classifications are treated as safe for Discord
`clippa/blinds.py:514`

After three missed clue passes, `missed()` puts the blind into `waiting` without a private-person or sensitivity classification. `as_dict()` converts the missing values to `False` and `[]`, and `alertable()` accepts them. With `alert = "all"` or a digest, the bot can post the original text of an item the classifier never successfully assessed.

### 25. Editing a blind leaves its old classification and alert eligibility attached to the new text
`clippa/blinds.py:349`

When a feed edits an existing blind, `store()` replaces only the text and edit history. A previously harmless, clued blind can be changed to a sensitive claim or have its answer appended, yet its old `clued_at`, clues, privacy flags, `waiting` status and pairing remain. `TO_READ` prevents reclassification, and the bot can post the new text under the old classification.

### 26. A feed changing a blind into a reveal does not change the stored item's kind
`clippa/blinds.py:349`

For RSS and WordPress, the ID is derived from the UID, independent of the title. A post originally titled “Blind Item” can be updated under the same UID to “Blind Item Revealed” with the answer added. The update does not change `kind`, `status` or `title`. The reveal matcher never sees a reveal row, and the record can remain a blind waiting for a guess.

### 27. Reveals matched before pairing are never propagated to subsequently paired twins
`clippa/blinds.py:829`

`check()` matches reveals before reading clues and pairing. In a backfill containing blind A, its reveal and equivalent blind B from another source, A gets its reveal before A and B are paired. `apply_pairs()` only writes pair fields. Later matching ignores the already-matched reveal, so B remains unrevealed and may still be offered for a guess.

### 28. A failed Discord digest permanently consumes that day's digest claim
`clippa/blinds.py:1212`

`start_digest()` inserts and commits the day in `digests` before the bot sends the digest header or any blind. If Discord rejects the header, `post_blinds()` exits without delivering anything. Every subsequent `digest_due()` that day sees the committed row and refuses another attempt. The same issue strands the unsent remainder after a partial digest failure.

### 29. A corrected reveal can be marked as delivered by an older, in-flight Discord post
`clippa/blinds.py:1352`

The bot reads an outstanding reveal, then sends it outside the database transaction. If `serve` processes a corrected reveal during that send, `store()` clears `reveal_told` and matches the corrected answer. The bot then calls `mark_told()` using only the blind ID. It marks the corrected answer as told even though Discord received the old one.

### 30. An incomplete claims CSV row can release every existing claim on a video
`clippa/claims.py:141`

With the expected header but a truncated row containing only a video ID, `zip(..., strict=False)` produces a dictionary with no `type` field. `_read_csv()` treats that as an intentional no-claims row. `merge()` then marks every existing claim on the video released. The code distinguishes malformed JSON snapshots from empty ones but does not make that distinction for short CSV rows.

### 31. Claim identifiers collapse distinct matches starting in the same second
`clippa/claims.py:57`

Two claims with the same type, title, artist and label starting at `12.1` and `12.9` seconds have the same identifier because `claim_id()` truncates the start to an integer. `merge()` treats the second as a duplicate and keeps only the longer match and worst policy. One actual match disappears from the stored timeline.

### 32. A configuration override can turn resolved filesystem paths back into strings
`clippa/config.py:725`

A stream's `config.toml` can override `[paths]`, but `_for_stream()` updates the dictionary without calling `_resolve_paths()`. For example, overriding `streams = "other-streams"` leaves a string rather than a config-relative `Path`. Code such as `actions.review_dirs()` then fails on `.glob()`. `for_show()` has a related issue when an environment path is reapplied to a paths section but is not among the show's explicitly overridden keys.

### 33. An unset media-library path becomes the configuration directory
`clippa/config.py:310`

`_resolve_paths()` treats only `prompts` as optional. Setting `[paths] broll = ""` or `clipart = ""` converts the empty value to the config directory. The corresponding `root()` checks for an unset path no longer work, and `find` or `add` creates the library index and media files beside the configuration instead of refusing the operation.

### 34. Exporting cookies with `--show` and `--to` crashes
`clippa/cli.py:1479`

`clippa --show kino cookies export --to cookies.txt` receives a pinned show configuration. `for_show()` deliberately omits private root bookkeeping such as `_dir`, retaining it under `_root`. `cmd_cookies()` directly accesses `cfg["_dir"]`, causing `KeyError` instead of resolving the destination relative to the configuration.

### 35. The CLI accepts `retake --comment` without the required item
`clippa/cli.py:944`

With `clippa retake --comment "remove the intro"`, `args.items` is `None`, which becomes `[None]`. Its length is one, so the check claiming to require exactly one item passes. `retake.run()` is called with an explicit replacement comment but no item selector.

### 36. An empty `--items` argument can turn a targeted retake into an unrestricted run
`clippa/cli.py:51`

The `Items` action silently drops every blank comma-separated component. For `clippa retake STREAM --items ","`, it produces `[]`, which `cmd_retake()` converts to `[None]`, the same input as running every pending retake. A malformed selection should not silently broaden the operation.

### 37. TikTok's `--dry-run` still reposts a caption
`clippa/cli.py:1085`

`clippa tiktok --caption ITEM --dry-run` calls `tiktok.repost_caption()` unconditionally. Unlike the draft and automatic-send branches, this operation receives no dry-run flag and is not refused. The command documented as sending nothing still requests a Discord post.

### 38. X's `--dry-run` does not prevent a manual status update
`clippa/cli.py:1100`

`clippa x --mark KEY failed --dry-run` dispatches directly to `xpost.mark(cfg, *args.mark)`. The parser allows this combination, but the dry-run setting is ignored for the state-changing branch.

### 39. Setting `--limit 0` in the archive commands removes the limit
`clippa/archive.py:547`

The archive commands slice with `todo[:limit] if limit else todo`. `clippa archive transcribe SUBJECT --limit 0` therefore submits the entire outstanding catalog for paid transcription. `archive video` and `archive check` use the same truthiness test, and negative limits also select all but the last few items instead of being rejected.

### 40. Dead YouTube links are skipped even when the archive has kept their video
`clippa/archive.py:540`

`archive video` supports YouTube and stores `source.mp4`. However, `run_transcribe()` exempts only Kick and HEI from dead-link skipping when a local copy exists. A YouTube video downloaded before deletion but not yet transcribed is skipped forever. Even without a dead-link record, the YouTube branch in `transcribe_item()` always tries another network download instead of reading the kept copy.

### 41. Unsupported archive sources can permanently starve link checks behind them
`clippa/archive.py:1328`

The checker applies `--limit` to the entire due catalog, then processes only Odysee and YouTube items. With an HEI item first and a YouTube item second, `archive check SUBJECT --limit 1` reports one link to check but checks zero. The HEI item never receives `checked_at`, so every subsequent limited run selects it again.

### 42. Stopping an archive batch drops results from jobs already running
`clippa/archive.py:594`

When the failure streak reaches `stop_after_failures`, `_transcribe_all()` calls `shutdown(wait=True, cancel_futures=True)` and breaks out of the results loop. Already-running jobs finish during shutdown, but their results are never processed. Successful calls can write transcripts without updating missing catalog durations or being counted in spend; failures can go unrecorded in `error.txt`. `check_links()` similarly loses completed in-flight checks on shutdown.

### 43. Archive item metadata is written non-atomically outside `jsonstate`
`clippa/archive.py:499`

The transcription path writes `meta.json` using `Path.write_text(json.dumps(...))`. A process interruption or NAS write failure can truncate an existing metadata file. Concurrent readers such as the archive indexer can also see a partially written document. This bypasses the project's required JSON state writer.

### 44. Archive indexing can permanently associate old transcript text with a new transcript timestamp
`clippa/archive_index.py:100`

`build()` reads the transcript into `segs`, constructs the windows, then stats the transcript again when inserting the index record. If a re-transcription replaces the file between the read and that final stat, the database contains old words with the new file's mtime. Subsequent incremental builds see matching mtimes and never index the replacement.

### 45. Incremental archive indexing retains removed items and obsolete metadata
`clippa/archive_index.py:84`

The incremental build only visits catalog items with an existing transcript whose mtime changed. Removing an item from the catalog, deleting its transcript or correcting its date/title without changing the transcript never removes or updates its indexed rows. Search results and date-filtered counts continue to include the old data until `--rebuild`.

### 46. A short or missing compilation video is not rebuilt when its sidecar survives
`clippa/cut.py:298`

`cut_compilations()` identifies missing segment cuts solely by checking for the `.json` sidecar. If a segment MP4 was pruned or removed but the JSON was retained, `cut_segments()` is not called for it. The generated concat list references a nonexistent file, and ffmpeg fails even when the original stream source is available.

### 47. Compilation joins do not escape apostrophes in filenames
`clippa/cut.py:306`

For a stream under a directory such as `Editor's Clips`, the concat file contains a line like `file '/data/Editor's Clips/segments/s01.mp4'`. The embedded apostrophe terminates ffmpeg's quoted filename. The join fails to open the existing segment. The audio command-file path in `audioedit.filter_script()` has the same quoting problem for bleeped cuts.

### 48. Overlapping erase edits mix both voice stems at full volume
`clippa/audioedit.py:109`

For erase intervals `[1,5)` and `[3,7)`, `flatten()` correctly produces one continuous source-muting interval. But `erases()` still creates two separate stem inputs, both playing from seconds 3 through 5. The final `amix` uses `normalize=0`, so that overlap contains both stems rather than one replacement voice track, potentially doubling the speech and clipping it.

### 49. Curly possessives evade configured word bleeping
`clippa/bleep.py:36`

`PUNCT.sub("", word)` removes the curly apostrophe before the possessive-removal regex runs. With a configured whole-word pattern `example`, `example's` becomes `example` and matches, but `example’s` becomes `examples` and does not. The latter word is left audible despite the explicit attempt to handle both apostrophe forms.

### 50. An overlapping word can escape bleeping at the start of a cut
`clippa/bleep.py:53`

The interval filter uses `a - 1 <= w["start"]` instead of testing whether the word's end overlaps the requested range. A listed word timed from 8.8 to 10.3 seconds is discarded for a cut starting at 10 seconds, leaving its final 0.3 seconds audible.

### 51. Seven-day analytics use UTC dates instead of YouTube Analytics reporting dates
`clippa/analytics.py:193`

YouTube Analytics day-based queries use Pacific calendar days. A video published at `2026-11-02T02:00:00+00:00` was published on November 1 in Pacific time. `fill_d7()` queries November 2–8, excluding the video's initial hours and including a different final day. The resulting numbers are cached permanently and used in scoring and monthly reports.

### 52. Refreshing analytics can erase the original show's and category's historical data
`clippa/analytics.py:174`

An existing analytics record may have the correct show, category, score and topic from an earlier refresh. If its stream folder is subsequently moved off the share, `entry_details()` substitutes the base configuration's show and empty review fields. `refresh_counts()` overwrites all the previous values with those fallbacks, changing historical reports and scoring feedback.

### 53. Concurrent analytics refreshes overwrite one another's results
`clippa/analytics.py:132`

A manual refresh and serve's automatic refresh can both load the same `analytics.json` and then spend minutes making API requests. Each finally writes its complete in-memory dictionary. A slower run with a transient error can overwrite newly fetched seven-day metrics, newer counts and error counters already saved by the other run.

### 54. Zero seven-day views are displayed and ranked as lifetime views
`clippa/analytics.py:216`

For an entry with `d7.views = 0` and lifetime `views = 400`, `show()` uses `d7.get("views") or r["views"]` both for ranking and display. It prints `400 views (7 d)` and ranks the video above genuinely better first-week performers.

### 55. Setting the analytics example count to zero sends every qualifying example
`clippa/analytics.py:237`

`feedback_block()` uses `rows[:n]` and `rows[-n:]`. With `[analytics] examples = 0`, the first slice is empty but the second is `rows[0:]`, so the entire qualifying history goes into the scoring prompt instead of zero examples.

### 56. The bot can permanently remember card controls it never actually updated
`clippa/bot.py:739`

After a button action the bot edits only the embed and, sometimes, attachments. It discards the components returned by `notify.card()`. `cardsync.remember_row()` nevertheless records a signature covering both the new embed and new components. If the action changes the buttons, the next refresh considers the card current and leaves the obsolete buttons in Discord.

### 57. Long `/pending` and `/schedule` responses exceed Discord's aggregate embed limit
`clippa/bot.py:859`

`chunks()` makes descriptions of up to 3,900 characters and `/pending` submits up to ten of them in one message. Discord permits only 6,000 aggregate embed characters per message, not 6,000 per embed. Two nearly full pages already cause rejection. `/schedule` has the same issue and additionally discards all pages after the first ten.

### 58. The retake-from-rejection form silently truncates the rejection reason to 100 characters
`clippa/bot.py:690`

The `rtfix` form allows 1,000 characters, but `on_button()` passes `default[:100]` to it. For a 300-character rejection describing several required fixes, pressing “Make it a retake instead” and submitting unchanged sends only the first 100 characters as the retake request.

### 59. News context buttons fail for show keys beginning with `s`
`clippa/bot.py:586`

A story belonging to a show named `studio` creates an Add button with a reference such as `studio.42`. `news_button()` interprets every reference starting with `s` as a numbered suggestion and calls `int("tudio.42")`. The user gets “Bad news button” instead of queuing the displayed context.

### 60. The bot can miss Discord's interaction deadline while loading a form
`clippa/bot.py:674`

Retitle, pin, thumbnail and retake-fix buttons call `actions.resolve()` and `actions.describe()` synchronously on the Discord event loop before acknowledging the interaction. `describe()` reads numerous NAS sidecars and can request missing links from Kitsu. A three-second share or Kitsu delay makes the modal response expire, and blocks unrelated bot interactions during the read.

### 61. Deleted Discord cards with changed thumbnails are retried forever
`clippa/cardsync.py:111`

On a 404, `refresh_stream()` saves the current embed signature but not the current thumbnail timestamp. If the deleted card's thumbnail changed, `new_thumb` remains true on every subsequent pass. The early skip requires both an equal signature and no new thumbnail, so the bot continues attempting to patch a message it already knows is gone.

### 62. The CLI reports a notification as queued after the queue write failed
`clippa/cli.py:1382`

`alerts.send()` explicitly returns `False` when it cannot create or write the outbox file. The test, send and digest branches ignore that return value and print success. A full or unavailable NAS therefore produces a successful command claiming the bot will deliver a notification that does not exist.

### 63. A malformed quiet-hours range stops outbox delivery
`clippa/alerts.py:137`

With `[notify] quiet_hours = "23:00"`, `_hm()` successfully parses the single time, but tuple unpacking in `quiet()` raises `ValueError` because there is no second time. Configuration loading only warns about the setting. Whenever files are pending, the bot's notification pass fails instead of delivering them or reporting the documented one-line configuration error.

### 64. Webhook delivery silently succeeds on HTTP errors
`clippa/alerts.py:101`

`requests.post()` does not raise for a Discord HTTP 400, 429 or 500 response by itself. The returned response is discarded without checking its status, so these failed webhook deliveries bypass the error handler and leave no indication that Discord refused the alert.

### 65. B-roll `--to 0` can encode an entire long video
`clippa/broll.py:691`

For `clippa broll add FILE --credit Maker --to 0`, `_inside()` does not reject the zero end because `start` is `None`. `add()` sets the start to zero, then `encode()` uses `if end` to decide whether to emit `-t`. Zero is false, so no duration restriction reaches ffmpeg and the entire source is encoded.

### 66. The B-roll duration limit is bypassed by providing an explicit end
`clippa/broll.py:645`

With `[broll] max_s = 60`, adding a 600-second source with `--from 0` is refused as too long, while `--from 0 --to 600` proceeds to `take()`. The maximum-duration check runs only for an omitted end. Supplying both bounds can download the entire long item that the library would otherwise only list.

### 67. B-roll range IDs collide for distinct subsecond cuts
`clippa/broll.py:80`

`clip_id()` formats times using `:g`, whose default precision is six significant digits. For a sufficiently long source, starts `10000.01` and `10000.02` both format as `10000`. With the same end, the second request gets the first range's ID and `take()` returns the already-existing, wrong video.

### 68. Concurrent B-roll additions share a single ffmpeg temporary output
`clippa/broll.py:461`

Two finds or adds of the same clip can both observe that the clip is absent and start encoding to the same `<id>.part.mp4`. Both ffmpeg processes use `-y`. They can overwrite each other's output, and the first rename leaves the second process without its temporary path. The JSON update lock is acquired only after encoding.

### 69. Concurrent clip-art finds lose tags and can undo a keep decision
`clippa/clipart.py:435`

Two finds can both load an absent entry and start downloading the same picture. The first saves it with tag A, and a reviewer may subsequently keep it. The second constructs a fresh `status="new"` entry using its earlier snapshot and assigns it under the JSON lock, replacing the kept status and tag A with its own tag B. The unique download temporary filenames do not protect this state update.

### 70. The cast auto-keeper accepts a photo the model explicitly rejected
`clippa/cast.py:350`

`label_photo()` represents `usable=False` solely by assigning `out["why"][:200]` to `flag`. The schema permits an empty explanation. A response containing a valid label, `usable: false` and `why: ""` consequently passes `sure()` for a high-confidence enrolled face and is automatically marked kept.

### 71. A completed no-op cast stage does not write its completion marker
`clippa/cast.py:397`

With `needed=True`, a valid `faces.json` and configured photos, if every named person already has the target number of photos, `names` becomes empty and `grab()` returns before writing `cast_grab.json`. The same occurs if the scan contains no named groups. Other no-work paths explicitly write the marker, but these leave a successfully completed stage looking unfinished.

### 72. The cast finder can count the same face twice under concurrent additions
`clippa/cast.py:313`

The embedding comparisons against existing and dropped photos happen before the lock. A worker grab and an automatic find can both see an empty library and accept the same picture under different source keys. The locked recheck compares only the photo ID and source key, not embeddings, so both entries are committed despite the duplicate-photo rule.

### 73. The chat budget can discard reservations belonging to a new day
`clippa/chat.py:516`

A model call starts just before UTC midnight. A new call after midnight resets `_BUDGET` and reserves its own estimate. When the old call finishes, `_settle()` subtracts the old reservation from the new day's held amount and adds the previous day's cost to the new day. Further calls can be admitted while the new call's actual reservation is no longer represented.

### 74. A model-client initialization failure permanently holds chat budget
`clippa/chat.py:543`

The chat reserves the estimated cost, then constructs `LLM(cfg, label="chat")` before entering the `try/finally` that releases the reservation. If client construction raises, `handle()` reports the outage but `_settle()` never runs. Repeated failures can exhaust the process's daily allowance without making a model call.

### 75. Clearing the chat does not keep an in-flight model answer out of the new chat
`clippa/chat.py:698`

While `ask_model()` is running, issue `/clear`. The old topic and messages are archived and removed from `current.json`. When the model finishes, `late()` appends its answer to the new `current.json` with the old topic ID. That topic no longer exists there, the archived receipt is not updated, and the supposedly cleared conversation's response reappears in the active message list.

### 76. The chat can evict a still-running job and allow a duplicate
`clippa/chat.py:771`

`start_job()` retains only the last 30 job records without preserving older running ones. A long-running story job followed by 30 short cover jobs can be removed from `chat["jobs"]` while its thread is still working. Another story can then start, and the original job's `finish()` finds no record and silently discards its result.

### 77. A failed first restart check leaves chat jobs permanently marked running
`clippa/chat.py:842`

`state()` sets `_CHECKED["lost"] = True` before calling `lost_jobs()`. If that first call times out on the NAS lock, it logs the error but never retries during the process's lifetime. Jobs abandoned by the previous process remain `running` and block new jobs of the same tool.

### 78. Background chat jobs drop the pinned show
`clippa/actions.py:611`

`clipper_cmd()` carries the configuration filename into child commands, but not `config.show_args(cfg)`. A server started with `--show kino` can prepare a cover-redo estimate using Kino's thumbnail settings, then start `python -m clippa.cli ... thumbs ...` without the pin. The child resolves the stream's normal channel show instead, potentially using different models and cover settings.

### 79. The chat can interpret part of a requested title as a stream selector
`clippa/chat.py:313`

Given `retitle c03 From Kino With Love`, with `kino` configured as a show, `_verb()` passes the remaining title through `_stream_words()`. It removes `From Kino` as a stream qualifier and builds a card to retitle the item `With Love`. The same parsing also removes stream-like text from rejection and retake notes.

### 80. The story cost estimate uses the most expensive stories, not the most recent
`clippa/catalog.py:806`

`_story_estimate()` aggregates costs by stream and then takes `sorted(per.values())[-10:]`. With ten recent $0.20 stories and an older $10 story, it includes the old $10 story and excludes one recent story. The confirmation card labels the resulting inflated average as the cost of the last ten stories.

### 81. The checkup can miss an approved item represented by another approved Kitsu status
`clippa/checkup.py:450`

`check_approvals()` requires `it.get("status") == "approved"`. The review action code explicitly recognizes both `approved` and `done` as approved decisions, and the card/count code uses `decision`. An old `{"status":"done","decision":"approved"}` item absent from both schedule lists is never reported as unplanned.

### 82. Concurrent partial checkups can discard each other's remembered findings
`clippa/checkup.py:500`

Two `checkup --mark --only ...` commands can read the same initial `seen` dictionary, independently preserve the other checks' old entries, then write complete replacement dictionaries. If one checks streams and one checks sign-ins, the last writer loses the other's newly remembered findings. The separate read and write do not form a locked update.

### 83. The weekly audit considers unrelated files successful backups
`clippa/audit.py:137`

`check_backups()` considers every regular file except one whose suffix is `.part`. A recently written note, lock file or unrelated export in the backup folder makes the backup age current even when all `taste-*.zip` files are absent or months old. The audit suppresses the backup failure that `backup.newest()` would identify.

### 84. The weekly audit undercounts repositories with more than 100 PRs or branches
`clippa/audit.py:149`

The GitHub helper requests `per_page=100` once and never follows pagination. With 101 open PRs, `check_repo()` reports 100 and cannot flag a stale PR on the second page. Branch counts are truncated in the same way.

### 85. Concurrent cost backfills can double-count historical model spend
`clippa/costs.py:247`

Both backfills read the existing ledger and calculate `have` before acquiring any write lock. They can both decide that `backfill:STREAM/candidates.json` is missing. `record()` serializes the individual appends but does not recheck the ID, so both identical cost records are appended and counted in later totals.

### 86. A failed cost backfill write is counted as a successful addition
`clippa/costs.py:261`

`record()` swallows disk and lock failures after logging a warning. `backfill()` increments `added` unconditionally afterward. A read-only or full ledger can therefore result in a report saying historical costs were added when none of those lines were persisted.

### 87. Comparison reports penalize candidates for windows they could not be given
`clippa/compare.py:327`

When `windows.json` has changed, `score_windows()` omits unrebuildable windows from the candidate run. The report says only matching windows are compared, but `base_picks` and `decided` still include the omitted IDs. If an omitted baseline window was approved, the candidate is scored as having missed an approval it had no opportunity to select.

### 88. An effort-only model comparison is rejected as an identical comparison
`clippa/compare.py:279`

If the original model used low effort and the user requests the same model with `--effort high`, the identical-model guard checks only the two model names and prompt version. It raises the “already scored” error before applying the different effort. The user has to specify `--repeat` even though this is a different configuration, not a repeat.

### 89. A code change moved to a different function can incorrectly reuse an earlier PR review
`clippa/codereview.py:162`

The digest omits hunk positions and all context. A PR that initially adds `    return` to one function and is then changed to add the same line to another function in the same file has the same fingerprint. `run()` treats the new diff as already reviewed and leaves the previous findings standing without reviewing the actual change.

### 90. A PR that reverts all its code changes can retain obsolete review findings
`.github/workflows/review.yml:14`

The workflow filters pull requests by their current changed paths. If a PR initially changes Python and documentation, gets reviewed, and then reverts all Python changes while leaving only documentation outside the configured paths, the synchronize event no longer matches the workflow. The clearing branch in `codereview.run()` never executes, so the old findings remain on the PR and linked issues.

### 91. A malformed heartbeat can crash status collection instead of reporting an unreadable service
`clippa/daemon.py:117`

A valid JSON heartbeat containing a naive timestamp such as `{"at":"2026-11-20T12:00:00"}` passes `read_heartbeat()`. `heartbeat()` subtracts that naive datetime from an aware UTC datetime and catches only `ValueError`, not the resulting `TypeError`. A non-string, nonempty `at` value also raises `TypeError`.

### 92. The supplied status time is ignored for the upcoming schedule
`clippa/actions.py:816`

`status(cfg, now=some_time)` passes the supplied time to `stream_counts()` but immediately replaces it with the machine's current time before computing `next_7_days` and `next`. The same response can therefore evaluate held items at one instant and scheduled releases at another.

### 93. Re-split deduplication fails for requests made just after a segment rewrite
`clippa/actions.py:500`

`_asked_resplit()` compares `segments.json`'s full-resolution modification time against a stored request timestamp truncated to seconds. If segments are written at `12:00:00.400` and the first request arrives at `12:00:00.800`, its saved timestamp is `12:00:00`. The next press treats that request as older than the segment rewrite and posts a duplicate Kitsu comment.

### 94. `review check --no-vision --dry-run` estimates calls the actual command will not make
`clippa/cli.py:961`

The dry-run branch calls `review_check.estimate()` without considering `args.no_vision`. The execution branch passes `vision=not args.no_vision`. For covers that would otherwise need vision checks, the estimate can report paid calls even though the requested run disables them.

### 95. The archive index loses a known video date when the detailed download lacks a timestamp
`clippa/archive.py:378`

A YouTube listing can supply a date from `upload_date` or the approximate listing timestamp. During transcription, if the detailed info contains neither `timestamp` nor `release_timestamp`, `meta.update()` replaces that known date with `None`. The index then merges the item metadata over the catalog date, stores an empty date, and omits the video from `--since` searches.

### 96. The comparison and archive tools can report success after every archive item failed
`clippa/archive.py:596`

`_transcribe_all()` catches each job failure, writes the error file and logs the failure count, but returns normally even when no item succeeded. `run_transcribe()` and `cmd_archive()` propagate no failure result. An unattended `archive transcribe` invocation can consequently exit successfully after every requested download or transcription failed. `run_videos()` has the same behavior.

### 97. Home-relative thumbnail photo directories are not expanded
`clippa/config.py:321`

For `[thumbnail] photos = "~/photos"`, `Path(d).expanduser().is_absolute()` is true, so `_resolve_photos()` skips the assignment entirely. The value remains the literal string `~/photos`. `cast.root()` constructs `Path(d)` without expanding it again and looks for a `~` directory under the process's working directory instead of the user's home.

### 98. A numeric TOML override can change the type expected from an environment override
`clippa/config.py:300`

`_apply_env()` coerces an environment variable using the current overridden value, not the documented default type. For a fractional numeric setting such as `schedule.budget_hours`, a TOML value of `8` makes the current type `int`. An environment override of `8.5` is then rejected by `int("8.5")`, even though the setting accepts fractional hours and environment variables are supposed to override the TOML value.

### 99. A malformed non-finite claim time escapes validation
`clippa/claims.py:67`

A CSV claim with `start=NaN` passes `float()` and the negative-time check because `NaN < 0` is false. `claim_id()` later calls `int(float("nan"))` and raises a raw `ValueError` rather than the file-specific `ClipperError`. A non-finite duration can also survive parsing into the claim record.

### 100. The archive's stop-after-failures policy is not applied to Odysee checks
`clippa/archive.py:1356`

An entire Odysee batch can return `unknown` repeatedly and increase the shared failure streak, but the stop condition is checked only inside the later YouTube loop. An Odysee-only catalog therefore continues through every batch despite reaching `[archive] stop_after_failures`, and a mixed catalog can carry the accumulated failures into an unrelated source.

## Risks

- **Retake-plan confirmations can act on a replacement plan (not fully traced).** `clippa/catalog.py:1147` — The chat checks the waiting plan's comment ID and conversation length, then calls `actions.retake_answer()` without the plan tag that Discord passes. If `retake.answer()` does not independently verify the same plan under its state lock, a concurrent replanning process can replace it between those operations.

- **Pre-show news suggestions may be consumed before Discord accepts them (not fully traced).** `clippa/bot.py:565` — `news.mark_suggested()` runs before `channel.send()`. If `news.due_suggestions()` excludes the mark on the next pass, a failed Discord post permanently loses that suggestion.

- **`upload --related ITEM --dry-run` may persist an actual related-video mark (not fully traced).** `clippa/cli.py:1048` — The CLI forwards the supplied items to `youtube.related()` without forwarding or checking `dry_run`. The parser describes the item-bearing form as recording the relationships, but the implementation is outside this part.

- **An archive repair may run while recorder status is unknown (not fully traced).** `clippa/archive.py:937` — `_refuse_while_live()` checks `rec["error"]` and `rec["live"]`, but not `rec["up"]` or heartbeat age. If `services.recorder()` returns a stale heartbeat with an empty live list and no error, the repair proceeds despite the stated requirement to know that nothing is live.

- **Imported-chat locking may not protect the worker's startup interval (not fully traced).** `clippa/chatfile.py:167` — After observing `.run.lock`, the importer relies on the heartbeat in `run.json` to decide whether the worker owns the stream. Correctness depends on `worker.py` holding the same `jsonstate` lock until its initial fresh heartbeat has been committed; otherwise a newly claimed stream can receive a chat import while processing starts.
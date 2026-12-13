# Part 4: 89 files

- clippa/youtube.py
- clippa/ytdl.py
- clippa/ytquota.py
- clippa/ytvod.py
- clippa/record/__init__.py
- clippa/record/chat.py
- clippa/record/client.py
- clippa/record/finalize.py
- clippa/record/hls.py
- clippa/record/recording.py
- clippa/record/state.py
- clippa/record/watch.py
- clippa/thumbs/__init__.py
- clippa/thumbs/classic.py
- clippa/thumbs/editor.py
- clippa/thumbs/enquirer.py
- clippa/thumbs/frames.py
- clippa/thumbs/pick.py
- clippa/thumbs/stage.py
- clippa/warroom/__init__.py
- clippa/warroom/blinds.py
- clippa/warroom/cast.py
- clippa/warroom/chat.py
- clippa/warroom/compare.py
- clippa/warroom/covers.py
- clippa/warroom/data.py
- clippa/warroom/faces.py
- clippa/warroom/heat.py
- clippa/warroom/httpd.py
- clippa/warroom/investigations.py
- clippa/warroom/keys.py
- clippa/warroom/logview.py
- clippa/warroom/lowres.py
- clippa/warroom/music.py
- clippa/warroom/news.py
- clippa/warroom/review.py
- clippa/warroom/search.py
- clippa/warroom/state.py
- clippa/warroom/tailscale.py
- clippa/web/budget.css
- clippa/web/chat.css
- clippa/web/chat.html
- clippa/web/chat.js
- clippa/web/theme.js
- clippa/web/warroom.css
- clippa/web/warroom.html
- clippa/web/js/apikeys.js
- clippa/web/js/app.js
- clippa/web/js/blinds.js
- clippa/web/js/budget.js
- clippa/web/js/cast.js
- clippa/web/js/chatdock.js
- clippa/web/js/compare.js
- clippa/web/js/core.js
- clippa/web/js/faces.js
- clippa/web/js/heat.js
- clippa/web/js/investigate.js
- clippa/web/js/music.js
- clippa/web/js/news.js
- clippa/web/js/palette.js
- clippa/web/js/panels.js
- clippa/web/js/review.js
- clippa/web/js/schedule.js
- clippa/web/themes/millennium.css
- clippa/web/themes/warroom.css
- clippa/weekly/__init__.py
- clippa/weekly/draft.py
- clippa/weekly/faces.py
- clippa/weekly/gather.py
- clippa/weekly/render.py
- clippa/weekly/style.py
- deploy/bootstrap.ps1
- deploy/bootstrap.sh
- deploy/common.ps1
- deploy/keys.sh
- deploy/mainguard.sh
- deploy/retire.sh
- deploy/stamp.sh
- deploy/tarsend.sh
- deploy/agent/Dockerfile
- deploy/agent/agent-run.sh
- deploy/agent/audit-deep.md
- deploy/agent/audit.sh
- deploy/agent/checkup-clippa.sh
- deploy/agent/checkup-git.sh
- deploy/agent/checkup-pr.sh
- deploy/agent/checkup.md
- deploy/agent/checkup.sh
- deploy/agent/compose.yaml

### 1. Two upload processes can upload the same video and exceed the daily cap
`clippa/youtube.py:828`

Two runs read the same scheduled entry with one upload remaining under `max_per_24h`. Both pass the due and quota checks and call `upload_video()` before either acquires the schedule lock. Both videos go up, potentially both public, and the second schedule update overwrites the first video ID. The first upload is no longer tracked.

### 2. An upload can proceed after a reviewer withdraws approval
`clippa/youtube.py:772`

`upload_due()` selects the entire batch before refreshing Kitsu. Neither the refresh nor `upload_one()` revalidates the scheduling decision. If a reviewer rejects or holds the second item while the first uploads, even a replan removing that item from `schedule.json` doesn't stop the upload. The completion path explicitly appends the removed entry back as uploaded.

### 3. A per-show lead-time override can publish a scheduled video immediately
`clippa/youtube.py:806`

With global `min_lead_minutes = 10`, a show's override of 60, and a regular video scheduled 30 minutes from now, `upload_due()` admits the video using the global setting. `upload_one()` then calculates `at_once = True` using the show's setting. With automatic publishing enabled, the video goes public 30 minutes early instead of being scheduled or skipped.

### 4. Recorder crash recovery duplicates or discards already downloaded video
`clippa/record/recording.py:170`

Segment bytes are appended and flushed immediately, but the segment counters and `last_seq` are saved only periodically. Kill the recorder after it writes segments 101–104 while the saved state ends at 100. On adoption it opens a new part and records 101–104 again if they are still in the playlist; the old part already contains them. Conversely, a new part whose saved segment count is still zero is excluded from finalization even when its file contains video.

### 5. A second recorder can finalize another recorder's active stream
`clippa/record/watch.py:72`

`adopt()` scans every unfinished recording under the shared streams root. A second watcher configured for channel B finds channel A's active recording, sees that A isn't in its channel list, and starts finalizing it. Finalization can join the still-growing part and delete it while the first watcher is still recording.

### 6. Finalization can silently discard recorded parts and report success
`clippa/record/finalize.py:78`

Given three recorded parts with nonzero segment counts, if part 2 is missing when the NAS is scanned, `join()` concatenates parts 1 and 3 without reporting the missing part. It records that subset as `joined` and finalization marks the stream done. A later rerun reuses the incomplete source even if part 2 becomes available again.

### 7. Studio attachment replaces the entire schedule entry, losing unrelated state
`clippa/youtube.py:1004`

`attach()` builds a new entry from a whitelist of fields, then removes the existing entry and appends its copy. Existing fields outside that whitelist are lost, including platform-specific state. Even a field written by another process after the initial read is discarded despite the final write taking the schedule lock.

### 8. Studio attachment and automatic upload can overwrite each other's video IDs
`clippa/youtube.py:962`

The checks for an already uploaded item and an already attached video happen before the Studio API calls, not under the final schedule lock. An automatic upload can complete between those checks and the attachment commit. The attachment then replaces its record, leaving the automatically uploaded video on YouTube without its ID in the schedule.

### 9. A long-running recorder thread can survive pause and resume alongside its replacement
`clippa/record/recording.py:68`

`pause()` stops waiting after 30 seconds per thread and clears the thread list without checking whether those threads exited. A stalled network read can exceed that time. If the stream resumes, `start()` clears the same stop event and starts replacement threads. The original thread can then continue recording too, with both threads modifying the same parts and sequence counters.

### 10. Concurrent YouTube title and source-link updates can undo each other
`clippa/youtube.py:394`

A link backfill reads the video's old title and description. A reviewer then successfully retitles the video. The backfill sends its previously read title back with the new description, reverting the rename while `schedule.json` still records the new title. The opposite ordering can lose the new links instead.

### 11. Saving an unrelated metadata field can revert another reviewer's edits
`clippa/web/js/review.js:374`

Open an item with title A, then let another reviewer change it to B. An overview refresh updates `STATE.items` but does not refill the modal's text fields. If the first reviewer edits only the description and presses Save, the comparison against the refreshed item treats the untouched title A as an edit and sends it back to Kitsu.

### 12. Find and replace can apply different edits from the preview
`clippa/web/js/review.js:156`

Start a preview replacing Alice with Bob, then change the replacement to Carol while the request is outstanding. The response displays Bob and unconditionally enables Apply. Apply reads the current controls and sends Carol. This also affects titles that are renamed on YouTube.

### 13. A replacement can overwrite a newer Kitsu edit even within one server process
`clippa/warroom/review.py:374`

`do_replace()` reads rows and computes replacement values before acquiring `LOCK`. A normal edit can complete between those steps and the replacement acquiring the lock. The replacement then writes the old computed value over the newer text, even though `_before()` has just read that newer text.

### 14. OpenRouter confirmation can submit a different spending cap from the one displayed
`clippa/web/js/budget.js:203`

Submit a preview for $20 and then another for $200 before the first response arrives. Both requests update the shared `ORB_FORM`. If the $20 response arrives last, the dialog shows $20, but `limitConfirm()` submits the $200 stored in `ORB_FORM`.

### 15. Studio attachments ignore the show's upload settings
`clippa/youtube.py:955`

`attach()` takes `yc` from the base configuration and passes that same configuration to `finish()`. For a show that disables captions and playlist additions while the global defaults enable them, attaching a Studio upload still adds both. The snippet also gets the global category and language rather than the show's values. Ordinary uploads use `for_stream()` first.

### 16. Source links can introduce banned words into an already sanitized description
`clippa/youtube.py:315`

`metadata()` applies the bleeper before links are generated. A `clip_source` template containing `{title}` then inserts the parent's raw schedule title without masking it. A parent title containing a newly banned word therefore puts that word into the published description, including during subsequent link backfills.

### 17. The Enquirer fallback can print the very banned word it is meant to remove
`clippa/thumbs/stage.py:38`

Suppose an existing Enquirer headline is `["BADWORD", "EXPOSED"]` and `BADWORD` is newly added to the bleep list. `printable()` detects the unsafe text and replaces it with the original headline, which contains the same word. Both horizontal and vertical rendering print it.

### 18. Cross-cover copy and chapter teasers bypass thumbnail text checks
`clippa/thumbs/enquirer.py:183`

`cover_context()` takes teaser text and band copy directly from other entries in `thumbnails.json`. `own_context()` also takes chapter titles directly from metadata. Neither path applies the current bleeper. A newly banned word in one old teaser can consequently appear on several newly rendered covers even when their own headlines are safe.

### 19. Generated thumbnail text can contain “hosts”
`clippa/thumbs/pick.py:184`

A model response with classic text `HOSTS LOSE IT` passes `clean_classic()` whenever the configured bleeper does not list that word. There is no independent house-rule check. The Enquirer cleaner and the topic/title-based fallbacks have the same problem, so the prohibited wording reaches the JPEG.

### 20. Channel-specific finalization settings are ignored
`clippa/record/finalize.py:215`

`channel_list()` accepts per-channel record overrides, and each `Recording` receives them. The watcher nevertheless calls `finalize()` with the original configuration, which reads global `cfg["record"]`. A channel configured with `keep_parts = true` loses its parts if the global setting is false. Its container, backfill, audio extraction and `on_finish` overrides are ignored too.

### 21. The recorder counts reconnect backoff as successful chat coverage
`clippa/record/chat.py:108`

After a subscribed socket drops, the thread waits out the reconnect delay before its `finally` block sets the span's end to the current time. The span therefore includes time when no socket existed. Finalization excludes that time from the history backfill, losing messages received during the wait.

### 22. End-of-stream playlist handling abandons pending segment retries
`clippa/record/recording.py:173`

An `ENDLIST` playlist contains segments 100–105. Downloading 101 fails, so the loop sets `retry_soon` and breaks with 102–105 still unprocessed. The unconditional `if endlist` then ends the video thread instead of retrying, losing the remaining tail despite `segment_retry_s` not having elapsed.

### 23. A quick broadcast restart loses its first 30 seconds
`clippa/record/hls.py:78`

After sequence 5000 ends at 12:00:00, a new broadcast starts at 12:00:05 with sequence 0. `have()` treats every lower sequence with a program time before 12:00:30 as already written. The watcher can recognize the new livestream ID and still discard those first 25 seconds because it does not reset the sequence state.

### 24. A failed initial recorder state save leaves a live channel permanently unrecorded
`clippa/record/recording.py:57`

`Watcher.tick()` installs the recording in `self.recs` before calling `start()`. `start()` sets its status to `recording` before saving. If that save fails during a transient NAS outage, no video or chat threads are started. Subsequent ticks see an active record with `ended = False` and do not start it again while the channel remains live.

### 25. The weekly issue selects the frame after the one chosen for the thumbnail
`clippa/weekly/gather.py:164`

Thumbnail frame numbers are one-based throughout `thumbs`. `faces_of()` indexes `frames[e["frame"]]` without subtracting one. With three candidates and frame 1 chosen, the weekly uses frame 2 with frame 1's face box. Choosing frame 3 raises `IndexError`, which is swallowed, dropping that person's frame entirely.

### 26. Weekly JSON state and backups are written outside the state-file helpers
`clippa/weekly/__init__.py:110`

`week.json`, `stats.json`, `issue.json` and the writer backup are written directly with `Path.write_text(json.dumps(...))`. A process interruption after truncation leaves a partial JSON file for the next render or another reader. This also directly violates the project's JSON-state rule.

### 27. Redrafting removes the active weekly issue before the replacement succeeds
`clippa/weekly/__init__.py:124`

`--draft` moves the existing `issue.json` to a backup before making the paid model call. A refusal or service failure leaves no active issue for `--render`. Two redrafts within the same minute also use the same backup filename, so the second can overwrite the first backup, including the original hand-edited issue.

### 28. A failed thumbnail batch leaves paid picks without rendered covers
`clippa/thumbs/stage.py:337`

If nine picks succeed and the tenth fails, all nine choices are saved but `run()` raises before rendering any JPEG. A subsequent `--missing` run excludes those nine assets because they already have state entries. It can finish successfully with nine videos still missing their thumbnails.

### 29. The cover editor writes stale fields over concurrent changes
`clippa/thumbs/editor.py:128`

The editor reads the complete entry, applies one change, and later overlays that complete stale entry onto the freshly locked state. If the worker selects a new frame while the reviewer edits only the subhead, the reviewer's save restores the previous frame, candidate list and other old fields. The lock protects the write, not the merge.

### 30. A cover save can silently discard edits made while saving
`clippa/web/js/panels.js:262`

Start saving a headline, then type a new subhead before the request finishes. The first request contains only the headline. Its response copies the now-current `CV.changes`, including the unsent subhead, into the client baseline and clears the changes. The editor shows the subhead as saved although it was never sent.

### 31. A late cover response can replace another item's editor
`clippa/web/js/panels.js:198`

Open cover A, close it while the frames are loading, and open cover B. The response for A does not check which editor is still open before assigning `CV` and rendering. If it arrives last, it replaces B's editor. The preview and save response handlers likewise use the current global `CV` rather than the cover that initiated the request.

### 32. Editing a band headline does not redraw the covers that display it
`clippa/thumbs/editor.py:132`

With two Enquirer covers A and B, A's `band_headline` is displayed on B. Editing only that field on A does not set `wide`, so the save re-renders A alone. B retains the old band headline, while A itself displays B's band.

### 33. The low-resolution renderer can permanently cache an obsolete cut
`clippa/warroom/lowres.py:77`

Start encoding a preview, then replace the source with a new retake while FFmpeg is reading the old file. The old encode finishes after the replacement, giving it a newer mtime than the new source. `lowres_ready()` now treats the obsolete video as current and serves it to reviewers on phones.

### 34. The review queue prefers an out-of-date preview over a newer cut
`clippa/warroom/data.py:44`

If a retake replaces the full cut before its preview is regenerated, `row_json()` still selects the preview merely because it exists. A reviewer can watch the old cut while deciding on the new revision. `compare_get()` already handles this situation by comparing the two mtimes, but the ordinary review path does not.

### 35. A successful upload can be recorded as failed because an optional follow-up failed
`clippa/youtube.py:850`

The video is marked uploaded before `finish()`, but an exception escaping a follow-up operation, such as a failed state write after captions succeeded, reaches the outer upload error handler. That handler writes `last_error`, counts the upload as failed and produces a failing run even though YouTube already has the video and the entry is uploaded.

### 36. One bad entry can starve all later uploads
`clippa/youtube.py:739`

With `max_per_run = 1`, the earliest due entry has a missing video file and the next one is valid. The list is truncated before any attempts. Every run retries only the missing file until its slot becomes missed, rather than moving on to the good video. A music-held entry consumes the same selection capacity without uploading anything.

### 37. Link backfill records links that were never actually added
`clippa/youtube.py:391`

A video with a 5,000-byte description needs a source link. `with_links()` appends it, then `clean(..., 5000)` removes the entire appended link. `note_links()` nevertheless records the full desired link. Future runs compare against that stored value and skip the video, so the missing link is never repaired.

### 38. Playlist backfill duplicates membership when the local cache is missing
`clippa/youtube.py:508`

A video is already in a playlist in Studio, but neither its schedule entry nor `youtube_playlists.json` records that fact. Backfill assumes an uncached playlist has no members. `add_to_playlist()` subsequently discovers the existing playlist by name and inserts the video again without checking its membership.

### 39. Playlist backfill disregards disabled playlist additions
`clippa/youtube.py:504`

`finish()` respects `add_to_playlist`, but `backfill_playlists()` iterates every metadata playlist without consulting that setting. Running `--playlists` on a show that explicitly disables playlist additions can still create playlists and populate them, using the global playlist privacy setting as well.

### 40. Retitle retries can consume quota reserved for uploads
`clippa/youtube.py:899`

With exactly 51 spare units, `retitle()` permits the operation. The initial snippet read costs one, and a failed update plus a successful retry costs another 100. `ytquota` counts both attempts, but `execute_with_retry()` does not recheck the spare budget. The operation spends 50 units reserved for uploads.

### 41. A card can be marked related before its Short has been uploaded
`clippa/youtube.py:281`

Pass the schedule key of a scheduled, not-yet-uploaded Short whose segment already has a video ID to `--related`. The explicit-reference path checks only the item's kind and the parent's ID. It records `related_video` despite there being no Short in Studio on which to set it. Once uploaded, the Short is excluded from the related-video reminders.

### 42. Private Studio and manual uploads are reported as public
`clippa/web/js/schedule.js:26`

`entryState()` treats an uploaded video's scheduled time passing as proof of publication. With `manual_publish = true`, YouTube receives no `publishAt` and the video remains private indefinitely until someone releases it. Studio attachments are also recorded with the current time regardless of their actual privacy. Both consequently appear public in the schedule, and `related_todo()` makes the same assumption about their availability as parent segments.

### 43. An attachment dry run can write review state and post Kitsu comments
`clippa/youtube.py:971`

`attach(..., dry_run=True)` calls `refresh_review()` before checking `dry_run`. That invokes `review.sync()` for published items. The ordinary uploader explicitly avoids that call in dry runs because it writes `review.json` and can post comments, but the attachment path does not.

### 44. Upload dry runs report captions and playlists that won't be added
`clippa/youtube.py:755`

A video has an SRT and a metadata playlist, but its show disables captions and playlist additions. The dry-run output still reports captions `yes` and names the playlist because it checks only metadata. The real `finish()` skips both. Conversely, the dry run omits a show-wide playlist when there is no individual playlist.

### 45. Valid non-ASCII YouTube titles are unnecessarily truncated
`clippa/youtube.py:118`

`clean()` interprets the 100-character title limit as 100 UTF-8 bytes. A 50-character Japanese title occupies approximately 150 bytes and is reduced to 33 characters despite being within the title limit. The same truncation occurs on retitles.

### 46. The tag budget can still exceed YouTube's limit
`clippa/youtube.py:144`

Forty distinct 11-character tags containing spaces pass the local `480` budget. YouTube counts the implicit quotation marks around multiword tags as well as separators, making the total 559 characters rather than the locally counted 480. The upload can consequently be rejected for invalid tags.

### 47. The YouTube download height cap has an unrestricted fallback
`clippa/ytvod.py:59`

With `fetch_max_height = 720`, a video whose only combined video/audio format is 1080p fails both height-constrained alternatives. The final `/b` alternative has no height constraint and downloads the 1080p video anyway.

### 48. An interrupted YouTube download can be mistaken for a complete source
`clippa/ytvod.py:55`

If yt-dlp or its remux step leaves `source.mp4` behind but returns an error, the first invocation raises. The next invocation returns that file immediately without checking its duration, completeness or whether the previous download succeeded. It can therefore send a partial source into the pipeline.

### 49. Concurrent chat fetches use the same temporary output file
`clippa/ytvod.py:104`

Two fetches of the same stream can both pass the initial existence check and download chat into independent temporary directories. They then both write `chat.tmp` in the stream directory. One can replace it while the other is writing or before the other replaces it, causing incomplete output or a `FileNotFoundError`.

### 50. Undo retries reapply successful inverses from a partially failed bulk undo
`clippa/warroom/review.py:145`

Undo a two-item bulk operation where restoring A succeeds and restoring B fails. The whole undo entry remains available because `undone` is false, with no per-item completion recorded. If A is edited again before the retry, retrying the undo restores A's old value again and destroys that intervening edit.

### 51. Simultaneous undo requests can both execute the same undo
`clippa/warroom/review.py:126`

Two requests can both read `undone = False` before either acquires the Kitsu-write lock. The second waits for the first, then performs the same inverse without rereading the undo entry. The completion flag is written outside that lock, allowing duplicate decisions and potentially reverting a newer edit.

### 52. A replan failure leaves successful bulk actions without an undo record
`clippa/warroom/review.py:233`

A bulk approval can successfully update all selected Kitsu items and then fail in `schedule.run()`. The exception prevents `remember()` from running. The request reports failure even though the approvals took effect, and the user cannot undo them from the war room. The slot-application path has the same ordering.

### 53. Next-slot planning treats refused items' slots as available
`clippa/warroom/review.py:274`

Select an already uploaded item and an approved unscheduled item together. The uploaded item is refused, but its key remains in `mine`. Its occupied slot is excluded from `taken`, so the planner can offer that slot to the other item. The subsequent bump calculation also excludes that key.

### 54. The queue reports dead workers as still running
`clippa/warroom/data.py:121`

For a worker whose `run.json` says `running` but whose heartbeat stopped yesterday, `running` correctly evaluates to false. The returned `run_status`, however, falls back to `run.get("status")`, which is still `"running"`. The pipeline widget continues counting the dead worker as processing.

### 55. Recorded streams with gaps get the wrong end time in the schedule
`clippa/warroom/data.py:109`

A recording starts at 10:00, ends at 12:00 and has a 20-minute interruption. Finalization stores a joined duration of 100 minutes and the actual wall-clock end in `recording.ended_at`. `stream_info()` ignores that end and calculates 11:40 from the joined duration, shortening the recording on the timeline and misrepresenting the interval before release.

### 56. The uploads panel marks missed slots as due
`clippa/warroom/data.py:335`

An ordinary scheduled item whose slot passed an hour ago satisfies the panel's `publish_at <= horizon` condition. The uploader instead puts it in `missed` and refuses to upload it. The panel also fails to give `asap` entries the priority and unconditional due status used by `upload_due()`.

### 57. Pin conflict warnings use the browser's timezone instead of the schedule's
`clippa/web/js/panels.js:93`

A reviewer in UTC enters 12:00 for a schedule in Los Angeles. `dayPin()` constructs a browser-local `Date` for the conflict check, but submits the literal 12:00 as Los Angeles time. The warnings check a time seven or eight hours earlier, so an existing 12:00 Los Angeles slot can be missed.

### 58. The weekly chatters count double-counts returning viewers
`clippa/weekly/gather.py:284`

If the same 100 people chat on each of two streams, each stream records 100 distinct users. `stats_of()` adds those counts and tells the writer there were 200 chatters for the week, even though there were only 100 distinct chatters.

### 59. Weekly top-emote rankings can omit the actual winner
`clippa/weekly/gather.py:104`

Each stream retains only its eight most common emotes before weekly aggregation. An emote used 90 times on each of ten streams, ninth on every stream, disappears entirely. If the eight higher-ranked emotes differ between streams, that omitted emote can be the week's most popular by a large margin.

### 60. The weekly word-frequency calculation uses inconsistent populations
`clippa/weekly/gather.py:301`

Word counts include pre-shows, but the duration used for `fuck_every_s` excludes them. One hour of live shows and one hour of pre-shows with 60 occurrences across the two produces a reported interval of 60 seconds instead of 120. A pre-show-only week reports zero seconds despite a nonzero count.

### 61. Weekly quote attribution ignores word order
`clippa/weekly/gather.py:144`

`said_by()` compares word counters instead of sequences. If Alice says “John called Mary” before Bob says “Mary called John”, the hook “Mary called John” scores a perfect match against Alice's earlier line. The later exact match cannot replace it because the comparison requires a strictly greater score. The writer receives the wrong speaker attribution.

### 62. Weekly cover cutouts remain stale after changing a pinned face
`clippa/weekly/faces.py:155`

The cutout cache key contains the person's name and the frame's filename stem only. Change the pinned face box or its `bottom` limit and rerender: the old cached PNG is returned without applying the new crop. Two different stream frames named `05_1.0.jpg` for the same person also collide.

### 63. An incomplete model draft is accepted and then crashes the weekly renderer
`clippa/weekly/draft.py:126`

A draft with only one article triggers `check_issue()`'s missing-article warning but is still returned and persisted. The writer pass or page 05 then indexes `articles[1]`, raising `IndexError`. Empty cover teaser or burst arrays similarly survive validation and fail later in `min()` or `max()`.

### 64. A weekly issue with zero-duration topics can divide by zero
`clippa/weekly/render.py:648`

A non-intro segment with a topic but no `duration_s` is gathered with duration zero. If all topics have zero screen time, the fallback cast is nonempty and `top` becomes zero. Page 08 then divides each topic's minutes by zero when computing the bar width.

### 65. A failed weekly rerender can leave a mixed issue that passes the completeness check
`clippa/weekly/render.py:792`

Start with ten existing pages, redraft the issue, and fail while rendering page 05. Pages 01–04 have been overwritten and pages 05–10 still belong to the old draft. `issue_pages()` checks only filenames and counts, so it accepts this mixed set as a complete issue.

### 66. Invalid weekly page arguments either crash or silently do nothing
`clippa/weekly/__init__.py:134`

`--write abc` raises a raw `ValueError` from `int()` instead of a one-line `ClipperError`. `--write 03,09` silently ignores the unsupported page, and `--only 99` renders nothing and returns success. A typo can therefore go unnoticed after an otherwise successful drafting run.

### 67. A cleaned-up candidate can be regenerated from the wrong time
`clippa/thumbs/stage.py:348`

The documented manual workflow lets a reviewer change `frame` in `thumbnails.json`. If the selected candidate file was cleaned up, the composition path recreates it using the entry's old `t`, not the selected frame's stored time. Changing frame 1 to frame 3 can consequently write frame 1's image under frame 3's filename.

### 68. Enquirer side teasers do not regenerate missing candidate frames
`clippa/thumbs/enquirer.py:184`

After cleaning up `thumbs/`, a compose-only run regenerates the current cover's frame, but `cover_context()` builds paths for other covers' side-teaser frames without recreating them. A cover with a side teaser from a later asset attempts to crop a nonexistent file before that asset has been processed.

### 69. Equal teaser minimum and starting font sizes crash composition
`clippa/thumbs/enquirer.py:310`

A valid layout override setting both `text_size` and `text_min` to 24 makes the `while size > text_min` loop execute zero times. `lines` and `f` are then uninitialized when the teaser text is drawn, raising `UnboundLocalError`.

### 70. The cover preview button fails when there are no edits
`clippa/warroom/covers.py:35`

The editor enables Preview immediately, including when `CV.changes` is empty. Clicking it sends `{changes: {}, preview: true}`. The server rejects the request with “nothing changed” before checking whether it is a preview.

### 71. Saving a cover removes the wrong preview file
`clippa/warroom/covers.py:43`

A preview is rendered to `thumbs/<key>/_preview.jpg`. After saving, the handler calls `with_name("_preview.jpg")` on the final asset JPEG, which points to `clips/_preview.jpg`, `segments/_preview.jpg` or `compilations/_preview.jpg` instead. The actual preview is left behind and an unrelated file at the other location is deleted if present.

### 72. Switching tools through the palette can invalidate the newly opened tool
`clippa/web/js/palette.js:107`

With a tool dialog open, use Ctrl+K to open Cast. `palRun()` closes the existing shared `#tool` dialog and immediately reopens it through `showCast()`. The queued close event from the previous dialog then runs Cast's unconditional close handler, increments `CASTWIN` and clears `CS`. The incoming Cast response is discarded as stale, leaving the new dialog stuck loading. Faces has the same unconditional cleanup pattern.

### 73. A failed cast-person addition leaves actions targeting the wrong person
`clippa/web/js/cast.js:102`

While viewing Alice, enter Bob as a new person and press Add. The code changes `CS.person` to Bob before the request succeeds. If the request fails, Alice's photos and editable aliases remain on screen, but subsequent Save, Find and photo actions send Bob as the person.

### 74. A failed chat-card request leaves its controls disabled
`clippa/web/chat.js:200`

Tap Yes or No while the server is temporarily unreachable. `tap()` disables both buttons and `post()` catches the error without restoring them. A later incremental poll can restore the card's open state, but `setCard()` only changes its classes and stamp. The user cannot retry until a full redraw or reload.

### 75. The latest chat response can be replaced by an older outstanding poll
`clippa/web/chat.js:152`

A poll starts before a send, and the send's response arrives first with a newer message ID and updated card state. When the older poll arrives, `apply()` unconditionally assigns its older `last`, card states and away status. A full response also clears the newer messages from the screen. Poll serialization does not cover concurrent POST responses.

### 76. The music editor does not refresh when an item becomes uploaded
`clippa/web/js/music.js:59`

Open an unuploaded item with music controls, then let the uploader finish without changing its music spans. `refreshMusic()` compares only the serialized music array, so it returns without rebuilding the section. The controls remain editable even though `musicSection()` would render an uploaded item as read-only.

### 77. Original audio can keep playing during a comparison
`clippa/web/js/music.js:111`

Play Original on a music span, then open Compare. `showCompare()` calls `stopMusic()`, but that function removes only the fixed-video time listener and invalidates outstanding requests. It never pauses the already playing `#mAudio` element. The original stream audio continues over the comparison videos.

### 78. The analytics month selector can omit the current month
`clippa/web/js/panels.js:294`

In a UTC+10 browser at 08:00 local time, `monthsBack()` sets the date to the local first of the month and then formats it with `toISOString()`. That instant is still the previous month in UTC. All four options shift back one month, and assigning the current report month to the selector selects no option.

### 79. The docked review pane loses its sticky positioning
`clippa/web/warroom.css:139`

The desktop dock rule sets a calculated `top` and then sets `inset: auto` in the same declaration block. The shorthand resets `top` to `auto`, so the sticky pane has no vertical inset and scrolls away with the queue instead of staying beneath the header.

### 80. The recorder's HLS parser mistakes a sequence header for a discontinuity
`clippa/record/hls.py:60`

`#EXT-X-DISCONTINUITY-SEQUENCE:4` matches the prefix test for `#EXT-X-DISCONTINUITY`. The first segment following the header is marked discontinuous even though the playlist contains no discontinuity before that segment. When that segment is new, the recorder unnecessarily opens another part.

### 81. Concurrent cookie exports can interfere with each other's atomic replacement
`clippa/ytdl.py:181`

Two export jobs targeting the same NAS file both write the same `<name>.tmp` path. One job can replace the temporary file while the other is still using it, causing the second replacement to fail or allowing the second writer to modify the file already installed by the first. The temporary filename is not unique per export.

### 82. Windows bootstrap fails when the user has no PATH variable
`deploy/bootstrap.ps1:26`

On a fresh Windows account with only a machine-level PATH, `GetEnvironmentVariable('Path', 'User')` returns `$null`. `Add-UserPath` calls `$user.TrimEnd(';')` on that null value. With `ErrorActionPreference = 'Stop'`, bootstrap terminates instead of adding the command directory.

### 83. Deployment settings use the first duplicate environment assignment instead of the effective one
`deploy/retire.sh:24`

An `env.local` containing an old `CLIPPA_DATA` line followed by its corrected value returns the old directory from `env_setting()` because it uses `grep -m1`. The NAS-copy helper explicitly recognizes that duplicate assignments occur and keeps the last one. Deployments using this helper can therefore select the wrong data directory.

## Risks

### 84. The prompt module imported by the thumbnail and weekly packages is absent from the index (not fully traced)
`clippa/thumbs/pick.py:23`

Both packages import `clippa.prompts`, but the supplied index contains neither `clippa/prompts.py` nor `clippa/prompts/__init__.py`. Unless the missing module is supplied or generated outside the indexed code, importing either package fails before any rendering starts.

### 85. Release-window calculations may permit publication before the actual recording embargo ends (not fully traced)
`clippa/record/finalize.py:174`

The recorder stores joined media duration separately from the actual wall-clock end of the recording. The war room already calculates the wrong end time for recordings with gaps. If `schedule.release_window()` also uses `started_at + duration_s` instead of `recording.ended_at`, a stream with a 20-minute gap becomes eligible 20 minutes early.

### 86. Review synchronization may race with war-room decisions (not fully traced)
`clippa/warroom/review.py:403`

`sync_all()` serializes synchronization requests with `SYNC_LOCK`, but its background `review.sync()` does not take the Kitsu-write `LOCK`. A sync that starts before a decision and finishes afterward can reinstall older review state unless `review.sync()` independently protects against that ordering.

### 87. The scheduled-task process finder may miss manually started workers using the new command name (not fully traced)
`deploy/common.ps1:119`

The process matcher requires the command line to contain the checkout's `clipper.exe`. Bootstrap installs both `clipper` and `clippa` launchers. A worker started through `clippa.exe` is not matched by that condition, so the install-time refusal to start alongside a manual worker depends on whether the worker itself enforces a shared single-instance lock.

### 88. The deep-audit dry run lacks the checkup wrapper's explicit dry-run environment protection (not fully traced)
`deploy/agent/audit.sh:75`

`checkup.sh` exports `CHECKUP_DRY=1`, which the command wrapper uses to refuse outbound alerts. `audit.sh` passes `--dry-run` to `agent-run` but does not export that variable. Whether the deep audit can still send an alert in a dry run depends on how `clippa.agent` propagates and enforces its dry-run flag.
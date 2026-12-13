# Part 3: 36 files

- clippa/receipts.py
- clippa/repairs.py
- clippa/retake.py
- clippa/review.py
- clippa/review_auto.py
- clippa/review_check.py
- clippa/rumble.py
- clippa/schedule.py
- clippa/scoring.py
- clippa/segments.py
- clippa/segscore.py
- clippa/serve.py
- clippa/services.py
- clippa/setup.py
- clippa/shorts.py
- clippa/signals.py
- clippa/songs.py
- clippa/speakers.py
- clippa/stages.py
- clippa/states.py
- clippa/status.py
- clippa/story.py
- clippa/story_edit.py
- clippa/streams.py
- clippa/swarm.py
- clippa/tighten.py
- clippa/tiktok.py
- clippa/timefmt.py
- clippa/timeline.py
- clippa/transcribe.py
- clippa/transcript.py
- clippa/twitch.py
- clippa/usage.py
- clippa/wiki.py
- clippa/worker.py
- clippa/xpost.py

### 1. Republishing a manually approved video leaves the replacement approved locally
`clippa/review_auto.py:122`

`republished()` returns before updating `review.json` unless the old approval was automatic. If an approved segment is re-cut and published without a subsequent sync, Kitsu is waiting for approval but `review.json` still approves it. A `schedule.run(..., sync_first=False)` can schedule the replacement using the old approval.

### 2. A compilation keeps its release slot after one of its segments is rejected
`clippa/schedule.py:543`

Suppose a separately reviewed compilation and its segments have future automatic slots. A reviewer then rejects one segment. The compilation remains an approved candidate, and `keep_earlier()` places it back in its old slot. `after_segments()` only examines compilations still in the queue, so it never checks the rejected segment. A fresh schedule would block that compilation.

### 3. Automatic approval can approve a cut whose preview Kitsu refused
`clippa/review_auto.py:247`

When a replacement preview exceeds the upload limit, `push_previews()` keeps the previous revision, sets `over_mtime` and calls `republished()`. The auto-approval verdict never checks `over_mtime`. With an old enough publication date, a qualifying score and clean checks, the item becomes due again even though Kitsu still shows the previous video.

### 4. Pruning can delete the source needed by a queued music retake
`clippa/streams.py:139`

An approved segment with a queued music change is removed from the schedule by `schedule.candidates()`. Prune sees an approved item without a schedule entry or a Kitsu Hold and considers it finished. On an old stream, the daily prune can delete `source.*` before `recut_music()` gets to re-cut it. Failed music retakes have the same problem.

### 5. X can publish an item that was just rejected or put on hold
`clippa/xpost.py:414`

The auto job chooses approved items, then `post()` loads a schedule snapshot and may spend time uploading earlier videos. If the reviewer rejects a later item and a replan moves it to `unscheduled`, `claim()` still finds it there and accepts the claim. It never rechecks approval, and `post()` sends the video from its earlier snapshot.

### 6. Reviewing a replacement cut can silently lose a newer publication
`clippa/review.py:864`

`fill_columns()` modifies the state snapshot returned by `push_previews()` and merges entire entries for every item in `todo`. If the worker reads revision 2, a retake publishes revision 3, and the worker then finishes filling columns, it writes revision 2's preview ID, video identity and other state back over revision 3. The merge protects unrelated keys, not concurrent changes to the same key.

### 7. A long review sync can delete an item another process just synced
`clippa/review.py:1218`

A whole-stream sync starts with a `review_state.json` containing only the fast-lane clips. The worker publishes the segments and another sync writes their decisions while the first sync is reading Kitsu. The first sync eventually takes the lock and restricts its output to its original `state`. The new segment decisions disappear, even if they were approvals or holds.

### 8. A stale scheduling pass can undo a newer hold or rejection
`clippa/schedule.py:359`

The schedule lock is acquired **after** reading the review decisions and building candidates. A slow pass can read an approval, pause, and resume after another pass has processed a Hold and removed the item. The slow pass reads the newer schedule under the lock but rebuilds it from its stale approved candidates, adding the held item back.

### 9. A failed story render can replace the good video with a partial file that the next run accepts
`clippa/story_edit.py:559`

`join()` passes the final segment path directly to ffmpeg with `-y`. A forced re-cut of an unchanged story that runs out of disk space can truncate the existing video and leave its old signature sidecar. The next ordinary cut sees the file and matching signature, sets `same = True`, and keeps the broken video. Individual rendered parts are also reused on existence alone after a failed encode.

### 10. A lost X post response can cause a duplicate public post
`clippa/xpost.py:468`

Only `requests.Timeout` during `POST /tweets` produces `unknown`. If X creates the tweet and the connection is reset before the response arrives, `requests.ConnectionError` reaches the outer handler and records `failed`. The next auto pass retries it, creating and billing a second post.

### 11. Weekly X threads have no protection against an ambiguous post result
`clippa/xpost.py:607`

If the first tweet of a weekly issue is accepted but its response times out, the exception tells the operator to run the command again. No post or unknown outcome is recorded, and the claim is removed in `finally`. Rerunning posts the same pages again, potentially as a second root tweet.

### 12. TikTok status crashes on drafts that lost their schedule slot
`clippa/tiktok.py:330`

`keep_platforms()` preserves a sent draft on an unscheduled row such as `{"key": "kick-1/v01_t20", "reason": "hold", "platforms": ...}`. That row has no `title`. `status()` indexes `e["title"]`, raising `KeyError`. The quiet status check in `--auto` also crashes when TikTok reports that such a draft was posted or failed, before saving the status updates.

### 13. TikTok can send the same draft twice and exceed its daily allowance
`clippa/tiktok.py:221`

`send()` calculates the available allowance and the to-do list from a single schedule snapshot. There is no claim before `upload_file()`. A hand send and an automatic send can both see the last available place and upload the same Short. Even one invocation with two references resolving to the same item sends it twice when there is room: saving the first result does not update the local entry.

### 14. X's stale posting claims are never retried automatically
`clippa/xpost.py:378`

A process killed after claiming a Short leaves `status="posting"`. After `CLAIM_S`, `active()` correctly stops counting that claim and `claim()` would accept another attempt. But `due()` excludes every existing X record except a retryable `failed` record. The Short is therefore permanently absent from `--auto`, even if the process died before sending any media.

### 15. A replacement story can inherit a completely different story cut's approval
`clippa/story_edit.py:517`

The story always uses the same segment video filename for a slug. Editing the parts and running `story cut --no-review` replaces that file and its segment state but leaves any existing approved `review.json` and schedule entry untouched. The scheduler can continue to offer the new video under the earlier approval, including with `publish = "asap"`.

### 16. The Short render cache ignores changes to bleeping and transcript words
`clippa/shorts.py:884`

Render an unbleeped Short, then enable bleeping or add a banned word without changing its window or layout. With tightening off, none of the bleep settings or the word timings enter `short_signature()`. The ordinary rerun skips the file. Correcting a caption in `words.jsonl` likewise leaves the old burned-in caption and audio in place.

### 17. Story parts can retain unbleeped audio after bleeping is enabled
`clippa/story_edit.py:551`

For a story without narration cards, the cut signature doesn't include the bleep settings at all. Even when a narration setting causes a rebuild, `part_file()` keys the encoded clips only by bounds, identifying text and loudness. Changing the bleep list can therefore reuse old unbleeped parts in a newly joined story.

### 18. A music retake can release a compilation without applying the requested fix
`clippa/retake.py:1581`

Suppose an unuploaded compilation contains a segment already uploaded to YouTube. The music change affects that segment. `_recut_comps()` skips the compilation because the segment's file wasn't re-cut. `run_queued()` nevertheless records the music change as applied and eventually published. `music_held()` then releases the compilation, although it still contains the old audio.

### 19. A music change on one item can leave other re-cut videos approved
`clippa/retake.py:1951`

`publish_retake()` publishes all the re-cut videos, but syncs only the item on which the music change was requested. For another affected item that was manually approved, `republished()` does not clear the approval in `review.json`. Once the retake's publish flag is cleared, a replan without sync can schedule that new cut without another approval.

### 20. A worker that loses its lock can still start a stage
`clippa/worker.py:357`

The worker checks `run.lost` at the top of the loop, then does more work before `run.save()`. If another worker takes over in between, `save()` returns `False` and sets `lost`, but its caller ignores the result and proceeds to `subprocess.call()`. Both workers can now run a paid scoring or transcription stage and write the same outputs.

### 21. A second audio extraction can corrupt the first extraction's installed WAV
`clippa/transcribe.py:244`

`extract_audio()` always uses `audio.tmp.wav`. Two invocations that find no usable WAV can both open it with ffmpeg `-y`. On a filesystem permitting both writes, one invocation can rename that file to `audio.wav` while the other still writes to the same file. The second replace then fails, and the first invocation has already installed and stamped audio that was still being modified.

### 22. Receipts state bypasses jsonstate and concurrent commands can lose an upload record
`clippa/receipts.py:85`

`save()` uses a shared `receipts.tmp` and replaces the whole JSON without locking or merging. For example, `script` loads the edit, an upload finishes and saves its YouTube ID, and then `script` finishes its model call and saves its older copy. The ID is gone, so the next upload no longer refuses a duplicate. Concurrent writes can also collide on the same temporary filename.

### 23. A failed Pass B is recorded as a completed scoring stage
`clippa/scoring.py:529`

When the model refuses Pass B, `run_pass_b()` returns a dictionary with `status="refused"` and no selections. `_finish()` turns that into an empty picks list, writes `candidates.json`, and deletes the paid Pass A checkpoint. The worker treats the stage as successful, and a normal score retry is refused because the completion marker exists.

### 24. Scoring resumes stale Pass A results after the candidate windows change
`clippa/scoring.py:493`

After a Pass B failure, rerun signals so `w01` now covers a different moment and `w02` is new. As long as the rendered prompt hash matches, scoring reuses successful results from the old checkpoint, retries only old errors, and never scores the new window. `_finish()` then writes the **new** `windows_sha` beside the **old** Pass A results.

### 25. Positional pick IDs can make a retake modify the wrong clip after rescoring
`clippa/retake.py:290`

Scoring deliberately retires numbers when a positional ID moves, so an old `c01_t03` and a new `c09_t03` can refer to different moments. The old review item still has `id="t03"`. `window()` and `trim_pick()` look up only that ID in the current candidates, not the numbered pick. Retaking the old review item therefore changes the new candidate's cut.

### 26. A Short can change the wrong horizontal clip's cover after rescoring
`clippa/retake.py:509`

`clip_of()` returns the first horizontal review item with the Short's candidate ID. With an older `c01_t03` and a newer `c09_t03` both in review, `v09_t03` can select `c01_t03`. Its cover edits and the uploaded-cover guard are then applied to the wrong clip.

### 27. An Undo can restore video and layout edits even after the item went up
`clippa/retake.py:704`

An Undo queued before upload can contain `cut_restore`, `layout_restore` and a title change. If the item uploads before the Undo runs, `settle_plan()` strips `trim` and `layout` but leaves the restore fields. The remaining title edit makes the revised plan applicable. After confirmation, `apply()` still restores the old video or Short layout despite saying that only the title can change.

### 28. An old Apply button can approve a revised plan
`clippa/retake.py:1835`

When an item or its parent clip uploads while a plan is waiting, `run_answered()` changes the plan and requests confirmation again. It does not change the comment ID or the number of `talk` entries, which are the only inputs to `plan_tag()`. The previous Discord button still passes the tag check and can approve the revised plan without the reviewer seeing it.

### 29. A failed replan makes the rejected old plan applicable again
`clippa/retake.py:1812`

A reviewer chooses Change it and asks for a different trim. If the model call or settling fails, the entry goes back to `proposed` with its previous `plan` and `words` intact. `answer(..., "apply")` accepts those edits, so the reviewer can end up applying the very plan they asked to correct.

### 30. A failed trim changes the authoritative cut points before rendering succeeds
`clippa/retake.py:881`

`trim_pick()` updates `candidates.json` before calling `cut_picks()`. Similarly, segment trims change `segments.json`, and Short trims install a window override first. If encoding fails, the retake is recorded as an error but the new points remain. A subsequent request for the same trim can be dismissed as a no-op because `window()` already reports the requested points, even though the video still contains the old cut.

### 31. Retrying publication after a Discord failure can undo a reviewer's approval
`clippa/retake.py:1943`

A retake can successfully publish a new Kitsu revision and sync it, then fail posting the Discord card. Its entry stays `publish="pending"`. If a person approves that revision before `finish_pending()` retries, the retry finds an unchanged video and unchanged revision number, so `_comment()` explicitly sets the task back to `wfa`. It discards the intervening approval.

### 32. Pruning can remove the only copy needed by a scheduled compilation
`clippa/streams.py:130`

Prune checks schedule entries only while iterating `review_state.json`. A compilation that inherits its segments' approvals has a schedule entry but no review-state row. If every segment is already uploaded or rejected, the stream passes the check even while that compilation is scheduled and not uploaded. Its source and audio are removed despite the documented pending-upload exclusion.

### 33. Prune uses a stale schedule for the entire deletion run
`clippa/streams.py:277`

`prune()` loads the schedule once before enumerating streams. While it is processing earlier streams, a reviewer can pin a previously unscheduled approved segment and the scheduler can place it. The later `check()` rereads the stream's decisions but receives the original schedule snapshot, so prune can still delete that stream's source.

### 34. A remux can silently discard additional audio streams
`clippa/timeline.py:335`

The remux command uses `-c copy` without explicit stream mapping. FFmpeg's automatic selection keeps one audio stream, not every audio track. A jumping MPEG-TS recording with two audio tracks can lose the second track while passing the duration, packet-order and 90% size checks, particularly when video accounts for most of the bytes. The remux then replaces the original.

### 35. A speechless recording crashes segment generation
`clippa/segments.py:130`

`transcribe.write()` legitimately writes an empty `words.jsonl` when there are no recognized words. `split()` indexes `words[-1]` to build the transcript, raising `IndexError` before the model call. The dry-run estimate has the same assumption.

### 36. Missing MLX word probabilities crash transcript writing
`clippa/transcribe.py:627`

`transcribe_mlx()` always creates a `score` key using `w.get("probability")`. A word without a probability therefore has `score=None`. `write()` checks only whether the key exists and executes `round(None, 3)`, raising `TypeError` after writing `transcript.json` but before writing the completion marker.

### 37. A compilation removed from segments.json can crash the entire scheduler
`clippa/schedule.py:592`

An approved compilation can remain in `review.json` after a filter change removes it from `segments.json`. The initial review loop adds it to `items`, but the later compilation loop never assigns `segment_keys`. When that item needs a slot, `after_segments()` raises `KeyError: 'segment_keys'`, stopping scheduling for every stream.

### 38. A new pin can collide with an existing automatic release
`clippa/schedule.py:543`

Suppose A has an automatic slot tomorrow at 15:00 and B is newly pinned to 15:00. Pins are placed first. `keep_earlier()` subsequently restores A to the same time without checking `p.taken` or `fits()`. Both releases stay scheduled together, even with a positive minimum gap or a daily cap of one.

### 39. Clearing a pin does not remove its off-grid slot, even with `--reshuffle`
`clippa/schedule.py:539`

Pin a clip to 03:17, a time absent from the configured slots, then clear Publish at. On the next plan, the old entry's source is still `pinned`, so it bypasses the reshuffle condition. The old time is retained and merely relabelled `auto`, rather than placing the clip into an automatic slot.

### 40. Future pins bypass both the Kick-first window and the upload lead time
`clippa/schedule.py:497`

A recording ends at 12:00 with `kick_first_hours=2`. Pinning it to 12:05 at 12:01 places it there immediately, even though its `earliest` is 14:00. `place_pinned()` also never receives the YouTube minimum lead interval that `plan()` applies to automatic slots.

### 41. An empty slot list crashes scheduling even for items without pins
`clippa/schedule.py:489`

With `clip_times=[]`, an approved clip reaches `place_pinned()` and indexes `[0]` before checking whether Publish at is populated. Instead of leaving the clip without an automatic slot, the scheduler raises `IndexError`, including when the item has an explicit date and time.

### 42. Automatic scheduling can ignore a configured future start date
`clippa/schedule.py:450`

Set `schedule.start` to next Monday and enable `stale_days`. The slot search starts at `min(start, now.date())`, so it can assign releases today or tomorrow. A configured future start is also bypassed when a priority item causes a jump.

### 43. An old configured start date can exhaust the whole scheduling horizon
`clippa/schedule.py:450`

With a fixed start of January 1 and `horizon_days=14`, a run on February 1 generates slots only for January 1–14. Every slot is already past, and all new approved items are left unscheduled. The planning horizon never advances with the current date.

### 44. An uploaded item can appear in both scheduled and unscheduled state
`clippa/schedule.py:462`

With backfill disabled, an uploaded item subsequently put on hold is added to `skipped` by `candidates()` and restored to `entries` by `keep_uploaded()`. Nothing removes the duplicate skipped row. `rumble.save_platform()` writes platform records to both rows, and the TikTok and X daily-count functions subsequently count the same post twice.

### 45. A compilation can be scheduled before a segment that still has a future release opportunity
`clippa/schedule.py:589`

`after_segments()` treats every remaining segment with an expiry as permanently dropped. With a two-day planning horizon and a seven-day stale window, a segment whose first available slot is on day three is still current. Nevertheless, its compilation can be placed on day one, and a later replan can schedule the segment after it.

### 46. An expired segment can block an explicitly pinned compilation indefinitely
`clippa/schedule.py:589`

An already-expired segment is removed from its queue by `queues()`. It is neither placed nor in `let_go`, which only includes over-budget items and expiring segments **still in the queue**. A compilation with an elapsed pin, which should take the next free slot and is exempt from staleness, is consequently blocked with “a segment has no slot yet.”

### 47. The scheduler's Kitsu memo can leave a removed slot displayed forever
`clippa/schedule.py:713`

A sync reads a blank Scheduled column. A push writes Friday 15:00 and remembers `over=""`. Someone clears that column in Kitsu, and a fresh sync again reads `""`. `needs_push()` mistakes this new blank for the old pre-push snapshot, assumes Friday 15:00 is still displayed, and skips the correction on every ordinary run.

### 48. The scheduler can treat a bad score on a rejected item as a fatal error
`clippa/schedule.py:204`

The candidate dictionary calls `float(score)` before testing the review decision. A nonnumeric Score value such as `"N/A"` on a rejected clip raises `ValueError` and prevents any stream from being scheduled. The module already has a tolerant `number()` helper but uses it only for the backfill score.

### 49. Overlapping auto-approval passes can approve the same item twice
`clippa/review_auto.py:428`

Two processes can both compute a `due` verdict before either takes `auto.json`'s lock. The first approves and records `approved_at`. The second checks only `out` under the lock, not `approved_at` or whether its verdict is still current. It sends another approval and replaces the approval timestamp.

### 50. Auto-approval trusts old clean checks when the current item was not checked
`clippa/review_auto.py:404`

An item has an old clean `checks.json` entry but its video has since been deleted, or its kind has been removed from `review.include`. `review_check.run()` omits it because `review.items()` cannot select it. `approve_due()` ignores the returned keys and recomputes the verdict using the old clean record. It can approve an item that the mandatory fresh check never examined.

### 51. A person's Kitsu edit is forgotten while Clippa's automatic hold is active
`clippa/review_auto.py:242`

A Short is held automatically for outside voices. A reviewer edits its title directly in Kitsu. `verdict()` returns the automatic-hold verdict before testing `r["edited"]`, so `_remember()` records no permanent opt-out. If the title is later restored and a re-cut lifts the hold, the item can approve itself despite the intervening human edit.

### 52. Compilations cannot qualify for their configured automatic score floor
`clippa/review.py:303`

Compilation review items populate Topic but never Score. `review_auto.score_of()` reads only the review fields or their saved proposals, not the compilation ranking computed by the scheduler. Thus a newly published compilation with a positive `auto_min_compilation` has “no score” and never becomes eligible without an external score being supplied.

### 53. A removed segment score remains available for automatic approval
`clippa/review.py:259`

`segscore.score_stream()` deliberately removes `score` when a rescore leaves a segment out. `review.items()` then falls back to the older cut sidecar's score. Even without a sidecar score, the field is omitted rather than cleared in Kitsu. A former score of 9 can therefore survive a rescore that explicitly left the segment unscored.

### 54. A reviewer-edited metadata column can become Clippa-owned again
`clippa/review.py:831`

Clippa proposes title A. A person changes it to B. A later metadata run independently proposes B, so no Kitsu write is needed, but `proposals_to_keep()` records B as Clippa's proposal anyway. When the next draft proposes C, `columns_to_fill()` overwrites the person's B. Only Hold receives the ownership protection needed to avoid this sequence.

### 55. Updating a clip's draft can check the previous title and publish the new one
`clippa/review_check.py:962`

The last sync contains Clippa's own title A, not a reviewer edit. A metadata rerun changes the draft to B. `as_edited()` overlays every nonempty synced field, including unchanged proposals, and checks A. `fill_columns()` then correctly updates the actual Kitsu title to B. The saved check result and Checks column describe the wrong title.

### 56. Compilation subject checks inspect footage that isn't in the compilation
`clippa/review_check.py:466`

A compilation retains a segment's old 100–200 second range via `parts_override`, while the standalone segment is later trimmed to 130–180. `item_spans()` reads the current segment row instead of the compilation's rendered `parts`. References made at 110 seconds are missed, and references present only in a later extension of the standalone segment can incorrectly satisfy the compilation check.

### 57. Failed check batches can save clean results without checking music
`clippa/review_check.py:886`

A batch first checks a segment that contains an uncleared song, then encounters a Short requiring unavailable OpenCV. The exception path persists the segment's fresh signed results and raises before `_with_music()` runs. `review.add_checks()` trusts those saved results, so the segment is displayed as clean despite the music finding.

### 58. Concurrent checks can replace a newer finding with an older clean result
`clippa/review_check.py:801`

The merge compares second-resolution timestamps using `<= started`. Two checks that start within the same second can read different file versions. If the newer check saves a finding in that second and the older check finishes later, the older check is allowed to overwrite it. More generally, the recorded completion time does not establish which run read the newer inputs.

### 59. A changed Short window can retain the old model-selected layout
`clippa/shorts.py:487`

A Short originally has one model-selected `cams` scene. A retake moves its window to a different scene. `choose_layout()` returns the previous layout whenever its name is still valid and `again` is false, without requiring `same_window`. Only multi-scene results get the window check. The changed Short is rendered with the old crop instead of being labelled again.

### 60. A Short below the configured minimum length is still rendered
`clippa/shorts.py:889`

For a 12-second pick with `min_s=30` and no other transcript lines available within its topic, `grow_window()` cannot reach the minimum. The stage prints a warning and proceeds to render and save the 12-second Short. Retake snapping likewise accepts a grown window still under `min_s` as long as it is at least three seconds.

### 61. The Short cache ignores several encoder and audio settings
`clippa/shorts.py:502`

Changing `crf`, `cut_crf`, the input cut codec, fade durations, `true_peak` or `lra` does not change `short_signature()`. With tightening disabled, changing FPS also leaves it unchanged. A normal rerun reports the old video unchanged rather than applying the new render settings.

### 62. Short metadata and outside-voice holds can remain stale after a rerun
`clippa/shorts.py:887`

The cache hit skips both `write_draft()` and the calculation of `source_audio_s`. For example, render Shorts before naming speakers, then name the speakers and run Shorts again. With unchanged picture and window, the old sidecar still has no outside-voice measurement, so `review.source_hold()` cannot apply the configured hold. Updated clip descriptions and hashtags are likewise not copied into unchanged Shorts.

### 63. Without the fast lane, Shorts are drafted before their clip metadata exists
`clippa/stages.py:104`

With the fast lane off, `order()` moves Shorts immediately after `cut`, ahead of `meta`. On a first run, `shorts.write_draft()` therefore takes its fallback title and reason rather than the promised clip upload draft. The Shorts stage is not run again after metadata generation, and its cache prevents later ordinary reruns from refreshing those drafts.

### 64. A fast-lane Short re-rendered after face detection can miss review
`clippa/worker.py:337`

A stream has picks but no qualifying long segments or compilations. Its Shorts go to review in the fast lane. The slow lane finds faces and re-renders a Short with a different crop. Its subsequent slow review stage is skipped because `cut_before("review")` checks only segments and compilations in fast-lane mode. The disk now has a different Short from the one in Kitsu.

### 65. `--layout` can fail to persist a manual layout choice
`clippa/shorts.py:887`

A model-picked Short currently uses `watch`. Running `shorts --layout watch` selects the same picture but changes how the choice should be owned. The identical signature causes an early `continue`, leaving `layout_by="model"`. A later `--rescene` is then free to replace the explicitly chosen layout.

### 66. Removing a layout can crash rendering of a saved multi-scene Short
`clippa/shorts.py:489`

A saved multi-scene Short contains `[[0, 20, "cams"], [20, 50, "watch"]]`. Remove `watch` from the show's layouts and rerun normally. The saved scenes are returned without validating their names. Looking up `layouts["watch"]` in the signature or render path raises `KeyError` instead of detecting the scenes again.

### 67. Unevenly divisible panel heights reject otherwise valid layouts
`clippa/shorts.py:204`

With an output height of 1920, one fixed 501-pixel panel and two free panels, floor division assigns the free panels 709 pixels each. The sum is 1919, so `panel_heights()` raises before reaching the logic that assigns the remainder to the last panel. The documented sharing of the remaining height fails.

### 68. Short captions can continue in the previous scene's position
`clippa/shorts.py:568`

A word ends at 9.95 seconds, the layout changes at 10 seconds, and the next word starts at 11 seconds. The last caption event ends at 10.20 because `g_end` is limited by the next word but not the scene boundary. It remains visible in the previous layout's caption position over the new scene.

### 69. Retake duration summaries ignore pauses already removed from Shorts
`clippa/retake.py:668`

A Short spans 100–160 seconds with 12 seconds of tightened pauses. It actually runs 48 seconds. `trim_lengths()` returns the raw 60-second span for every Short, so the confirmation text says “instead of 1:00,” and `summary_agrees()` validates against that wrong duration as well.

### 70. Retake previews can show footage beyond the proposed trim
`clippa/retake.py:789`

For a proposed cut of 2–6 seconds and `preview_s=10`, the after-end preview starts at zero and FFmpeg reads ten seconds. It shows four seconds after the proposed end. The after-start preview can similarly extend beyond the end of a short proposed cut.

### 71. Handled legacy retake notes suppress unrelated items
`clippa/retake.py:80`

For older `review.json` entries without Kitsu comment IDs, `note_id()` hashes only the text. `pending()` collects handled IDs across the entire stream. Once `c01` has handled “start 5 seconds earlier,” an identical note on `c02` is considered handled too, although it concerns a different video.

### 72. Explicit retake runs can apply an already-handled note
`clippa/retake.py:2183`

The explicit-item path reads the current comment without checking its decision or whether its ID is already in `retakes.json`. If the original note is still visible in Kitsu while a proposal is waiting, a second explicit run treats that same original note as a new reply and replans it. With confirmation disabled, an already-applied relative trim can be applied again.

### 73. Retake dry runs can change Kitsu and local review state
`clippa/retake.py:2190`

With `dry_run=True` and the default `sync=True`, the command still calls `review.sync()` before planning. A pending thumbnail-text edit causes `apply_thumbnail_text()` to re-render and attach thumbnails, possibly write a corrected column or a comment in Kitsu, and update the JSON state. The dry run is not read-only.

### 74. Starting two retakes before the first child launches defeats serve's one-runner check
`clippa/serve.py:329`

`start_retake()` calls `create_task()` without marking the job running. `running()` checks only `self.procs`, which is populated after awaiting subprocess creation. Two requests arriving in that interval start two children rather than queueing one repeat. One can fail on the retake lock, and the children can overwrite each other's process and job status.

### 75. A stopped worker stage can be retried as a passing network error
`clippa/repairs.py:81`

`serve.signal_name()` explicitly recognizes exit 143 as a handled SIGTERM, but `worker.exit_text(143)` produces `exited 143`. `KILLED_RX` recognizes only negative exits. An exhausted `transcribe exited 143: ... timed out ...` run can therefore be given another paid attempt by checkup despite the rule against retrying signal-stopped stages.

### 76. The repair cap is checked outside the ledger update lock
`clippa/repairs.py:258`

Two overlapping `checkup --fix` runs can read the same ledger with one attempt left. Both pass `tries()` and invoke their repair before either appends the attempt. For a failing temporary-file deletion, both actions run and both attempts are recorded, exceeding `max_repairs`. The same separation also allows duplicate daily would-fix records.

### 77. A retry can be granted for a different failure than the one planned
`clippa/repairs.py:100`

Checkup plans a retry for an old connection timeout. Before `_give_back()` acquires the worker lock, a manual run fails again, this time killed by a signal or with a permanent error. `_give_back()` rechecks status and attempts but not the error or failure time, so it grants the retry immediately for the new, ineligible failure.

### 78. Repair history truncation can reset a still-active seven-day cap
`clippa/repairs.py:281`

The cap looks back seven days, but the ledger keeps only 1,000 entries including would-fix notices. With enough distinct findings in that period, the earliest real repairs fall out of the ledger. Their finding keys can then receive more attempts before seven days have elapsed.

### 79. Repeated scoring retries repay successfully retried Pass A windows
`clippa/scoring.py:502`

A saved checkpoint has three errored windows. The next run successfully scores all three, but Pass B fails again. The newly successful results are never written back to the checkpoint on the resume path. Every subsequent retry pays for those same three windows again.

### 80. A resumed scoring run drops earlier paid work from its recorded cost
`clippa/scoring.py:554`

The checkpoint saves `cost_usd` for the original Pass A work, but the resume path never reads it. If the first attempt spent $5 scoring windows and the retry spends $0.20 on Pass B, the finished `candidates.json` reports only $0.20.

### 81. Cached summary and scan results survive transcript replacement
`clippa/scoring.py:179`

`stream_summary()` accepts any existing file for the prompt version. The scan cache checks only the rendered scan prompt, not the transcript. After correcting or retranscribing a stream, even a forced score can rank fresh clip candidates against an old summary and discover transcript windows from speech no longer present.

### 82. Pass B does not enforce the configured maximum number of picks
`clippa/scoring.py:405`

If `max_picks=3` and the model returns five distinct valid kept IDs, the validation drops neither duplicates nor unknown IDs and retains all five. There is no count limit in the response schema or the returned picks list. The cut and Shorts stages receive more picks than the configured cap.

### 83. Segment rescoring can reuse scores from a different set of segments
`clippa/segscore.py:171`

Score `s01`, `s02` and `s03` together. Then change the filters so only `s01` and `s02` are cut. The stored asked IDs no longer match, but `all("score" in s for s in segs)` is true, so automatic scoring skips the call. The two remaining segments retain their scores from the previous comparison set despite the documented rescore on a changed cut set.

### 84. Different compilation topics can resolve to the same file and review key
`clippa/segments.py:173`

Topics `"C++"` and `"C#"` both slugify to `c`. If both have enough cut segments, `compilations()` creates two records naming `c.mp4`. The scheduler also keys both as `comp-c`, so the two compilations cannot be stored, reviewed or scheduled independently. The same collision occurs for topics sharing the first 50 slug characters.

### 85. Segment regeneration can lose a concurrent retake's cut points and overrides
`clippa/segments.py:253`

A scoring-enabled segment rerun reads `segments.json`, then waits for its model call. During that call a retake updates a segment and installs `parts_override` for its compilations under `jsonstate.update()`. The rerun finally writes its entire earlier snapshot, silently reverting both edits while the re-cut files remain on disk.

### 86. A refused receipts search replaces the active edit with an empty one
`clippa/receipts.py:170`

When `json_call()` returns `None`, `find()` treats that refusal as zero stories. It moves the previous, potentially hand-edited `receipts.json` to a backup and writes an empty edit as the current file, reporting success instead of raising an error. The script path correctly distinguishes a refusal.

### 87. A weak archive hit can suppress a strong hit needed by another story
`clippa/receipts.py:183`

The deduplication key is added before checking fit, locating the quote or applying `per_story`. With `maybe=false`, a weak hit in story one consumes the archive moment without using it. A strong, verified hit for the same moment in story two is skipped entirely, potentially leaving the second story with no usable receipt.

### 88. Receipt source links do not follow manual trims
`clippa/receipts.py:192`

`find()` stores the timestamped source link once. If the reviewer changes the start from 20 to 120 seconds, `cut()` downloads the new section but `describe()` still uses the link pointing at approximately 23 seconds. The uploaded description directs viewers to the wrong moment.

### 89. Receipt uploads ignore description edits made after cutting
`clippa/receipts.py:555`

After a cut, change the editable `description` in `receipts.json` and invoke upload. The title is taken from the current JSON, but the description is read entirely from the earlier `description.txt`. The old description is uploaded without warning.

### 90. Receipt metadata can contain the forbidden word “hosts”
`clippa/receipts.py:213`

A generated story named `"The hosts respond"` is copied directly into the default video title. `describe()` also copies generated story text into the description. Neither path checks the project's forbidden wording, so the generated receipts metadata violates the rule before upload.

### 91. Other generated upload metadata also accepts “hosts” without enforcement
`clippa/segments.py:173`

A compilation response with `title="The hosts react"` or a description containing that word is saved verbatim. The same applies to Pass B titles, story-edit titles and descriptions, retake metadata and thumbnail words. The review text check only reports a finding; it does not prevent those generated values from being stored as upload drafts.

### 92. Receipt text containing a percent sign can disappear from the rendered video
`clippa/receipts.py:266`

The shared `drawtext()` filter uses FFmpeg's default text expansion. A lower third such as `"A 50% increase"` contains a literal percent sign, which drawtext interprets as expansion syntax and reports as a stray `%`. The affected text can render blank. Story cards and story lower thirds use the same helper.

### 93. Story edits store machine-specific source paths that fail on another NAS client
`clippa/story_edit.py:200`

Planning on Windows stores each part's `dir` as a string such as a Windows share path. Cutting that story on the Linux hub constructs `Path(p["dir"])` directly for the words and, for linked streams, the source video. It never resolves the item through the current machine's archive or streams root, so a valid shared edit fails on the other machine.

### 94. A forced story cut does not force metadata or thumbnail regeneration
`clippa/story_edit.py:607`

`force=True` re-encodes parts and the final video, but the metadata and thumbnail stages still compare their saved signatures without considering `force`. If the edit's text and signature are unchanged, metadata runs with `missing=True` and thumbnails with `force=False, missing=True`, contrary to the documented `--force` behavior.

### 95. An unchanged story can demand a rendered part that was never created
`clippa/story_edit.py:565`

For a story without narration cards, `signature()` omits part IDs, while `part_file()` includes them. Rename `P01` to `P02` in a valid hand edit without changing the source, bounds or text. The final video is considered unchanged, but the duration and caption pass tries to read the nonexistent `P02_...mp4` render.

### 96. Story trims can leave narration for a removed clip
`clippa/story_edit.py:673`

Trim the end just two seconds into a part that follows its own lead-in card. The lead-in overlaps the retained range and stays in the edit, while the part is marked unused because fewer than three seconds remain. `sequence()` later omits that part's lead-in too, so the actual cut loses the whole retained card that the proposed trim said would stay.

### 97. Story source exclusions are lost when a source temporarily drops out of the dossier
`clippa/story.py:587`

A reviewer marks a source struck. A swarm rerun pushes it below `dossier_sources`, so the next dossier contains no row for it. The following rerun reconstructs `struck` only from that latest dossier. If the source returns to the top results, the exclusion is gone and its moments are eligible for the video again.

### 98. Story generation carries on after the swarm explicitly reports a spending limit
`clippa/story.py:735`

`swarm.run()` returns a nonempty `limit` when an OpenRouter limit interrupts worker searches. `story.run()` ignores that result and continues into triage, ingest and finding using the partial trail. `done("swarm")` subsequently treats the recorded run as completion, so an ordinary resume does not finish the interrupted search.

### 99. A failed story rerun can leave an older dossier looking complete
`clippa/story.py:713`

Start with a completed story and rerun `--from find`. The new search writes a new `moments.json`, but dossier generation fails. The old `dossier.json` remains. `done()` checks only that each file exists, so the next ordinary run reports every step done. `story_edit.plan()` can then combine new moment IDs with an old timeline and citations.

### 100. A swarm finding can lose the information required to ingest its video
`clippa/swarm.py:332`

A web search finds a Kick VOD first, storing its URL and title. Later the Kick listing finds the same VOD with its `id` and `m3u8`. `merge()` adds the task ID and possibly improves relevance, but never copies the richer video fields. `story.as_item()` rejects the merged finding for lacking the ID and playlist, so a successfully discovered video is omitted from triage.

### 101. The swarm's date window does not apply to all dated sources
`clippa/swarm.py:285`

The YouTube, Kick and Odysee tools apply `in_window()`, but Reddit, web search and `our_streams` return their results directly. A dated web result from 2022 can therefore enter a story restricted to 2026. A linked old stream is especially problematic because the story's own index is searched without a date filter.

### 102. Rumble Undo is reversed by the next preparation run
`clippa/rumble.py:264`

Suppose `review.json` already contains `Rumble="uploaded"` and a URL. `mark_done(..., undo=True)` clears the schedule record and updates Kitsu but leaves the cached review fields unchanged. A subsequent `rumble.run()` before another review sync sees those old fields in `done_in_kitsu()` and marks the item uploaded again.

### 103. Rumble preparation can overwrite a concurrent uploaded mark
`clippa/rumble.py:305`

`run()` takes its snapshot before copying potentially large videos. While it copies, another process can mark an item uploaded. The later `save_platform()` rereads the schedule under lock but replaces that platform's complete record with the earlier preparation's `ready` record. The uploaded status and URL are lost.

### 104. Rumble's guaranteed credit can be truncated out of the description
`clippa/rumble.py:116`

If an edited description already reaches `max_description_chars`, the missing credit is appended after it. The final `youtube.clean(desc, max_description_chars)` cuts the text at the limit, eliminating the newly appended credit. There is no space reserved for it.

### 105. The X post-length check uses the wrong unit for Shorts
`clippa/xpost.py:246`

`post_text()` truncates by Python character count. X counts most emoji and CJK characters twice, as this same module's `x_len()` recognizes for weekly posts. A caption of 150 CJK characters fits a configured limit of 280 according to `post_text()` but weighs 300 on X. The Short is sent with an over-limit caption and fails.

### 106. A custom X credit is silently omitted when there are no mentions
`clippa/xpost.py:285`

With `credit="Footage: {show}"` and an empty `mentions` list, `text_for()` sets the credit to an empty string instead of formatting the configured text. No mention is needed for that template, but the configured attribution disappears.

### 107. An unnamed song can be mistaken for another song from the same label
`clippa/songs.py:57`

`name()` uses the label before the reference ID for unnamed songs. Two unrelated publisher claims with no usable title and the same label consequently have identical names. `Library.identify()` deduplicates by that name and discards one match. Allowing the retained reference can then clear the whole stretch despite the other reference not being allowed.

### 108. Concurrent song-learning runs can learn the same claim twice
`clippa/songs.py:157`

Each `learn()` invocation snapshots the known claim IDs before extraction. Two runs can both find a claim absent and extract it. `add()` locks ID allocation but never rechecks the claim ID inside that lock, so both references are committed with different IDs for the same claim.

### 109. Concurrent voice enrollments overwrite one another
`clippa/speakers.py:137`

Two streams of the same show enroll different speakers at the same time. Both load the same voice bank, add their own embedding, and write the entire bank. The last writer discards the other enrollment. Atomic JSON replacement alone does not protect this read-modify-write sequence.

### 110. Re-diarizing can apply hand-assigned names to different people
`clippa/speakers.py:98`

A previous diarization labels Andy `SPEAKER_01`, and the user names that label by hand. A fresh diarization can number the speakers differently. `apply()` unconditionally restores the old hand name by label, even when the diarization model changed or the new embedding matches somebody else. The new transcript attributes the wrong person's speech to Andy.

### 111. Concurrent speaker updates can overwrite a newly transcribed words file
`clippa/speakers.py:114`

`speakers.apply()` loads all words and later replaces `words.jsonl` from that snapshot using a shared `words.tmp`. A concurrent transcription can install a newer word list in between, only to have the speaker pass replace it with the old transcript. Two simultaneous speaker passes also compete for the same temporary filename.

### 112. The final word of a transcript interval can be counted in both adjacent intervals
`clippa/transcript.py:35`

`transcript_lines()` excludes words with `end < a`, rather than `end <= a`. A word ending at exactly 900 seconds appears in both the 0–900 and 900–1800 summary blocks. The same boundary error in `outside_voice_s()` can attach a preceding speaker's word to the next interval's turn grouping.

### 113. An old chat part can mark unrelated stream time as covered
`clippa/signals.py:50`

For a chat part ending ten seconds before the recording starts, `ceil(a + CHAT_CHUNK_S)` is `-10`. The coverage assignment becomes `covered[0:-10] = True`, marking almost the entire recording covered rather than none of it. Loudness peaks in those seconds can then generate windows despite there being no chat data.

### 114. Twitch chat pagination loses messages during dense bursts
`clippa/twitch.py:167`

If a whole returned page consists of messages from second 100 and more messages exist in that same second, the next offset-100 request returns the same page. Deduplication finds nothing new, so the code advances to 101. The remaining messages from second 100 are permanently omitted from the completed chat file.

### 115. Setup state is written non-atomically outside jsonstate
`clippa/setup.py:209`

`save_state()` directly calls `write_text(json.dumps(...))` on `setup_state.json`. An interrupted write can leave a truncated file, and `load_state()` treats the resulting parse failure as an empty setup. Previously completed steps and the selected extras are then lost, including the extras needed by the bootstrap resume.

### 116. Setup reports a role complete before its packages are installed
`clippa/setup.py:520`

When extras are missing, `step_roles()` marks `roles` done and saves that status before raising `EXIT_SYNC`. If the package installation fails, or the operator simply reruns setup without doing the suggested sync, the normal to-do calculation skips the roles step and its package checks entirely.

### 117. Setup cannot edit a valid TOML section with a trailing comment
`clippa/setup.py:285`

For an existing header such as `[schedule] # release settings`, the exact string comparison fails to find the section. `toml_set()` appends another `[schedule]` header, and `tomllib.loads()` raises a duplicate-table error. A valid, commented configuration therefore crashes the guided setup instead of having its timezone updated.

### 118. Setup can fail after writing a manually supplied replacement Discord token
`clippa/setup.py:729`

The Discord branch writes the replacement directly to the configured token file before checking it. A mistyped replacement is reported as invalid only after the previous file contents have been overwritten. Unlike the environment-key path, the failed check does not restore the earlier value.

### 119. TikTok and X client JSON files bypass jsonstate
`clippa/tiktok.py:66`  
`clippa/xpost.py:80`

Both client loaders use `json.loads(p.read_text(...))` rather than the project's JSON loader. A malformed or partially written client file raises a raw JSON decoding exception instead of going through the project's JSON-file handling.

### 120. Serve scans raw schedule text instead of checking uploaded YouTube entries
`clippa/serve.py:198`

`has_upload()` searches for the literal `"uploaded"` anywhere in the schedule file. A schedule containing only upcoming YouTube videos and an uploaded Rumble platform record satisfies this check, so the analytics job starts despite there being no YouTube uploads. This also bypasses `jsonstate` for shared JSON state.

### 121. Library failure paths raise raw exceptions instead of one-line ClipperErrors
`clippa/receipts.py:274`  
`clippa/receipts.py:297`  
`clippa/review.py:548`  
`clippa/signals.py:68`  
`clippa/retake.py:553`  
`clippa/swarm.py:182`

A failed receipt encode raises `RuntimeError` containing up to 800 characters of potentially multiline FFmpeg stderr. Failed receipt downloads, mismatched Kitsu playlists and failed swarm listings also explicitly raise `RuntimeError`; malformed WAV files and invalid trims explicitly raise `ValueError`. These are concrete violations of the library error contract, rather than the single-line `ClipperError` the CLI expects.

### 122. Non-Windows worker stop and restart commands report success without doing anything
`clippa/services.py:137`

On a Linux control machine with no configured hub, requesting a worker restart reaches the non-Windows branch of `run_task()`. It prints that the Windows task is unavailable, returns zero and leaves the worker untouched. `services.run()` therefore reports successful completion to its caller.

### 123. A failed recorder heartbeat check can be mistaken for an idle recorder
`clippa/services.py:64`

A readable heartbeat with an invalid `at` string produces `age=None` and `up=False`, but leaves `error=""`. Even if its channel data says `"recording"`, `live` becomes empty. The stop/restart guard checks only `error` and `live`, so it proceeds without `--force` despite being unable to determine whether recording is active.

### 124. Usage results can be attributed to the wrong month or provider configuration
`clippa/usage.py:186`

The usage cache is keyed only by `"claude"` or `"openrouter"`. A request just before midnight on the last day of a month can cache the prior month's totals for five minutes. The next request returns those totals labelled with the new month and compares them with the new month's local log. Different configurations queried in one process likewise receive the first configuration's cached totals.

## Risks

### 125. Worker lock acquisition and release require reentrant jsonstate locks (not fully traced)
`clippa/worker.py:177`

`Run.acquire()` holds `jsonstate.locked(self.lock)` and calls `self.save()`, which takes that same lock again. `release()` does likewise. `review_auto.approve_due()` also nests `jsonstate.update()` inside `jsonstate.locked()` for the same path. If `jsonstate.py` does not recognize same-thread reentry, these paths wait for their own lock and time out.

### 126. A missing schedule may allow pruning despite pending uploads (not fully traced)
`clippa/streams.py:77`

`_schedule()` calls `jsonstate.read(path, {})`. If a temporarily missing schedule on the NAS returns that default, every scheduled-but-not-uploaded item appears unscheduled to prune. Whether an unavailable share can produce that result depends on the missing-file and retry behavior in `jsonstate.py`.

### 127. Hand-pick review publication may fail on the Found by column (not fully traced)
`clippa/review.py:105`

The Kitsu list descriptor allows only `chat` and `transcript`, but `found_by()` supplies `hand` for IDs beginning with `h`. Whether publishing those shots fails or silently loses the value depends on Kitsu's enforcement of list choices.

### 128. A failed replan can allow uploads from an obsolete approval snapshot (not fully traced)
`clippa/serve.py:320`

`auto_upload()` deliberately runs upload even when scheduling fails. If a reviewer has just rejected or held an item and the failed schedule pass leaves its previous entry intact, the outcome depends on whether `youtube.upload_one()` independently revalidates that decision before sending the video.

### 129. A failed local audio decode may be reused without its source (not fully traced)
`clippa/transcribe.py:226`

When `source_file()` raises `ClipperError`, `extract_audio()` returns an existing WAV without consulting the stale marker or its source stamp. In particular, a WAV explicitly marked stale after a failed removal can become usable again if the source cannot be located. Which missing or unreadable-source conditions reach that fallback depends on `media.source_file()`.
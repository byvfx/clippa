# Part 2: 36 files

- clippa/defaults.toml
- clippa/digest.py
- clippa/doc.py
- clippa/doc_resolve.py
- clippa/doctor.py
- clippa/draw.py
- clippa/errors.py
- clippa/faces.py
- clippa/fingerprint.py
- clippa/gold.py
- clippa/hei.py
- clippa/investigate.py
- clippa/jsonstate.py
- clippa/keys.py
- clippa/kick.py
- clippa/lift.py
- clippa/llm.py
- clippa/local.py
- clippa/media.py
- clippa/meta.py
- clippa/modal_app.py
- clippa/modal_lipsync.py
- clippa/modal_music.py
- clippa/modalmon.py
- clippa/models.py
- clippa/music.py
- clippa/music_tile.py
- clippa/narrate.py
- clippa/news.py
- clippa/notify.py
- clippa/oauth.py
- clippa/openrouter_budget.py
- clippa/people.py
- clippa/perform.py
- clippa/pick.py
- clippa/preshow.py

### 1. Two processes reclaiming a stale JSON lock can both enter the critical section
`clippa/jsonstate.py:162`

Suppose a worker dies holding `schedule.json.lock`. Two processes both stat that lock and find it older than 120 seconds. A deletes it and acquires a new lock. B then executes its already-decided `unlink`, deleting **A's new lock**, and acquires another one. Both can now read the same schedule and overwrite each other's updates. The ownership check on normal release does not protect this takeover path.

### 2. A live JSON writer loses its lock after 120 seconds
`clippa/jsonstate.py:161`

The lock's timestamp is never renewed. If an `update()` takes more than 120 seconds, another process can acquire the lock while the original writer is still inside its block. This is possible, for example, during `people.import_all()`, which scans the cast and archive shares while holding the lock. The original writer can then commit its stale snapshot over the newer changes.

### 3. JSON temporary files are not unique across NAS clients
`clippa/jsonstate.py:76`

The temporary filename contains only the PID and thread identifier, neither of which is unique across machines or containers. Two clients with the same identifiers writing the same path through `jsonstate.write()` can truncate each other's temporary file. One can rename it into place while the other is still writing, exposing a partial JSON file and leaving the second writer with `FileNotFoundError`.

### 4. An interrupted local import can cause `--move` to delete a different video's only copy
`clippa/local.py:225`

Two same-sized videos with identical first and last MiB but different middle footage have the same fingerprint. If an interrupted import left the first video's `source.mp4` without `meta.json`, importing the second with the same filename and `--move` passes `_new_folder()` and the fingerprint equality check. It then unlinks the second original without ever copying its different middle footage. The stream contains the first video, and the second is lost.

### 5. Concurrent local imports can overwrite a completed move and its metadata
`clippa/local.py:209`

There is no lock spanning `_new_folder()`, `_place()` and publication of `meta.json`. Two imports of different files with the same slug and six-character fingerprint prefix can both pass the collision check before either creates its source. With `--move`, both then rename their originals onto the same destination. The second rename destroys the first moved file, and the metadata that wins need not describe the surviving video.

### 6. Hand picks overwrite concurrent changes to `candidates.json`
`clippa/pick.py:306`

Two `pick` commands can both read the same candidates, make their model calls and allocate `h01` and the same next pick number. Each writes its entire old snapshot plus its own additions. The last writer silently removes the other's picks, even if the first command has already cut and published them. The initial `worker_busy()` check neither reserves the stream nor serializes these writes.

### 7. Gold proposals can erase labels confirmed while proposals are being gathered
`clippa/gold.py:146`

`propose()` reads the existing gold file, loads transcripts and builds proposals, then writes its original snapshot without rereading under a lock. If `confirm()` sets a label and note during that work, the subsequent proposal write restores the old unconfirmed entry. This violates the explicit guarantee that proposals never overwrite confirmed labels.

### 8. Music stems can be overwritten before the new music state is accepted
`clippa/music.py:598`

Stems are named solely by span ID and are replaced before the locked comparison of hand edits. For example, an existing span starting at 100.1 seconds and a newly detected span starting at 100.8 seconds both use `m000100`. A rerun can overwrite the old stem with differently timed audio, then fail or discover a concurrent hand edit. The old `music.json` still points to that filename with the old timestamps. `stems_fit()` checks the recorded bounds and file existence, not whether those bounds describe the new bytes.

### 9. An unreadable music state silently disables the known-song upload hold
`clippa/music.py:902`

`spans_of()` uses `read_or(..., {})`, so a malformed `music.json` or a NAS read failure is indistinguishable from a stream with no music. `held_songs()` consequently returns no holds even when the file previously identified a song left in the cut and `[music] block_upload = true`.

### 10. A changed music span can inherit a previous cut's applied fix without covering the same audio
`clippa/music.py:855`

A cut sidecar records `m000100` muted from 100 to 110 seconds. A new music scan finds the same starting second but extends the song to 140 seconds. `item_rows()` matches by ID alone, reports the old 10-second interval as muted and, if the requested fix is still mute, reports no pending change. `findings()` then skips the row entirely, including the 30 seconds of identified music still audible in the file.

### 11. Hand-editing a small part of a detected music stretch discards the rest of the detection
`clippa/music.py:318`

With an automatically detected song at 100–180 seconds and a hand-written `keep` span at 120–125, `keep_hand()` removes the entire automatic span because it overlaps the hand span. Only the five-second hand span survives. The other 75 seconds lose their fixes and their song identification, so the upload hold cannot catch them either.

### 12. A music-library save can teach or clear the wrong span after a concurrent rescan
`clippa/music_tile.py:144`

`mark()` reads the spans without a lock, creates references and changes the allow list, then reads the current music state under a lock but only compares span IDs. If a rescan removes a span during that interval, the new reference and clearance remain despite no span being updated. If the rescan reuses its ID with different bounds, the old recording's identification and clearance are attached to the new span.

### 13. A documentary dry run can remove the AI narration disclosure from an existing timeline's kit
`clippa/doc.py:1004`

Build a Resolve timeline using bought narration, then add your own recordings and run `doc build --dry-run`. The dry run replaces `work/build.json` with `bought = []` but leaves the actual Resolve timeline and `state.json` untouched. `doc master` still renders the old AI-narrated timeline, whereas `doc kit` now uses `own_voice_disclosures` and omits the disclosure. A failed real Resolve build after this write has the same problem.

### 14. The documentary publish kit is written and printed before its banned-term check
`clippa/doc.py:1262`

If a new description contains a name in `banned.txt`, `kit()` replaces a previously clean `kit.md` and prints the entire offending text before raising `ClipperError`. The failed operation therefore leaves precisely the publishable file the check was supposed to prevent, and the banned text is already in captured command output.

### 15. The documentary leak check can reuse another video's transcript
`clippa/doc.py:1134`

The transcript cache key uses only the video basename, byte count and modification time rounded down to whole seconds. Two different `--file` inputs named `final.mp4`, from different directories, with the same size and second of modification share the cache. Checking the second video returns the first video's words without transcribing it, so a newly spoken banned name can pass.

### 16. Simultaneous documentary leak checks can transcribe each other's audio
`clippa/doc.py:1146`

Every leak check for a piece extracts to `work/leak/audio.wav`. If one check extracts video A and another extracts video B before A's Modal upload reads the WAV, A can cache B's transcript under A's video signature. Either check can also delete the other's WAV in its `finally` block.

### 17. The documentary leak matcher misses names split into several words
`clippa/doc.py:1101`

With `ABC` in `banned.txt`, a transcript containing `A B C` produces three tokens. The matcher considers only one- and two-token windows because the banned spelling is one token. Neither matches, and fuzzy matching is disabled for three-letter names. The same failure occurs with `A-B-C` in the kit, despite the documented promise to catch the same letters split or joined differently.

### 18. A documentary mute does not cover audio brought back by automatic transition fades
`clippa/doc.py:698`

For a clip beginning at 10 seconds after a narration line, the default lead-in extracts audio from 9.4 to 10 seconds. A mute specified as `[[9.5, 10.2]]` removes the in-clip portion but `make_blends()` still extracts the preceding 9.5–10 portion without applying the mute. The same problem occurs with the automatic outgoing tails. Material deliberately muted around a clip boundary can therefore be audible in the render.

### 19. Resolve accepts a failed timeline switch and can append to the wrong timeline
`clippa/doc_resolve.py:146`

`SetCurrentTimeline(tl)` returns a success flag, but `build()` ignores it and subsequently calls the media pool's `AppendToTimeline()`, which targets the current timeline. If Resolve refuses the switch, the previous timeline can receive the new edit before the readback check notices the new timeline is empty. `render()` likewise ignores the switch result and can render the previously selected timeline under the requested name.

### 20. A Resolve build reports success even when the project was not saved
`clippa/doc_resolve.py:175`

If all placements succeed but `SaveProject()` returns `False`, the program prints `saved False` and still returns the timeline name. `doc.build()` records that name in `state.json` and prints that it was built and saved. Closing Resolve without saving leaves the persisted state referring to a nonexistent timeline.

### 21. A transient Discord error discards the existing review thread and all its message IDs
`clippa/notify.py:577`

The GET of an existing thread catches every `ClipperError`, not just `Missing`. A temporary HTTP 500 or an exhausted rate-limit retry therefore takes the deleted-thread path. If creating a thread works on the next request, `stream_thread()` resets `messages` and `save_state()` replaces the old state. Subsequent posts duplicate cards instead of using the still-existing thread.

### 22. Concurrent review posts can replace each other's Discord thread state
`clippa/notify.py:550`

Two first-time posters can both read an empty `discord.json` and create different threads. Whenever their thread IDs differ, `save_state()` clears the entire current file and replaces it with the caller's snapshot, including when saving just one card. Interleaved saves lose message IDs and strand review cards in separate threads.

### 23. Concurrent posts of the same Kitsu revision send duplicate review cards
`clippa/notify.py:721`

Two posters using the same existing thread both read `discord.json` before either posts. Both see the revision as missing, both upload it, and then their locked saves overwrite the same message entry. Only one of the two cards is tracked for future updates. The lock protects the final assignment, not the decision to post.

### 24. Investigation checks can overwrite a newer investigation or a reviewer's edits
`clippa/investigate.py:1186`

`run_check()` loads all of `leads.json` before performing potentially lengthy searches and writes the entire snapshot back afterward. A concurrent `run_leads()` can replace that file with a new investigation, or a person can change `keep`, a headline or notes. The final `save_leads()` restores the old run or old decisions. `run_confirm()` has the same read-modify-write race.

### 25. Investigation facts swallow rejected keys and Anthropic credit exhaustion
`clippa/investigate.py:398`

If preflight succeeds but a subsequent facts call raises `KeyRejected`, an Anthropic authentication error or `OutOfCredits`, the generic per-item exception handler prints it and continues scheduling the remaining catalog. The function ultimately returns its cost normally, allowing `run_all()` to proceed to leads using incomplete facts. Only `OpenRouterLimit` gets the required stop-and-reraise treatment.

### 26. Investigation runs can spend past their configured budget on unpriced models
`clippa/llm.py:1018`

`estimate()` turns a missing price into `(0, 0)`, and `_account()` does the same when the provider supplies no cost. Unlike `gold.run()` and `models.test_model()`, investigation runs do not reject an unknown price. With a paid non-OpenRouter model absent from `[llm.prices]`, every reservation is zero and `Budget.spent` stays zero, so even a zero-dollar budget permits the entire investigation.

### 27. Price lookup can use another provider's price for the same model name
`clippa/llm.py:92`

Given only a price for `local:example` of `[0, 0]`, looking up `openai:example` succeeds because the prefix fallback compares the provider-stripped names. A paid model is then treated as known and free. This also defeats the missing-price and spending checks in `models test` and `models gold run`.

### 28. An invalid provider header can put the API key into errors and saved reports
`clippa/llm.py:896`

A key file accidentally containing an embedded line break makes Requests reject the Authorization header. Its `InvalidHeader` exception includes the header value. `_compat()` interpolates the full exception into `RuntimeError`; preflight and model-check error handling propagate or save that message. This violates the no-secrets-in-logs-or-messages rule. `keys.check()` explicitly avoids this same problem by reporting only the exception type.

### 29. Changing the configured OpenRouter key can leave the budget panel editing the old key
`clippa/openrouter_budget.py:1059`

The remote cache is keyed only by the streams directory. After a key rotation, a status request within the five-minute TTL can still show the old key's numbers and management record. `_patch_key()` takes its target from that cached record rather than resolving the current inference key again. An edit intended for the newly configured key can therefore change the previous key's limit or disabled state.

### 30. The budget panel cannot re-enable a disabled key when the inference endpoint refuses it
`clippa/openrouter_budget.py:852`

When `/key` returns 401 or 403 for the disabled inference key, `_load_remote()` returns immediately with `can_edit = False`. It never attempts the management lookup. Consequently `apply_disabled(False, confirm=True)` fails at `_need_edit()` even with a management key that can see and enable the disabled key.

### 31. A failed pre-show feed prevents every other show's uploads from being grabbed
`clippa/preshow.py:182`

If one watched channel's RSS and yt-dlp fallback both fail, `feed()` raises from `new_entries()`. `check()` calls `new_entries()` before entering its per-video `try`, so none of the accumulated entries are fetched and later channels aren't checked. A persistently broken feed can prevent unrelated shows from being processed indefinitely.

### 32. The pre-show age limit treats failed date lookups as newly published videos
`clippa/preshow.py:126`

When RSS is unavailable, the fallback listing has no dates. If the subsequent timestamp lookup fails or produces no timestamp, `published_at()` substitutes the current time. An ungrabbed months-old pre-show near the top of the listing then passes `max_age_hours = 36` and can be downloaded and processed automatically.

### 33. Fetching a different one-off from the same YouTube video keeps the previous edit
`clippa/preshow.py:167`

Fetch one window from a YouTube video and run the segments stage. Fetch a second, different window from that same video. Both use `yt-<video id>`; the second fetch overwrites `meta.json` but leaves `segments.json` intact. `write_segments()` returns the first window's existing segment unless forced. The stored request and the actual cut now describe different stretches.

### 34. End trimming can produce a negative-duration pre-show segment
`clippa/preshow.py:280`

For a 100-second video and a one-off window starting at 99 seconds and ending at the video's end, the default three-second trim changes `end` to 97. The model-bounds fallback restores that already-invalid window. The resulting segment is marked `cut = true` with `start_s = 99`, `end_s = 97` and `duration_s = -2`.

### 35. Pre-show downloads do not apply the project's stream-folder link guard
`clippa/preshow.py:149`

Unlike the local and Kick fetch paths, `preshow.fetch()` calls `mkdir(exist_ok=True)` directly on the destination. If an old `yt-<id>` folder is a symlink or junction, it accepts the linked directory as the stream, can reuse an unrelated existing `source.mp4` there and writes the new `meta.json` into that directory. This can replace another stream's metadata rather than creating the requested pre-show.

### 36. The source selector returns a partially downloaded Kick video as complete
`clippa/media.py:132`

Kick downloads directly to `source.ts` with `--no-part` and uses `source.ts.ytdl` to indicate an unfinished download. `source_file()` skips the note itself but returns `source.ts` without checking for that note. Faces, music and other consumers can therefore process an incomplete recording. If only `source.ts.skipped` remains, that tally is also accepted as a video.

### 37. A failed Kick download can permanently lose its skipped-fragment count on retry
`clippa/kick.py:263`

After yt-dlp succeeds, `fetch_video()` removes `source.ts.skipped` before merging the count into `meta.json`. If the process stops or the NAS refuses the metadata write between those operations, the next fetch sees a finished `source.ts` with no resume note and returns immediately. Neither the tally nor the metadata now records the missing fragments.

### 38. Kick chat chunk reuse omits messages when the requested duration grows
`clippa/kick.py:515`

An interrupted fetch of a 1,000-second VOD can leave a cached final chunk covering seconds 900–1,000. If the duration is corrected to 1,500 seconds before retry, the requested final chunk is now 900–1,500 but has the same filename. The old 100-second chunk is reused, and the resulting completed `chat.jsonl` permanently omits the final 500 seconds.

### 39. Kick chat fetches share temporary files and can overwrite a completed chat
`clippa/kick.py:535`

Two fetches of the same stream both pass the initial `chat.jsonl` existence check and use the same `chat.tmp` and per-chunk `.tmp` names. One can rename a file while the other is writing to it, or remove the other's temporary file before its rename. This can publish incomplete chat, overwrite another process's output or fail with `FileNotFoundError`.

### 40. A Kick 429 does not actually pause all chat workers
`clippa/kick.py:51`

`wait()` reserves a time under the lock and then sleeps outside it without rechecking. If three workers have reserved upcoming requests when the fourth receives a 30-second Retry-After, those three still send their requests at the old times. `throttled()` changes only future reservations, contrary to the shared rate limiter's documented behavior.

### 41. Disabling the news judge with an empty model still makes a model call
`clippa/news.py:354`

The defaults document `[news] judge_model = ""` as no judging, and doctor even skips its prompt check in this configuration. But when `check()` runs with its default `judge=True` and a headline matches, `_judge()` preflights the empty model string. `llm.split("")` routes that to Anthropic rather than disabling the judge. A supposedly model-free news check can fail on credentials or an invalid model.

### 42. Concurrent news checks can abort on the same newly fetched URL
`clippa/news.py:295`

Two checks fetching a previously unseen feed can both execute the URL existence query before either inserts anything. The later insert then violates `items.url`'s primary key once the first transaction commits. `sqlite3.IntegrityError` is not caught by the feed error handler. The explicit support for concurrent manual and automated checks covers judging but not ingestion.

### 43. Concurrent news matching can clear a verdict another check already committed
`clippa/news.py:350`

A check reads all rows with `matched IS NULL` into memory. Another check can then match, judge and commit one of those rows. The first check's unconditional update resets its rating to `NULL` while leaving the existing story ID in place. A subsequent judge can create another story for the same item.

### 44. News can claim completely unmatched headlines for paid judging
`clippa/news.py:410`

Feed ingestion commits new items before the separate matching pass. A concurrent check entering `judge_items()` during that gap selects rows with `rating IS NULL`, including rows whose `matched` field is still SQL `NULL`. `judge_request()` calls `json.loads(r["matched"])` on those rows and raises `TypeError`. The claim query does not require matching to have finished.

### 45. Duplicate headlines can permanently lose a valid watchlist match
`clippa/news.py:306`

Suppose two feeds carry the same headline. The first snippet doesn't mention a watched person, so it receives rating `""`. The second snippet does mention the person, but its row is marked `dup_of` the first. It is excluded from judging, and `copy_verdicts()` copies the first row's empty rating onto it. No story is created despite the second article matching the watchlist.

### 46. Lowercase terms explicitly added to the news watchlist are silently ignored
`clippa/news.py:138`

With `watch = { "somecreator" = [] }` and `auto_watch = false`, `terms()` calls `add()` with `search=True`, but the capital-letter heuristic rejects the explicit name anyway. The watchlist is empty, so `check()` fetches nothing. The heuristic intended to filter inferred names also defeats user-specified terms.

### 47. News context can be applied twice after a state-write failure
`clippa/news.py:701`

`apply_pending()` changes the stream's `config.toml` before the surrounding `jsonstate.update()` commits the pending notes as used. If the process dies or the share rejects the JSON replacement after the TOML replacement succeeds, the same notes are still pending. The next attempt appends identical text again, or applies the same note to another stream.

### 48. News context rewrites valid quoted TOML keys as different settings
`clippa/news.py:647`

A stream configuration containing a quoted key such as `"special.name"` is parsed as a single key containing a dot. `write_toml()` emits it unquoted as `special.name`, which TOML parses as a nested table. Keys containing spaces can instead make the rewritten configuration invalid. Adding a news note thus changes unrelated stream settings.

### 49. The metadata checkpoint can silently reuse results for different footage or a different model
`clippa/meta.py:347`

After a successful metadata call and a failed chapters call, change the cut ranges, transcript or `[meta] model` without changing the asset IDs or prompt version. The next `meta` run accepts the old checkpoint. It can draft the new cut using the old title, description and chapter times, and records the newly configured model as their author even though it did not generate them.

### 50. Metadata generation accepts and persists the forbidden word “hosts”
`clippa/meta.py:327`

A schema-valid model response with title `The Hosts React` or a lead containing `hosts` is written unchanged when bleeping is off. `draft()` checks length but not the house rule, and the default bleep patterns do not cover that word. `preshow.write_segments()` also copies a refused model call's original YouTube title directly into its generated segment. A prompt instruction alone does not enforce the project's rule.

### 51. The metadata title-format setting is not applied to the generated title
`clippa/meta.py:327`

With `[meta] title_format = "MY SHOW | {title}"`, a model response of `What Happened Next` is stored as exactly `What Happened Next`. `draft()` receives the metadata settings but never uses `title_format`; its saved title is just the stripped and masked model output.

### 52. Missing metadata responses are treated as a successful stage
`clippa/meta.py:420`

The response schema permits `{"assets": []}` even when ten assets were requested. The loop warns for each missing ID, removes the checkpoint, prints a successful cost summary and returns an empty result without writing any drafts. A partially missing response similarly leaves some assets without metadata while reporting success.

### 53. A failed subtitle write is not repaired by `meta --missing`
`clippa/meta.py:426`

The metadata JSON is committed before its `.srt` is written. A disk error or interruption after the JSON write leaves a draft with no complete subtitles. On retry, `missing=True` filters out that asset based solely on the JSON's existence, so it never regenerates the missing or partial SRT.

### 54. Generated SRT lines can exceed the configured line length even with ordinary words
`clippa/meta.py:124`

With `srt_line_chars = 42`, a cue containing twelve six-letter words is 83 characters including spaces. It fits the two-line batching limit, but `wrap()` chooses the last space before character 51, putting seven words on the first line. That line is 48 characters long, although a six-word/six-word split would fit both lines.

### 55. Minimum subtitle display times can overlap the next cue
`clippa/meta.py:152`

A sentence-ending word at 1.00–1.10 seconds followed by the next word at 1.15 seconds produces two cues. The first cue's end is extended to 1.30 seconds unconditionally, overlapping the second cue by 150 ms. The same minimum can extend the final cue past the end of a cut or into the next compilation part.

### 56. Changing the configured chapter minimum or maximum does not enforce it
`clippa/meta.py:179`

`segment_chapters()` always accepts three or more chapters and never caps the result. If `min_chapters = 5` and the model returns four valid, sufficiently separated chapters, all four are retained. Likewise a response with twelve chapters is kept despite `max_chapters = 8`. These settings are passed into the prompt but not used to validate the returned chapters.

### 57. The documented default and string constructors for the model client crash
`clippa/llm.py:490`

`LLM()` and `LLM("wrkspc_123")` take the non-dictionary constructor branch, which sets up the workspace and default settings. Both then call `prices(cfg)`, which executes `cfg.get(...)` on a string. The result is `AttributeError` before any model call. The `Claude` alias has the same behavior.

### 58. OpenRouter's published output limit is ignored when the requested answer is larger
`clippa/llm.py:873`

For a model with `max_completion_tokens = 8192`, a normal structured call requests 16,000 tokens and a streaming one requests 64,000. `max(asked, min(room, cap))` retains the larger requested value. A 400 response about the token limit cannot trigger the fallback because the submitted value already equals `asked`. The call fails despite the client having fetched the model's actual cap.

### 59. A compatibility retry on the last attempt tries to parse the error response as success
`clippa/llm.py:903`

After five retryable failures, suppose the sixth response is HTTP 400 saying the model does not support `reasoning_effort`. `_handle_compat_status()` removes the option and returns `True`. The retry loop ends without making another request, and `_compat_done()` receives the 400 response. It accesses `data["choices"][0]` on the error body, raising `KeyError` rather than reporting the provider's failure.

### 60. Exhausted OpenRouter in-flight limits are not propagated as spending-limit errors
`clippa/llm.py:466`

An HTTP 402 with `limit_source = openrouter_in_flight_budget` and no usable Retry-After raises `RuntimeError`; exhaustion of the six attempts does too. Both the module-level contract and `errors.OpenRouterLimit` identify these cases as `OpenRouterLimit`. As implemented, `stops_run()` returns false, so a caller such as metadata generation can treat the limit as an ordinary per-item error instead of stopping the run.

### 61. Anthropic preflight calls are absent from the cost ledger and budget
`clippa/llm.py:733`

The Anthropic preflight sends a real, billable `messages.create()` request but discards the response without calling `_claude_meta()` or `_account()`. Every successful Anthropic preflight is therefore missing from the per-call ledger and client total. The equivalent OpenAI-compatible preflight goes through `_compat_done()` and is counted.

### 62. The compatibility schema checker accepts extra fields despite `additionalProperties = false`
`clippa/llm.py:334`

A response containing all required fields plus an unexpected field passes `check_schema()`. The submitted native schema uses `strict = False`, and JSON-mode servers rely entirely on this local check. In particular, `pick_stretch()` preserves the entire returned clip dictionary, and `save_picks()` expands that dictionary after setting trusted fields such as `id`, `status` and `source`. An extra model-supplied `id` can replace the allocated hand-pick ID while Pass B still points to the allocated one.

### 63. The model fitness report can recommend a text-only model for visual review checks
`clippa/models.py:188`

`review.check_model` is documented as the cover's vision call, but it is absent from `NEEDS`. `fitness()` consequently requires only the JSON check for it. A model that fails the vision fixture but passes JSON is reported as fit for `review.check_model`, even though the same failed fixture correctly disqualifies it from thumbnail selection.

### 64. Gold scoring gives failed model calls credit for rejecting clips
`clippa/gold.py:186`

For a confirmed `third_party` window, an absent result or model refusal is scored as `"error"`. The `keep_right` calculation compares only whether the two values equal `"keep"`, so it counts this error as a correct reject. A candidate that returns no usable answers on ten confirmed negative windows gets a reported keep-or-not score of 10/10.

### 65. Gold runs evaluate missing windows against the candidate but not the original model
`clippa/gold.py:256`

If nine of ten confirmed windows can be rebuilt, the command prints that it will evaluate nine. It nevertheless calls `score(gold, said)` with all ten, giving the unreconstructed window an error. The original model gets credit for its stored answer on that same window. The comparison and its denominator therefore describe different input coverage from the run advertised.

### 66. Gold budget estimates use the base price instead of the stream's resolved price
`clippa/gold.py:221`

A show can override `[llm.prices]`. If the candidate is priced only in that show's configuration, `llm.estimate(cfg, ...)` using the base configuration counts the calls as zero. The subsequent known-price check uses the resolved show configuration and passes. The run can therefore proceed under a budget smaller than its own correctly resolved estimate.

### 67. Facts from the final chunk of an unknown-length archive item are discarded
`clippa/investigate.py:282`

For an item with `duration_s = 0` and a single transcript chunk beginning at 0, `end` falls back to `start`, also 0. `locate()` is then restricted to approximately the first second of the entire video. A verified quote at 30 seconds is dropped even though it was present in the transcript sent to the model. The resulting incomplete facts file is cached as current.

### 68. The investigation quote verifier accepts changed amounts and amounts assigned to the wrong people
`clippa/investigate.py:259`

The transcript `I paid ten dollars and he paid twenty dollars` and model quote `I paid twenty dollars and he paid ten dollars` agree at seven of nine positions and contain the same set of number words. Both numeric subset tests pass, so the fact is accepted despite reversing the amounts. The model's incorrect statement survives alongside the source's corrected quote.

### 69. A refused facts chunk is cached as successfully processed forever
`clippa/investigate.py:291`

If the model refuses one chunk, `item_facts()` increments `refused`, skips it and returns a normal record with the current signature. `run_facts()` saves that record. Every later `facts_todo()` considers the item current, even if every chunk was refused. A transient refusal can permanently remove an entire video from investigations until its transcript or settings change.

### 70. A budget stop can make `investigate run` permanently skip older unfinished items
`clippa/investigate.py:317`

On a first run with many archived videos, the facts stage works newest first. Suppose it saves the newest video's facts and then hits the budget. Subsequent ordinary `investigate run` calls pass `new=True` and set the lower date bound to that newest saved date. All older videos that were left unread by the budget stop are now outside the range, rather than being resumed.

### 71. Investigation checks can label a lead fresh when every external search failed
`clippa/investigate.py:1177`

When no swarm search finishes, `findings()` records an error but still appends matches from the subject's own video titles. Those titles explicitly do not count as external coverage. Because `found` is now nonempty, `run_check()` can accept a model verdict of `fresh` instead of leaving the lead unchecked. The special OpenRouter-limit branch handles this case, but ordinary total search failure does not.

### 72. A failed archive-index query is reported as proof that a subject never mentioned something again
`clippa/investigate.py:763`

If the later-transcript search raises `sqlite3.OperationalError`, `still_silent()` substitutes an empty result and appends `not in any later transcript` to the candidate. A locked or otherwise unavailable search index thus produces a positive factual claim that the search never established.

### 73. Confirmation results already paid for can be lost on a later archive search failure
`clippa/investigate.py:935`

After confirming the first lead, its result exists only in memory. If `answer()` raises while retrieving evidence for the second lead, the `finally` releases the reservation but no `save_leads()` runs before the exception escapes. The earlier confirmation and confidence change are lost. The later check-model call has a save-on-error handler, but the archive search does not.

### 74. Investigation trails are reused across different leads runs
`clippa/investigate.py:1083`

Lead IDs restart at `L01` for every run, but swarm results and trails are stored solely by lead ID. After generating a new set of leads, `show_trail()` can still display the previous investigation's `L01` results or extra old IDs that do not exist in the new run. The Discord link code distinguishes runs using `made_at`, but the trail storage does not.

### 75. A configured music replacement never inserts replacement music
`clippa/music.py:388`

With `strip = "all"`, `under_talk = "replace"`, `separator = "demucs"` and a nonempty library, `decide()` records `replace`, and the report says the span will be replaced. `APPLIED` maps it to `erase`, and `Fixes.edits()` supplies only the voice stem. No code in the edit path reads the replacement library. The result is erased music, not the configured replacement.

### 76. Music detection misclassifies overlapping speech as more talk than was actually present
`clippa/music.py:139`

For a ten-second stretch with two speakers both talking during seconds 0–2, `talk_share()` adds two seconds for each speaker. It returns 0.4 instead of the actual 0.2 of the interval containing speech. At the default threshold of 0.3, the stretch gets the under-talk treatment instead of the music-only treatment.

### 77. The supported A10 music GPU is estimated at zero dollars
`clippa/music.py:644`

`[music] modal_gpu` documents `A10` as a supported choice, but `modal_music.GPU_PRICES` contains only `A10G` for that GPU family. `estimate()` looks up `A10` and defaults to zero. A dry run advertises `$0.00` for a billable GPU run, despite `modal_app.GPU_PRICES` having the A10 price.

### 78. An interrupted documentary voice run can leave a permanently invalid cached take
`clippa/doc.py:456`

`process_take()` writes the final processed WAV directly to its cache filename. If the process stops after creating it but before completing the audio, `voice()` sees `done.exists()` on retry and skips processing. It then tries to time the partial WAV. The raw bought recording can be intact, yet subsequent runs cannot recover without deleting the partial cache manually.

### 79. A failed narration-word check is skipped on the next run
`clippa/doc.py:542`

When Whisper returns no words for a bought take, the empty list is saved before `check_read()` raises `ClipperError`. On the next `doc voice`, the cached list is not `None`, and the bought-read branch immediately continues. The command prints `narration ready` even though `doc build` will still fail with `no words heard in the read`.

### 80. The configured maximum label duration does not limit individual labels
`clippa/doc.py:624`

A 60-second clip with a label and the default `label_max_s = 19.5` gets one 60-second overlay. The maximum is consulted only when merging an existing label with a following shot, not when creating a new label. A long individual shot therefore ignores the documented cap.

### 81. Consecutive silent cards can still have music underneath them
`clippa/doc.py:765`

A score cue starting at frame 0 with silent cards at `[0, 150)` and `[150, 300)` is moved to frame 150 by the first matching quiet interval. The next search requires `a < q0`, so it misses the second card starting exactly at frame 150. The music is placed underneath that silent card.

### 82. A failed Resolve track addition can hang the build indefinitely
`clippa/doc_resolve.py:149`

Both track-creation loops depend exclusively on `GetTrackCount()` increasing. If Resolve refuses `AddTrack()` and returns `False`, the count remains unchanged and the loop calls it forever. No error reaches the caller, and the build cannot progress.

### 83. Resolve readback does not check the sound of ordinary video clips
`clippa/doc_resolve.py:206`

An unmuted clip is submitted as a `sync` row and is expected to create both picture and sound. `check()` checks `sync` only against video tracks; the audio pass checks only explicit `audio` rows. A reel with no audio stream can produce the planned picture, no corresponding clip sound and a successful readback. `set_sound()` also only iterates items that exist, so it does not detect the missing sound.

### 84. Resolve media lookup conflates distinct files on case-sensitive filesystems
`clippa/doc_resolve.py:105`

With `reels/Foo.mp4` and `reels/foo.mp4` on Linux, `find_media()` correctly treats `Foo` and `foo` as different media names. `same()` lowercases both complete paths, however, so the pool dictionary retains just one item. Both timeline rows can reference the same footage; the placement check compares positions and durations, not source identity.

### 85. Re-preparing a performance reuses renders from the previous take
`clippa/perform.py:95`

Prepare take 1, save `render1.mp4` and the remaining renders, then prepare take 2 into the default folder for the same recording. The pieces and manifest are replaced, but the `renderN.mp4` files remain. `status()` reports the old renders as ready and `stitch()` combines them according to take 2's timing. The final video can contain the wrong performance.

### 86. Take detection always finds a match in unrelated non-silent recordings
`clippa/perform.py:59`

The correlation is normalized by its own maximum, not by the energy of the read and the candidate recording window. For unrelated non-silent inputs with any nonzero cross-correlation, the strongest accidental match becomes exactly 1.0. It always passes the 0.5 threshold, so `prepare()` cuts an unrelated portion instead of reporting that the read isn't audible.

### 87. Performance cutting can leave a final piece shorter than `min_piece_s`
`clippa/perform.py:89`

With the defaults and a 16-second take containing no usable pauses, `cut_points()` hard-cuts at 15 seconds and returns `[0, 15, 16]`. The final piece is only one second long despite the configured minimum of three seconds. The minimum is applied to candidate pause positions but not to the hard-cut fallback or the resulting last piece.

### 88. Sync can return an HTTP error page as the completed video
`clippa/perform.py:222`

Once the job reports `COMPLETED`, the output download returns `.content` without checking the HTTP status. A temporary HTTP 503 response is written as `raw.mp4`, and the later ffprobe or ffmpeg step fails. The paid job's ID is not saved for retry, so rerunning the operation starts another paid generation rather than downloading the completed result.

### 89. The voice changer can truncate the original picture
`clippa/narrate.py:151`

The video branch stream-copies the picture but uses `-shortest` when muxing the converted voice. If a 30-second take has 28 seconds of audio or the converted output is shorter, the result ends when that shorter audio stream ends. The promised untouched picture loses its final frames.

### 90. Removing a person's inherited channel or alias does not actually remove it
`clippa/people.py:215`

Suppose `streamers.json` supplies a YouTube channel for a person. `people set ... --unchannel youtube=@Old` removes it from the merged record and writes `people.json`. The next `load()` calls `add_channels()` on the old list again and restores it. Cast aliases removed with `--unalias` are restored similarly. There is no persisted exclusion for inherited list entries.

### 91. Person lookup can silently assign another person's channel to the wrong record
`clippa/people.py:209`

If `people.json` contains separate `Phil (Burnell)` and `Phil (Collins)` records and an older list supplies `Phil (Collins)` with a channel, the lookup gathers matches for all name forms, including the shared `phil`. It chooses the earliest record in insertion order rather than the unique full-name match. With Burnell first, Collins's channel and full name are added to Burnell's record, and `import_all()` persists the incorrect merge.

### 92. A rescan publishes new face sheets while the old group IDs are still active
`clippa/faces.py:436`

A rescan deletes the old sheets and writes the new ones before replacing `faces.json`. Group IDs are reassigned by group size, so a face formerly in `F02` can now appear on the `F01.jpg` sheet. A reviewer naming `F01` during that interval updates the old group. The final `carry_names()` then transfers the hand label according to the old centroid, naming someone other than the face the reviewer saw.

### 93. Thumbnail candidate selection can drop every usable face of a person
`clippa/faces.py:373`

For a portrait source cropped to 16:9, suppose a person's sharpest face is entirely outside the retained crop and a slightly less sharp face is visible five seconds later. `best_faces()` chooses the sharper one and suppresses the nearby visible one due to its 30-second gap. `video_faces()` then filters the unusable result by identity. No candidate is offered even though `seen` counted the visible face.

### 94. Thumbnail saving silently exceeds the configured byte limit
`clippa/draw.py:203`

If even the quality-60 JPEG exceeds `max_bytes`, the quality loop falls through and writes it anyway. For example, setting `max_bytes = 1000` for a detailed 1280×720 image produces a file larger than the requested maximum and returns its size as a normal success. There is no further compression, resize or refusal.

### 95. Discord preview caching can misrepresent an excerpt as a complete video
`clippa/notify.py:514`

Make a 20-minute preview under the 10 MB limit, which selects a 60-second excerpt. Increase the server's upload limit enough to allow the full preview and repost without changing the source file. The old excerpt passes the cache's mtime and size checks, but `excerpt` has been recomputed as false. The card now presents a 60-second video without the excerpt warning.

### 96. Re-split notices are skipped when there are no published review items
`clippa/notify.py:867`

For a stream whose only segment exceeds `split_over_s`, that segment has no cut or Kitsu item. If `review.publish()` returns no published keys, `publish_and_post()` never calls `post()`. The code specifically designed to post an unreviewed re-split notice is therefore unreachable through this path for the stream that needs it most.

### 97. The daily digest uses the wrong calendar day when given a clock in another timezone
`clippa/digest.py:24`

With the default Los Angeles schedule timezone, pass `now` as `2026-12-02T02:00:00+00:00`, which is still December 1 locally. Schedule entry dates are converted to Los Angeles time, but `now.date()` remains December 2. The digest reports December 2 as today and December 3 as tomorrow, excluding the releases that actually went out that local day.

### 98. Modal backfill mistakes unrelated music calls for existing transcription records
`clippa/modalmon.py:128`

`backfill()` builds its `have` set using only `what`. Both `music.tag_modal()` and `music.split_spans()` log the stream ID as `what`. If an older transcript has a Modal cost record but no transcription log entry, a later music run on the same stream causes backfill to skip that transcript. Its transcription cost and run are missing from the totals.

### 99. Modal archive ETA counts failed items as remaining work while the remaining-item count excludes them
`clippa/modalmon.py:259`

An archive with one recently completed one-hour item and one failed one-hour item has `done = 1`, `errors = 1` and `left = 0`. But `left_h` is calculated as total hours minus completed hours, giving one remaining hour and a positive ETA. The same archive summary simultaneously reports no items left and more work to finish.

### 100. Doctor rejects correctly shared sibling paths as local files
`clippa/doctor.py:1684`

If the NAS is mounted at `/mnt/clippa` on both machines, with `/mnt/clippa/streams`, `/mnt/clippa/schedule.json` and `/mnt/clippa/news`, all three are shared. `check_shared_with_serve()` tests only whether schedule and news are descendants of the streams directory. It reports both as local and fails `doctor --role bot` or `all`, despite this being the default relative layout on a shared installation.

### 101. Doctor can pass a GPU worker that cannot transcribe
`clippa/doctor.py:381`

For a worker configured with the default WhisperX backend, failure to import `torch` records only a warning and returns before checking WhisperX or CUDA. If the other checks pass, doctor exits successfully even though its own diagnostic says the machine cannot transcribe and the default worker stages include transcription.

### 102. Doctor's encoder test falsely rejects the supported VAAPI encoder
`clippa/doctor.py:78`

With `[cut] clip_codec = "h264_vaapi"`, `encoder_works()` supplies ordinary software frames from `lavfi` without a VAAPI device or hardware-frame upload. A functioning VAAPI encoder requires hardware frames, so this test fails even on a machine with a working VAAPI setup. The generic diagnostic tells the user to pick another codec.

### 103. Agent doctor ignores an OpenRouter requirement used only by the audit model
`clippa/doctor.py:1604`

Configure OpenCode with a non-OpenRouter default/checkup model and an `audit_model` using OpenRouter. `check_agent()` resolves both jobs, but passes only the checkup result into `_needs_openrouter_file()`. The audit model does not participate in that decision, so a missing OpenRouter key file goes unreported even though the scheduled audit requires it.

### 104. Doctor reads provider JSON files outside the shared JSON reader
`clippa/doctor.py:682`

`check_tiktok()` and `check_x()` use raw `json.loads(path.read_text(...))` for their client JSON files. A transient `PermissionError` during replacement escapes their exception handlers and aborts doctor rather than getting `jsonstate.load()`'s retry behavior. These reads also violate the project's stated JSON-reader rule.

### 105. The agent and Claude doctor roles do not perform the same online checks
`clippa/doctor.py:784`

The documented `claude` role is an alias of `agent`, and both reach `check_agent()`. But only `claude` enters the online checks for Modal, music, NAS cutting, pre-show feeds and Hindsight. An identical installation can therefore fail under `--role claude` and pass under `--role agent` purely because of the alias used.

### 106. A malformed documentary plan escapes as a Python exception rather than a one-line ClipperError
`clippa/doc.py:211`

A TOML-valid card such as `card = "intro"` with `seconds = "five"` raises a bare `ValueError` from `float()`. The same happens for malformed clip times and music offsets, and a nonempty `[room_tone]` table without `file` raises `KeyError`. These bypass `parse_plan()`'s documented error contract and the project's library-error rule.

### 107. Several command failure paths bypass ClipperError or produce multiline errors
`clippa/preshow.py:146`

A failed pre-show metadata lookup raises `RuntimeError`, and a failed download does likewise. `kick.fetch_video()` raises a raw `CalledProcessError` on yt-dlp failure, while `doc._run()` embeds up to 600 characters of potentially multiline ffmpeg output and `meta.generate()` explicitly inserts a newline into its `ClipperError`. These are concrete violations of the one-line library-error contract.

### 108. The music settings file cannot be created when its configured parent is missing
`clippa/music_tile.py:78`

Set `[paths] music_settings` to `settings/music_settings.json` in a new installation without a `settings` directory. Both `save()` and `allow()` immediately enter `jsonstate.update()`. Its lock creation requires the parent to exist, so the first settings save raises `FileNotFoundError` instead of creating the configured state file.

### 109. The OpenRouter warning validator silently changes fractional percentages
`clippa/openrouter_budget.py:190`

Passing numeric `75.9` to `set_warn()` produces `75` because `parse_warn()` converts with `int()` before validating the range. The stored threshold is different from the submitted value, despite the validator promising to reject anything other than a whole percentage.

### 110. The documentary starter plan corrupts titles that contain backslashes
`clippa/doc.py:131`

`doc new` substitutes the title directly into a TOML basic string, replacing double quotes but not escaping backslashes or newlines. A title such as `The \New Story` produces an invalid TOML escape and makes the generated plan unreadable. A literal `\n` instead silently becomes a newline when the plan is loaded.

## Risks

- **Hand-picked clips may bypass the configured music check (not fully traced).** `clippa/pick.py:382` — `make_picks()` goes straight to cutting, metadata, thumbnails, Shorts and review. A new hand pick outside the original music windows has no corresponding scanned audio. Whether this reaches review without a music check depends on whether the unseen cut or Shorts stages independently rerun `music.run()`.

- **Music cuts in Shorts may leave unmuted portions around word boundaries (not fully traced).** `clippa/music.py:449` — `Fixes.drops()` moves cut boundaries inward to avoid splitting words, but `within()` classifies the entire original overlap as cut using only the span ID. Whether the residual audio is actually muted depends on the unseen Shorts audio-edit path.

- **The default scoring version may ignore the gambling setting (not fully traced).** `clippa/defaults.toml:365` — scoring defaults to prompt version `v5`, while the gambling rules are documented as `v7+` and doctor only requires the gambling prompt file for version 7 onward. Whether the default `gambling = "reject"` is enforced independently depends on `scoring.py` and the prompt loader.

- **Metadata captions may follow the wrong timeline after music removal (not fully traced).** `clippa/meta.py:84` — clip assets derive subtitle timing from one continuous `in_s`–`out_s` range. If the unseen cut stage starts physically removing time from horizontal assets rather than muting it, captions after the removal will be late because this path ignores any edited timeline.

- **The recorder/worker run lock may not be the lock taken by Kick fixup (not fully traced).** `clippa/kick.py:419` — `_run_lock()` passes `.run.lock` to `jsonstate.locked()`, which appends another `.lock`, while `pick.worker_busy()` checks `.run.lock` itself. Correct exclusion depends on the unseen worker using the same `.run.lock.lock` guard around acquisition and replacement of its `.run.lock` marker.
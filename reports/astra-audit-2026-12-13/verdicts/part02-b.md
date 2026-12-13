# part02 findings 56-110: verdicts

Checked against `C:\clipper-audit` (origin/main e663872). Read only.

| # | title (short) | verdict | severity | evidence | fix |
|---|---|---|---|---|---|
| 56 | chapter min/max not enforced | REAL | low | meta.py:164 `segment_chapters` only checks `>= 3`; min/max_chapters go to the prompt only (meta.py:380) | Trim to `max_chapters` after the gap filter; keep 3 as the floor (YouTube's). |
| 57 | `LLM()`/`LLM("ws")` crash | REAL-LATENT | low | llm.py:486 `prices(cfg)` calls `.get` on a str; no caller uses the str form (grep) | `prices(cfg if isinstance(cfg, dict) else {})`. |
| 58 | OpenRouter output cap ignored when asked > cap | REAL-LATENT | low | llm.py:866 `max(asked, min(room, cap))` keeps `asked`; the 400 fallback at :826 needs `body > asked`; no cap applied at all without effort | Clamp to `min(..., cap)` when cap is known. |
| 59 | compat retry on last attempt parses the error body | REAL-LATENT | low | llm.py:886-898: a `True` from `_handle_compat_status` on attempt 5 ends the loop and `_compat_done` reads `data["choices"]` of the 400 | After the loop, raise if the last response isn't `r.ok` (for/else). |
| 60 | in-flight 402 not OpenRouterLimit | FALSE | low | llm.py:434-442 and :921 say on purpose an in-flight refusal is a per-call RuntimeError; only errors.py:44 docstring says otherwise (stale) | Fix the errors.py docstring. |
| 61 | Anthropic preflight not in ledger | REAL | low | llm.py:730 `messages.create` result dropped; compat preflight goes through `_compat_done`/`_account` | Pass the response to `self._claude_meta(model, resp)`. |
| 62 | check_schema ignores extra fields; pick id can be overwritten | REAL-LATENT | med | llm.py:311 no additionalProperties check; pick.py:301 `**c` after `"id": pid, "source", "status"`; needs a non-strict (JSON-mode) provider for `[pick] model` | Spread `**c` first (trusted keys last) in save_picks; optionally reject extra keys in check_schema. |
| 63 | fitness passes text-only model for review.check_model | REAL | low | models.py:184 NEEDS lacks `review.check_model` (defaults.toml:667 "the cover's vision call") | Add `"review.check_model": ("json", "vision")`. |
| 64 | gold keep_right credits errors as rejects | REAL | low | gold.py:186 `(t=="keep")==(p=="keep")` true for p="error" on negatives | Count only `p != "error"` rows as right. |
| 65 | gold scores candidate on unrebuilt windows | REAL | low | gold.py:263 `score(gold, said)` over all gold incl. the `missing` ones; original scored on all | Score both on the gold items whose windows were rebuilt. |
| 66 | gold estimate uses base prices | REAL-LATENT | low | gold.py:221 `llm.estimate(cfg, ...)` vs `known_price(j[1], ...)` with the show config | `llm.estimate(scfg, ...)`. |
| 67 | last chunk of unknown-length item: facts dropped | REAL-LATENT | med | investigate.py:282 `end = ... it["duration_s"] or start` -> locate window [start-1, start+1]; needs duration_s=0 items | Use `None` (no upper bound) or the last segment's end for the final chunk. |
| 68 | quote verifier accepts swapped amounts | REAL | low | investigate.py:259 numbers compared as sets; 7/9 in place passes 70% | Compare the number tokens in order (sequence) between quote and core. |
| 69 | refused chunk cached as done | REAL | low | investigate.py:291 refusal counted, record saved with current `key`; facts_todo:331 then treats it current | Save without the signature (or skip saving) when `refused > 0`. |
| 70 | budget stop makes `investigate run` skip older items | REAL | med | investigate.py:1405 `new=not since`; facts_todo:319 sets `since` to newest read date; items run newest first in parallel | In `new` mode take the newest date only after all older picked items are current, or drop the date floor and rely on the signature cache. |
| 71 | lead "fresh" when every search failed | REAL | low | investigate.py:1114-1119 own titles appended to `found` after a total failure; run_check:1176 only overrides when `not found` | Treat `errors.get("swarm")` like `cut_short` (fresh -> unchecked). |
| 72 | index error reported as "not in any later transcript" | REAL | low | investigate.py:765 `OperationalError` -> `later = []` -> claim appended | On error, pass the candidate on without the claim. |
| 73 | confirm results lost on archive search failure | REAL | low | investigate.py:931 `answer()` (a model call) has no save-on-error; only json_call at :964 does | Wrap `answer()` in the same `except: save_leads(...); raise`. |
| 74 | trails reused across leads runs | REAL | low | investigate.py:1082/1181 stored by lead id only; show_trail:1196 lists every `L*.json` | Clear `swarm/` when a new leads.json is written (or store made_at and filter). |
| 75 | music replace never inserts music | FALSE | low | Documented as not built: music.py:24/377 "replace erases for now", defaults.toml:986 "for replace (later)" | - (the report verb "replaced" at music.py:820 could say "erased"). |
| 76 | overlapping speakers double-count talk | REAL-LATENT | low | music.py:130 sums every word's overlap; needs overlapping word times from diarization | Merge word intervals before summing. |
| 77 | A10 music GPU priced $0 | REAL-LATENT | low | modal_music.py:31 has A10G only; defaults.toml:990 offers A10; in use: L4 | Add `"A10": 1.10`. |
| 78 | interrupted take leaves a bad cache | REAL-LATENT | low | doc.py:456 writes `dst` in place; doc.py:535 skips on `done.exists()` | Write to a tmp file and `os.replace`. |
| 79 | failed narration-word check skipped next run | REAL | low | doc.py:541-544 empty `heard` saved, then `check_read` raises; next run `heard == []` -> `continue` | Don't write an empty word list (or re-check when `heard` is empty). |
| 80 | label_max_s doesn't cap a single label | REAL | low | doc.py:621 cap only on extending; new label at :624 gets the full `n` | Split `n` into `fr(label_max_s)` pieces when appending. |
| 81 | music under back-to-back silent cards | REAL | low | doc.py:765 one skip; quiet intervals not merged (doc.py:741 `sorted(quiet)`) | Merge adjacent quiet intervals before use. |
| 82 | AddTrack refusal loops forever | REAL-LATENT | low | doc_resolve.py:149-152 loops only on `GetTrackCount()` | Check AddTrack's return and raise ClipperError. |
| 83 | readback doesn't check clip sound | REAL | low | doc_resolve.py:206 `sync` checked on video tracks only | Also check sync rows on their audio track. |
| 84 | case-folded media paths on Linux | REAL-LATENT | low | doc_resolve.py:100 `same()` lowercases; Resolve runs on the Windows laptop here | Lowercase only on Windows/macOS. |
| 85 | re-prepare reuses old renders | REAL | low | perform.py:93-123 rewrites pieces/manifest, leaves `renderN.mp4` | Remove (or move aside) `render*.mp4` when prepare writes a new manifest. |
| 86 | take detection always matches | REAL | low | perform.py:59 `c /= c.max()` makes the best match 1.0 vs 0.5 threshold | Normalize by the energies of read and window (true correlation coefficient). |
| 87 | last piece shorter than min_piece_s | REAL | low | perform.py:89 hard cut at `limit` with no check on `end - limit` | On a hard cut use `min(limit, end - min_piece_s)`. |
| 88 | Sync download not status-checked | REAL | low | perform.py:222 `requests.get(...).content` without status; gid not kept | `raise_for_status()` and name the job id in the error. |
| 89 | voice changer `-shortest` trims picture | REAL-LATENT | low | narrate.py:151 `-shortest` with picture copy; needs audio shorter than video | Drop `-shortest` (or `apad` the voice). |
| 90 | removed inherited channel/alias comes back | REAL | low | people.py:207 `load()` re-adds older lists' channels/aliases; set_person:329-334 removes only in the merged record | Persist removed entries in people.json and skip them in load. |
| 91 | lookup merges into wrong "Phil" | REAL | low | people.py:201 hits from all name forms, first by insertion order, not the full-name match | Prefer the record matching `canon(e["name"])` before short forms. |
| 92 | rescan sheets out before new faces.json | REAL-LATENT | low | faces.py:436-449 sheets swapped, then faces.json replaced; needs a hand name during the rescan | Draw sheets into a temp dir and swap them in after faces.json is written. |
| 93 | best face outside crop hides usable ones | REAL-LATENT | low | faces.py:362 `best_faces` suppresses by time before the `usable` filter | Filter to usable faces before the time suppression. |
| 94 | thumbnail can exceed max_bytes | REAL-LATENT | low | draw.py:199 loop falls through at q60; 2 MB default far above a 1280x720 q60 | Raise ClipperError (or downscale) when still over. |
| 95 | cached excerpt shown as full preview | REAL-LATENT | low | notify.py:513 cache check by mtime/size only; needs a changed upload/excerpt setting | Keep the span in the cache name or a sidecar and compare it. |
| 96 | re-split notice skipped with nothing published | REAL | low | notify.py:867 `post()` only when `published`; post:707 is where notices are made | Also call post() when `unreviewed_resplits` is non-empty. |
| 97 | digest day in wrong timezone | REAL-LATENT | low | digest.py:23 `now.date()` not converted; alerts passes container-local time; hub TZ = LA (compose.yaml:17) = schedule tz | `now = now.astimezone(tz)`. |
| 98 | backfill skips transcripts that have music runs | REAL-LATENT | low | modalmon.py:129 `have` by `what` only; music logs the stream id (music.py:543/575) | Key `have` by `(kind, what)`. |
| 99 | archive ETA counts failed items | REAL | low | modalmon.py:251 `left_h = total_h - done_h` includes error items; `left` excludes them | Subtract failed items' hours from `left_h`. |
| 100 | doctor rejects sibling shared paths | REAL | low | doctor.py:1684 requires schedule/news under streams; default layout has them as siblings (defaults.toml:11-13,60) | Accept paths under the config root (streams' parent) too. |
| 101 | doctor passes GPU worker without torch | REAL | low | doctor.py:375-380 `warn` + return under `--role gpu` with whisperx backend | `fail` when the role is gpu and backend is whisperx. |
| 102 | encoder test rejects VAAPI | REAL-LATENT | low | doctor.py:77 no `-vaapi_device`/hwupload; cut.py:67 adds them; QSV in use | Use cut.py's vaapi args in encoder_works. |
| 103 | agent doctor ignores audit model's OpenRouter | REAL-LATENT | low | doctor.py:1604 passes only `resolved` (checkup), `audit` unused | Check `_needs_openrouter_file` for audit too. |
| 104 | doctor raw json.loads | FALSE | low | doctor.py:690/721 read utf-8-sig hand-written key files, exempt by tests/test_jsonstate_reads.py:19; nothing replaces them | - |
| 105 | agent vs claude online checks differ | FALSE | low | doctor.py:784-790: the claude container runs Modal/music/NAS-cut/pre-show/Hindsight; "same check" (wiki Agent-on-the-NAS:46) is check_agent | - (wiki could say the online part differs). |
| 106 | bad plan values escape as ValueError/KeyError | REAL | low | doc.py:211/226 `float(...)`, :234 `tone["file"]` outside the ClipperError wrap | Catch ValueError/KeyError/TypeError in parse_plan and raise ClipperError with the line. |
| 107 | non-ClipperError / multiline errors | REAL | low | preshow.py:99/147/157 RuntimeError; kick.py:270 CalledProcessError; doc.py:433 raw stderr tail; meta.py:298 `\n` | Raise one-line ClipperError (collapse whitespace) in each. |
| 108 | music settings parent dir missing | REAL-LATENT | low | music_tile.py:73/89 `jsonstate.update` needs the parent; default path is at the root | `mkdir(parents=True, exist_ok=True)` the parent first. |
| 109 | warn 75.9 becomes 75 | REAL | low | openrouter_budget.py:190 `int(value)` truncates floats | Reject floats with a fractional part. |
| 110 | doc new title backslash breaks TOML | REAL | low | doc.py:131 only `"` replaced in a basic string | Insert the title with `json.dumps` (a valid TOML basic string). |

Counts: REAL 30, REAL-LATENT 21, FALSE 4, UNREACHABLE 0, UNSURE 0.

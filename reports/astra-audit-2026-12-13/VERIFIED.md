# Astra 6.3 audit: the top 15 checked by hand (2026-12-13)

Model: openrouter:openai/gpt-6.3-astra, high effort. Parts 3-5 ran ($7.40); parts 1-2 failed
(OpenRouter credits, HTTP 402). Each finding below was read against the code at 16e394d.

| # | Finding | Verdict | Notes |
|---|---|---|---|
| P4 #2 | Upload goes ahead after a reviewer rejects/holds | **Real** | `upload_due` picks the batch, `refresh_review` syncs Kitsu, but nothing re-checks approval before `upload_one`. Window: replan to that item's upload. |
| P4 #3 | Show's `min_lead_minutes` override can publish at once | **Real, latent** | `upload_due` uses the base value (youtube.py:727), `upload_one` the show's (:806). No show overrides it on the NAS today. |
| P4 #8 | Studio attach vs auto upload overwrite each other | **Real, narrow** | attach's "already uploaded" check is before the API calls, not re-done under `jsonstate.update`; it then replaces the entry. |
| P4 #7 | attach drops fields outside a whitelist | **Real** | youtube.py:983 keeps 8 keys and replaces the entry under the lock; anything else on it is lost. |
| P4 #1 | Two upload processes double-upload | **Not reachable normally** | serve's job is guarded by `running("upload")`; needs a hand `clippa upload` at the same time. |
| P4 #6 | Finalize silently drops a missing part | **Real** | finalize.py:78 filters parts whose file is missing, no warning, and records the subset as `joined`. |
| P4 #4 | Crash recovery duplicates/drops video | **Real, small** | State saved every 10 s, bytes at once: up to ~10 s duplicated after a crash; a part saved with `segments=0` but with data is left out of the join. |
| P4 #5 | Second recorder finalizes another's stream | **Not reachable** | Only one recorder runs; would need two watchers on one root. |
| P5 #3 | `cat >` truncates clipper.toml before sending | **Real** | deploy/record/deploy.sh:105, only with `CLIPPA_TOML` set. No tmp + mv. |
| P5 #2 | ssh failure taken as "no clipper.toml" | **Real, guarded** | Also needs a `./clipper.toml` in the checkout, which there isn't (AGENTS rule). |
| P5 #8 | Hub deploy replaces .env before checking the data dir | **Real, low** | deploy/hub/deploy.sh:78-81: a wrong `CLIPPA_DATA` leaves the new .env in place after the error. |
| P5 #9 | Clone URL with credentials echoed to logs | **Latent** | `echo "cloning $REPO"`; the origin here has no credentials in it. |
| P5 #10 | Hindsight URL with credentials in logs/Discord | **Latent** | Only if userinfo is put in `HINDSIGHT_API_URL`; the token is a separate header here. |
| P3 #20 | Worker that lost its lock still starts a stage | **Real** | worker.py:358 ignores `run.save()`'s False before `subprocess.call`. One-line fix. |
| P3 #31 | Retake publish retry undoes an approval | **Real, narrow** | retake.py:1942: on retry the revision is unchanged, so `_comment(..., "wfa")` puts an approved item back. Needs Discord to fail after Kitsu, then an approve before the next pass. |

## Parts 1-2 (rerun 2026-12-13, $7.00): spot checks

| # | Finding | Verdict | Notes |
|---|---|---|---|
| P1 #1 | `upload --next 0` runs a real upload | **Real** | cli.py:1040 `if args.next:` with no default: 0 is falsy and falls through to `upload_due`. Fix: `is not None`. |
| P2 #1 | Two processes reclaiming a stale lock both get it | **Real, after a crash** | jsonstate.py:158: stat-then-unlink isn't atomic; B can delete the lock A just re-made. Only when a stale lock exists. |
| P2 #3 | Temp file names collide across NAS clients | **Plausible** | jsonstate.py:76 uses pid + thread id; serve, bot and worker are separate containers with their own small pids. Matters only for an unlocked `write()`. |

# Lolcow Cinema check-in: 2026-11

Written 2026-12-01 by the monthly check-in task (#42). Sources: `2026-11.md` and `2026-11.csv` (refreshed
2026-12-01 17:03 UTC; YouTube Analytics runs about two days behind), and `clippa costs --month 2026-11`.
The report and CSV were written to the NAS share (`//192.168.0.155/docker/clipper/reports/analytics/`), not to
the repo. Nothing was changed: these are suggestions for you to accept or skip.

## The month

- **Views 31,939 (-54% vs October), watch time 680 h (-45%), subscribers +230 (-6%).** 401 uploads
  (137 Shorts, 262 segments, 2 compilations), up from 171 in October's 13 days. The drop is mostly October's
  H3 wave ending: H3/Ethan Klein/Teddy Fresh/Harley videos are 88 of November's uploads and 7.9k of their
  28.3k lifetime views (28%), down from 72% in October.
- **Where views came from:** YouTube search 45% (14.4k, **3x October's 4.8k**), Shorts feed 28% (8.9k,
  down from 21.2k), subscriptions 12% (3.8k, down from 35.1k: that was H3 traffic), advertising 7% (2.1k,
  the paid ad week; leave those videos out of organic judgements).
- **Shorts still carry reach, segments watch time.** 7-day medians: Shorts 47 (n=107, 66% watched),
  segments 8 (n=212, 26% watched). Segments gave 13,280 7-day watch minutes vs 2,404 for Shorts. By show:
  Kino Shorts 78 (n=52), Chud Shorts 70.5 (n=10), Don's Shorts 31 (n=45); segments 9 / 7.5 / 8. 116 of 212
  segments had under 10 views in their first week.
- **Segments have a search tail.** Segments published before 11-15 had a median of 8 views at 7 days
  but 13-16 lifetime. Chud's segments have 4,572 lifetime views from 1,213 in week one (Rags/EFAP 2,573).
- **People in Short titles:** non-H3 Shorts naming PPP median 77 (n=35), Andy 111.5 (n=6), Chud 70.5
  (n=10), DSP 53 (n=14), Don 25 (n=19), The Quartering 30.5 (n=32).
- **Cost: $244.55** ($56.44 estimated). The running pipeline (score, segments, meta, thumbs, transcribe,
  review, x, weekly) was about $131, roughly $0.33 per upload and $4 per 1,000 views (October: about
  $0.40). The rest went to trials and side work: archive $36, `compare score` $35 (the v9 trial), code
  review $21, segments backtest $11. **thumbs ($39) was the largest pipeline stage**, more than
  segments ($29). Claude moved to OpenRouter on 11-26 at the same prices.

## Suggestions

### 1. Keep 4 Shorts a day (end the test as "keep")
**Change:** keep `short_times` at 11/15/18/20 and the three segment slots added on 11-29. Don't go back to 9.
**Numbers:** under 4 a day (from 11-19), Don's non-H3 Shorts had a 7-day median of 41 (n=7) vs 24.5 (n=28)
for 11-03 to 11-18. Kino's test Shorts have no 7-day numbers yet, but at 1-6 days old their median is
already about 72 (n=17; 985 for "DSP now orbits the show", 262 and 225 for two more). Kino's 11-03 to 11-18
Shorts had a full-week median of 57. The Shorts-feed total fell anyway (8.9k vs 21.2k) because fewer
Shorts went out and H3 cooled. Each Short gets more reach, though, which is what the test checked.
**Confidence:** medium. Don's n=7 is small, Kino's numbers are partial, and DSP stories were hot in the
last week.
**Check:** around 12-07, run `clippa analytics` and compare the full 7-day median of Kino's Shorts from
11-25 to 11-30 against 57. If it is under 57, try 6 a day.

### 2. Give Chud Shorts slots again
**Change:** see why no Chud Short went out after about 11-16 (only 10 all month, all in weeks 45-46).
Check whether `mix_shows` or `stale_days` let them go once there were 4 slots, or whether review held
them. If they were let go, give Chud Shorts a fair turn in the 4 slots (for example, one slot a day while
a Chud stream has approved Shorts waiting). Look first, and change config only once the cause is known.
**Numbers:** Chud Shorts had a 7-day median of 70.5 (n=10), second only to Kino and over twice Don's 31.
Two of the month's top 4 Shorts were Chud's (Russell Brand 988, Remembrance Day 631). Chud segments had
a median of 7.5 (n=82), and 50 of them had under 10 views in week one.
**Confidence:** medium for "Chud Shorts do well" (n=10). The reason they stopped isn't checked yet.
**Check:** at least 1 Chud Short every 2 days in December, with a 7-day median at or above Don's.

### 3. Fewer Chud segments, more Kino segments in the extra slots
**Change:** Chud's budget is segment 3 per 8 h (~4 a day for ~10 h), and it published 82 segments in
November, as many as Kino. Try segment 2 per 8 h for Chud and let the slots fill with Kino segments,
which went stale on 11-29 (20 approved).
**Numbers:** Chud segments: median 7.5 at 7 days, 61% under 10 views. Kino segments: median 9, 51% under
10. Both are weak, but Kino's top topics are much stronger (H3 Podcast 52, The Quartering 17). The
exception is Chud's long tail from search (the Rags/EFAP and Metokur pieces), so keep the Chud
segments about named YouTube people.
**Confidence:** low to medium. The medians are close, and search may still reward Chud over months.
**Check:** January's report, Chud segment lifetime views per upload for December vs November (a median of 13 lifetime
for those published before 11-15).

### 4. Write segment titles for search
**Change:** a meta prompt version (or a `house_style` rule) for segments only: lead with the
searchable names and the event ("Ethan Klein's Divorce Filing", "Rags", "Mr. Metokur's Plushie Ad").
Keep the punchline second. Shorts stay as they are.
**Numbers:** search is now 45% of views (14.4k, 3x October), and segments get most of their views after
week one. The Chud segments with the longest tails name the people and the topic plainly. The report
doesn't split traffic sources per video, so the link between search and segments is inferred.
**Confidence:** low. It's a hypothesis. A per-video traffic-source split in `clippa analytics` would
test it properly (a small feature, if you want it).
**Check:** the YouTube search share and segment lifetime medians in December vs November.

### 5. Try Sonnet for cover picks
**Change:** `[thumbnail] model` is Opus, and thumbs was the costliest pipeline stage ($39.27). Run
`clippa compare` (or a by-hand A/B on one stream) with Sonnet on cover picks for a few streams, and
switch if you can't tell the covers apart. If Shorts get covers made too, consider skipping them, since
the Shorts feed rarely shows a custom thumbnail.
**Numbers:** thumbs $39 vs segments $29 and meta $27. Sonnet costs about 1/5 of Opus per token, so this
could save about $25-30 a month.
**Confidence:** high on cost. Unknown on quality until you look at the covers side by side.
**Check:** December's `clippa costs` thumbs line, and whether you reject more covers.

## Not worth acting on yet

- **Hours and weekdays:** 20:00 (median 83) and 21:00 (113.5) look best, but they were Shorts slots, so
  the table shows the kind, not the hour. Sundays (median 21, 5,055 views) are about H3 days.
- **Score as a predictor:** for Kino Shorts, score 7 gives a median of 576.5 (n=20) vs 117 for score 6
  (n=57), with Spearman +0.36. Score predicts nothing for Don's Shorts (+0.00). For segments, chat heat
  doesn't predict views (Kino -0.02). The backtest rankers (`bt`, `model`, +0.22 to +0.38) do better
  than heat. That's a case for #258, view-based ranking, not a config change now.
- **Compilations:** 2 went out (16.5 median). That's fine for months without a big story.

## Last month's suggestions (all but 5 taken 11-02)

1. **More Shorts (6 → 9 a day): didn't work, and you already reversed it.** Non-H3 Kino Shorts fell from
   a median of 475 to 44 over weeks 43-46. The Shorts feed fell from 21.2k to 8.9k views. Your 11-19 test
   (4 a day) is the correction, and suggestion 1 says keep it.
2. **Big-story preset (`docs/big-story.toml`): never used.** No stream got it in November, not even for
   the Harley/H3 leaks wave on 11-19. Nothing to judge yet.
3. **Compilations only on big nights: worked.** 2 instead of a daily 9-plus. They had low views, but
   they no longer take slots.
4. **Fewer Channel 404 segments: neutral.** Don's segments (median 8, n=51) are now level with Kino's
   (9, n=79) because Kino fell, not because Don rose. His budget went back up to 9 on 11-22.
5. **Shorts without the show prefix: skipped.** Every Short still has the prefix, so there's still no
   data. The best Shorts lead with a person and a sharp claim after the prefix. That doesn't call for a
   change.

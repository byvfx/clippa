Nothing goes out before a person approves it. Review happens in
[Kitsu](https://www.cg-wire.com/kitsu), the record for every decision, with one production per
show and one episode per stream ([Kitsu](Kitsu) sets it up). The Discord bot mirrors each
item as a card with buttons, and the [war room](War-room) (a web page `clippa serve` serves)
shows what is live, where each stream is in the pipeline, the review queue and the upload
schedule, with bulk edits, undo, a cover editor and a drag-and-drop schedule. A second person
reviewing from a phone starts at [Reviewing](Reviewing).

## Decisions

Approve, reject, hold, or leave a note asking for a change. A note becomes a retake: the item
is re-cut or re-thumbnailed and comes back for review. An edit stays on the video it was asked
for: a note to start or end a compilation earlier or later moves its first or last part in the
compilation only (cut from the stream for it, `compilations/parts/`; the segment's own video
stays as it is), and trimming a segment leaves the compilations it's in as they were (each keeps
the segment's old in and out points, `parts_override` in `segments.json`). The middle of a
compilation can't be changed by a note.

### Retake plans

A note doesn't change anything by itself. Clippa reads it and writes a **plan**: what it will do,
one line an edit, with the times it will really cut at ("Starts 8.3 s later"; "starts 0.4 s
earlier than asked, at the nearest clean cut between words"), the other videos a trim cuts again,
and what it can't do. A number of seconds in a note or a reply is taken as asked: "start 3 seconds
later" moves the start 3 s, to the nearest gap between words, and the end you didn't mention stays
exactly where it was. A note without a number ("cut the setup") starts on a whole line. A plan
again after **Change it** that cuts where the last one did says "The same cut as the last plan",
and the model's one-line summary is left out when its numbers aren't the cut's (#507); a stream time
it quotes ("(9169.4 s)") is taken out, since the lines below give it as h:mm:ss (#521).
When a note could mean two things (the cover or the length?) the plan asks instead of guessing.
The plan waits for an answer where the note was left:

- **Apply** makes it, with no second model call: the item is cut again or re-covered and comes
  back for review as a new revision.
- **Change it** says what it should do instead. Clippa plans again from the note, its plans so far
  and every reply, as one conversation (a model call, about $0.02 a round).
- **Cancel** drops it; nothing changes, and the item stays in retake until you decide it.

While a plan waits, the item can't be approved: approving would pass the plan over and leave it
waiting. Apply or cancel the plan first. This holds in the war room (its Approve is dimmed, and a tap says why),
on Discord, in Clippa chat and with `clippa review approve`. Kitsu itself doesn't know about the plan:
setting the status to approved there still goes through (#534).

A plan that asks shows its question first ("Clippa asks: the cover or the length?") with
**Answer** in place of Change it: your answer goes into the conversation and Clippa plans again
(about $0.02), until a plan has something to make and an Apply. In Kitsu its note starts "It asks:";
reply with your answer. While a plan asks, a reply of "yes" or "no" is its answer, not Apply or Cancel:
write "apply" or "cancel" for those. A plan with edits and a question besides has Apply and Answer (#540).

The buttons are on the item in the war room ([War room](War-room#review-queue)) and on the plan's
message in the stream's Discord thread; the war room's retake links that message. On an older
stream, whose thread Discord's app no longer lists, the review channel also gets a one-line link
to the plan, and to the card that comes back after Apply or Undo (`[discord] old_thread_hours`,
[Discord app](Discord-app)). In Kitsu the plan is a `[clippa]` note on the task: answer it with
Kitsu's **Reply** under that note, or with a new comment that keeps the retake status. "apply"
(or "yes", "ok", "do it") applies it, "cancel" (or "no") drops it, and anything else changes it.
A note left in the war room or with Discord's Changes while a plan waits is a reply too. Two
Kitsu replies before Clippa reads them (a correction, then "apply") are both taken: the
correction is planned again and asked again. An answer on an older round of the plan (an
earlier Discord message, or a Reply under an earlier round's note) is refused; answer the plan
that's waiting now. A Reply under a plan's note after the plan was applied or cancelled changes
nothing, and Clippa's note on the task says so.

A plan that moves the cut carries a short preview: for each end it moves, `[retake] preview_s`
(6 s) of how it is now and how the plan would make it, labelled BEFORE and AFTER (local ffmpeg
from the stream's source, no model). It plays under the plan in the war room and comes attached
to the plan's Discord message, so a changed end can be checked before Apply (a card's excerpt
is only the first minute).

A video that's up on YouTube keeps its cut, layout, cover and description: a plan for it changes
only the title, and applying it renames the video on YouTube. A plan applied after its video
went up is asked again with what it can still do. `[retake] confirm = false` applies every plan
straight away, as before 2026-12.

A trim's words count what the cut really makes: a segment or a compilation starts on the
keyframe before its new start (its cut copies the stream), and a compilation's length is its
parts, not the stream between them.

A **story** ([Story dossiers](Story-dossiers)) is trimmed through its edit: the plan says which
cards and parts the new start and end leave out and how far the part an end lands in moves in its
own video (a card is kept whole), and Apply writes `story.json` (the old one kept beside it) and
cuts the story again. The planner sees the story piece by piece, so a note about one part ("make
the Denny Love part shorter", "drop the JD part") shortens or leaves out that part alone, its
lead-in card with it when it goes, and the cards around it stay. A plan that would change nothing
(an end that lands in a card) says so and has no Apply (#545). A **Short's cover**, once Shorts' covers go up (`[youtube]
short_thumbnails` with enquirer covers), is drawn from its clip's: a plan for it says the clip's
cover changes too.

**Undo** puts an item's last retake back in one step: its cut, layout, title, description,
hashtags, cover words and the cover itself as they were before it (kept in `review/before/`, so
no new pick and no model call), sent for review as a new revision. It's on the retake in the war
room, on the retake's Discord card (**Undo retake**) and in [Clippa chat](Clippa-messenger)
("undo retake c03"). A description or hashtags that were empty before are cleared again, a
Short with several scenes gets its scenes back, and a Short's cover comes back with its clip's
(the cover it is drawn from). Not for a music change (the Music list sets those back) or a video
that's on YouTube already, nor a Short's cover once its clip is.

A Short's or a clip's Undo puts the kept video back rather than cutting it again: no encode, and
its preview goes to Kitsu as it was. That holds while nothing the cut is made from has changed
since the retake. If its layout, captions, music fixes or encode settings did change, it is cut
again from the old in and out points, and the retake says so ("cut again from the old points"). A
layout or `--no-tighten` you chose after the retake stays.
A segment, a compilation or a story is always cut again; those cuts are stream copies, so that
is quick (#508).

A reject never starts a retake. When its reason reads like a fix ("say PPP, not Andy", "starts
too late", a wrong name in the title), the war room's toast for the reject offers **Make it a retake**,
the item window shows it in place of the Retake note pencil (<kbd>C</kbd> does the same), and
the bot's reply to the Reject has **Make it a retake instead**: each asks what should change,
starting from the reason, and sends it back as a retake note. Otherwise the reject stays.

A line of the note that starts with a time is pinned to that moment of the video: `0:12 — cut
here`. The war room's **Note here** writes the time for you ([War room](War-room#review-queue)),
and a line typed that way in Kitsu or on Discord counts the same. The retake planner gets each
pinned moment on the stream's clock as well as the video's (through a Short's cut pauses and a
compilation's parts), so it cuts where you paused rather than guessing from words like "around
when he laughs". Approved items are scheduled and
uploaded ([Scheduling and uploads](Scheduling-and-uploads)). `clippa review status` shows the
decisions and what's scheduled (`--sync` reads Kitsu first).

### From the command line

Every decision on a card (approve, reject, hold, pin, a note, the text edits) has a `clippa review`
command. Each one goes through the same code as the
bot and the war room and writes the same decision to Kitsu, so it's the surface for a script, for
[Claude on the NAS](Claude-on-the-NAS), or for a terminal when the phone is out of reach. An
`item` is `kick-131151926/c03_t01`, or just `c03` / `s02` when only one stream has it.

| Command | Does |
|---|---|
| `clippa review list [stream]` | items waiting for a decision, with Kitsu links and previews; `--all` every item, `--no-sync` skips reading Kitsu, `--json` |
| `clippa review approve item [text]` | approve, with an optional comment |
| `clippa review reject item [text]` | reject, with the reason |
| `clippa review changes item text` | a retake note: a [plan](#retake-plans) follows, as from any other surface |
| `clippa review reopen item` | back to waiting for approval |
| `clippa review hold item` | keep it out of the schedule; `--off` releases it |
| `clippa review pin item "YYYY-MM-DD HH:MM"` | pin a release time (a date alone works); `--clear` unpins |
| `clippa review retitle item text` | a new YouTube title; a video that's up is renamed on YouTube too |
| `clippa review thumbtext item text` | new words on the cover |
| `clippa review description item text` | a new description, without its hashtag line |
| `clippa review hashtags`, `tags`, `playlist` `item text` | the hashtags closing the description, the YouTube tags, the playlist |

`description`, `hashtags`, `tags` and `playlist` also take `--file F` (`-` reads stdin) for text
that's awkward to quote.

What the command line can't do yet: answer a retake plan (Apply, Change it, Cancel), Undo a
retake, or Make it a retake. Those are on the war room, Discord, Kitsu replies and
[Clippa chat](Clippa-messenger). `clippa retake` plans the notes that are waiting (`--items c03
--comment "..."` tries a note of your own), but its answers come from those surfaces. `--dry-run`
makes no cut and stores no plan, but it isn't free or read-only: each plan is a model call (about
$0.02), and it reads Kitsu first, which updates `review.json` and can carry over cover-word edits
made there; add `--no-sync` to use `review.json` as it is. The agent tools (#365) are where they'd land.

`clippa review publish <stream>` sends a stream's previews to Kitsu and posts its cards
(`--no-notify` skips Discord, `--only shorts` sends one kind, `--force` sends unchanged items as
new revisions). An item whose video hasn't changed since it went to Kitsu isn't sent again, even
when its preview was pruned: no re-encode, and its approval stands. The worker runs it as its last
stage; don't run it by hand without a reason.
`clippa review notify <stream>` posts the cards again: `--items c01,s02` only those, `--force`
reposts ones already posted.

## Pre-flight checks

Before an item reaches you, `clippa review publish` looks at it the way you would
(`clippa review check <stream>` by hand; `[review] checks = false` turns it off):

- **Text**: the `[checkup] words` ("hosts" and the like), YouTube's limits, a word `[bleep]`
  would mask, no description.
- **A Short's webcams**: frames of the rendered Short through the face detector. A webcam panel
  with no face in most frames, or a face cut off at the panel's edge (an eye, the nose or the
  mouth past it; a chin past the edge is only someone leaning in), is a finding. The webcam
  panels are the ones marked `cam = true` in the show's layouts (or `focus = "face"`); a layout
  with neither isn't checked. The mark doesn't change the picture, so adding it renders nothing again.
- **The cover**: the face on it against the person the cover is meant to show, by the known
  faces ([Faces](Faces)), and one vision call (`[review] check_model`, about a cent a cover) on
  the finished cover: the right person, a face cut off, words that don't read.
- **The subject**: a person the title names whom the transcript around the item never names
  (and its segment isn't about), and a segment or compilation whose first `[review]
  open_minutes` (15) name someone else three times or more and its subject never: the cut may
  start on another story.
- **Music** ([Pipeline](Pipeline#music)): what the music check left in the video's file. A known
  song left in and not cleared in `[music] allow` is bad; with `[music] block_upload` (on by
  default) the schedule also holds the video until its fix is cut or the song is cleared (`clippa
  schedule` lists why, "0:42-1:10 "Free Bird", Lynyrd Skynyrd left in; [music] block_upload"), and
  the upload checks again just before it goes, so a plan made earlier can't send it.
  Other music left in for longer than `[music] warn_s` (5 s) is a warning, unless someone kept it
  by hand (**Keep, I listened** in the war room's [Music list](War-room#music)). These need no model: they're read again on every run, and after a Save in the war
  room's Music list, so **Cleared** takes the finding off every video of the stream without
  checking the rest again.

The text checks read the title, description, hashtags and tags as they'll upload: a change you
made in Kitsu (as of the bot's last sync) over the draft's. What it finds goes in the stream's `checks.json`, the Kitsu **Checks** column, a Findings field
on the Discord card, the war room's ⚠ badge and item window, and `clippa status` ("2 with check
findings"). An item is checked again only when something it reads changed (`--force` to check
anyway; `--dry-run` prices the vision calls; `--no-vision` skips them). A check that fails is a
finding too; one that failed on OpenRouter's in-flight budget (a moment's crowding) is checked
again on the next run. A missing OpenCV is the exception: a cover face match, or a Short frame that
actually goes through the webcam check, needs it (`uv sync --extra faces`, the same extra as
[Faces](Faces)). Without it the run stops after the other items have been saved, instead of
recording a bad cover; those items are saved with their text findings and a `not fully
checked` finding that names the fix, and no signature, so the next run checks them again
without `--force`. An OpenRouter spending limit stops a run the same way: what was checked is
kept, and the rest get a `not checked` finding. The review stage of a publish doesn't stop on
either: the items go to Kitsu with that finding in the **Checks** column, and the results that
still match their files are left as they are. One saved from that failure before (a cover check that
failed on the import) is checked again without `--force` too. Findings don't stop anything: they say
where to look, and an item with any waits for you rather than
[approving itself](#approval-by-silence).

## Approval by silence

A show can let its clean items approve themselves: `[shows.<key>.review] auto_approve = true`
(off by default). Every 10 minutes serve runs `clippa review auto`, which approves an item when:

- nobody has acted on it: no decision, hold, note, edit or reopen, from Discord, the war room,
  the command line or Kitsu itself. Anything you do leaves it to you for good (a hold Clippa
  set itself, for [other voices](#shorts-held-for-other-voices), only while it's on);
- its [pre-flight checks](#pre-flight-checks) found nothing (run again just before, so an item
  re-rendered since is checked anew). Once an hour the job also checks again the items held only
  by their findings (or by a check run that failed), so a stale finding clears itself once what
  it read or the checks' version changes; one that still holds costs no vision call. That updates
  `checks.json` (the war room, the card, `clippa status`) and the Kitsu Checks column (Clippa's
  own column: a change there never counts as your edit). Shows without auto-approval get the same
  hourly recheck of their pending items with findings, so their ⚠ badges don't go stale, as long as
  one show has it on (serve's job runs only then). An item that is no longer one of the stream's
  review items is left out until its checks change. An item never checked still waits for you;
- its score is at least its kind's floor (`auto_min_short = 6`; picks, segments and compilations
  are 0, which leaves them to you);
- it has been in review `auto_grace_minutes` (120).

The approval is an ordinary Kitsu decision with the rule in its comment ("Approved automatically:
no action in 120 min, checks clean, score 7"), and the item is scheduled at once. Until then its
Discord card and war room window say "approves itself Sat 14:30 unless you act", or why it waits
for you ("waits for you: score 5 under 6"). `clippa review auto --dry-run` lists the same for
every open item without changing anything. To take one back, reopen it or reject it: an upload
stays private until its publish time.

A **pre-show** approves itself at publish when its checks are clean (`auto_preshow = "now"`;
`"grace"` gives it the window, `"off"` leaves it to you). Pre-shows go public the moment they
upload, so nobody will have seen one before it is public. Stories and one-offs always wait for you.

The approval holds the stream's `auto.json` lock only for the Kitsu decision itself, and gives
Kitsu 25 s for it, so your own action at the same moment (which waits up to 60 s for that lock)
always lands after it and wins. If Kitsu takes the approval but its answer is lost, the next pass
sees it in Kitsu and counts it as automatic, not as yours.

`clippa doctor` (role serve) says which shows have it on and warns when serve, which does the
approving, isn't running. A new revision of an item (a re-render) takes an automatic approval
back: the item is judged again. What happened is kept in the stream's `auto.json`. The weekly [audit](Audit) counts the items that
approved themselves, and the [checkup](Checkup) names any that a person then rejected, reopened,
held or sent back: the rule let through something it shouldn't have. A pin or an edit doesn't
count, and neither does one taken back in the war room or on Discord (a hold released, or the war
room's undo of a reject, send-back or reopen back to approved). On the past Shorts (11-14), the
rule at 6 would have approved 105 of 181 approved Shorts by itself and one of four rejected ones
("too much Jer", a taste call the window is for).

## Shorts held for other voices

A Short whose voices other than the show's own people (`[meta] cast`) run over `[scoring]
max_source_audio_s` (5 s) arrives held: the speaker tags count the seconds of `[?]` voices
(usually a video being played) and other names, and the Kitsu "Other voices" column and the
Discord card show them ("22 s of other voices (limit 5 s)"). Pass B is meant to drop those, but
some got through. Watch it: if the show's commentary carries the moment, release the hold and
it schedules as usual; otherwise reject it or ask for a trim. A hold you release isn't put back,
and a re-cut under the limit comes off hold by itself. It needs speaker names
([Speakers](Speakers)); a show without them is not checked. `[shorts] hold_source_audio = false`
turns it off.

## Alerts

The bot also DMs you when something needs you (`[notify]`): a stream ready for review, an
upload failing, a stage failing after its retries, recorder trouble, the streams share
filling up, a daily digest at 09:00, and the morning [checkup](Checkup) report. Quiet hours
(00:00-08:00) hold them until morning. `clippa alert test` sends a test DM; `clippa alert
digest` prints today's digest (`--send` DMs it now too); `clippa alert send "text"` queues one of
your own (`-` or no text reads it from stdin). Its kind is `checkup` unless `--kind` names
another kind (a kind left out of `[notify] kinds` isn't sent).

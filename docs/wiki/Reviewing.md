You approve what goes out. Nothing is uploaded without a person's approve, and every decision
lands in Kitsu whichever surface you make it on. Four surfaces; pick what fits the moment:

| | Discord | Kitsu | War room | Clippa chat |
|---|---|---|---|---|
| Where | the server's review channel, a thread per stream | `http://<host>:8090`, your login | the page `clippa serve` serves; on a phone through the tailnet | beside the war room, or its own page at `/chat` |
| Good for | the phone, one card at a time | the detail: columns, comments, every revision | the queue at once, bulk edits, covers, the schedule | saying it in your own words, several items at once ([Clippa chat](Clippa-messenger)) |

## Getting in

- **Discord**: the operator runs `clippa review invite <your user id>` (Discord → Settings →
  Advanced → Developer Mode on, then right-click your name → Copy User ID) and restarts the
  bot (`clippa services restart bot`, [Getting started](Getting-started#stop-and-restart)).
  Until then the bot answers "You're not on this bot's allowlist".
- **Kitsu**: a login from the operator ([Kitsu](Kitsu)); the show is a production you are on.
- **War room**: a link from the operator, `https://<name>.ts.net/?key=...` through their
  tailnet; open it once and it keeps a cookie for a year ([Phone access](Phone-access)). Your
  phone has to be on the same tailnet. (The war room listens on localhost only unless the
  operator sets `[warroom] host = "0.0.0.0"` and a token; only then is `http://<host>:8765/?key=...`
  on the LAN an option.)
- **Clippa chat**: the same link and cookie as the war room. It sits at the war room's side, or
  open `/chat` on its own; on a phone the buddy list folds away ([Clippa chat](Clippa-messenger)).

## The card (Discord)

Each stream has its own thread in the review channel. Discord's app lists only recent threads,
so a card or a retake plan posted in an older stream's thread also gets a one-line link to it in
the review channel itself.

The thread's first message counts what is in review. After the fast lane it says the clips and
Shorts are in review and the segments are next; it is edited as more cards are posted, and says
the stream finished processing once the segments are in.

Each item is one card: the preview (480p, the first 60 s of a long item), the Kitsu link, and
buttons. The title leads with the status and a word, then the YouTube title (`⏸ Held · …`,
`⚠ Finding · …`, `⏱ Auto-approve · …`, `✓ Approved · …`, `✓ Auto-approved · …`,
`✂ Re-split · …`, `✕ Rejected · …`, `✎ Changes · …`). Approve green is the same green as the
logo, so the card always shows the icon and the word as well as the color. The first line of
the card is that status in a sentence. Times and scores render in a mono face. The footer is
`clippa`, the item, and "Clippa stays up. You stay in charge."

A **Findings** field lists what the [pre-flight checks](Review#pre-flight-checks)
found (a face cut off, the wrong person on the cover, a title naming someone the item never
mentions): look there first. When the show [approves by silence](Review#approval-by-silence), an
**Auto-approve** field counts down with a live timestamp, or says why the item waits for you;
any button you press leaves it to you. A segment longer than `[segments] split_over_s` (0, off,
unless a config sets it) is marked **Re-split**, and its Re-split button sits on a third row.
A press adds one Kitsu comment; pressing again adds none until `clippa segments` runs again. A
segment over the limit that has no card yet gets a Re-split notice in the thread; its button
records the ask (`resplit_asks.json`, a second press says it was already flagged) and names
`clippa segments <stream> --force`, the model call that splits it again.
**Approve**. **Reject…** with a reason. **Changes…** says what to change:
Clippa writes a retake plan and posts it in the thread with **Apply**, **Change it…** (**Answer…**
when the plan asks a question) and **Cancel** ([Review](Review#retake-plans)), with a video of each end a trim moves, before and after; on
Apply the item is cut again or re-covered and comes back as a new card, with **Undo retake** to put
it back. A reject whose reason reads like a fix offers **Make it a retake instead**. **Hold / release** keeps it out of the
schedule until you release it. **Reopen** undoes a decision. **Pin time…** sets its publish time.
**Retitle…** edits the YouTube title, description, hashtags, tags and playlist in one form.
**Thumbnail text…** changes the cover's words; the new cover replaces the old one. Slash
commands: `/status`, `/pending`, `/item`, `/schedule`, `/post`. Discord has no bulk approve:
each card is its own. For several at once, tick them in the [war room](War-room#review-queue) or
ask [Clippa chat](Clippa-messenger#several-at-once) ("approve s07 and s09").

## The same words on each surface

| What you mean | Discord | Kitsu | War room | Clippa chat |
|---|---|---|---|---|
| Yes, publish it | Approve | status **approved** (or done) | Approve (<kbd>A</kbd>) | "approve s03" |
| No | Reject… | status **rejected** | Reject (<kbd>R</kbd>), with the reason | "reject s03 too long" |
| Change it and show me again | Changes… | status **retake** with a comment | Send retake note (<kbd>C</kbd>) | "retake s03 start at the laugh" |
| Answer a retake plan | Apply, Change it…, Cancel on the plan's message | Reply under the `[clippa]` plan note, or a new comment: "apply", "cancel", or what to do instead | Apply, Change it, Cancel | "apply c03", "change plan c03 …", "cancel plan c03" |
| Put the last retake back | Undo retake | (not here) | Undo on the retake | "undo retake c03" |
| A reject that's really a fix | Make it a retake instead | status **retake** with a comment | Make it a retake | "retake c03 …" |
| Back to waiting | Reopen | status **wfa** (waiting for approval) | Reopen | "reopen s03" |
| Keep it back for now, or let it go | Hold / release | the **Hold** column | Hold / Release (<kbd>H</kbd>) | "hold s03", "release s03" |
| Publish at this time | Pin time… | the **Publish at** column | Pin, Unpin | "pin s03 friday 9am" |
| Fix the words | Retitle…, Thumbnail text… | YouTube title / description, Thumbnail text columns | the item's fields | "retitle s03 …", "cover text s03 …" |
| Several at once | (one card each) | (one task at a time) | tick them, then the bar | "approve s07 and s09" |

Once it's done, Discord, the war room and Clippa chat say the same word: **Approved**,
**Rejected**, **Sent back for a retake**, **Reopened**, **Held**, **Released**, **Pinned**,
**Unpinned**, **New thumbnail text** (one table, `actions.DONE_WORDS`).

The war room's buttons and keys are on [War room](War-room). Approved items go into the next
free slots and are uploaded private with a publish time ([Scheduling and uploads](Scheduling-and-uploads));
a hold or a pin moves them. A Short that arrives **held** carries other people's voices over the
limit ([Review](Review#shorts-held-for-other-voices)): release the hold if the show's own
commentary carries it, reject it or ask for a trim if not.

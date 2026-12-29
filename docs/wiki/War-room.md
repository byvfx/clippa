A web page for running the review and the schedule. `clippa serve` serves it together
with the background jobs (`http://localhost:8765`, `[warroom] port`); `clippa warroom
--open` runs the page on its own and opens it in the browser. `clippa serve --port N` and
`clippa warroom --port N` use another port for one run. It
shows what is live, where each stream is in the pipeline, the review queue and the upload
schedule. Press <kbd>?</kbd> on the page for every keyboard shortcut.

## Pages and the top bar

The page bar under the top bar has eight pages, one on screen at a time: **Review** (the queue,
with the item open beside it; the page opens here), **Schedule** (Next up, the Week or the Timeline, and the tray of items with no slot),
**Pipeline** (the streams and Health), **Money** (Costs, Modal and API usage), **Stats** (the
analytics), **Library** (the cast library, and where faces are named), **Research** (News, Blinds
and Investigations) and **Settings** (the keys, the keyboard shortcuts and the look). The browser
remembers the page. Review counts what waits for you; Schedule counts the approved items with no
slot. Library, Research and Settings open today's windows from a tile each for now.

The top bar is one row: the live shows, four widgets, **Search**, **Chat** and **⋯**. When the
live shows don't fit beside the rest (a narrower window, the chat open, a show gone live), they move
to a row of their own under it, whole, rather than wrapping inside the bar.

- **Uploads**: the last 24 hours against `max_per_24h`, as a meter. Opens Schedule.
- **Spend**: this month's model and Modal spend, the Costs panel's total. Opens Money.
- **Pipeline**: how many streams are recording (● live) or running, or idle. Opens Pipeline.
- **The health light**: green when serve and the bot are up and the numbers are fresh, amber past
  45 s or when a job failed, red past 2 min, when serve or the bot is down or the Kitsu sync
  failed. Hover for what's wrong and how old the numbers are. Opens Pipeline.
- **⋯** has the actions that change things: Sync Kitsu, Replan, Undo…, the log, the keyboard shortcuts.

## Search and the G keys

<kbd>Ctrl</kbd> <kbd>K</kbd> (<kbd>Cmd</kbd> <kbd>K</kbd> on a Mac), or **Search** in the top bar, opens
one box that reaches everything: the eight pages, an item by its title, show, kind or name
(`s07`), the ⋯ actions, the Cast, News, Blinds, Investigations and Keys windows, the other look,
the Clippa chat, a live show and the queue tabs. Type a few letters, pick with <kbd>↑</kbd>
<kbd>↓</kbd>, <kbd>Enter</kbd> runs it, <kbd>Esc</kbd> closes it. It shows the best 8 items; the
queue's own search box finds the rest. On a phone it is **Search…** under **More** in the bottom bar.

<kbd>G</kbd> then a letter jumps to a page from anywhere but a box: <kbd>R</kbd> Review,
<kbd>S</kbd> Schedule, <kbd>P</kbd> Pipeline, <kbd>M</kbd> Money, <kbd>T</kbd> Stats,
<kbd>L</kbd> Library, <kbd>F</kbd> Research, <kbd>,</kbd> Settings. An item open on top of the
page closes first (it asks about unsaved edits). The number keys still switch the queue tabs.

The page used to have a Layout button for dragging panels between columns and saving layouts
(`[paths] warroom_layouts`); the fixed pages replace it (2026-11-18), and a saved-layouts file
left on the share is no longer read.

## The chat at the side

The [Clippa messenger](Clippa-messenger) sits at the right of the page: tell Clippa what to do
without leaving the war room. It is the `/chat` page itself in a frame, so it is the same chat
(the same topics, history and cards) wherever you open it. **Chat** in the header, or
<kbd>M</kbd>, shows or hides it, and the browser remembers which; <kbd>M</kbd> also puts the
cursor in its box, and <kbd>Esc</kbd> there hands the keys back to the war room. **↗** opens
`/chat` on a page of its own. While it is hidden, the Chat button counts Clippa's new messages.
On a wide screen the page makes room for it; narrower, it lies over the right edge and the live
player moves left of it. On a phone it is the **Chat** tab at the bottom instead, so it never
covers the review cards.

## Looks

The war room and its chat wear one look, picked on the Settings page (or **Look** in the
chat's buddy list): `warroom`, the default, or `millennium`, the alternate, the same two as the
[Clippa messenger](Clippa-messenger#looks) (`retro` and `pager` were retired on 2026-11-18; a
browser that had one picked goes back to the default). The browser remembers the pick and its
other tabs follow it, `/chat` included. A look is one file in `clippa/web/themes/`; see
[Looks](Clippa-messenger#looks) for what goes in one.

`warroom` looks like a video editor: dark panels edge to edge with flat title bars, one blue
accent for what is selected, a colour per show, and green, amber and red for status only. The
interface is set in Inter and the numbers, times and ids in JetBrains Mono, both shipped in
`clippa/web/fonts/` (SIL Open Font License, the licence files beside them), so the page loads
nothing from outside. The icons are one line set, drawn in the page itself. While a panel waits
for its first numbers it shows a grey outline of its rows.

## Live shows

Click a live show's chip to watch it in a player on the page or on kick.com in a new window;
the chip also says whether the NAS is recording it, and whether the show approves its clips
by itself: **AUTO** in green when `[review] auto_approve` is on for it, a faint *manual* when not.
Hover the chip for which kinds of clip approve themselves, from what score, after how long
([Review](Review#approval-by-silence)).
Shows in `[warroom] hide_shows` (e.g. `["trish", "blade"]`) are left off these chips and the
show filter; their streams and items still appear.

## Review queue

Click a card and the item opens in a pane beside the grid, about 40% of the width; drag the
pane's left edge to make it wider (the browser remembers). <kbd>J</kbd> / <kbd>K</kbd> move it
along the queue, opening it if it was closed, and <kbd>Esc</kbd> or ✕ closes it. Below 1100 px,
on a phone, and from any other page (a schedule slot, say) the item opens on top instead.

Each card shows its show as a small tag in that show's colour, the same colour on every page
(`--show-1` to `--show-6` in each look, in `[shows]` order; a show not in `[shows]` is grey), and
the title without its "SHOW NAME |" prefix, which the tag already says (hover for the full title).

A Short's card is phone-shaped: a 9:16 still of the Short itself, captions burned in as they'll go
out, with its words beside it, rather than its cover. The war room makes the still (`lowres/<key>.jpg`
beside the preview, from its low-res copy, 2.5 s in) for each Short waiting for review, with the
low-res copies; until it's there, a desktop shows the video's frame and a phone its cover, if it has one.

The tabs along the top are Waiting, Changes, Approved, Uploaded, Rejected, All and **Retakes**:
the items with a retake, newest first, each card with its last note, when it ran, what it cost and
what it did (the Retakes panel before 2026-11-18). A retake note's item leaves the list it was in,
and its plan arrives here a minute or so later: the toast says so, with a **Retakes** button, and the
tab carries a count of the plans waiting for your answer. A retake plan waiting for an answer shows on
its card and in the open item, with the replies so far: **Apply retake**, **Change it** (asks what it
should do instead) and **Cancel**. The item's own **Approve** is dimmed until the plan is answered, and a tap on it says why ([Review](Review#retake-plans)). A plan that asks a question shows it in a box above the plan, with
**Answer** (it prompts with the question) in place of Change it ([Review](Review#retake-plans)), and a trim's before/after video
under it. An item's last retake has **Undo** (it puts back what the retake changed, as a new
revision), and a rejected item whose reason reads like a fix has **Make it a retake** in its window, in amber in
place of the Retake note pencil, and the reject's toast offers it too.
A rejected item has **Reopen** beside Approve, to send it back to waiting.
**Hold** keeps an item out of the schedule; on a held item the same button reads **Release**, in the
hold's color, and on a phone a release asks first.
When Waiting is empty it says "Nothing
waiting" and when the next upload goes out.

It works from the keyboard:

| Key | Does |
|---|---|
| <kbd>J</kbd> / <kbd>K</kbd> | next / previous item |
| <kbd>A</kbd> | approve |
| <kbd>R</kbd> | reject |
| <kbd>U</kbd> | reopen: an approved or rejected item back to waiting |
| <kbd>C</kbd> | retake note |
| <kbd>H</kbd> | hold |
| <kbd>Space</kbd>, arrows | play, seek the video |
| <kbd>O</kbd> | pop the video out into its own window |
| <kbd>B</kbd> | Who's this? (a face on the paused video) |
| <kbd>M</kbd> | show or hide the [chat](#the-chat-at-the-side) |
| <kbd>1</kbd>–<kbd>7</kbd> | the queue tabs (7 is Retakes) |
| <kbd>/</kbd> | the search box |
| <kbd>Ctrl</kbd> <kbd>K</kbd> | [search everything](#search-and-the-g-keys) |
| <kbd>G</kbd> then a letter | [jump to a page](#search-and-the-g-keys) |
| <kbd>Esc</kbd> | close the item |

Each card shows the item's score (when it has one) and, under the hook, one line on why it was
picked: the editor pass's reason for a clip or a Short (or the model's for a [hand pick](Pipeline#shorts-from-a-stretch-you-name)),
the segment score's reason for a segment; items with neither, like a compilation, have none. Hover it for the whole line; the open item shows
it in full under **Why**.

An item with more than one revision has **compare** beside its revision number: the cut before
its last retake and the new one, side by side and playing together from the start (on a phone one
at a time, **Before** / **After** switching at the same moment), with what changed above them
(in and out points moved by how much, the length, the title, the cover words, a new cover, a
Short's layout) and the note that asked for it, and **Approve the new cut** under them. A retake
keeps the item as it was, its last one only: `review/before/<key>.r<revision>.mp4` (a hard
link where the disk allows, so it costs nothing; a copy otherwise) and a copy of its cover. A
revision with no retake behind it (made before 2026-12, or by a re-cut since) is compared with
the one before it, fetched from Kitsu the first time and kept there too.

In the open item, **Note here** pauses the video and starts a line of the retake note at that
moment (`0:12 — `; on a phone, play it, tap the scrubber, then Note here). Each pinned line is a
mark under the video, amber for the note being written and grey for the last one sent; click
one to go there. The retake planner uses the times ([Review](Review#decisions)).

<kbd>Tab</kbd> reaches the card titles, schedule slots and live chips too; <kbd>Enter</kbd> or
<kbd>Space</kbd> opens them. The card buttons name their key on hover.

The search box looks through every stream's titles, descriptions, topics and hashtags, and
what is said in each video (its captions). Show, kind, status, order, grouping and dates sit behind
**Filters**; each one that is on shows as a chip beside it (× clears it, "Clear all" clears them
all), and they combine with the search. The queue is newest stream first; the order filter sorts
by score, length or kind instead. **By stream** groups it one stream at a time: a header per
stream (its show, day, how many items and how many are waiting, and its title), its items under
it in the queue's order. A tap on the header folds it; on a phone they start folded. <kbd>J</kbd> /
<kbd>K</kbd> and Select shown skip a folded stream. The view, order and grouping included, is in
the page's URL, so it can be bookmarked.

Tick items (shift-click for a range, "Fill the gaps" on a phone, or "Select shown") to approve, reject, hold, release,
pin, reopen or send the same retake note to all of them, or to find and replace in their
titles, descriptions, hashtags, tags or playlists: the dry run lists every line that would
change before anything is written. A selection survives a change of tab or filter, but bulk
actions only touch what is on screen: the bar says how many picks are left out.

The health light in the top bar shows the age of the page's numbers (amber past 45 s, red past
2 min). When a refresh fails it says Offline there (hover for why), with one
toast when it starts and one when serve is back; before the first answer the panels say
Loading… or why they are empty. A tab in the background stops polling and catches up when
you come back. A page whose sign-in has gone says Signed out there and asks for the `?key=` link again.

A new title for an item that's already on YouTube renames the video there too
([Scheduling and uploads](Scheduling-and-uploads#renaming-a-video-thats-up)): the item window
says so above the title box and asks before it saves, and find and replace's preview marks
which items it would rename. Its description and hashtags stay Kitsu-only.

Decisions, hold, pin, title/description/hashtag edits, find and replace and thumbnail words
can be undone from their toast for 10 s or from "Undo…" under **⋯** (the last 20). Undo goes through
Kitsu too, and an item already on YouTube keeps its live text (change it in Studio), except its
title: undoing a title change made while it was up renames the video back on YouTube (one made
before the upload is undone in Kitsu alone). Not on
the list: the cover editor, faces, cast, the [Music list](#music), and a retake already started (undo puts the item's
status back; the retake still runs).

What costs money says so first. A retake note says what a retake costs (the average of the
recent ones), a note sent to several items asks before it starts that many, and the Retakes
tab shows each one's cost and this month's count and total. Cast's Find line says what its
labels can cost.

A button sends once: a double tap is one request, and Sync Kitsu and Replan (under **⋯**) stay greyed out
until they finish. Closing an item, opening another card beside it, or moving on with J/K, a swipe or Approve, asks
before throwing away a title, description, note or release time you typed but didn't save.

Titles, descriptions, hashtags and cover words are checked as you type ("hosts", unmasked
swearing, YouTube's length limits with the show prefix), and cards with a problem carry a ⚠
badge. The badge counts the [pre-flight checks](Review#pre-flight-checks)' findings too (a face cut
off, the wrong person on the cover), and the item's window lists them under **Checks**.

## Music

Once the [music check](Pipeline#music) has run on a stream, a card with music in it carries a music-note
badge with the number of stretches: red when a song the library knows, or one YouTube claimed before,
is left in; "…" when a change is saved but not cut again yet. Hover it for the list. The
**Music** status filter (under **Filters**) shows every item with music, across streams.

The item window starts the list with one line on the item's music ("2 music stretches erased;
1 song: ..."), which its Discord card shows too, under Music. It lists the stretches under
**Music**, one row each: where it plays in this video
(hover for the stream's time), the song (or "music"), whether someone talks over it, its fix and
why. **Fixed** plays it in the video as it was cut; **Original** plays the stream's own audio for
it, a second either side (made once into `music/listen/` and kept). On a phone, start the video
first and Fixed jumps to the stretch.

Change a row's fix (erase keeps the voices, mute silences talk too, cut drops it from a Short and
mutes it elsewhere until segments and clips can drop time, keep leaves it) and **Save music fixes**:
the change goes into `music.json` as set by hand, so a rerun keeps it, and `clippa retake` cuts
again every video over that stretch that isn't up yet. No model calls: only a new erase splits its
stems first, and reads the stream's picked audio again if the picks changed since the check ran
(Modal, cents). A stretch saved but not cut again (that run failed) shows so, and Save cuts it again. Each video comes back for review as a new Kitsu revision with a
"[clippa] Retake applied: muted 1:40-2:10 ... (was erase)" note, and on the Retakes tab. Until
then `clippa schedule` leaves those videos out ("a music fix not cut yet"), even approved ones, so
none goes up with the old sound. A compilation is joined again from its segments' new files; one
whose segment over the stretch is up already stays as it is, and the schedule holds it ("a part is
on YouTube with the old sound") until you approve it again in Kitsu (set it to another status and
back): then it goes up as it is, and Studio's Erase song can fix it there. A video that's on YouTube already
can't be cut again: its rows link to its claims in Studio, where Erase song keeps the link and views.

Music that isn't a known song and that the check left in also offers **Keep, I listened**: it stays
as it is, set by hand from then on, so the review check stops warning about it
([Review](Review#pre-flight-checks)), and nothing is cut again. A known song's way to stay in is
**Cleared**, below.

The fix menu also teaches the [song library](Pipeline#the-song-library):

- **Cleared** leaves the stretch in, and the song with it in every video from then on: a song the
  library knows goes on its show's `[music] allow` as it is; music it doesn't know is added to the
  library first (up to 60 s of the stretch, from the stream's source, named by stream and time).
- **This is a song** adds the stretch to the library (type its title and artist, or leave them
  blank), so the music check knows it in every stream, and gives the stretch the fix a known song
  gets (with `strip = "identified"`, it's now stripped). A stretch set by hand keeps its own fix.

Either way the stretch counts as set by hand from then on, so a rerun of the music check keeps what
you taught it.

Neither needs a model (the library's fingerprints are made on serve's CPU). When the fix changes,
Save cuts the video again as above.

### Music settings

The Settings page's **Music** tile sets what the music check does on its own, per show, so most
videos need no one to touch them: which music (`strip`), music under talk (`under_talk`), music on
its own (`music_only` and `mute_max_s`), a song claimed before (`claimed`), whether a song left
in holds its video's upload (`block_upload`) and how long other music left in may run before the
review check warns (`warn_s`), each with a line saying what the choice does (`replace` shows once `[music] library` is set). **Every show** is
for all of them; a show's own wins over it. **Hear what erase does** plays a stretch a cut erased
(the newest stream's), as the stream had it and as it was cut. The tile also lists the music
cleared with **Cleared**, each with a button to take it off.

The tile doesn't write `clipper.toml`: it keeps its settings in `[paths] music_settings`
(`music_settings.json` beside it), which goes over `clipper.toml`'s `[music]` ("Every show") and
a show's `[shows.<key>.music]` table (the show's own); the tile's `allow` adds to the list.
`clipper.local.toml` and `CLIPPER_MUSIC_*` env vars still win, and "use clipper.toml's" takes a
value back off the tile. `clippa config get music.strip --stream <id>` lists the layer, and `clippa config diff` the tile's values. The
settings apply when a stream's music check runs: one checked already keeps its fixes, changed in
its item's Music list.

## Cover editor

"Edit cover" in an item's window opens it: pick the main frame (shift-click for the inset)
from the candidate frames, drag and resize the face boxes, choose a photo or teaser photo
from `[thumbnail] photos` (a cast library person by label too: "Jer · angry"), change the words. Preview renders without saving; Save re-renders
with no model calls (every cover of the stream when the teaser changes) and re-attaches it in
Kitsu.

## Faces

Who is who on screen (#54), kept in `[paths] faces/known.json` for every show.

- **A stream's groups:** "Faces" in an item's window, or "faces" on a scanned stream in
  the pipeline panel. Each group of faces `clippa faces` found has its contact sheet (first
  row its clearest faces, second a spread over the stream), its name, and whether that came by
  hand or by face (with the match, 0.7+ names a group). Type a name and press Name (this stream
  only) or Name + enroll (every stream; the stream's look-alike groups are named at once).
  "✓ Right" keeps a by-face name as a hand one; Clear removes a name. Filter by named/unnamed.
- **Who's this? (B):** pause the video on a face, press B or the button, and drag a box round
  one face. Clippa takes that frame at full size, finds the face in the box (small ones too)
  and says who it looks like; Keep this face adds it to the known faces and names the stream's
  look-alike groups. For a face too rare or small to make a group: a guest, a costume, a
  picture-in-picture. Not on a phone (no inline video there).
- The × on a known face forgets that person (every sample). Hand names stay.

The command line does the same: `clippa faces <stream> --name F03=Jer --enroll`,
`clippa faces <stream> --at 1:23:45 --box x,y,w,h --person Jer`, `clippa faces --forget Jer`.

## Heat

**heat** on a stream in the Pipeline panel, or beside the stream's name in an item's window,
opens that stream's heat graph: the curve the [signals stage](Pipeline) makes from chat and
loudness, over the whole stream. The picker at the top changes the stream.

- The shaded bands are the windows Clippa looked at (`windows.json`), each with a dot at its
  peak; the dashed line is the least heat a window needs (`[signals] min_heat`). A grey stretch
  had no chat recorded.
- Under the curve, each cut segment, Short and clip sits where it came from, coloured by where
  it is: not in review yet, waiting, changes asked, approved, scheduled, uploaded or rejected.
  The legend counts them. Opened from an item, that item is outlined.
- Point at the graph (or tap it) for the time, the heat, the window's chat, laughing, "clip"
  and loudness scores, and the items there. Click an item to open it; Tab reaches them too.
- The table lists the twelve hottest windows with what was said at the peak (when the transcript
  was there as signals ran) and what was cut from each, or "nothing cut here".

A long stream is wider than a phone's screen: the graph scrolls sideways. It shows the hottest
second of each stretch (about 1,200 across the stream), so a short peak isn't averaged away.
Nothing here costs anything or changes anything.

## News

Headlines about the shows' people (`clippa news`, #110). **News** on the Research page opens it.

- **Stories** from the last 1, 3, 7 or 30 days, newest first: the headline the judge wrote, strong
  or maybe, who and which show, why it matters, and the outlets' links. "posted" means the bot
  put it in Discord (`clippa serve` finds them, the bot posts them); "in context" that it was
  added to a show's next stream.
- **Tonight's context…** shows the text the stream would get and the show it goes to (change it
  in the menu); **Add to its next stream** queues it. **Dismiss** hides a story and the bot never
  posts it.
- **Search** asks Google News now (the last 7 days) and adds the stored headlines that match.
- The header line says how often serve checks and how many sources are failing (hover for why).

## Blinds

Gossip blind items with their clues read (`clippa blinds`, #111). **Blinds** on the Research page
opens it: each blind's text, its typed clues, the claim, and a box for your guess, which you give before
Clippa looks into anything. The whole of it is on [Blind items](Blind-items#the-war-room).

## Keys

The API keys serve itself has, which on the hub are the ones serve, the bot and the worker use.
**Keys** on the Settings page opens it. Each key shows its env var, where it was found (`$ANTHROPIC_API_KEY`,
or its file in `secrets/`), what uses it, and the last answer from its provider: ✓ works,
✗ rejected, or ? (no answer about the key, or not reachable). **Check** asks one provider again,
and **Check all** asks every one that's set. Each check is one free request (a model list or a
"who am I"); Brave, Pixabay, DVIDS and sync.so aren't asked, since there's no free way to. The
answers are kept in `streams/.serve/keys.json`. Streams the worker holds for a rejected key
([How the processes talk](How-the-processes-talk#child-processes)) are listed at the top.
No key's value ever reaches the page. To change one, edit `deploy/hub/env.local` (or its file in
`secrets/`), then run `deploy.sh`, which checks it against the laptop's own first
([NAS-hub](NAS-hub#deploy)). `clippa keys` prints the same table for the machine it runs on
(`--check` asks, `--check Anthropic` asks one; exit 1 on a rejected key). `--check` asks
Anthropic whenever `ANTHROPIC_API_KEY` is set, including after the
[OpenRouter overlay](Model-rollout#moving-every-claude-model-to-openrouter) has moved every
stage: one free model-list request, and the same for the Admin key when that one is set.
OpenRouter's check uses `OPENROUTER_API_KEY` (or `[paths] openrouter_key`).

## Cast

The cast library (#41): a few head-and-shoulders photos of each regular in `[thumbnail]
photos/<Person>/`, for covers and the weekly. **Cast** on the Library page opens it.

- **The list** is everyone with photos or an enrolled face, with how many are kept and new;
  "!" marks fewer than `[cast] min_photos`. "Someone new" adds a person.
- **A person:** other names and channels (YouTube `@name` or Kick addresses), saved with Save;
  the channels are what Find > Channels reads.
- **Find:** Commons (Wikimedia, freely licensed), Channels (their avatar and recent video
  thumbnails), Image search (Brave; needs `$BRAVE_API_KEY`), a photo's web address, or a stream
  id (that stream's sharpest faces of the person, named in its Faces window). One runs at a
  time in the background; the window shows its progress and fills in. Each photo is checked
  against the person's known face, so other people are left out, and labelled by a small model.
- **New photos** come first, blue-edged; ⚠ is the labeller's doubt (a designed thumbnail with
  text, a hidden face). Keep or Drop each; fix a label with its menu. Drop asks first: the photo is
  deleted and its source never fetched again, with no undo. Kept photos are what covers use: the cover model picks
  the label that fits the headline (angry for a meltdown, laughing for a gloat), else neutral;
  a stream, Commons or channel photo before an image search one. The weekly draft does the
  same for people it pictures from a photo, and everyone with a kept photo joins the prompts'
  known figures.

Photos also arrive by themselves (the worker after each stream, serve's daily `cast auto`);
the sure ones are already kept (not from image search, an enrolled face matched well, a label
with no doubt), so
look over Kept too and drop what's wrong.

The command line: `clippa cast list|grab|find|add|keep|drop|label|set|auto` ([Cast library](Cast-library)).

## Schedule and uploads

The Schedule page answers "what goes out next". **Next up** across the top shows the next five
uploads with their covers and how long until each (a red edge: its last upload failed). Under it,
**Week** shows seven days from today, hours down; the arrows page a week at a time out to the
scheduler's `horizon_days`. Each clip is a block in its show's colour with a stripe for its kind:
filled once it is uploaded (private until it goes public), outlined until then, faded once its time
has passed, with a pin when it is pinned. Each day's head shows its count against `max_per_day`, a
red line marks now, and the open slots are dashed. Hover a block for the whole title and its
state; click it to open the item. **List** shows the days one under the other instead, as before
(a phone always gets the List and the next three; see [On a phone](War-room#on-a-phone)).

**Timeline** answers why a show got nothing this week and how close the upload cap is. It runs
from two days ago to seven ahead, a lane per show with a mark for each item at its time (the same
fills and outlines as the Week; Shorts are the short marks). The top lane is the recordings: a bar
in the show's colour for each, to now while it is still live (dashed when the show is live but not
being recorded), then a hatched stretch until `kick_first_hours` after it ended, when nothing of
it may go out; the same stretch shows in that show's lane. A lane with nothing planned ahead says
"nothing ahead" in amber. The **Uploads** lane marks each upload of the last two days and says how
many of `[youtube] max_per_24h` the last 24 hours used, the shaded band across every lane; a
dotted green line marks when the cap next has room, if it is full. **Open slots** are the small
dashed marks along the bottom; drop an item on one to pin it, as on the Week.

**Ready to slot**, beside it, lists the approved items with no slot that can still go out, newest
stream first: the same number as on the Schedule tab. Held items aren't in it: "N on hold", under
it, opens them in the queue. The ones the scheduler let go (over
their stream's budget or stale, see [Staying current](Scheduling-and-uploads#staying-current))
are the other link, "N not going out", which opens them in the queue; a pin there (Pin or
Next open slot in the item) sends one anyway. Drag an item or a block onto an open slot (or a
day's head) to pin it, or onto "unpin"; the page warns before a drop breaks the spacing rules.
Or tap an item in Ready to slot, then an open slot or a day's head: a bar at the bottom says
which item you picked up (the open slots show while you do, even when they are hidden), and
**Cancel**, <kbd>Esc</kbd>, another page or a second tap on the item puts it down.

Or let clippa pick the slot: the arrow-to-a-line button beside an item (or **Next open slot** in its window) finds
the first open slot of its kind that the scheduler's rules allow: the slot times, `max_per_day`,
`min_gap_minutes`, `kick_first_hours` after the stream and `[youtube] min_lead_minutes` from
now. **Segments to open slots…** does that for every approved segment without a slot, but
only into a slot before its `stale_days` cutoff, as the scheduler would. Both show a preview
first and pin through Kitsu ("Publish at"), like the Pin button, then replan; Undo takes the
pins back. A pin counts against its stream's `stream_budget` first, so pinning a segment from a
stream whose budget is full bumps that stream's weakest automatic one: the preview names it.
The bulk button leaves those streams out, since a pin there would only swap one for another.
Raise `stream_budget` to send more of a stream.

The Uploads panel under the tray shows uploads in the last 24 h against the cap, the last automatic
run and its errors, and what goes next. Uploaded slots show views and a YouTube link.

## The log

**Log** on the Health panel (or **⋯** > the log) shows the end of the serve or bot log (`[paths] serve_log`,
`bot_log`), with a word filter and an "errors and warnings" switch. An error toast that says
"details in the serve log" has a Log button that opens it filtered to errors. Values of secret
environment variables and the page's key are blanked before the lines leave serve. A log set
to `""` (console only) says to use `docker compose logs` instead.

## Modal, costs and analytics

The Money page has the OpenRouter budget, Costs, Modal and API usage. The Stats page has
the analytics.

- **Modal**: the month's Modal bill, the spend rate, GPUs up, transcriptions
  running and failed, and each archive's progress. `clippa modal` prints the same.
- **Costs**: the month added up (the Spend widget shows its total). Every model call (logged as it is made, with its
  stage and stream), Modal runs, and `[costs] monthly` fixed costs, by stage and show.
  `clippa costs` prints the same; revenue joins it once the channel is monetized.
- **API usage**: the month by the Claude API's and OpenRouter's own count,
  today, by model, OpenRouter's week, limit and balance, each next to what Clippa's log recorded.
  Claude's needs an Admin API key ([Costs](Costs#the-providers-own-numbers));
  `clippa costs --providers` prints the same.
- **OpenRouter budget**: the clippa key's own cap, first on the Money page, ahead of Costs,
  Modal and API usage (those stay). It reads `OPENROUTER_API_KEY` (or the file at
  `[paths] openrouter_key`) and the account balance, cached for five minutes.
  **Ask OpenRouter again** fetches now. **Warn at** is a whole percent from 1 to 99
  (default 75, **Change…**), saved in `<streams>/.serve/openrouter.json`. At or past it,
  Spend turns amber and Money shows **!**. A spent cap (`openrouter_key_limit`) turns
  Spend red and the health light to **Stopped**, and so does a disabled key. The banner
  says the run stopped at its next model call (an account out of credits says to top up).
  A stop stays for ten minutes from the latest refusal even when the cached figures still
  show room, unless the limit is changed or the key enabled here (not for a credits stop). `openrouter_key_limit` (HTTP 402 or 403) and
  `openrouter_credits` (HTTP 402) stop at once: the error says `OpenRouter limit` and `not retried`. `openrouter_in_flight_budget`
  (HTTP 402) waits for a `Retry-After` of up to two minutes and is sent again, up to six
  calls; the panel counts down, one line per call, and says whether it went through. No
  usable header, or six refusals, fail only that call, not the run. The rest is on
  [Costs](Costs#the-openrouter-budget). **Top up on OpenRouter**
  opens `https://openrouter.ai/settings/credits`. Buying credits and auto top-up stay on
  OpenRouter. **Edit limit…** asks for the limit and reset, then confirms with a Now →
  After diff, and **Disable key…** / **Enable key…** confirm once. Both send
  `PATCH /api/v1/keys/{hash}`. The hash stays on the server. The buttons work when
  `OPENROUTER_MANAGEMENT_KEY` (or `[paths] openrouter_management_key`,
  `secrets/openrouter_management_secret.txt`) is set and that key can see the clippa key.
  With only the inference key the panel is read-only. The per-run `--budget` card explains
  that flag: Clippa stops one run at its own budget, and the OpenRouter cap covers every
  run on the key. Detail on [Costs](Costs#the-openrouter-budget).
- **Analytics**: a month of YouTube. Views, watch time and
  subscribers against the month before, views per day, where views came from (Shorts feed,
  search, ...), and the first-7-day numbers of that month's uploads by show, kind, weekday and
  hour, with the best and weakest. `clippa analytics --report` writes the same as
  `reports/analytics/<month>.md` plus a .csv of every upload, and ends with
  [what predicts views](Scheduling-and-uploads#what-predicts-views), which the panel leaves out.
  serve refreshes the numbers every `[analytics] auto_hours`. A passing Google error (a 500, a
  rate limit) is retried on the spot; a video still failing is skipped and asked again next run,
  and only one failing three runs in a row fails the job. A failed run is tried again in 30 min,
  then less often ([How the processes talk](How-the-processes-talk)), not a day later.

## On a phone

The page bar moves to the bottom: Review, Schedule, Pipeline, Chat and More, which lists the other
pages. The top bar keeps the Uploads widget, the health light and **⋯** (Sync Kitsu and Replan
are in there, never the first thing to tap). The Review queue is one column, the first card on
the first screen; **Filters** opens as a sheet from the bottom (**Done**, or a tap above it, puts
it away). Items open full screen with the decisions at the bottom and swipe to the next one, and videos
play from a 360p copy (`lowres/` beside each preview, about a quarter of the data). It can be
added to the home screen. Away from home it goes through Tailscale: `clippa warroom --tailnet
on` ([Phone access](Phone-access)).

The Schedule is an agenda: Next up, then what is still to come by day. What already went out or
was due folds into one row at the top (tap it for the last two days), days with nothing are
left out, and the open slots show only while you pin: tap an item in Ready to slot, then a slot
or a day (nothing is dragged on a phone). Pipeline, Money and Stats are one column of the same
panels, and the windows (Cast, News, Blinds, Investigations, Keys, the log) open full screen.

## For developers

The page is in `clippa/web/` (`warroom.html` and what it loads). `warroom.css` is structure
only: every colour and the shape of windows, title bars, buttons and fields comes from the look's
file in `web/themes/` (`themes/warroom.css` is the one place the default's colours live, and
declares its fonts from `web/fonts/`), loaded by `theme.js`, which the chat page shares. The icons
are `<symbol>`s in a sprite at the top of `warroom.html`, each with the id `i-` and its name;
markup points an `<svg class="ic">`'s `<use>` at one and scripts call `ic("name")` (`js/core.js`), and a test
checks that every name asked for is in the sprite and that no emoji stands in for one. `js/chatdock.js` shows and hides the chat frame. The server is the `clippa/warroom/`
package. `httpd.py` holds the route tables `GET_API` and `POST_API`, which map each `/api/...` path to
a function; `data.py` builds the page's data, `review.py` the decisions (through `clippa/actions.py`),
and each panel has a module of its own.

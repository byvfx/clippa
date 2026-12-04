`clippa receipts` turns a stream's stories about the archive subject (`[receipts] subject`, with
`topics` and `figures` naming them the way the show does; unset until you fill them in, and
`clippa receipts find` says so) into one video of their own old clips, to send to the show:

```bash
clippa receipts find kick-<id>     # Sonnet names the stories + a search each; `archive ask` finds the clips (~$0.20)
clippa receipts list kick-<id>     # stories, receipts ([x] = used), quotes, links
clippa receipts script kick-<id>   # Opus writes Mother Moo's voice-over for the used ones (~$0.02)
clippa receipts cut kick-<id>      # receipts/receipts.mp4 + description.txt; voices changed lines (ElevenLabs)
clippa receipts upload kick-<id>   # private, outside the schedule; the link goes in receipts.json
```

The edit is `streams/<id>/receipts/receipts.json`: flip `use`, reorder, trim `start`/`end`
(seconds in the source video), rewrite a story card (`story`, `now`) or the `title` /
`description`, then `cut` again. Each clip carries the channel and date on screen and its
source link at that moment in the description, with chapters per story. Clips are bleeped
from the archive's word timings like Clippa's own cuts. With a script, the open, each story card
and a "THEN / date" card before each clip carry the read (`[narrate] voice_id`, Mother Moo);
edit any line in receipts.json and `cut` re-voices only that one. Every part is normalized to
`[receipts] lufs`. It needs `ELEVENLABS_API_KEY` ([Character pieces](Character-pieces#narration-voice-elevenlabs)) only when there is a
script. Nothing is scheduled or made public: the
upload stays private until someone changes it in Studio, and sending it on is up to you. A
second `receipts upload` is refused while a copy is up; `--again` uploads another.

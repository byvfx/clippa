The Udder Truth's host is performed to playback: a script read in her voice, the performer
lip-syncing to it on camera, a video model turning the take into her.

```bash
clippa narrate speak script.txt                       # the read, in [narrate] voice_id
# film yourself lip-syncing while the read plays out loud (one or more takes)
clippa perform prepare take.mov --read script.read.wav --take 1   # cut at the read's pauses
# render each pieceN.mp4 with the character model -> renderN.mp4 (Runway, WAN 3 Prime)
clippa perform status take.perform                     # which pieces have a render yet
clippa perform stitch take.perform                     # final.mp4 + final_phone.mp4
clippa perform lipsync take.perform                    # redraw the mouth to match the read
```

`perform prepare` writes to `<take>.perform/` unless `--out DIR` says otherwise.

`clippa narrate voice <take>` re-voices a take in her voice when the performer's own delivery
is wanted instead. Setup is below.

## Lip-sync pass

The performer's own lip sync is rarely exact. `clippa perform lipsync <dir>` redraws the mouth
of the dir's `final.mp4` to match its read and writes `final.lipsync-<engine>.mp4`; it also
takes a plain video, with `--audio <file>` for the sound to sync to. `--engine` picks
LatentSync on Modal (the default, `[perform] lipsync_engine`; about 9 minutes and $0.30 for 50 s
on an L40S), `sync` for the sync.so API (`[perform] sync_model`, a key in `SYNC_API_KEY` or
`secrets/sync_api_key.txt`), or `both`. Before the first LatentSync run, `clippa perform lipsync --deploy`
deploys its Modal app (`[perform] latentsync_app`) and exits.

## Narration voice (ElevenLabs)

`clippa narrate voice <take>` re-voices a performance (a phone take, a webcam clip, an audio
file) with the ElevenLabs Voice Changer: the words, timing and delivery stay the performer's,
the voice becomes the character's. A video comes back as `<take>.voiced.mp4` with the picture
untouched. The performer's accent carries through.

1. Make an ElevenLabs account (a paid tier for commercial use). Reads and voiced takes come
   back as lossless 48 kHz WAV (`[narrate] output_format = "pcm_48000"`, Creator plan and up);
   a plan without it gets a 128 kbps MP3 instead, with a note. Profile → API keys → create a key (it needs the Voice Changer and Voices permissions).
   Paste it, alone on one line, into `secrets/elevenlabs_api_key.txt` (gitignored), or set the
   Windows *user* environment variable `ELEVENLABS_API_KEY`, which wins if both are set.
2. Pick the voice: `clippa narrate voices --accent british --gender female --age old` lists your
   voices and matching library voices; `--search moo` keeps those whose name or description has
   the word. Add a library voice with
   `clippa narrate voices --add OWNER:VOICE_ID --name "Mother Moo"`.
3. Put the printed id in clipper.toml:
   ```toml
   [narrate]
   voice_id = "..."
   ```
4. `clippa doctor` checks the key, the plan and the voice. `--voice-id` on `narrate voice` or
   `narrate speak` uses another voice for one run, and `-o FILE` (`--out`) writes elsewhere.

Takes longer than `[narrate] max_s` (300 s) are split at pauses first.

`clippa narrate speak script.txt` reads a script in the same voice (text to speech,
`[narrate] tts_model` = eleven_v3; inline cues like `[sighs]`, `[pause]`, `[whispers]` steer the
delivery) and writes `script.read.wav`. The performer can then lip-sync to it on camera, so the
face and timing are theirs and the voice and accent are the read's. Three eleven_v3 settings
steer the read: `--stability` (0 creative, 0.5 natural, 1 steadiest), `--style` (0-1, how much
to exaggerate) and `--speed` (0.7-1.2).

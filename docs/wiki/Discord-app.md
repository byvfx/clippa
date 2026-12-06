The Discord bot (`clippa bot`) posts a card per item in a thread per stream and answers its
buttons, and DMs you when something needs you ([Review](Review), [Reviewing](Reviewing)). Five
things on Discord's side, once:

1. **Create the app.** https://discord.com/developers/applications → New Application (name it
   after your channel). Under **Bot**: Add Bot, then Reset Token and copy the token. The bot
   needs no privileged intents: leave Presence, Server Members and Message Content off (it
   uses the `guilds` intent only).
2. **Save the token** as the `DISCORD_BOT_TOKEN` environment variable on the machine that runs
   the bot (`clippa setup` asks for it on a bot role and checks it against Discord), or in the
   file `[paths] discord_token` (`secrets/discord_token.txt`). Never in clipper.toml.
3. **Invite it to your server.** Under **OAuth2 → URL Generator** tick the scopes `bot` and
   `applications.commands`, and the bot permissions View Channels, Send Messages, Create Public
   Threads, Send Messages in Threads, Embed Links, Attach Files and Read Message History (plus
   Manage Channels if Clippa may make `#weekly`, `#news` or a private `#blinds` for you). Open
   the URL it builds and pick the server.
4. **Copy the ids.** Discord → Settings → Advanced → Developer Mode on. Then right-click → Copy
   ID on the server (`[discord] guild_id`), on the review channel, a text or forum channel
   (`review_channel_id`: one thread or post per stream), and on yourself (`allowed_user_ids`;
   the first id gets the DMs unless `[notify] user_id` says otherwise). In clipper.toml:
   ```toml
   [discord]
   enabled = true
   guild_id = "..."
   review_channel_id = "..."
   allowed_user_ids = ["..."]
   ```
   `clippa review invite <user id>` adds another person later ([Reviewing](Reviewing)).
5. **Run it.** `clippa doctor --role bot` checks the token and the three ids; `clippa bot`
   (or its container, [Roles and services](Roles-and-services#services)) signs in, registers
   the slash commands on your server and starts answering. Cards appear at the end of `clippa
   review publish` (the worker's last stage) while `[discord] enabled` is true; `clippa review
   notify <stream>` posts a stream's cards by hand, and `clippa alert test` DMs you a test.

Settings worth knowing, all under `[discord]` and `[notify]` in `clippa/defaults.toml`:
`max_upload_mb` (10 on a plain server, 50 or 100 with boosts) decides how previews are shrunk
to fit; `thread_name` names the threads; `replan` reruns the schedule after each decision;
`refresh_minutes` keeps the cards in step with decisions made in Kitsu or the war room, and with
items that [approved themselves](Review#approval-by-silence).
`old_thread_hours` (24): Discord's app lists only a channel's recent threads, so a card or a
retake plan posted in an older stream's thread (made more than this long ago, or archived) also
gets a one-line link to it in the review channel; a forum moves the post to the top by itself and
gets none; 0 turns the links off.

Cards use the Night Watch colors in `brand/` (approve `#5EA88A`, hold `#D4A054`, finding
`#D07070`, pending `#6B8FD4`, re-split `#A992D4`, accent `#7EB8C9`). `clippa bot` sets its own
status line: On watch, Watching a show, how many items are in review, Waiting on you, or Quiet
board. The name, the avatar and the about line are not set by the bot. In the Developer Portal
they stay: name Clippa, avatar `brand/png/clippa-discord-avatar-512.png`, about "Clippa stays up.
You stay in charge."

The bot also posts the [news watcher](News-watcher)'s stories and asks you about gossip
[blind items](Blind-items#discord), each in a channel of its own.

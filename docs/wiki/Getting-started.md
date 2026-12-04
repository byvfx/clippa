> [!TIP]
> Try anything risky on a short test stream first: fetch any short VOD and run it end to end.

## Install a machine

From the clipper folder on a new machine (keep the folder path short on Windows, e.g. `C:\clipper`):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\bootstrap.ps1   # macOS/Linux: bash deploy/bootstrap.sh
```

It installs uv, Python 3.12 and ffmpeg if they're missing, puts `clippa` and `clipper` commands on
PATH (the same program under its new and old name; open a new terminal to use them), then runs `clippa setup`, a
walkthrough that asks whether this machine joins an existing install or starts a new one,
what it runs, where it transcribes, its streams folder and encoder, and the keys (checked as
you enter them), then runs `clippa doctor`. Run it again to carry on; `clippa setup --step
keys` redoes one step and `clippa setup --check` shows where each step stands.

[Install](Install) has the full per-platform steps, including what setup doesn't do yet
(Discord ids, YouTube sign-in, [adding a show](Adding-a-show)), the [NAS recorder](NAS-recorder)
and running the worker and bot unattended.

## One stream end to end

```bash
clippa fetch <kick vod url>     # or the path of a video file you already have
clippa run <stream id>
```

A video on disk works the same way ([Fetching VODs](Fetching-VODs#a-file-you-already-have)),
and without Kitsu the run leaves the cut videos in the stream's folder
([Fetching VODs](Fetching-VODs#without-kitsu)).

`fetch` keeps going past a video segment Kick no longer has (a gap beats no video) but says how
many it skipped and stores the count as `skipped_fragments` in the stream's `meta.json`: clips
over a gap jump there. A download that fails part way resumes on the next `fetch` and keeps the
count of the segments it skipped before (in `source.ts.skipped` until it finishes).

Each stage skips what's done; `clippa run <id> --from cut` redoes from a stage on
([Pipeline](Pipeline)). Review the items in the [war room](War-room) or on the Discord cards
([Review](Review)); `clippa serve` schedules approved ones and uploads every `[youtube]
auto_upload_minutes` (`clippa schedule`, `clippa upload` by hand when that's 0; see
[Scheduling and uploads](Scheduling-and-uploads)).

## Check

`clippa status` is the one screen. It opens with **needs you**: streams with items waiting
on a decision or held, and [Checkup](Checkup)'s findings on the services, stuck or failed runs,
late releases and sign-ins that are gone or expiring. Below that: the services' heartbeats and the recorder, each recent
recording's show, date and stages, review counts, the next releases and the month's spend.
Streams older than a week with nothing waiting are left out (`--all` lists them); `--json`
prints the same as data. Behind it:
`clippa doctor --role gpu|serve|bot|nas|agent|claude|control` (this machine's setup; [Roles and services](Roles-and-services#logs-and-alerts) says which is which), `clippa worker --status`,
`clippa review status` (decisions and what's scheduled) and `clippa costs` ([Costs](Costs)).

## Stop and restart

`clippa serve`, the bot and the worker run as containers on the NAS:
`clippa services status|stop|restart serve|bot|worker|all` runs `docker compose` there (`all` is
the worker, serve and the bot), and code
changes go out with `bash deploy/hub/deploy.sh` ([Roles and services](Roles-and-services#services),
[NAS hub](NAS-hub)). Serve and the bot run unattended only through compose (`deploy/hub`, any
Docker host); only a GPU worker on Windows can be a scheduled task instead
(`deploy\worker\worker-task.ps1`, which `clippa services` drives when `[serve] hub` is unset). The recorder is its own container on the NAS:
`bash deploy/record/deploy.sh`, only when no show is live (a restart starts a new recording part);
`clippa services status recorder` shows it, but a stop or restart of it has to be named on its own.

## When something breaks

The bot DMs you (`[notify]`, see [Review](Review)). A failed stage's own output is in
`streams/<id>/run_<stage>.log`, the first place to look. Serve and the bot also write
`logs/serve.log` and `logs/bot.log`; the worker and the recorder log to the console only, so on
the NAS that's `ssh nas 'cd clippa-hub && docker compose logs worker'` (`clippa-record` and
`recorder` for the recorder). `clippa doctor` prints a fix for each problem it finds. `clippa
checkup` finds the quiet ones: a stuck stage, a service that stopped, a late upload
([Checkup](Checkup)).

## Commands and flags

`clippa -h` lists the commands by group; `clippa <command> -h` gives each one's flags, every
one explained. A flag means the same thing wherever it appears: `--items s02,c03` picks items
(the old `--ids`, `--keys`, `--item` and `--segments` still work), times are `H:MM:SS`, `H:MM`
or seconds, `--dry-run` changes nothing and says what would happen, `--force` redoes what is
already done, and `--no-sync` skips the Kitsu read. Two are command-specific: `--from` is a
stage on `run` and `story run` but a time on `pick`, `preshow fetch` and `broll add`, and `--limit N` caps
only `upload` and the `archive` and `investigate` commands.
Flags for different jobs on one command (`upload --links` and `--next`, say) are refused together.

A stream argument takes the id (`kick-137022368`), a stream folder, or a shortcut: `latest` is
the stream that started last (a recording still going has no start yet and is skipped),
`latest:kino` that show's, and any unique start of an id works (`kick-13702`); a mistyped id
names the nearest ones. The read commands take `--json` for a script or the Claude container:
`review list`, `schedule --list`, `shows`, `costs`, `config diff`, `checkup`.

Tab completion: `clippa completion powershell` (or `bash`) prints a script for the shell,
made from this version's commands, actions and flags; stream arguments complete to `latest`
and `latest:<show>`. Write it to a file once and load that from your profile, and make it
again after an update that adds commands:

```powershell
clippa completion powershell > $HOME\clipper-completion.ps1
Add-Content $PROFILE '. $HOME\clipper-completion.ps1'
```

(bash: `clippa completion bash > ~/.clipper-completion.bash` and source it from `~/.bashrc`.
zsh, the Mac's own shell, loads the same bash script; in `~/.zshrc`:)

```bash
autoload -U +X compinit && compinit && autoload -U +X bashcompinit && bashcompinit
source ~/.clipper-completion.bash
```

A long `clippa run` logs "stage 4 of 16" as each stage starts.

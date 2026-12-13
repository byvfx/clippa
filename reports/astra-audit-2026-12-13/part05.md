# Part 5: 25 files

- deploy/agent/deploy.sh
- deploy/agent/entrypoint.sh
- deploy/claude/Dockerfile
- deploy/claude/audit-deep.md
- deploy/claude/audit.sh
- deploy/claude/checkup-git.sh
- deploy/claude/checkup-pr.sh
- deploy/claude/checkup.md
- deploy/claude/checkup.sh
- deploy/claude/compose.yaml
- deploy/claude/deploy.sh
- deploy/claude/entrypoint.sh
- deploy/claude/hindsight-check.sh
- deploy/cookies/cookies-task.ps1
- deploy/hub/Dockerfile
- deploy/hub/compose.yaml
- deploy/hub/deploy.sh
- deploy/kitsu/deploy.sh
- deploy/kitsu/local.sh
- deploy/record/Dockerfile
- deploy/record/compose.yaml
- deploy/record/deploy.sh
- deploy/worker/worker-supervisor.ps1
- deploy/worker/worker-task.ps1
- pyproject.toml

### 1. Starting a checkup PR can delete an unrelated directory
`deploy/claude/checkup-pr.sh:26`

If `CHECKUP_PR_DIR` names an existing directory that isn't a registered Git worktree, `git worktree remove --force` fails and the fallback recursively deletes the entire directory. This happens even on the first checkup run, before the script has created anything there. There is no check that the directory belongs to an earlier checkup.

### 2. A transient SSH failure can overwrite the NAS's only configuration
`deploy/record/deploy.sh:106`

With `CLIPPA_TOML` unset, suppose the NAS already has its current `clipper.toml` and the deploying checkout has an older copy. If the SSH connection for `test -f` fails, the script treats that as confirmation that the file is absent. If the next connection succeeds, it overwrites the current NAS configuration with the stale checkout copy. The hub shares that configuration too.

### 3. Installing the recorder configuration truncates the live shared file before transferring its contents
`deploy/record/deploy.sh:105`

With `CLIPPA_TOML` set, the remote `cat >` truncates the existing configuration immediately. A connection failure during the transfer leaves an empty or partial TOML file in place of the previous working configuration. Even a successful transfer exposes an incomplete file to concurrent readers on the NAS. The initial-install path at line 108 has the same non-atomic write.

### 4. The recorder's live check can inspect a different recorder from the one being restarted
`deploy/record/deploy.sh:69`

Set the local Clippa configuration to use NAS A's streams, then deploy with `RECORD_SSH_HOST` and `--env` targeting NAS B. The status command runs against the local Clippa configuration before the script even resolves the deployment's `CLIPPA_DATA` at line 87. An idle recorder on A therefore permits a non-forced restart of a live recorder on B.

### 5. A recording that starts during the image build is interrupted without `--force`
`deploy/record/deploy.sh:111`

The only live check happens before copying the package, transferring it and building the Docker image. If a show starts while that build is running, the subsequent retirement and Compose update proceed without another check. When the image changes, the running recorder is stopped mid-show, producing the very recording split the default guard promises to prevent.

### 6. Deploying Kitsu from a fresh checkout replaces an existing installation's generated secrets
`deploy/kitsu/deploy.sh:22`

A NAS with an existing Kitsu database and `env.clipper` can be redeployed from a checkout that has no `deploy/kitsu/env.local`. The script generates entirely new database, indexer and application secrets, then extracts the new `env.clipper` over the existing one at line 38. The existing database volume remains, but its original password is no longer in the deployed configuration. The local installer has the same problem at `deploy/kitsu/local.sh:22` and `deploy/kitsu/local.sh:36`.

### 7. Concurrent deployments can deploy the other checkout's code and configuration
`deploy/hub/deploy.sh:78`

Two deployments targeting the same hub directory share the remote `src`, `.env`, Compose file and image tag without a deployment lock. Deployment A can finish uploading its checkout, then deployment B can replace those files before A reaches `docker compose build serve`. A consequently builds and starts B's code and configuration while reporting success to A's operator.

The recorder, Claude and agent deployment scripts use the same shared-directory sequence at `deploy/record/deploy.sh:102`, `deploy/claude/deploy.sh:130` and `deploy/agent/deploy.sh:87`.

### 8. A failed hub configuration check leaves the working deployment's configuration replaced
`deploy/hub/deploy.sh:78`

Deploy with an otherwise valid `--env` whose `CLIPPA_DATA` points to the wrong NAS directory. The script replaces the deployed `.env`, Compose file and build context and creates directories under the incorrect data path before checking for `clipper.toml` at line 80. It then exits with an error, leaving the previously working Compose project configured to mount the wrong data directory on its next recreation.

### 9. Repository credentials can be written directly to container logs
`deploy/claude/entrypoint.sh:19`

On a first start with a credential-bearing HTTPS repository URL, the entrypoint prints the complete URL before cloning. This can also happen without setting `CLIPPA_REPO` explicitly: `deploy/claude/deploy.sh:77` defaults it to the checkout's Git remote URL without removing embedded credentials.

The agent has the same behavior at `deploy/agent/entrypoint.sh:20` and `deploy/agent/deploy.sh:74`. This violates the project's rule against writing secrets to logs.

### 10. Hindsight connection failures can put credentials into both logs and Discord messages
`deploy/claude/hindsight-check.sh:10`

If `HINDSIGHT_API_URL` contains embedded authentication information and the health request fails, the diagnostic includes the complete URL. The entrypoint writes that diagnostic to stderr at `deploy/claude/entrypoint.sh:50`, and the nightly checkup sends it as a Discord message at `deploy/claude/checkup.sh:51`. Neither path removes the credentials.

### 11. A manual deep audit can overwrite the scheduled audit's report
`deploy/claude/audit.sh:90`

The audit has no equivalent of the checkup's `flock`, and every invocation uses `/tmp/audit-brief.md`, `/tmp/audit-deep.md` and `/tmp/audit.err`. If a manual `clippa-audit --deep --dry-run` starts while a scheduled deep audit is running, its output redirection truncates the same report file. The scheduled invocation then passes that shared file to `--keep-deep` at line 99, potentially saving the dry-run answer or mixed output instead of its own report.

### 12. The audit can change the checkup's source code while the checkup is running
`deploy/claude/audit.sh:40`

Both scripts default to `$HOME/checkup-src`, but only `clippa-checkup` takes `/tmp/checkup.lock`. If a manual audit starts after a checkup has generated its findings and a new commit has reached `origin/main`, the audit checks out that commit in the active checkup's worktree. Subsequent checkup commands and the diagnosis can consequently inspect different code from the code that produced the findings.

This can also happen during scheduled operation: a checkup that cannot acquire its lock exits successfully, and the entrypoint proceeds to the audit anyway.

### 13. A valid checkup time can permanently stop the scheduler at the daylight-saving transition
`deploy/claude/entrypoint.sh:66`

With the default `America/Los_Angeles` timezone and `CHECKUP_AT=02:30`, starting the scheduler on the spring-forward date makes GNU `date` reject the nonexistent local time. The error handler exits the background scheduler successfully rather than advancing to the next valid day. Neither checkups nor audits run again until the container restarts.

The agent's equivalent handler at `deploy/agent/entrypoint.sh:54` puts it into an indefinite idle loop instead.

### 14. Failed notification delivery is reported as a successful checkup or audit
`deploy/claude/checkup.sh:64`

When the checkup finds no problems, a failed `clippa alert send` makes the pipeline at line 63 fail, but the following unconditional `exit 0` discards that status. The same happens on the missing-command and broken-checkup diagnostic paths. The entrypoint consequently does not report that the checkup failed.

`deploy/claude/audit.sh:106` likewise exits successfully even when the weekly digest or a deep-audit fallback message could not be delivered.

### 15. A newly created `CHECKUP_REF` cannot be used on the first run
`deploy/claude/checkup.sh:34`

Suppose `/app` was cloned before a new remote branch was created, `CHECKUP_REF` is set to that branch, and the checkup worktree does not yet exist. The script attempts to create the worktree from the nonexistent local `origin/<branch>` reference and exits on failure. The fetch that would obtain the branch is below that operation and is never reached. Repeated runs fail until something else fetches the branch.

`deploy/claude/audit.sh:38` has the same ordering.

### 16. A dry-run PR can prevent the real checkup from starting its fix
`deploy/claude/checkup-pr.sh:24`

The dry run gets a separate worktree directory, but it still creates a branch in the shared Git repository using only the date, minute and slug. If a dry run starts a fix and the real run starts the same fix within that minute, both choose the same branch name. The second `git worktree add -b` fails because the dry run already created that branch, even though it never opened a PR.

### 17. The PR size and path checks can count unrelated upstream changes
`deploy/claude/checkup-pr.sh:55`

A checkup starts its branch from commit A. While it is editing and testing its small fix, a phone session fetches a newer `origin/main` containing a change to `deploy/hub/compose.yaml`. Git remote-tracking references are shared across these worktrees. The checkup now compares its index to the newer upstream commit rather than its starting commit, sees the upstream Compose change in reverse, and refuses the PR for modifying a forbidden path. Unrelated upstream changes can similarly inflate the line count at line 57.

### 18. A checkup crossing midnight can skip a scheduled weekly or monthly audit
`deploy/claude/audit.sh:23`

With `CHECKUP_AT=23:59` and the default Sunday weekly audit, a Sunday checkup that finishes at 00:02 Monday causes the audit to evaluate Monday's weekday and skip the weekly digest. If Saturday's checkup finished before midnight, there is no compensating Sunday invocation. The same problem affects the month-day comparison at line 24.

### 19. Quoted dotenv settings with trailing comments are deployed with the wrong values
`deploy/claude/deploy.sh:58`

For a valid dotenv line such as `CLIPPA_DATA="/volume1/docker/clipper" # shared data`, `setting` removes quotes only when the closing quote is the final character. It therefore returns the quotes, space and comment as part of the directory name, and the subsequent NAS configuration check fails despite the real directory containing `clipper.toml`. The same parser also feeds file-based API key values and is duplicated at `deploy/agent/deploy.sh:55`.

## Risks

### 20. The recorder health check may monitor a different streams directory from the recorder (not fully traced)
`deploy/record/Dockerfile:24`

The health check hardcodes `/data/streams/.record/status.json`, while `env_file: .env` can override the image's `CLIPPA_PATHS_STREAMS` environment variable. If `clippa/config.py` honors that override and the recorder writes its heartbeat under the overridden directory, Docker will mark a healthy recorder unhealthy.

### 21. A failed notification may consume the next checkup's new-finding state (not fully traced)
`deploy/claude/checkup.sh:59`

The real run passes `--mark` before diagnosis or notification delivery. If `clippa/checkup.py` commits the reported-finding state during that command, a subsequent Discord failure leaves the user without the report while the next checkup already considers the findings old.

### 22. Recovering the Claude environment from the NAS may silently re-enable disabled memory (not fully traced)
`deploy/claude/deploy.sh:89`

An explicit `HINDSIGHT_API_URL=off` is deployed as an empty value. If `env_from_nas` in `deploy/mainguard.sh` restores that empty value unchanged on a different machine, the next deployment interprets it as a request to inherit that machine's Hindsight configuration rather than preserve the explicit off setting.

### 23. Cookie export can report success when the executable no longer exists (not fully traced)
`deploy/cookies/cookies-task.ps1:38`

Only `-Install` checks that `$ClipperExe` exists. If the executable subsequently disappears, `Invoke-Export` has already switched to `Continue` when it attempts to invoke it. A PowerShell command-resolution failure does not establish a new native `$LASTEXITCODE`, so the script can log and return a null or stale successful status without exporting cookies. This depends on whether `deploy/common.ps1` independently validates the executable before the task reaches `Invoke-Export`.
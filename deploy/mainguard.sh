# Sourced by deploy/{hub,claude,agent,record}/deploy.sh: require_main <repo root> <script> [force] [flag],
# need_env, and env_from_nas (a first deploy from another machine).
#
# A deploy ships what this checkout has (the hub's code, the claude container's Dockerfile and
# scripts), so one from a branch behind main puts old files back on the NAS. 2026-11-25: a
# claude deploy from a pre-#437 branch rebuilt the image without nodejs while the home volume
# kept the Hindsight plugin's hooks, and every hook failed with `node: not found`.
#
# require_main fetches origin/main, then refuses (exit 1) when HEAD lacks commits of it, naming
# the branch, the commit and how far behind. Offline (the fetch fails) it checks against the last
# fetched origin/main and says so; with no origin/main at all, or no git, it warns and goes on.
# force (the scripts' --force; [flag] names the option, deploy/record uses --any-branch because its
# --force means "while a show is live") turns the refusal into a warning. Commits HEAD has that main
# hasn't, and uncommitted changes, are only noted: deploying a PR's branch on purpose is fine.

require_main() {
    local root=$1 script=$2 force=${3:-} flag=${4:---force} branch head main behind ahead
    if ! head=$(git -C "$root" rev-parse --short HEAD 2>/dev/null); then
        echo "warning: $root isn't a git checkout: can't tell whether it is up to date with origin/main" >&2
        return 0
    fi
    branch=$(git -C "$root" symbolic-ref --short -q HEAD || echo "a detached HEAD")
    local t=()
    command -v timeout >/dev/null 2>&1 && t=(timeout 60)   # macOS has none
    # ${t[@]+...}: macOS's bash 3.2 calls an empty array unbound under the scripts' set -u
    if ! GIT_TERMINAL_PROMPT=0 ${t[@]+"${t[@]}"} git -C "$root" fetch --quiet origin main 2>/dev/null; then
        echo "warning: couldn't fetch origin/main (offline?): checking against the last one fetched" >&2
    fi
    if ! main=$(git -C "$root" rev-parse --short --verify -q refs/remotes/origin/main); then
        echo "warning: no origin/main in $root: can't tell whether $branch is up to date with it" >&2
        return 0
    fi
    behind=$(git -C "$root" rev-list --count HEAD..refs/remotes/origin/main)
    ahead=$(git -C "$root" rev-list --count refs/remotes/origin/main..HEAD)
    if [ "$behind" -gt 0 ]; then
        echo "this checkout is $branch at $head, $behind commit(s) behind origin/main ($main):" \
             "a deploy from it ships older files than main's" >&2
        if [ -z "$force" ]; then
            echo "deploy from main: git switch main && git pull, or in a worktree of main" \
                 "git checkout --detach origin/main (with --env at your main checkout's env.local);" \
                 "to deploy this anyway: bash $script $flag" >&2
            exit 1
        fi
        echo "$flag: deploying it anyway" >&2
    fi
    if [ "$ahead" -gt 0 ]; then
        echo "note: $branch at $head has $ahead commit(s) that aren't on origin/main: they ship too" >&2
    fi
    if [ -n "$(git -C "$root" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
        echo "note: $root has uncommitted changes: they ship too" >&2
    fi
    return 0
}

# need_env <repo root> <env.local> <its path in the repo, e.g. deploy/hub/env.local>
#   From a worktree with no env.local of its own, while the main checkout has one: stop and name
#   it for --env, rather than deploy (or start filling in) a fresh copy of the template.
need_env() {
    local root=$1 env_local=$2 rel=$3 main
    [ ! -f "$env_local" ] || return 0
    main=$(dirname "$(git -C "$root" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo "$root/.git")")
    if [ "$main" != "$root" ] && [ -f "$main/$rel" ]; then
        echo "this worktree has no $rel: deploy with the main checkout's, --env $main/$rel" >&2
        exit 1
    fi
    return 0
}

# env_from_nas <ssh host> <compose dir on the NAS> <env.local> [KEY ...]
#   A machine with no env.local yet (a second laptop, the Mac): the template's PUID/PGID,
#   RENDER_GID, TS_HOSTNAME and CLIPPA_DATA are placeholders, so filling in only the keys ships
#   wrong values. When the NAS already runs this project, offer to copy back the .env it runs
#   (#498). At a terminal it asks; otherwise it prints the command and leaves it. 0 when copied.
#   Each KEY is one the deploy moves out of .env into a file on the NAS (the claude container's
#   ANTHROPIC_API_KEY, the agent's OPENROUTER_API_KEY), so the copy lacks it: an empty KEY= line
#   goes in, which check_keys then fills from this machine's own (DEPLOY_KEYS=sync, or at a prompt).
env_from_nas() {
    local host=$1 dir=$2 env_local=$3 yn data key
    shift 3
    [ ! -f "$env_local" ] || return 1
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$host" "test -f '$dir/.env'" 2>/dev/null || return 1
    if [ ! -t 0 ]; then
        echo "no $env_local, but $host runs this project: to deploy with its settings," \
             "(umask 077; ssh $host 'cat $dir/.env' > $env_local)" >&2
        return 1
    fi
    read -r -p "no $env_local: copy back the .env $host runs ($dir/.env)? (recommended) [Y/n] " yn
    case $yn in [nN]*) return 1 ;; esac
    if ! (umask 077; ssh "$host" "cat '$dir/.env'" > "$env_local.tmp"); then
        rm -f "$env_local.tmp"
        return 1
    fi
    # The deploy appends CLIPPA_DATA to what it ships, so the NAS's copy can hold it twice: keep the last.
    data=$(grep '^CLIPPA_DATA=' "$env_local.tmp" | tail -1 || true)
    (umask 077; { grep -v '^CLIPPA_DATA=' "$env_local.tmp" || true; [ -z "$data" ] || echo "$data"; } > "$env_local")
    rm -f "$env_local.tmp"
    chmod 600 "$env_local"
    echo "copied $host:$dir/.env to $env_local" >&2
    for key in "$@"; do
        grep -q "^$key=." "$env_local" && continue
        grep -q "^$key=" "$env_local" || printf '%s=\n' "$key" >> "$env_local"
        echo "  $key isn't in the NAS's .env (the deploy keeps it in a file there): this machine's own" \
             "value is copied in at the key check, or fill it in $env_local" >&2
    done
    return 0
}

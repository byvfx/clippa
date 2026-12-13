#!/bin/sh
# The claude container's start (deploy/claude): clone the repo on the first start, keep its
# venv in step with uv.lock, set up git and gh, wait for a claude.ai sign-in, then run
# `claude remote-control` in /app.
set -eu

# Remote Control refuses API-key auth; clippa reads its key from [paths] anthropic_key.
unset ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN

# gh reads GH_TOKEN itself; this makes git use it too (the first clone of the private repo,
# then pushes).
if [ -n "${GH_TOKEN:-}" ]; then
    gh auth setup-git >/dev/null 2>&1 || echo "gh auth setup-git failed: git will ask for a login" >&2
fi

if [ ! -d /app/.git ]; then
    REPO=${CLIPPA_REPO:-${CLIPPER_REPO:-}}   # the old spelling, from an env.local before #286 pass 3
    [ -n "$REPO" ] || { echo "CLIPPA_REPO is empty: set it in deploy/claude/env.local" >&2; exit 1; }
    # shown without any user:token@ a URL may carry
    echo "cloning $(printf '%s' "$REPO" | sed -E 's#^([a-z+]+://)[^/@]*@#\1#') into /app"
    GIT_TERMINAL_PROMPT=0 git clone "$REPO" /app \
        || { echo "clone failed: a private repo needs GH_TOKEN in deploy/claude/env.local" >&2; exit 1; }
fi

if [ -n "${GIT_USER_NAME:-}" ]; then git config --global user.name "$GIT_USER_NAME"; fi
if [ -n "${GIT_USER_EMAIL:-}" ]; then git config --global user.email "$GIT_USER_EMAIL"; fi

# A broken lock on a branch Claude left mid-change mustn't keep the session from starting.
cd /app
uv sync --frozen --extra modal --extra faces --extra discord \
    || echo "uv sync failed: clippa may be out of date in /app/.venv" >&2

if ! claude auth status >/dev/null 2>&1; then
    echo "Claude Code isn't signed in. On the laptop:"
    echo "  ssh -t nas 'cd clippa-claude && docker compose exec claude claude auth login'"
    echo "waiting for the sign-in..."
    until claude auth status >/dev/null 2>&1; do sleep 10; done
    echo "signed in"
fi

# Memory (#435): the Hindsight bank the laptop's Claude uses, through the same plugin. Its
# settings are all environment (compose.yaml, .env); installing puts its hooks in
# ~/.claude/settings.json and its MCP server in ~/.claude.json, from the image's pinned copy.
# Without HINDSIGHT_API_URL memory is off: hooks an earlier start installed come out (a
# `docker compose exec` session wouldn't see the variable below, and the plugin's default
# server is Hindsight Cloud).
HS_INSTALLER=/opt/hindsight-coding-agents/dist/installer.js
# deploy.sh ships "off" literally (an empty value would be refilled from the laptop's server by
# a deploy from a machine without env.local): the same as unset here
[ "${HINDSIGHT_API_URL:-}" != off ] || unset HINDSIGHT_API_URL
if [ -n "${HINDSIGHT_API_URL:-}" ]; then
    node "$HS_INSTALLER" install claude-code </dev/null >/tmp/hindsight-install.log 2>&1 \
        || echo "Hindsight plugin install failed, see /tmp/hindsight-install.log" >&2
    hindsight-check >&2 || true
else
    export HINDSIGHT_DISABLED=1
    if grep -q hindsight-coding-agents "$HOME/.claude/settings.json" 2>/dev/null; then
        node "$HS_INSTALLER" uninstall claude-code </dev/null >/tmp/hindsight-install.log 2>&1 \
            || echo "Hindsight plugin uninstall failed, see /tmp/hindsight-install.log" >&2
    fi
fi

# The nightly checkup (#185) at CHECKUP_AT (HH:MM, the container's TZ; "" = off), in the
# background beside the session: checkup.sh runs `clippa checkup` and, when it finds
# something, a read-only `claude -p` that DMs one report.
if [ -n "${CHECKUP_AT:-}" ]; then
    (
        case "$CHECKUP_AT" in
            [0-9]:[0-5][0-9]|[01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]) ;;
            *) echo "CHECKUP_AT=$CHECKUP_AT isn't HH:MM: no checkup" >&2; exit 0 ;;
        esac
        while :; do
            now=$(date +%s)
            # A time the clock skips that night (the spring DST change) doesn't parse: try again
            # in an hour rather than end the clock
            next=$(date -d "today $CHECKUP_AT" +%s) || { sleep 3600; continue; }
            [ "$next" -gt "$now" ] || next=$(date -d "tomorrow $CHECKUP_AT" +%s) || { sleep 3600; continue; }
            sleep $((next - now))
            wd=$(date +%u) md=$(date +%-d)   # the audit's day is the checkup's start, whenever it ends
            clippa-checkup >>/tmp/checkup.log 2>&1 || echo "checkup failed, see /tmp/checkup.log" >&2
            AUDIT_ON_WEEKDAY=$wd AUDIT_ON_MONTHDAY=$md clippa-audit >>/tmp/audit.log 2>&1 \
                || echo "audit failed, see /tmp/audit.log" >&2   # its days only
        done
    ) &
fi

# The first start asks to enable Remote Control and to trust /app: answer once with
# `docker attach clippa-claude` (detach with Ctrl-P Ctrl-Q). Both answers are kept in home/.
exec claude remote-control --name "${CLAUDE_SESSION_NAME:-Clippa on the NAS}" \
    --spawn same-dir --permission-mode "${CLAUDE_PERMISSION_MODE:-default}"

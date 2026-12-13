#!/usr/bin/env bash
# Deploy or update the live recorder (`clippa record watch`) on the NAS.
#
# Run from the repo root:  bash deploy/record/deploy.sh [--force] [--any-branch] [--env PATH]
#   Refused while a show is being recorded (`clippa record status` exits 3) and when the
#   recorder's state can't be read (exit 1): the restart starts a new recording part. --force
#   deploys anyway (never while a show is live: wiki NAS-recorder). The check runs this
#   checkout's .venv clippa, else the `clippa` on PATH, else the main checkout's .venv (from a
#   worktree of main, which has none of its own).
#   Also refused when this checkout is behind origin/main (deploy/mainguard.sh): the image is
#   built from this checkout's code. --any-branch deploys it anyway. --force doesn't, and
#   --any-branch doesn't skip the live check: skipping one check never skips the other.
#   --env PATH       the env.local to deploy (default: deploy/record/env.local here), so a
#                    worktree of main can deploy with the main checkout's env.local
#   RECORD_SSH_HOST  ssh host alias (default: nas)
#   RECORD_DIR       compose dir on the NAS, relative to the ssh user's home (default: clippa-record;
#                    the first deploy after #286 pass 3 stops the old clipper-record project and
#                    retires its compose.yaml, deploy/retire.sh)
#   CLIPPA_TOML      a config to install as $CLIPPA_DATA/clipper.toml (the old CLIPPER_TOML too). Unset: the one there is
#                    kept (since 2026-11-05 it is the only copy, shared with deploy/hub; edit it
#                    there), and ./clipper.toml is copied only if there is none yet. The
#                    recorder reads [record] and [kick]; the image pins paths.streams to
#                    /data/streams (= $CLIPPA_DATA/streams), whatever the file says
#   RECORD_SUDO      prefix for docker commands if the ssh user needs it (e.g. "sudo")
#
# First run copies env.template to deploy/record/env.local (gitignored; alert webhook or
# bot token). Recordings in progress pause on the restart and resume, as a new part,
# when the new container starts.
set -euo pipefail

HOST=${RECORD_SSH_HOST:-nas}
DIR=${RECORD_DIR:-clippa-record}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
TOML=${CLIPPA_TOML:-${CLIPPER_TOML:-}}
source "$HERE/../retire.sh"
ENV_LOCAL=$HERE/env.local
FORCE=
ANY_BRANCH=
while [ $# -gt 0 ]; do
    case $1 in
        --force) FORCE=1 ;;
        --any-branch) ANY_BRANCH=1 ;;
        --env) [ $# -ge 2 ] || { echo "--env needs a path" >&2; exit 2; }; ENV_LOCAL=$2; shift ;;
        --env=*) ENV_LOCAL=${1#--env=} ;;
        *) echo "usage: bash deploy/record/deploy.sh [--force] [--any-branch] [--env PATH]" >&2; exit 2 ;;
    esac
    shift
done
source "$HERE/../mainguard.sh"
source "$HERE/../tarsend.sh"   # pack_dir: no Mac xattrs in the tar (#498)
require_main "$ROOT" deploy/record/deploy.sh "$ANY_BRANCH" --any-branch
if [ "$ENV_LOCAL" != "$HERE/env.local" ] && [ ! -f "$ENV_LOCAL" ]; then
    echo "no $ENV_LOCAL (--env)" >&2
    exit 1
fi
need_env "$ROOT" "$ENV_LOCAL" deploy/record/env.local   # a worktree of main: the main checkout's, by --env

if [ -z "$FORCE" ]; then
    CLIPPA=
    # The main checkout: a worktree's git-common-dir is its .git
    MAIN=$(dirname "$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo "$ROOT/.git")")
    for c in "$ROOT/.venv/Scripts/clippa.exe" "$ROOT/.venv/bin/clippa" "$ROOT/.venv/Scripts/clipper.exe" "$ROOT/.venv/bin/clipper" \
             "$(command -v clippa || true)" "$MAIN/.venv/Scripts/clippa.exe" "$MAIN/.venv/bin/clippa"; do
        [ -n "$c" ] && [ -x "$c" ] && { CLIPPA=$c; break; }
    done
    [ -n "$CLIPPA" ] || { echo "no clippa in $ROOT/.venv, on PATH or in $MAIN/.venv: run deploy/bootstrap, or deploy with --force" >&2; exit 1; }
fi
# Not with --force; run before the build and again after it, since the build takes minutes and a
# show can start meanwhile (the restart would cut it into a new part). The heartbeat is read on
# $HOST, the recorder this deploy restarts (not whatever this machine's config points at), and
# judged by this checkout's `clippa record status` from a copy.
check_live() {
    [ -z "$FORCE" ] || return 0
    local rc hb hbw beat
    hb=$(mktemp -d)
    # No .record folder: a recorder that never ran (nothing printed). A folder whose file can't be
    # read on three tries (the writer replaces it every few seconds) is unknown, never quiet.
    if ! beat=$(ssh "$HOST" "d='$DATA/streams/.record'; [ -d \"\$d\" ] || exit 0; \
            for i in 1 2 3; do cat \"\$d/status.json\" 2>/dev/null && exit 0; sleep 0.3; done; exit 4"); then
        rm -rf "$hb"
        echo "couldn't read the recorder's heartbeat on $HOST ($DATA/streams/.record); to deploy anyway: bash deploy/record/deploy.sh --force" >&2
        exit 1
    fi
    if [ -n "$beat" ]; then mkdir -p "$hb/.record" && printf '%s\n' "$beat" > "$hb/.record/status.json"; fi
    hbw=$(cygpath -m "$hb" 2>/dev/null || echo "$hb")   # a Windows clippa.exe reads a Windows path
    set +e
    (cd "$ROOT" && CLIPPA_PATHS_STREAMS="$hbw" "$CLIPPA" record status)
    rc=$?
    set -e
    rm -rf "$hb"
    if [ $rc -eq 3 ]; then
        echo "a show is being recorded${1:+ $1}: deploy after it ends, or: bash deploy/record/deploy.sh --force" >&2
        exit 1
    elif [ $rc -ne 0 ]; then
        echo "couldn't read the recorder's state (exit $rc); to deploy anyway: bash deploy/record/deploy.sh --force" >&2
        exit 1
    fi
}

[ -f "$ENV_LOCAL" ] || env_from_nas "$HOST" "$DIR" "$ENV_LOCAL" || true   # another machine: the NAS's own .env (#498)
if [ ! -f "$ENV_LOCAL" ]; then
    cp "$HERE/env.template" "$ENV_LOCAL"
    chmod 600 "$ENV_LOCAL"
    echo "created $ENV_LOCAL (add CLIPPA_ALERT_WEBHOOK for Discord alerts; an older env.local's CLIPPER_ALERT_WEBHOOK works too)"
fi
DATA=$(data_dir "$ENV_LOCAL")   # CLIPPA_DATA, or an older env.local's CLIPPER_DATA
check_live

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/src"
cp "$ROOT/pyproject.toml" "$ROOT/uv.lock" "$TMP/src/"
cp "$HERE/Dockerfile" "$TMP/src/"
cp -r "$ROOT/clippa" "$TMP/src/clippa"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
source "$HERE/../stamp.sh"
stamp_build "$ROOT" "$TMP/src"   # which commit the image is: clippa --version, the heartbeat
cp "$HERE/compose.yaml" "$TMP/"
cp "$ENV_LOCAL" "$TMP/.env"
printf '\nCLIPPA_DATA=%s\n' "$DATA" >> "$TMP/.env"   # compose.yaml's mount reads this spelling

pack_dir "$TMP" | ssh "$HOST" "mkdir -p '$DIR' && rm -rf '$DIR/src' && tar -C '$DIR' -xzf - \
    && chmod 600 '$DIR/.env' && mkdir -p '$DATA/streams'"
# Sent to a .new file and renamed: a dropped connection mid-send can't leave the live config
# (which the hub reads too) empty or cut short. UGOS sftp is chrooted; plain ssh isn't.
put_toml() { ssh "$HOST" "cat > '$DATA/clipper.toml.new' && mv -f '$DATA/clipper.toml.new' '$DATA/clipper.toml'" < "$1"; }
if [ -n "$TOML" ]; then
    put_toml "$TOML"
else
    # test's 1 is "no file"; anything else (ssh's 255) is a failed check, never a missing file
    has=0; ssh "$HOST" "test -f '$DATA/clipper.toml'" || has=$?
    if [ "$has" -gt 1 ]; then
        echo "couldn't check for $DATA/clipper.toml on $HOST (ssh exit $has): nothing sent" >&2; exit 1
    elif [ "$has" -eq 1 ]; then
        [ -f "$ROOT/clipper.toml" ] || { echo "no $DATA/clipper.toml on $HOST and no $ROOT/clipper.toml: give one with CLIPPA_TOML=<file>" >&2; exit 1; }
        put_toml "$ROOT/clipper.toml"
    fi
fi
ssh "$HOST" "cd '$DIR' && ${RECORD_SUDO:-} docker compose build"
check_live "(it started during the build; the new image is built, the old recorder still runs)"
retire_old "$HOST" clipper-record "$DIR" "${RECORD_SUDO:-}"   # after the build, so the old one records until then
ssh "$HOST" "cd '$DIR' && ${RECORD_SUDO:-} docker compose up -d --remove-orphans && ${RECORD_SUDO:-} docker compose ps"
echo "logs: ssh $HOST 'cd $DIR && docker compose logs -f'"

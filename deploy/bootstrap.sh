#!/usr/bin/env bash
# First run on a new macOS or Linux machine (#78). From the clipper folder:
#
#   bash deploy/bootstrap.sh
#
# Installs what's missing (uv, which brings Python 3.12; ffmpeg; on Linux the fonts Windows
# and macOS come with), the Python packages, then
# runs `clipper setup`, which asks the rest. When setup picks roles that need more packages
# it exits with code 3; this script syncs them and starts setup again. Run it again any time
# to carry on. Arguments go to clipper setup, e.g. bash deploy/bootstrap.sh --answers a.toml
set -euo pipefail
cd "$(dirname "$0")/.."
have() { command -v "$1" >/dev/null 2>&1; }
LOGIN_PATH=$PATH   # before this script adds to it
apt_updated=
apt_install() {
  # a new VM or container has empty (or stale) package lists: refresh them once
  if [ -z "$apt_updated" ]; then sudo apt-get update; apt_updated=1; fi
  sudo apt-get install -y "$@"
}

if ! have uv; then
  echo "== Installing uv (it brings Python 3.12)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

# The login shell's startup file, for a PATH line it should keep.
login_rc() {
  case "${SHELL##*/}" in
    zsh) echo "$HOME/.zshrc" ;;
    bash) if [ "$(uname)" = Darwin ]; then echo "$HOME/.bash_profile"; else echo "$HOME/.bashrc"; fi ;;
    *) echo "$HOME/.profile" ;;
  esac
}

# Short captions need ffmpeg's subtitles filter (libass). Homebrew's ffmpeg has none, so on a Mac
# it's ffmpeg-full, which is keg-only: its bin goes first on PATH, here and in the startup file
# (#498). The filter list goes in a variable: `| grep -q` under pipefail can SIGPIPE ffmpeg.
has_libass() { local f; f=$(ffmpeg -hide_banner -filters 2>/dev/null || true); case $f in *" subtitles "*) return 0 ;; esac; return 1; }
if [ "$(uname)" = Darwin ] && have brew && ! { have ffmpeg && has_libass; }; then
  echo "== Installing ffmpeg-full (Homebrew's ffmpeg has no subtitles filter for Short captions)"
  brew install ffmpeg-full
  ffbin="$(brew --prefix ffmpeg-full)/bin"
  export PATH="$ffbin:$PATH"
  rc=$(login_rc)
  # shellcheck disable=SC2016  # $PATH expands when the shell starts
  line="export PATH=\"$ffbin:\$PATH\""
  if ! grep -qsF "$line" "$rc"; then
    printf '\n%s\n' "$line" >> "$rc"
    echo "== $ffbin added to PATH in $rc (open a new terminal)"
  fi
elif ! have ffmpeg; then
  echo "== Installing ffmpeg"
  if have apt-get; then
    apt_install ffmpeg
  elif have brew; then
    brew install ffmpeg   # Linux with Homebrew; a Mac took the branch above
  else
    echo "install ffmpeg (macOS: Homebrew from https://brew.sh, which this script then uses), then run this again"
    exit 1
  fi
fi

# Covers, Short captions and the weekly issue use Impact, Georgia, Arial and Roboto Condensed:
# Windows and macOS have the first three, Linux none. Microsoft's core fonts package asks you
# to accept its license; without it clipper falls back to other fonts (doctor says which).
# Each family is checked on its own; the list goes in a variable, since `fc-list | grep -q`
# under pipefail can fail with SIGPIPE when grep stops early.
if [ "$(uname)" = Linux ] && have apt-get; then
  fonts=$(fc-list 2>/dev/null || true)
  if ! grep -qi robotocondensed <<<"$fonts"; then
    echo "== Installing fonts (Roboto Condensed)"
    apt_install fontconfig fonts-roboto-unhinted
  fi
  if ! grep -qi impact <<<"$fonts"; then
    echo "== Installing fonts (Impact, Georgia, Arial: accept Microsoft's license when it asks)"
    # declining the license still exits 0, with the package installed and no fonts
    apt_install fontconfig ttf-mscorefonts-installer || true
    if ! grep -qi impact <<<"$(fc-list)"; then
      echo "== No Impact/Georgia/Arial yet: sudo dpkg-reconfigure ttf-mscorefonts-installer (and accept the license)"
    fi
  fi
fi

# A venv that can't run its command gets synced too: one made before the package moved to
# clippa/ (#286) still has bin/clipper, but it fails on import.
if ! .venv/bin/clipper --version >/dev/null 2>&1; then
  echo "== Python packages (first sync, or a venv that no longer runs; setup adds the ones its roles need)"
  uv sync
fi

# `clipper` typed anywhere: a link in ~/.local/bin to this folder's venv. Bootstrapping another
# folder points it there. uv's installer puts ~/.local/bin on PATH, but uv from Homebrew or pip
# doesn't, so add it to the login shell's startup file when it isn't on PATH already.
mkdir -p "$HOME/.local/bin"
for name in clippa clipper; do  # the new name and the old (#286); a venv from before it has no clippa until its next sync
  if [ -x ".venv/bin/$name" ]; then
    ln -sf "$PWD/.venv/bin/$name" "$HOME/.local/bin/$name"
    echo "== $name command in ~/.local/bin (runs $PWD/.venv/bin/$name)"
  fi
done
case ":$LOGIN_PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *)
    rc=$(login_rc)
    # shellcheck disable=SC2016  # $HOME and $PATH expand when the shell starts
    line='export PATH="$HOME/.local/bin:$PATH"'
    if ! grep -qsF "$line" "$rc"; then
      printf '\n%s\n' "$line" >> "$rc"
      echo "== ~/.local/bin added to PATH in $rc (open a new terminal)"
    fi
    ;;
esac

export CLIPPER_BOOTSTRAP=1
# A joined config used in place: setup saves CLIPPER_CONFIG / CLIPPER_LOCAL_CONFIG in the shell
# profile, which this shell predates; pick them up before each (re)start of setup.
saved_env() {
  local f
  for f in "$HOME/.zshrc" "$HOME/.bashrc"; do
    if [ -f "$f" ]; then
      eval "$(grep -E '^export CLIPPER_(LOCAL_)?CONFIG=' "$f" || true)"
    fi
  done
}
for _ in 1 2 3; do
  saved_env
  code=0
  .venv/bin/clipper setup "$@" || code=$?
  [ "$code" -eq 3 ] || exit "$code"
  extras=$(.venv/bin/clipper setup --sync-args)
  echo "== uv sync $extras"
  # shellcheck disable=SC2086  # one word per flag
  uv sync $extras
done
echo "setup still finds packages missing after syncing them; see the lines above"
exit 1

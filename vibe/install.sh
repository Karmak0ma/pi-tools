#!/usr/bin/env bash
# Sets up Mistral Vibe with everything in this folder. Run it again to update.
#
#   ./install.sh                 build the fork, then link the extensions and the theme
#   ./install.sh --wheel FILE    install a wheel that was built elsewhere, then link
#   ./install.sh --links-only    leave the installed Vibe alone
#
# VIBE_FORK_DIR  where the source of the fork goes (~/.local/src/mistral-vibe-fork)
# VIBE_HOME      Vibe's own folder (~/.vibe)
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd -P)"
source_dir="${VIBE_FORK_DIR:-$HOME/.local/src/mistral-vibe-fork}"
vibe_home="${VIBE_HOME:-$HOME/.vibe}"
upstream="https://github.com/mistralai/mistral-vibe.git"
base="v3.2.8"
branch="feat/python-extensions"
bundle="$here/fork/python-extensions.bundle"

fail() { echo "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null || fail "$1 is missing. $2"; }

get_source() {
  if [ ! -d "$source_dir/.git" ]; then
    mkdir -p "$(dirname "$source_dir")"
    git clone "$upstream" "$source_dir"
  fi
  cd "$source_dir"
  git rev-parse -q --verify "$base^{commit}" >/dev/null || git fetch --tags origin
  if git rev-parse -q --verify "refs/heads/$branch" >/dev/null; then
    git checkout -q "$branch"
  else
    git checkout -q --no-track -b "$branch" "$base"
  fi
  git fetch -q "$bundle" "refs/heads/$branch"
  git merge -q --ff-only FETCH_HEAD ||
    fail "$source_dir has changes of its own. Move it away, or set VIBE_FORK_DIR."
  echo "Source of the fork: $source_dir, commit $(git rev-parse --short HEAD)"
}

# The same test as in the fork's scripts/install-fork.sh.
refuse_while_running() {
  local tool running=""
  tool="$(uv --color never tool dir)/mistral-vibe"
  [ -d "$tool" ] || return 0
  tool="$(cd "$tool" && pwd -P)/"
  if [ -d /proc/self ]; then
    running="$(grep -lF -- "$tool" /proc/[0-9]*/maps 2>/dev/null || true)"
  else
    running="$(lsof -nP -a -u "$(id -u)" -d txt 2>/dev/null | grep -F -- "$tool" || true)"
  fi
  [ -z "$running" ] || fail "A vibe is running. Close it first."
}

link() { # what, where
  mkdir -p "$(dirname "$2")"
  if [ -e "$2" ] && [ ! -L "$2" ]; then
    echo "Left alone, because it is not a link: $2" >&2
    return
  fi
  ln -sfn "$1" "$2"
  echo "Linked $2"
}

mode="build"
case "${1:-}" in
  "") [ $# -eq 0 ] || fail "Empty argument" ;;
  --wheel)
    [ $# -eq 2 ] && [ -f "$2" ] || fail "--wheel needs the path of a wheel"
    mode="wheel"
    wheel="$(cd "$(dirname "$2")" && pwd -P)/$(basename "$2")"
    ;;
  --links-only) mode="links" ;;
  *) sed -n '2,9s/^# \{0,1\}//p' "$0"; exit 1 ;;
esac

if [ "$mode" != links ]; then
  need uv "See https://docs.astral.sh/uv/getting-started/installation/"
  refuse_while_running
fi
if [ "$mode" = build ]; then
  need git "Install it with your package manager."
  need cargo "See https://rustup.rs"
  need cc "Install a C compiler, such as gcc."
  (get_source)
  "$source_dir/scripts/install-fork.sh"
elif [ "$mode" = wheel ]; then
  # Without --reinstall-package uv keeps the installed files, for the version stays the same.
  uv tool install --python 3.12 --reinstall-package mistral-vibe --force "$wheel"
fi

# DCP's tools and commands are named after the link, so it must be `dcp`.
link "$here/dcp-python" "$vibe_home/extensions/dcp"
link "$here/subagents" "$vibe_home/extensions/subagents"
link "$here/sidebar" "$vibe_home/extensions/sidebar"
link "$here/usage" "$vibe_home/extensions/usage"
link "$here/themes/monokai-vflo.toml" "$vibe_home/themes/monokai-vflo.toml"

if [ -e "$vibe_home/config.toml" ]; then
  echo "Kept $vibe_home/config.toml. Compare it with $here/config.example.toml"
else
  cp "$here/config.example.toml" "$vibe_home/config.toml"
  echo "Wrote $vibe_home/config.toml"
fi
command -v herdr >/dev/null || echo "Herdr is missing: the subagents extension does nothing without it. See https://herdr.dev"
echo "Done. Start vibe."

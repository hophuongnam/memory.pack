#!/usr/bin/env bash
# Memory.Pack installer — make the auto-memory engine a real
# `git clone && ./install.sh` app on any macOS/Linux host.
#
#   ./install.sh [--prefix DIR] [--yes] [--with-sdk] [--check | --doctor]
#   ./install.sh --uninstall [--prefix DIR] [--purge] [--yes]
#
# What it does (all idempotent):
#   1. preflight deps (bash git python3 jq sqlite3 node)
#   2. copy the engine to $PREFIX (no .git, no runtime state, no search.db)
#   3. merge the manifest's hook registrations into ~/.claude/settings.json
#      and set env.MEMORY_PACK_HOME=$PREFIX (foreign hooks/keys untouched)
#   4. append a SCHEMA.md pointer to ~/.claude/CLAUDE.md (once)
#   5. preflight the claude-agent-sdk (replay); --with-sdk installs it
#      engine-local
#   6. build an empty/local FTS5 index (engine-only data model; <1s)
#
# The engine code is already path/host portable (MEMORY_PACK_HOME +
# md5/md5sum shim + portable SDK resolver) — this script does NOT patch
# sources; it only places files and wires settings.json.
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
DEFAULT_PREFIX="${MEMORY_PACK_HOME:-$HOME/.memory-pack}"
PREFIX="$DEFAULT_PREFIX"
PREFIX_GIVEN=false
DOCTOR=false ASSUME_YES=false UNINSTALL=false PURGE=false CHECK_ONLY=false WITH_SDK=false

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) [ "$#" -ge 2 ] || { echo "missing --prefix argument" >&2; exit 2; }; PREFIX_GIVEN=true; PREFIX="$2"; shift 2 ;;
    --yes|-y) ASSUME_YES=true; shift ;;
    --uninstall) UNINSTALL=true; shift ;;
    --purge) PURGE=true; shift ;;
    --with-sdk) WITH_SDK=true; shift ;;
    --doctor) DOCTOR=true; shift ;;
    --check) CHECK_ONLY=true; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown arg: $1" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1;36m::\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

# ---- 1. preflight -----------------------------------------------------
preflight() {
  local d missing=()
  for d in bash git python3 jq sqlite3 node; do
    command -v "$d" >/dev/null 2>&1 || missing+=("$d")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    warn "missing required dependencies: ${missing[*]}"
    warn "install them and re-run (e.g. apt install ${missing[*]} / brew install ${missing[*]})"
    return 1
  fi
  python3 -c 'import sys; sys.exit(sys.version_info < (3,8))' || { warn "Python 3.8+ required"; return 1; }
  sqlite3 :memory: 'CREATE VIRTUAL TABLE t USING fts5(x)' || return 1
  python3 -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")' || return 1
  say "preflight OK: bash git python3 jq sqlite3 node all present"
  return 0
}

if $CHECK_ONLY; then preflight; exit $?; fi
preflight || die "dependency preflight failed"

# Outside Claude Code the active custom prefix may only exist in settings.
if $DOCTOR && ! $PREFIX_GIVEN && [ -z "${MEMORY_PACK_HOME:-}" ] && [ -s "$HOME/.claude/settings.json" ]; then
  PREFIX=$(jq -r --arg fallback "$DEFAULT_PREFIX" '.env.MEMORY_PACK_HOME // $fallback' "$HOME/.claude/settings.json")
fi
[ -n "$PREFIX" ] || die "empty prefix"
PREFIX=$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$PREFIX")
opts=(--prefix "$PREFIX")
if $UNINSTALL; then opts+=(--uninstall); fi
if $WITH_SDK; then opts+=(--with-sdk); fi
if $PURGE; then opts+=(--purge); fi
if $DOCTOR; then opts+=(--doctor); fi
EXCL_NAMES=(
  '.memory-pack-install.json' '.git' '.worktrees' '.DS_Store'
  '__pycache__' '*.pyc'
  'index/search.db' 'index/search.db-*'
  '.boot-context-*' '.boot-marker-*'
  '.replay-*' '.skip-replay-*'
  '.statusline-clock-*'
  'statusline-token-rate.log'
  'node_modules' 'package.json' 'package-lock.json'
  '.mcp.json' '.claude' '.superpowers' 'vibeCodingMethod'
)
python3 "$SELF_DIR/install/manage.py" "${opts[@]}" -- "${EXCL_NAMES[@]}"
if $UNINSTALL; then say "uninstall complete"; exit 0; fi

# ---- 5. claude-agent-sdk preflight (replay) --------------------------
sdk_ok=false
if MEMORY_PACK_HOME="$PREFIX" node --input-type=module -e '
    import {pathToFileURL} from "node:url";
    const lib = await import(pathToFileURL(process.env.MEMORY_PACK_HOME + "/hooks/_lib.mjs"));
    await lib.loadSdk();
  ' >/dev/null 2>&1; then
  sdk_ok=true
fi
if ! $DOCTOR && ! $sdk_ok && $WITH_SDK && command -v npm >/dev/null 2>&1; then
  say "installing @anthropic-ai/claude-agent-sdk engine-local (--with-sdk)"
  ( cd "$PREFIX" && npm install --silent --no-audit --no-fund @anthropic-ai/claude-agent-sdk >/dev/null 2>&1 ) \
    && sdk_ok=true || warn "engine-local SDK install failed — install it manually"
fi
if $sdk_ok; then say "claude-agent-sdk resolves (replay enabled)"
else warn "claude-agent-sdk NOT found — replay/boot-context will no-op until you either:
     npm i -g @anthropic-ai/claude-agent-sdk   |   re-run with --with-sdk   |   export CLAUDE_AGENT_SDK=/path/to/sdk.mjs
   (index + search + memory hooks work without it)"; fi

# ---- 6. bootstrap the FTS5 index (engine-only data model) ------------
if $DOCTOR; then exit 0; fi
say "building FTS5 index from $HOME/.claude/projects (engine-only; empty is fine)"
MEMORY_PACK_HOME="$PREFIX" python3 "$PREFIX/index/index-memories.py" --rebuild || \
  warn "index build reported an issue — index-memories.py --rebuild can be re-run anytime"

say "done. Memory.Pack installed at $PREFIX"
say "open a new Claude Code session to load the hooks. Uninstall: $PREFIX/install.sh --uninstall"
say "  Tip: install a Nerd Font (https://www.nerdfonts.com/) for the icon-rich statusline."

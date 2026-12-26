#!/bin/bash
# SessionEnd hook: launch replay of ending session.
# Replay runs detached via replay_worker.py; boot context written to .boot-context
# for the boot-inject hook to inject on the next session's first turn.
#
# Never replay a replay: replay.mjs exports MP_REPLAY_CHILD=1 so its SDK
# children — and the hook processes THEY spawn — inherit it. Without this
# guard a child's own SessionEnd re-entered this script, the substance
# gate rescued it (1 user turn but ≥25k chars of embedded transcript),
# and replays chained exponentially, ×2 per generation (one per replay.mjs
# pass) — observed 2026-07-25 draining the whole 5h usage window.
[ -n "$MP_REPLAY_CHILD" ] && exit 0
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$SCRIPT_DIR/_lib.sh" || { echo "memory-pack: cannot source $SCRIPT_DIR/_lib.sh" >&2; exit 1; }

INPUT=$(cat)
# Field-name aliases: CC's published hook docs say snake_case but the
# runtime hook stdin emits camelCase in some CC versions (see
# reference_cc_hook_input_fields.md). boot-inject.sh accepts both via jq
# `//`; this hook must do the same. When the PROJECT_DIR fallback
# misfires, replay writes the boot context to a hash that's the user's
# subdir (e.g. `.../NexusLit/src-tauri` after `cd src-tauri`), the next
# session in the actual project root looks for the project-root hash and
# sees nothing, and the replay agent is fed the wrong project's
# MEMORY.md / SESSIONS.md as well.
SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // .sessionId // empty')
TRANSCRIPT=$(echo "$INPUT" | jq -r '.transcript_path // .transcriptPath // empty')
# Tilde-expand like auto-save-stop.sh:61 — unexpanded, _mp_real_user_turns
# reads 0 for EVERY session → trivial-skip forever → no replay, silently.
TRANSCRIPT="${TRANSCRIPT/#\~/$HOME}"
# Prefer workspace.project_dir (stable across cd's) to match statusline-command.sh.
PROJECT_DIR=$(echo "$INPUT" | jq -r '.workspace.project_dir // .workspace.projectDir // empty')
CWD=$(echo "$INPUT" | jq -r '.cwd // empty')

[ -z "$SESSION_ID" ] && exit 0

# Orphan-backstop ledger: record that this session's end reached a DECISION
# (launch, trivial-skip, skip-sentinel — all count as handled).
# orphan-backstop.sh treats a quiet, post-baseline, UNSTAMPED transcript as a
# crashed session and re-drives it through this script; without a stamp on
# every path each cleanly-ended session would look like a crash and be
# replayed twice. GC'd by auto-save-stop.sh's 7-day sweep.
# Called at each decision point, NOT up front: CC kills this hook at its
# timeout (5s), and the transcript scans below take ~28ms/MB each. A stamp
# written before the scan marked a hook killed mid-scan as "handled" — no
# replay, no carry-forward, and the sweep skipped it forever.
stamp_handled() {
  mkdir -p "$HOME/.claude/hook_state" 2>/dev/null
  : > "$HOME/.claude/hook_state/${SESSION_ID}_end_handled"
}

# Scope boot context + pid file per-project so project A's replay can't leak
# into project B's next session. PROJECT_KEY is resolved against CC's
# per-session slug (basename of dirname of transcript_path) so a mid-session
# `cd` into a subfolder cannot retarget the hash — that is the silent-amnesia
# class the resolver in _lib.sh defends against.
PROJECT_KEY=$(_mp_resolve_project_key "$TRANSCRIPT" "${PROJECT_DIR:-${CWD:-$PWD}}")
PROJECT_HASH=$(printf '%s' "$PROJECT_KEY" | _mp_hash)
PROJECT_NAME=$(basename "$PROJECT_KEY" 2>/dev/null)
[ -z "$PROJECT_NAME" ] && PROJECT_NAME="unknown"
BOOT_CTX="$SCRIPT_DIR/.boot-context-${PROJECT_HASH}"
PID_FILE="$SCRIPT_DIR/.replay-pid-${PROJECT_HASH}"
ERR_MARKER="$SCRIPT_DIR/.replay-error-${PROJECT_HASH}"
# Carry-forward: when this session's replay is skipped — either by the
# user opt-out sentinel or the trivial-session auto-skip below — the next
# session would otherwise load as "No boot context available" because
# boot-inject.sh already consumed this session's incoming boot context at
# startup and nothing replaces it. That silently breaks the memory chain
# at every skip. boot-inject.sh snapshots each consumed boot context to
# .boot-context-last-${PROJECT_HASH}; resurrect it here (with a header
# marking it as carried over) so continuity survives the skip.
carry_forward() {
  reason="$1"
  # Never clobber a fresh boot context (would only exist if boot-inject
  # failed to consume it this session — leave it for the next session).
  [ -f "$BOOT_CTX" ] && return 0
  LAST_BOOT="$SCRIPT_DIR/.boot-context-last-${PROJECT_HASH}"
  [ -f "$LAST_BOOT" ] || return 0
  # Strip a prior carry-forward header (+ its blank line) before
  # re-wrapping, so a run of consecutive skips keeps exactly one header
  # instead of stacking them unboundedly.
  {
    printf '[Carry-forward: %s. The summary below is from a prior session, not the one that just ended.]\n\n' "$reason"
    awk 'NR==1 && /^\[Carry-forward:/ {h=1; next} NR==2 && h && /^$/ {next} {print}' "$LAST_BOOT"
  } > "$BOOT_CTX.tmp.$$" && ln "$BOOT_CTX.tmp.$$" "$BOOT_CTX" 2>/dev/null
  rm -f "$BOOT_CTX.tmp.$$"
}

# Skip-replay opt-out: one-shot sentinel set during the session when the
# user asked to skip this session's replay. See boot-inject.sh's static
# "Skip-replay protocol" block for the trigger phrases and consumption
# contract. Consumed here (rm) so the next session replays normally
# unless the user opts out again.
SKIP_SENTINEL="$SCRIPT_DIR/.skip-replay-${PROJECT_HASH}"
if [ -f "$SKIP_SENTINEL" ]; then
  rm -f "$SKIP_SENTINEL"
  stamp_handled
  carry_forward "replay skipped by user request"
  osascript -e "display notification \"Replay skipped\" with title \"Claude Code · $PROJECT_NAME\"" >/dev/null 2>&1 || true
  exit 0
fi

# Skip trivial sessions, but still carry the prior boot context forward so
# the next real session isn't amnesiac about the last meaningful one.
# _mp_real_user_turns excludes tool_results / isMeta / slash-command
# entries — the old grep -c '"type":"user"' counted every tool_result, so
# any session with ≥4 tool calls cleared the bar and got a (paid) replay
# it didn't deserve.
#
# Turn count alone also fails in the OTHER direction: a 1-2-prompt session
# can drive an hour of autonomous work worth replaying (measured
# 2026-06-10 across 1535 non-empty ≤5-turn transcripts on this host: one
# real 2-turn session was 1.1MB raw holding only ~10k conversation chars;
# a 1-turn session held 49k conversation chars in 51KB raw). A ≤5-turn
# session is therefore rescued when it is big on EITHER axis:
#   chars — _mp_conversation_chars (≈ what replay would summarize)
#           ≥ MP_REPLAY_MIN_CHARS (default 25000; the median replayed
#           >5-turn session holds ~32k)
#   bytes — raw transcript size ≥ MP_REPLAY_MIN_BYTES (default 200000;
#           trivial interactive sessions top out ~120KB, autonomous
#           monsters start ~250KB — their bulk is tool_results, which the
#           chars axis can't see)
# 0-turn sessions always skip: headless/programmatic runs (no real prompt)
# have no human thread to carry and would spam SESSIONS.md.
COUNTS=$(_mp_transcript_counts "$TRANSCRIPT" "$SESSION_ID") || exit 1
read -r TURNS CONVERSATION _ <<< "$COUNTS"
if [ "$TURNS" -le 5 ]; then
  RESCUE=0
  if [ "$TURNS" -gt 0 ]; then
    RAW_BYTES=$(wc -c 2>/dev/null < "$TRANSCRIPT" | tr -d '[:space:]')
    case "$RAW_BYTES" in ''|*[!0-9]*) RAW_BYTES=0 ;; esac
    # Knobs must be pure integers — a garbage env value would error the
    # [ -ge ] tests to false and silently kill the rescue axis.
    MIN_CHARS="${MP_REPLAY_MIN_CHARS:-25000}"
    case "$MIN_CHARS" in ''|*[!0-9]*) MIN_CHARS=25000 ;; esac
    MIN_BYTES="${MP_REPLAY_MIN_BYTES:-200000}"
    case "$MIN_BYTES" in ''|*[!0-9]*) MIN_BYTES=200000 ;; esac
    if [ "$RAW_BYTES" -ge "$MIN_BYTES" ] \
       || [ "$CONVERSATION" -ge "$MIN_CHARS" ]; then
      RESCUE=1
    fi
  fi
  if [ "$RESCUE" -eq 0 ]; then
    stamp_handled
    carry_forward "session had $TURNS user turn(s) — too short to replay"
    exit 0
  fi
fi

# Resolve replay script location (follow symlinks to find co-located replay.mjs)
SCRIPT_PATH="$SCRIPT_DIR/$(basename "$0")"
REAL_DIR="$(cd "$SCRIPT_DIR" && cd "$(dirname "$(readlink "$SCRIPT_PATH" 2>/dev/null || echo "$SCRIPT_PATH")")" && pwd)"
REPLAY="$REAL_DIR/replay.mjs"
[ ! -f "$REPLAY" ] && REPLAY="$SCRIPT_DIR/replay.mjs"

# Register before returning to Claude. Each detached worker gets independent
# staging and stderr files. Only the newest generation publishes the result.
MP_PID_FILE="$PID_FILE" MP_LIVE="$BOOT_CTX" \
MP_LAST_BOOT="$SCRIPT_DIR/.boot-context-last-${PROJECT_HASH}" \
MP_ERR_MARKER="$ERR_MARKER" MP_REPLAY="$REPLAY" \
MP_SESSION_ID="$SESSION_ID" MP_PROJECT_KEY="$PROJECT_KEY" \
MP_NOTIFY_TITLE="Claude Code · $PROJECT_NAME" \
  python3 "$SCRIPT_DIR/replay_worker.py" launch || exit 1
stamp_handled
rm -f "$SCRIPT_DIR/.boot-marker-${SESSION_ID}"
find "$SCRIPT_DIR" -maxdepth 1 -name '.boot-marker-*' -mtime +3 -delete 2>/dev/null

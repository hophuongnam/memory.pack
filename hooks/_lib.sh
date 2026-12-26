# shellcheck shell=bash
# Memory.Pack shared shell library. Sourced by hooks (via
# `. "$SCRIPT_DIR/_lib.sh"`); never executed as a hook itself, hence the
# leading-underscore name and no shebang / no +x.

# _mp_hash: read stdin, print the first 8 hex chars of its MD5 digest.
#
# Value-preserving, OS-independent replacement for the legacy expression
#   printf '%s' "$KEY" | md5 | head -c 8
# macOS `md5` prints the digest alone ("<hex>\n"); GNU `md5sum` prints
# "<hex>  -\n"; python3's hexdigest()[:8] prints the 8 hex chars alone.
# All three yield the SAME first 8 hex chars (MD5 is tool-independent), so
# the derived PROJECT_HASH is byte-identical across macOS / Linux / Windows
# — existing .boot-context-<hash> and .skip-replay-<hash> sentinels stay
# valid, and statusline-command.sh's independent derivation keeps matching.
#
# Branch ORDER is a latency choice, NOT a value choice (the hash is
# identical whichever tool computes it): md5sum/md5 are ~2ms and run first
# because _mp_hash sits on boot-inject.sh's pre-marker critical path, which
# was hand-tuned to beat the statusline race by tens of ms. python3 is the
# universal fallback (a hard install dependency; the ONLY hash tool on a
# bare Windows host, where neither md5sum nor md5 exists) and pays its
# ~50ms cold start only when no fast tool is present. statusline uses the
# same md5sum→md5→python3 ordering so the two derivations never diverge.
#
# Still fails LOUD (stderr + return 1) when NONE of the three exist rather
# than emitting an empty hash: a silent empty PROJECT_HASH would mis-scope
# every boot-context/sentinel filename — exactly the silent-amnesia class
# this shim exists to eliminate.
_mp_hash() {
  if command -v md5sum >/dev/null 2>&1; then
    md5sum | head -c 8
  elif command -v md5 >/dev/null 2>&1; then
    md5 | head -c 8
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import hashlib,sys;sys.stdout.write(hashlib.md5(sys.stdin.buffer.read()).hexdigest()[:8])'
  else
    echo "memory-pack: no md5sum, md5, or python3 for PROJECT_HASH derivation" >&2
    return 1
  fi
}

# _mp_slugify: CC's project-dir slug for an absolute path, byte-for-byte.
# Ground truth is the CC bundle (read off 2.1.284), NOT a guess:
#   k(e)  = e.replace(/[^a-zA-Z0-9]/g,"-")
#   PR(e) = k(e) if ≤200 chars, else k(e).slice(0,200)+"-"+abs(UJ(e)).toString(36)
#   UJ    = Java-style 32-bit string hash over UTF-16 code units
# The engine's earlier `[/.] → -` rule kept spaces and underscores, so every
# project under e.g. "Application Support" or "x86_64-…" slugified to a dir CC
# never wrote: the resolver below found no ancestor and fell back to the live
# cwd (invariant #4 split-brain), and MEMORY_DIR pointed at nothing.
# Fast path (pure ASCII, ≤200 chars) is one sed fork. python3 only for the
# rare rest: JS counts UTF-16 code units, which sed cannot — a non-BMP
# character is TWO dashes in CC's slug.
_mp_slugify() {
  case "$1" in
    *[!\ -~]*) ;;
    *) if [ "${#1}" -le 200 ]; then
         printf '%s' "$1" | LC_ALL=C sed 's|[^a-zA-Z0-9]|-|g'
         return 0
       fi ;;
  esac
  python3 -c '
import sys
s = sys.argv[1]
b = s.encode("utf-16-le", "surrogatepass")
units = [int.from_bytes(b[i:i+2], "little") for i in range(0, len(b), 2)]
r = "".join(chr(c) if (48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122) else "-" for c in units)
if len(r) > 200:
    e = 0
    for c in units:
        e = ((e << 5) - e + c) & 0xFFFFFFFF
    if e >= 0x80000000:
        e -= 0x100000000
    e = abs(e)
    d = ""
    while True:
        e, m = divmod(e, 36)
        d = "0123456789abcdefghijklmnopqrstuvwxyz"[m] + d
        if e == 0:
            break
    r = r[:200] + "-" + d
sys.stdout.write(r)
' "$1"
}

# _mp_resolve_project_key: derive PROJECT_KEY anchored to CC's authoritative
# per-session slug (= basename of dirname of transcript_path), not the live
# cwd. Walks up from $2 (best-guess starting dir, normally
# workspace.project_dir-or-cwd-or-$PWD) looking for the ancestor whose
# _mp_slugify value equals CC's slug. That ancestor is the project
# root CC chose at session launch; using it keeps every Memory.Pack hash /
# slug / MEMORY_DIR / boot-context filename aligned with what CC writes the
# JSONL under.
#
# Why this exists: PROJECT_KEY="${PROJECT_DIR:-${CWD:-$PWD}}" was the prior
# scheme. workspace.project_dir is empty in some CC versions (proven in
# active use — boot-context-947df9d4 in Pre.Audit, Green.World subfolder
# hash, holding content that belongs in Pre.Audit's e5edaabc store); the
# fallback to .cwd then follows the user's mid-session `cd`. Result:
# session-end writes boot-context under the subfolder hash, the next
# session at the project root reads under the parent hash, sees nothing,
# silent amnesia. This resolver is the writer↔CC path-parity defense and
# is the source-of-truth for both session-end.sh and boot-inject.sh (and
# mirrored in statusline-command.sh for invariant #2).
#
# Args:
#   $1 = transcript_path from hook stdin (may be empty)
#   $2 = fallback project key (e.g. "${PROJECT_DIR:-${CWD:-$PWD}}")
# Output: the resolved absolute project root, or $2 unchanged if the
# transcript anchor is missing or no ancestor of $2 matches.
_mp_resolve_project_key() {
  _mp_transcript="$1"
  _mp_fallback="$2"
  if [ -z "$_mp_transcript" ] || [ -z "$_mp_fallback" ]; then
    printf '%s' "$_mp_fallback"
    return 0
  fi
  _mp_cc_slug=$(basename "$(dirname "$_mp_transcript")")
  if [ -z "$_mp_cc_slug" ]; then
    printf '%s' "$_mp_fallback"
    return 0
  fi
  _mp_dir="$_mp_fallback"
  while [ -n "$_mp_dir" ] && [ "$_mp_dir" != "/" ] && [ "$_mp_dir" != "." ]; do
    _mp_candidate=$(_mp_slugify "$_mp_dir")
    if [ "$_mp_candidate" = "$_mp_cc_slug" ]; then
      printf '%s' "$_mp_dir"
      return 0
    fi
    _mp_dir=$(dirname "$_mp_dir")
  done
  printf '%s' "$_mp_fallback"
}

# Shared transcript counters. The hooks request all three in a single scan.
_mp_transcript_counts() {
  python3 "${BASH_SOURCE[0]%/*}/transcript.py" "$1" "${2:-}"
}

_mp_real_user_turns() { _mp_transcript_counts "$1" | cut -d' ' -f1; }
_mp_conversation_chars() { _mp_transcript_counts "$1" | cut -d' ' -f2; }
_mp_relevant_output_chars() { _mp_transcript_counts "$1" | cut -d' ' -f3; }

# _mp_have_nerdfont: returns 0 if a Nerd Font is available for the statusline
# icon set, 1 otherwise. Env override MEMORY_PACK_NERDFONT={1,true,yes} forces
# yes, MEMORY_PACK_NERDFONT={0,false,no} forces no, empty/unset falls through
# to `fc-list :family | grep -qi 'nerd'`. Used by hooks/statusline-icons.sh to
# pick the glyph table. fc-list is part of fontconfig (Linux: usually present;
# macOS: present via Homebrew or system Cairo); absent → returns 1 (Unicode
# fallback wins). Never prints to stdout.
_mp_have_nerdfont() {
  case "${MEMORY_PACK_NERDFONT:-}" in
    1|true|yes) return 0 ;;
    0|false|no) return 1 ;;
  esac
  command -v fc-list >/dev/null 2>&1 || return 1
  fc-list :family 2>/dev/null | grep -qi 'nerd'
}

# Memory.Pack — engine dev/maintenance guide

Session-continuity + auto-memory engine for Claude Code. Git repo
(`github.com/hophuongnam/memory.pack`, branch `main`), wired globally from
`~/.claude/settings.json` — hooks run by **absolute path**, never symlinked
per-project. `hooks/` is the single source of truth. Two kinds of artifact
are symlinked into `~/.claude` so the repo OWNS them (version-controlled):
`statusline-command.sh` (repo root) → `~/.claude/statusline-command.sh`
(invoked via settings.json `statusLine.command`), and each `skills/<name>/`
→ `~/.claude/skills/<name>` — the `memory-search` + `memory-lint` skills CC
discovers (symlink-following + `$MEMORY_PACK_HOME`-portable bodies verified
CC 2.1.177; see `reference_cc_skill_symlink_discovery` in the project store).
This project owns its development (relocated out of the Management project
2026-05-18); `install.sh` wires both symlinks + `.statusLine` on any host,
foreign-safe (a pre-existing real file/dir of the same name is never
clobbered; `--uninstall` removes only symlinks pointing into `$PREFIX`).

## Working style (this project)

- Radical candor. Don't flatter. Tell me what I need to hear, including when
  a design is wrong or a "fix" is actually a regression.
- Research-first, then surgical edits. Read the actual code/`SCHEMA.md`
  before changing behavior — never reason from assumptions.
- **TDD is non-negotiable here.** Every change (feature or bugfix):
  failing test first → watch it fail for the right reason → minimal GREEN.
  The engine's failure mode is *silent amnesia* — a regression is invisible
  until a future session boots empty, so tests are the only safety net.
- This project has its own auto-memory store
  (`~/.claude/projects/-Users-namhp-Resilio-Sync-Memory-Pack/memory/`).
  Engine architecture + lessons live there (`project_memory_pack_engine.md`
  + `feedback_*`/`reference_*`). Read `SCHEMA.md` for the memory contract.

## Architecture

**15 hook registrations** (canonical list: `install/hooks.manifest.json`):
`SessionStart`→boot-inject + orphan-backstop; `UserPromptSubmit`→boot-inject + memory-search-inject;
`SessionEnd`→session-end + memory-index-reconcile; `Stop`→auto-save-stop +
log-token-rate + fetch-usage; `PostToolUse` (matcher-less, all tools)→boot-catchup,
Read→memory-recall, Write→archive-resurrect + memory-index-update,
Edit/MultiEdit→memory-index-update. Boot context is thus injected at THREE
sites — SessionStart (polls 4s), UserPromptSubmit (polls 9s), and
`boot-catchup.sh` on PostToolUse (mid-turn catch-up): when the prior
session's detached replay outlasts both poll windows the `.boot-context-<hash>`
lands mid-turn and only the next prompt would inject it — too late for a long
turn in flight. boot-catchup fast-rejects forklessly (`${0%/*}` + glob) when
the shared `hooks/` dir holds NO live context; otherwise — that dir is shared
across ALL projects, each writing its own `.boot-context-<hash>` — it reads
stdin and resolves THIS session's hash (`_mp_resolve_project_key`, exactly
like boot-inject, invariant #4) and `exec`s boot-inject.sh ONLY for our own
`.boot-context-<hash>`. Handing a foreign project's unconsumed leftover to
boot-inject would make it emit "[No boot context available]" + flip our marker
to `none` on every tool call (the shared-dir contamination class — pinned by
`test_boot_catchup`). boot-inject already handles `EVENT=PostToolUse` and emits
the context as `additionalContext` (CC injects a PostToolUse hook's
additionalContext into the model on its next request within the SAME turn —
verified in bundle 2.1.181, see
`reference_cc_posttooluse_additionalcontext` in the project store).

**Two-pass replay** (`hooks/replay.mjs`, detached by `session-end.sh` via
`replay_worker.py`; model = PINNED `claude-sonnet-5-5`, `MP_REPLAY_MODEL` env
overrides, `thinking: {type:'between_tools'}` in BOTH passes (pinned by
`test_replay_extraction`). History: the bare-`sonnet`-alias floated to Sonnet 5
with an SDK update, and Sonnet 5.x runs adaptive thinking BY DEFAULT when the
request omits thinking config — replay children burned 60k-115k OUTPUT
tokens/pass, 327-624s wall-clock, for ~500-token summaries. Pinned 4.6 until
2026-09-30, then moved to 5.5 with thinking explicitly off (never drop that
option: it is the only thing holding the cost down). If the model is ever
retired the SDK error surfaces as the "Replay failed" banner (visible, never
silent amnesia) and the fix is an env edit; `maxTurns:6`, `tools:[]`,
`settingSources:[]`):
pass 1 → `.boot-context-<hash>` (consumed once by `boot-inject.sh`, archived
to `sessions.log.md` + `SESSIONS.md`); pass 2 → strict "default NONE"
promotion agent appends to `PENDING_MEMORIES.md` (proposes, never writes —
runs detached without read access to memory bodies). The supervisor assigns a generation ID under a project lock.
Pass 1 writes a private staging file, then immediately asks the supervisor
to publish it if this generation is still current. A manual replay can
still use stdout. Exit 0 with empty stdout is normal after direct delivery.
Pass 2 checks file identity before appending its note. Boot injection moves
the live summary to a PID-specific claim before it reads or archives it.
A dead process's claim is recoverable on a later start. Only the current
generation can publish failures or clear the shared PID. A missing optional
SDK returns 2 and carries forward the previous summary.

Transcript text comes
from `_lib.mjs extractConversation` (skips isMeta + tool_result user
entries, accepts string AND array-text prompts) bounded by
`truncateConversation` (head+tail ≈200k chars — a long session must not
blow the prompt and lose its summary). Exit codes: 0 ok, 2 benign no-op,
3 real failure (session-end synthesizes a self-reporting "Replay failed"
boot-context embedding the per-project `.replay-error-<hash>.log` tail —
but ONLY when no context is on disk: a replay that dies in pass 2 AFTER
pass 1 delivered keeps the delivered summary, and the failure shows through
the error marker, the log and the notification alone, 2026-09-29).
Dynamic values reach the supervisor through environment variables and
argument arrays, including paths containing spaces and quotes.

**Never replay a replay** (loop-breaker, 2026-07-25): agent SDK 0.3.x
defaults `settingSources` to load-ALL-filesystem-settings (0.2.x isolated),
so after the 0.3.220 upgrade (`90c495e`) every replay child ran the user's
hooks — its own SessionEnd re-entered `session-end.sh`, the substance gate
RESCUED it (1 real user turn but ≥25k chars of embedded transcript) and it
replayed the replay, ×2 per generation (one per pass). Self-amplifying: it
drained a whole 5h usage window. Both passes now pass `settingSources: []`
(primary fix), and replay.mjs sets `MP_REPLAY_CHILD=1` — inherited by the
SDK child and every hook IT spawns — which `session-end.sh`, `boot-inject.sh`,
`auto-save-stop.sh` and `memory-search-inject.sh` exit 0 on (the belt, so an
SDK default change can't re-open it; boot-inject's matters most — a child
otherwise CONSUMES the real next session's boot context). A usage-limit
signal in pass 1 exits 2, not 3, so a quota outage carries the prior context
forward silently instead of spamming "Replay failed" per session end —
classified by `_lib.mjs isUsageLimitSignal` (pure + unit-tested) off the
REAL SDK shapes: `terminal_reason: 'blocking_limit'`/`'rapid_refill_breaker'`,
a `rate_limit_event` whose `rate_limit_info.status` is `rejected` (NOT
`allowed_warning` — still being served), or limit text in `errors[]` /
a thrown process error's message (the SDK appends the stderr tail to
"Claude Code process exited with code N"). `SDKResultError` has NO
`result`/`error` field — regexing those was prod-dead. Deliberately TIGHT
and asymmetric: calling a real crash benign hides it forever, calling an
outage a crash only costs a banner. Pinned by `test_replay_extraction` +
`test_session_end_launcher`.

**Crash-orphan backstop** (`hooks/orphan-backstop.sh`, SessionStart,
2026-07-27): SessionEnd does NOT fire on abnormal termination
(crash/force-quit/terminal closed), so before this a crashed session was
never replayed — no boot context, no pending-memory mining. session-end.sh
now stamps `~/.claude/hook_state/<sid>_end_handled` at every DECISION
(launch, trivial-skip, skip-sentinel alike) — at the decision, never up
front (2026-10-05): CC kills the hook at its 5s timeout and the transcript
scans cost ~28ms/MB each, so an up-front stamp marked a hook killed mid-scan
as handled, with no replay and no sweep. For the same budget the trivial gate
checks raw bytes first and runs the chars scan only when bytes did not
rescue. `orphan-backstop.sh` hook mode drops the starting session's own
stamp: `claude --resume` reuses the original session id, so a crash after a
resume was otherwise handled forever. The backstop detaches a sweep
(hook mode exits instantly — the 5s SessionStart budget is never spent
scanning) over ALL `~/.claude/projects/*/*.jsonl` and, per project, picks
the newest transcript that is post-baseline (`hook_state/orphan-baseline`
self-inits on first run — pre-feature history is exempt FOREVER),
in-horizon (`MP_ORPHAN_HORIZON_MIN`, 3d), QUIET (`MP_ORPHAN_QUIET_MIN`,
30min — the PRIMARY liveness signal: CC does NOT hold the transcript fd
open between writes, verified 2026-07-27 lsof-on-live-transcript exits 1,
so lsof runs only as an opportunistic extra veto; quiet fails SAFE),
NOT LIVE (`_mp_session_live`, 2026-09-29: quiet cannot tell an IDLE session
from a dead one — a session left open past the window was replayed, paid,
and lost its boot marker. CC's registry `~/.claude*/sessions/<pid>.json`
carries `{pid, sessionId, procStart}`; pid alive AND procStart equal to the
process's UTC `ps lstart` = live. procStart defeats pid reuse, so a crashed
session's stale registry file never shields its orphan; the glob spans
sibling config dirs because their transcripts share `projects/`),
unstamped, INTERACTIVE (`.boot-marker-<sid>` present in hooks/ — positive
evidence the session booted through boot-inject; markers survive crashes,
are deleted only on a HANDLED end, GC'd at 3d = the horizon. Without this
gate the sweep ate replay.mjs's own hook-less SDK children —
`settingSources: []` means no hooks, so no marker AND no stamp — whose
transcripts land in the SAME project dir, quiet + cwd-verified: the ASYNC
replay-of-replay storm observed 2026-07-28, each garbage replay spawning
two more orphan-shaped children; the 2026-07-25 sync-loop fix is exactly
what manufactures the orphan shape), not the current session, and not
superseded by a newer STAMPED sibling (replaying an older orphan would
REGRESS boot context). Its
project key is recovered from cwd values INSIDE the transcript and
accepted only if it slugifies back to the transcript's parent-dir slug
(invariant #4 — never mis-file); a live `.skip-replay-<hash>` is honored
but NOT consumed. Claim = noclobber `<sid>_end_handled` write (concurrent
sweeps launch each orphan once), then it pipes synthesized SessionEnd
stdin into the REAL session-end.sh — every existing gate reused, zero
duplication — capped `MP_ORPHAN_MAX` (2) per sweep, newest-first. Pass 2
re-scans after the quiet window to catch crash-then-immediate-restart
(too fresh at SessionStart); when the replay lands, boot-catchup injects
it into the very session that triggered the sweep. Idea from
acdesigntech/memory-project's backstop (see
`reference_acdesigntech_memory_project` in the project store); their
lsof-primary liveness was rebuilt as quiet-window-primary after the fd
assumption failed against real CC. Pinned by `test_orphan_backstop`.

`hooks/transcript.py` computes turns, conversation length, relevant output
and token boundaries in one streaming pass. The Stop hooks and SessionEnd
reuse per-session checkpoints. The cache verifies file identity, size, mtime
and samples of the prefix and checkpoint boundary. Only complete lines
advance the checkpoint. Arbitrary in-place edits in the middle followed by
an append can evade the bounded samples. Remove the session checkpoint
after rewriting a transcript outside the normal append workflow.

**Memory-write split (4 ways):** (a) `auto-save-stop.sh` blocks every
`SAVE_INTERVAL=10` REAL user turns (`_mp_real_user_turns` in `_lib.sh`:
tool_results, isMeta bookkeeping, and slash-command entries excluded — raw
`"type":"user"` counting fired after ~50 transcript ENTRIES ≈ a handful of
real turns; same counter feeds session-end's trivial-replay skip, which
skips only when turns ≤5 AND the session is small on BOTH substance axes:
`_mp_conversation_chars` < `MP_REPLAY_MIN_CHARS` (25k) AND raw transcript
< `MP_REPLAY_MIN_BYTES` (200KB) — a 2-prompt session can be a 2MB
autonomous monster worth replaying, and tool-heavy monsters hold few
conversation chars so BOTH axes are load-bearing; 0-turn headless
sessions always skip). Tool-heavy sessions accrue REAL turns too slowly
to ever reach 10 (a measured 2026-06-13 session: 2MB / 2 turns), so (a)
ALSO trips when RELEVANT OUTPUT grows ≥ `MP_AUTOSAVE_MIN_CHARS` (100k,
env-tunable) since the last size-save. Relevant output
(`_mp_relevant_output_chars`) = conversation + exec results
(Bash/remote_run/remote_script) + edit inputs (Edit/Write/MultiEdit/
NotebookEdit); NOT raw `wc -c`, which OVER-fired — on context-heavy
sessions file-reads + attachments dominate the transcript (a 2.6MB
NexusLit session fired on prompt 1 at only ~180k relevant), so the raw
axis checkpointed on context volume, not work. Narrowing fixes the
over-fire; the LIVE checkpoint still feeds Claude its FULL context, so
this is fire-RATE, not what the detached replay (extractConversation)
saves. The two axes keep INDEPENDENT baselines in `${sid}_last_save`
(`"<turns> <relevant>"`, legacy `<bytes>` 2nd field tolerated — read as
relevant, a stale large value just makes the delta negative until
re-baselined) so a size-save never resets the statusline turn-countdown
(which tracks the turn axis alone — a size-save can fire sooner)
→ Claude writes bodies. (b) `boot-inject.sh`
writes `sessions.log.md`/`SESSIONS.md`. (c) `replay.mjs` pass 2 writes
`PENDING_MEMORIES.md`. (d) `memory-recall.sh`→`update-recall.mjs` edits
*frontmatter only* (recall_count/last_recalled), session-deduped, and
auto-promotes archived→active at `recall_count>=3`. The CC harness
auto-stamps `originSessionId` on every memory Write/Edit — legitimate,
never strip it.

**Per-model usage segment** (`fetch-usage.sh` → `fetch-usage-worker.sh`):
CC's statusline stdin carries only the COMBINED `five_hour`/`seven_day`
windows — never a per-model breakdown. The per-model weekly windows (e.g.
Fable) exist only in Anthropic's OAuth usage endpoint
(`api.anthropic.com/api/oauth/usage`, `anthropic-beta: oauth-2025-04-20`),
in a newer `limits[]` array whose per-model entries are exactly those with a
`scope.model.display_name` — filter on that PRESENCE, never on
`kind=="weekly_scoped"` and never on the literal `"Fable"`, or a model
rename silently empties the segment. The launcher TTL-gates (120s) and
`nohup`-detaches; the worker reads the ACTIVE account's token (macOS
Keychain, else plaintext `.credentials.json`), curls, and atomically
replaces `hook_state/usage_scoped`:
`<fetch_epoch>\n<pct> <resets_epoch> <display name>` (name LAST so a plain
`read` slurps spaces; the stamp line is load-bearing — it is what the TTL
gate compares against, and it lands even for an account with ZERO scoped
windows, which would otherwise re-fetch every turn). The token rides a curl
CONFIG FILE on stdin (`curl --config -`), NEVER argv — `-H "…Bearer $tok"`
publishes a live OAuth token to `ps aux`. **No token refresh, ever**: we
only read the token CC itself owns and keeps fresh, so an expired token just
skips the tick (no `invalid_grant` quarantine, no 401-retry, no persist
callback — ~150 lines of claude-swap we never write). Any failure (no token,
network, changed shape) leaves the last-good cache UNTOUCHED and exits 2;
statusline renders it stale and drops the segment past 24h rather than lie.
Undocumented endpoint: when `limits[]` changes shape the segment vanishes
quietly — the tests pin OUR parser, not their schema.
**This one file is per-ACCOUNT** (`CLAUDE_CONFIG_DIR`, 2026-08-22): a second
account runs as `CLAUDE_CONFIG_DIR=~/.claude-work claude`, and its usage
windows and its token both belong to THAT account, so `fetch-usage.sh`,
`fetch-usage-worker.sh` and `statusline-command.sh:512` resolve the cache
under `${CLAUDE_CONFIG_DIR:-$HOME/.claude}` (one trailing slash stripped) and
the worker asks the Keychain for `Claude Code-credentials` on the default dir
or `Claude Code-credentials-<sha256(dir)[:8]>` on any other — the naming CC
itself uses, read off the live Keychain. The test is the RESOLVED path, never
whether the variable is set: `CLAUDE_CONFIG_DIR=$HOME/.claude` is a normal
export and that account owns the plain item. A miss does NOT fall back to the
unsuffixed item — it holds a DIFFERENT account's token, so its percentages
beside this account's badge would be a lie; the segment vanishes instead.
**Everything else stays SHARED on `$HOME/.claude` even under a second config
dir** — `hook_state` markers and `projects/` index the shared transcript tree,
and a blanket swap leaves each account scanning the other's transcripts with
none of its own `<sid>_end_handled` stamps: `orphan-backstop.sh` keeps its
correctness gate but loses its cost guard and re-arms `orphan-baseline` per
account. `test_fetch_usage` Layer 4 pins that boundary structurally, including
`statusline-command.sh`, which is the one file holding BOTH kinds. Full
reasoning: `project_multi_account_config_dir` in the project store.

**5h usage file** (`statusline-command.sh`, 2026-09-29): every render that
carries `rate_limits.five_hour` atomically writes the 5h percentage, rounded
to an integer, as ONE line (`94`) to `/tmp/claude-usage-5h`
(`MP_USAGE_5H_FILE` overrides). No rate_limits or a garbage value leaves the
last-good file alone. One file per HOST: two accounts overwrite each other.
The tmp write is noclobber and the final `mv` is a rename (no symlink follow).
It replaced the PreToolUse/Agent quota gate (`usage-inject.sh`), which did
not work for the user and was removed the same day. Pinned by
`test_usage_5h_file`.

**FTS5 search** (`index/`): `index-memories.py` walks all
`~/.claude/projects/*/memory/**/*.md` → SQLite `search.db` (gitignored,
derived, rebuilt at install — never packaged). `search-memories.py` =
BM25 CLI behind the `memory-search` skill. `memory-search-inject.sh`
auto-injects ≤3 prompt-relevant hits per UserPromptSubmit (bash+jq+sqlite3,
threshold and coverage filtered). Local results get a 1.25× ranking weight.
`MEMORY_SEARCH_SCOPE=project` restricts injection. Up to 32 rows, a match
covering 80% of tokens with at least three exact words can bypass the default
BM25 cutoff. Explicit thresholds remain strict. Index writers share a lock,
retry contention and rebuild verified corruption into a separate file.
`hooks/diagnostic.py` writes rotating, structured failure events.

**`SCHEMA.md`** (repo root) is THE canonical memory contract for every
project store — types, frontmatter, decay model. No per-project copy.

## Invariants that MUST NOT regress (silent-amnesia class)

1. **`_mp_hash` value-preservation** (`hooks/_lib.sh`). Order
   `md5sum→md5→python3→loud-fail` is a *latency* choice only; the value is
   byte-identical across every branch (MD5 is MD5) and equals the live
   on-disk sentinels (e.g. project key `…/Management` → `3bfed408`). Never
   value-depend on which tool ran; never collapse the shim (bare
   `md5|head -c8` produced an empty `PROJECT_HASH` on Linux → silent
   boot-context amnesia — the reason this exists); never reorder so python3
   precedes md5sum/md5 (it sits on boot-inject's pre-marker race path).
2. **statusline parity.** `statusline-command.sh`'s (repo root)
   `mp_proj_hash` must stay value-equal to `_mp_hash` or `⏭skip-replay`
   targets the wrong sentinel. `test_hash_shim` proves this in-repo
   (resolves the script off `$HERE`, never a hard-coded path).
3. **snake↔camel hook stdin.** Every hook parsing CC stdin must accept
   both `session_id`/`sessionId`, `hook_event_name`/`hookEventName`, etc.,
   or marker/boot-context writes silently no-op across CC releases.
4. **Project slug** must mirror CC's `~/.claude/projects/<slug>` naming
   identically in `boot-inject.sh`, `replay.mjs`, `orphan-backstop.sh` and
   `statusline-command.sh`, or memories mis-file. The rule is CC's own, read
   off the 2.1.284 bundle: EVERY non-alphanumeric → `-`, and past 200 chars
   the first 200 plus `-<base36 hash>` — single-sourced in `_mp_slugify`
   (`_lib.sh`) and `slugify` (`_lib.mjs`). The engine's earlier `[/.]→-`
   guess kept spaces and underscores, so a project under
   `Application Support` or `x86_64-…` never matched its CC slug
   (2026-09-29). Test fixtures must slugify by CC's rule or a LITERAL, never
   by the engine's own helper — a self-consistent fixture is how the wrong
   rule stayed green. PROJECT_KEY is resolved
   via `_mp_resolve_project_key` (`_lib.sh`) — anchor to CC's per-session
   slug (`basename(dirname(transcript_path))`) and walk up the
   workspace/cwd ancestor whose `_mp_slugify` value matches. The bare
   `${PROJECT_DIR:-${CWD:-$PWD}}` chain follows the user's mid-session
   `cd` and split-brains memory across subfolder hashes when
   `workspace.project_dir` is empty (the Pre.Audit symptom: a Green.World
   subfolder hash holding boot-context content that belonged in the
   parent's store). Mirrored in `statusline-command.sh` for invariant #2;
   `test_slug_anchored_to_transcript_path` pins all three sites.
5. **Runtime state is never packaged.** `.boot-context-*`, `.boot-marker-*`,
   `.replay-*`, `.skip-replay-*`, `search.db`, `statusline-token-rate.log`
   are derived/ephemeral (`.gitignore` + `install.sh` EXCL + the test scan
   must all agree).

## Portability

Engine root relocatable: `index/*.py` resolve the DB via
`$MEMORY_PACK_HOME` > `~/.memory-pack` and deliberately IGNORE
`MEMORY_SEARCH_DB` (pinned by `test_mph_resolution`); only
`memory-search-inject.sh` honors `MEMORY_SEARCH_DB` as a highest-precedence
override (SCHEMA pointers resolve, not literal). `hooks/_lib.mjs`
`resolveSdkSpecifier` resolves the agent SDK portably (env > MPH-local >
unix globals > Windows `%APPDATA%\npm` > bare; degrades gracefully).
Install with `./install.sh` and verify using `./install.sh --doctor`.
`install/manage.py` records exact commands, files and symlinks in the versioned
`.memory-pack-install.json` receipt. It also powers `merge-settings.sh`.
The old prefix comes from the receipt or the previous settings environment.
A matching basename alone gives no ownership. Preserve unrelated files and
links on install, upgrade and uninstall. Purge needs a matching receipt
and checks the directory for unmanaged files before unwiring anything.

**Windows = WSL2** (engine runs unchanged). A native
PowerShell port was analyzed and **deliberately declined** (permanent
dual-maintenance, negative-EV, reinvites silent amnesia). Native-only
boundary documented at `tests/test_path_portability.mjs:1` — do NOT "fix"
the POSIX-correct `/memory/archive/` string ops, `python3`-vs-`python`,
or slug encoding for native without revisiting that decision.

## Tests

30 suites in `tests/` — run all before any commit (CI mirrors the same
loops on ubuntu + macos: `.github/workflows/test.yml`). Use this
fail-propagating form — a bare `|| echo FAIL` loop exits 0 even when
suites fail:

```
fail=0
for t in tests/test_*.sh;  do if bash "$t" >/dev/null; then :; else echo "FAIL $t"; fail=1; fi; done
for t in tests/test_*.mjs; do if node "$t" >/dev/null; then :; else echo "FAIL $t"; fail=1; fi; done
exit $fail
```

`test_reliability` runs isolated installer, race, recovery, transcript and search regressions plus `tests/benchmark_recall.py`.

`test_hash_shim` (value-preservation + python3 + loud-fail + statusline
parity), `test_mph_resolution` (MEMORY_PACK_HOME + no-hardcoded-path,
runtime-state-excluded), `test_hooks_wired`, `test_install`,
`test_settings_merge`, `test_sdk_resolve`, `test_path_portability`,
`test_update_recall_promotion` (the archive→active auto-promotion path:
flat promote + MEMORY.md section insert + marker move + audit log,
collision-skip, NaN-threshold fallback, nested archive/sub/ promotes to
the memory ROOT by basename, below-threshold mutation guard, and the
size-capped `.archive-promote.log` rotation),
`test_recall_frontmatter_preserve` (recall hook must NOT reshape
frontmatter — runs the real `update-recall.mjs` + real Python
`parse_frontmatter` against flat/nested/`node_type` fixtures; guards the
silent-amnesia class), `test_frontmatter_shape_agnostic` (the WRITE-side
sibling: the flat-frontmatter rule was retired 2026-07-10, so no code line
in `hooks/`/`index/`/`skills/` may anchor a recognized frontmatter key at
column 0 — a `grep '^type:'` silently misses the 42% of the corpus the
harness nests. Structural scan + a mutation check that the scanner
discriminates bad from tolerant forms + a doc-regression guard that
`SCHEMA.md`'s normative body never re-grows the retired instruction while
its history section keeps the epitaph), `test_inject_preamble_epistemic` (the
memory-hint inject preamble must carry the verify-before-asserting
epistemic clause, not just the relevance gate — structural-source pin
for the *read-side* analog of the silent-amnesia class),
`test_pending_header_epistemic` (the PENDING_MEMORIES.md header template
in `replay.mjs` must label proposals unverified-claims, name
confabulation, and carry a ground-truth verification step — transcripts +
live systems — that PRECEDES the Create/Merge choice; review-side sibling
of the inject-preamble pin, born of the 2026-06-11 incident where a
detached replay narrated a carried-forward TODO as observed fact — see
`feedback_verify_replay_memory_proposals` in the Rikkei-HelpDesk store),
`test_statusline_marker_path` (statusline must read
`.boot-marker-<id>`/`.skip-replay-<hash>` from the same dir the writers
write them — self-located via the symlink, BSD-safe bare `readlink`, no
hardcoded Resilio path; structural + behavioral-via-symlink + a
pending/booted contents mutation; the reader↔writer path-parity analog of
invariant #2, silent on relocated installs),
`test_statusline_render`'s scoped-segment cluster (per-model windows on line
2: bar + ↻ in full, percentage-only in medium/narrow via `format_pct`'s
`compact` arg — medium already spends ~66 of 80 columns on ctx/5h/7d, and
dropping the segment instead would hide a MAXED window on a split pane; the
24h hard-drop boundary; the epoch-0 sentinel hiding ↻ rather than printing
"now"; torn rows SKIPPED silently — asserted by grepping the ICON, since a
row torn to just "2" has no name to grep and a missing empty-name guard
renders a nameless pill; and a torn STAMP under real dash, the one FATAL
arithmetic surface, which must still render all 3 lines),
`test_slug_anchored_to_transcript_path` (PROJECT_HASH must derive from
CC's per-session slug = `basename(dirname(transcript_path))` walked back
up from cwd, not from the live cwd that follows mid-session `cd` — pins
the resolver in `_lib.sh`, its use in `boot-inject.sh` +
`session-end.sh` + `statusline-command.sh`, a behavioral subprocess that
loads a parent-hash boot-context when cwd is a subfolder, and a value
mutation where parent context wins over a sibling subfolder context;
guards the writer↔CC path-parity analog of invariant #4, the
silent-amnesia mode that split Pre.Audit's boot-contexts across
Green.World/ACPay/Red.Sunrise subfolder hashes),
`test_nerdfont_helper` (`_mp_have_nerdfont` env override + fc-list probe;
must produce NO stdout on every branch — silent-amnesia analog because
the helper is sourced by `statusline-icons.sh`),
`test_log_token_rate` (Stop hook `log-token-rate.sh`: happy/race-lost/
empty/missing/snake↔camel paths + malformed-JSONL doesn't crash;
backfill semantics — emits one cum per turn boundary (assistant whose
next user-or-asst is a real user-prompt — NOT tool_result continuation,
NOT `isMeta:true` mid-turn system-reminder; isMeta skip is load-bearing
per real-CC transcripts, mutation-pinned), idempotent re-fire, monotonic
cum>last_cum filter, per-session isolation; cumulative tokens are sum of
all 4 fields so a dropped subfield kills 4 assertions),
`test_statusline_render` (the renderer cluster: theme + icons + render
helpers + statusline-command.sh integration. ~129 assertions covering
source-time silence on every sourced helper, ICON_* existence in both
Nerd/Unicode tables, `mp_pill_fg` luminance flip with mid-boundary
coverage, `mp_gradient_color` interpolation across all 4 segments,
`mp_sparkline_data` 16-cap + negative-clamp, full/medium/narrow render
output line counts + bar widths + sparkline glyph presence + boot
indicator preservation across all width modes, COLUMNS=0/empty/unset
coerce-to-default — pins the silent-amnesia analog where CC spawns the
statusline subprocess with `COLUMNS=0` and `${COLUMNS:-80}` keeps it at
`0` because `:-` only substitutes for unset/empty, so line 3 silently
dropped on every CC invocation; plus the cache-age-clock REMOVAL contract
— no clock token, no `.statusline-clock-*` anchor side effect, no
`mp_clock_format` — and a ≤3-jq-forks pin on the single-pass stdin
extraction; plus the line-1 turns-until-autosave countdown —
`<remaining>↓` read from `hook_state/<sid>_turns` via a plain shell `read`
(NO jq, so the fork budget holds), OK/WARN/CRIT color ladder mutation-pinned
at the 30%/10%-of-interval boundaries, since>interval clamped to `0↓`,
absent file → hidden, and a corrupt/torn file (a float or bare identifier)
must NOT blank the whole render — a FATAL arithmetic error under dash
(Linux /bin/sh), suite-run under real `/bin/dash` where present (macOS and
CI ubuntu both ship it), as are the garbage rate-limit-epoch renders; plus the 7d pace limit —
the 7d bar turns yellow at `days_elapsed × 14` (14, 28, … 84, 98) and FULL
mode prints that limit between the percentage and the bar,
`33% | 70% ▓▓▓▓░░░░░░`; medium/narrow omit it for the column budget, a
garbage `resets_at` has no pace so no limit, formula/gate/guard each
mutation-verified),
`test_bilingual_stdin` (invariant #3 across EVERY stdin-parsing hook:
structural scan that any JSON-accessor read of a snake_case CC field
carries its camel twin on the same line, plus behavioral camel-only
stdin through auto-save-stop — trigger fires — and memory-recall —
recall_count bumps AND per-session dedup holds; the dedup loss was the
nasty one: empty session_id inflated counts → wrong auto-promotions),
`test_real_user_turns` (`_mp_real_user_turns` + `_mp_conversation_chars` +
`_mp_relevant_output_chars` units + session-end trivial-skip/carry-forward
behavioral with node stubbed via PATH + the auto-save SMALL-tool-heavy
no-trigger AND relevant-output size-axis trigger cases; pins that
turn counters count REAL prompts, not tool_result/isMeta entries — a real
594-line transcript held 153 user-type entries but 2 prompts — AND the
substance rescue: few-turn sessions big on either axis (conversation
chars / raw bytes) must replay, 0-turn headless must not, `MP_REPLAY_MIN_*`
knobs mutation-pinned in both directions; a bytes-rescued session runs
one shared incremental transcript scan; the chars helper mirrors
`extractConversation` incl. first-assistant-block-only; plus auto-save-stop
caching `<since_last> <interval>` to `${sid}_turns` every Stop for the
statusline countdown — value-pinned, skipped on 0-turn Stops; plus the
RELEVANT-OUTPUT size axis (`_mp_relevant_output_chars` = conv +
Bash/remote results + Edit/Write inputs): a big-raw file-READ session does
NOT trip (raw bytes over-fire on context volume) while Bash-heavy AND
Edit-heavy 2-turn sessions DO — the edit-input term is mutation-pinned
(emptying the edit-tool set drops edit-heavy work and re-opens the amnesia
gap) — `MP_AUTOSAVE_MIN_CHARS` (default 100k) knob pinned both directions,
and a relevant-trip leaves the TURN baseline untouched so the countdown
stays honest — independent `"<turns> <relevant>"` baselines in
`${sid}_last_save`),
`test_replay_extraction` (`extractConversation`: isMeta string/array
exclusion, tool_result exclusion, array-text prompt inclusion;
`truncateConversation`: head/tail preservation + elision marker + default
caps; `isUsageLimitSignal`: 12 cases over shapes read off the installed
`sdk.d.ts`, the NEGATIVES load-bearing — `error_max_turns`, `api_error`,
ENOENT, a missing SDK and an `allowed_warning` event must all stay exit 3,
mutation-pinned against a too-broad classifier; plus the loop-breaker —
`settingSources: []` COUNTED at exactly 2 (one per pass) and the
`MP_REPLAY_CHILD` export present, both against comment-STRIPPED source,
since the prose describing each guard would otherwise satisfy a
presence-only grep; plus the early-delivery contract behaviorally — a
stubbed SDK via `CLAUDE_AGENT_SDK` whose pass 2 sleeps, asserting
`$MP_BOOT_CTX` lands well before exit, that a context consumed mid-pass-2
is never resurrected by the trailing promotion note (mutation-verified),
and that the no-`MP_BOOT_CTX` stdout fallback still works for manual runs),
`test_session_end_launcher` (quote-safe env-passing launcher: apostrophe
project path still replays; failure path writes per-project
`.replay-error-<hash>.log` + synthetic banner + exit marker; no fixed
/tmp log; unique tmp.$$; skip-replay sentinel consumed one-shot with NO
launch and carry-forward of the prior boot context; exit-2 benign no-op
carries forward too; an unconsumed fresh context is snapshotted not
destroyed; plus the loop-breaker behaviorally — `MP_REPLAY_CHILD=1` in the
env means exit 0, NO launch, no boot context, and a comment-stripped scan
that all four reachable hooks carry the guard as code; plus exit 0 with
EMPTY stdout as a SUCCESS shape — the replay-written context survives with
no failure marker and no tmp litter, the early-delivery contract; plus
death AFTER delivery — a stub that writes `$MP_BOOT_CTX` then exits 137
must leave the delivered context in place with the failure marker written),
`test_memory_search_inject` (the FTS5 pipeline end-to-end: real indexer
over a sandboxed store — build / nested-shape type resolution / archived
status / incremental edit+delete sync — then the real inject hook via
MEMORY_SEARCH_DB: relevant prompt injects with the epistemic preamble,
nonsense/slash/short prompts and an impossible threshold inject NOTHING.
Fixture corpus is padded to 15 docs because BM25 IDF collapses to ~0 in a
tiny corpus and the production -8.0 threshold can never be cleared),
`test_runtime_state_gc` (auto-save prunes 7d-old `*_last_save` + `*_turns` + rotates
hook.log >512KB→500 lines; log-token-rate rotates >4000→2000 lines with
newest samples surviving; boot-inject SessionStart sweeps legacy
`.statusline-clock-*`; every sweep has a keep-fresh mutation guard),
`test_index_tools` (the two index-side tools no suite drove before
2026-09-29: `memory-links.py` — `--selftest`, a behavioral rewrite with no
tmp litter and the file mode kept, and a structural pin that the rewrite is
write+rename, never an in-place truncating write; and
`memory-index-reconcile.sh` — exits 0 silently and runs the co-located
indexer with `--quiet`),
`test_archive_resurrect_preserve` (resurrect must not reshape: nested
`metadata:` children/`node_type` survive byte-for-byte while
created/recall_count inherit and last_reviewed stamps; malformed files
untouched; pins the shared `fmParse`/`fmSetInPlace`/`fmSerialize` in
`_lib.mjs` consumed by BOTH update-recall.mjs and archive-resurrect.mjs),
`test_fetch_usage` (the per-model usage refresh: `security` AND `curl` both
shadowed by PATH stubs that RECORD their invocation, so a hook reaching the
real binary by absolute path fails the suite loudly instead of silently
hitting api.anthropic.com with a live OAuth token. Layer 1 stubs the worker
and drives the launcher's TTL gate — fresh cache must NOT spawn, stale and
corrupt-stamp must, and a corrupt stamp must not reach `$(( ))` (run under
real dash: fatal there, merely noisy under bash). Layer 2 drives the REAL
worker synchronously — happy path, token ABSENT from curl argv but present
in the stdin config, curl failure / malformed JSON / missing `limits[]` all
leave the last-good cache byte-identical, zero-scoped-window accounts get a
stamp-only cache, a display name with spaces survives `read` because name is
the LAST field, missing `resets_at` → epoch-0 sentinel, no tmp litter, token
never persisted. Mutation-pinned in four directions: TTL gate, dash
int-guard, token-into-argv, clobber-on-parse-failure. Layer 3 drives the
CLAUDE_CONFIG_DIR split — cache in the config dir and NOT the shared one, the
config-dir-scoped Keychain service name, the default dir and an explicit
`CLAUDE_CONFIG_DIR=$HOME/.claude` both keeping the unsuffixed name, trailing
slash normalized, the config-dir plaintext fallback, the shared
`.credentials.json` refused as a cross-account fallback, and the TTL gate
reading the config-dir cache while a fresh SHARED stamp does not gate it.
Layer 4 is the structural bucket boundary: no hook outside the usage trio may
name CLAUDE_CONFIG_DIR (comment-stripped scan, mutation-verified against a
planted reference in session-end.sh), and inside `statusline-command.sh` —
allowlisted because it holds both buckets — `HOOK_STATE_DIR` is pinned by
value at `$HOME/.claude/hook_state` with the per-account readers capped at
exactly 2),
`test_usage_5h_file` (the statusline writes `/tmp/claude-usage-5h` as one
integer line — rounding mutation-verified, last-good kept when `rate_limits`
or its 5h window is absent, garbage never blanks the render under real dash,
no tmp litter, an unwritable path SILENT on stderr, the tmp write noclobber
(`set -C`: /tmp is world-writable and the tmp name guessable, so a planted
symlink must fail the write, not redirect it), and every suite that feeds
`rate_limits` to the statusline exports `MP_USAGE_5H_FILE` — the render suite
once overwrote the REAL file with fixture `58`; plus the removed quota gate
stays removed: no hook script, no manifest entry),
`test_boot_catchup` (the PostToolUse mid-turn catch-up: a forkless gate
that `exec`s boot-inject only for a LIVE `.boot-context-<hash>`, never the
`.boot-context-last-<hash>` carry-forward snapshot — Layer 1 stubs
boot-inject to isolate the gate, with a mutation that strips the `-last-`
exclusion and watches the stale snapshot leak through; Layer 2 runs the
REAL boot-inject with an `EVENT=PostToolUse` stdin and asserts it emits
`hookEventName:"PostToolUse"` additionalContext + mv's the live file to the
carry-forward snapshot + injects nothing on the next tool call once the gate
is dry; guards the mid-turn analog of the boot-context injection path — a
slow prior-session replay landing after both poll windows must not leave a
long turn blind),
`test_orphan_backstop` (the crash-orphan sweep: Layer A pins session-end.sh
stamping `<sid>_end_handled` on every handled path — launch, trivial-skip,
skip-sentinel — mutation-verified, and NOT before the transcript scan
finishes (A4: a Python stub records a stamp that exists mid-scan — a hook killed
at the timeout must stay sweepable); Layer B drives the real sweep with a
RECORDING session-end stub: happy-path synthesized stdin field-exact,
baseline self-init + pre-baseline exemption, quiet-window, horizon,
current-session exclusion, stamped skip, marker gate (a marker-less
hook-less-SDK-child transcript is never a candidate — the async
replay-of-replay pin, mutation-paired with the marker-holding happy path),
newer-stamped-sibling supersede,
newest-per-project, `MP_ORPHAN_MAX` cap with newest-first ordering,
unverifiable-cwd skip-without-claim, lsof-veto mutation pair,
skip-replay-sentinel honored-not-consumed, and two-pass claim idempotence
— quiet/baseline/supersede/cwd-verify/ordering all mutation-verified;
Layer C pins hook-mode routing incl. the MP_REPLAY_CHILD belt,
camelCase-only stdin, and a starting session dropping its OWN end stamp
while a foreign stamp stays (C4, the resume-then-crash gap); Layer D pins the manifest registration, the
noclobber claim, and the stamped-skip cost guard — that one structurally,
since dropping it is behaviorally equivalent by design: the claim is the
correctness belt, the filter only keeps handled transcripts away from the
full-file jq cwd pass).
Two accepted patterns for the side-effecting
`.mjs`/`.sh` scripts (they can't be unit-imported): **structural
source-regression** (`test_sdk_resolve.mjs:62` idiom) — scan code-only
(exclude comment lines AND runtime-state dotfiles), assert the portable
form present / POSIX-only form absent; or **behavioral subprocess**
(`test_install.sh` / `test_recall_frontmatter_preserve.mjs` idiom) — run
the real script against temp fixtures and assert observable output. For
value-critical assertions add a mutation check (corrupt → watch the test
fail on value → revert).

## Gotchas

- The `Bash` tool runs under **zsh**: unquoted `$var` does NOT word-split
  (bash-ism). Use explicit literal lists or arrays in loops.
- Editing a memory file you just `Read` races `update-recall.mjs`
  (frontmatter bump). Edit memory files via Bash+Python fresh-read +
  atomic `os.replace`, never the Edit tool — see
  `feedback_memory_edit_recall_race.md` in the project memory store.
- BSD (macOS) vs GNU sed/`md5sum` differ; macOS ships `md5`, Linux
  `md5sum`. Prefer `awk`/`python3` over sed quantifier tricks.
- `os.replace`/`mv` do NOT fire the PostToolUse indexer hook — run
  `index/index-memories.py` (incremental) after out-of-band file moves,
  or let SessionEnd `memory-index-reconcile.sh` catch it.

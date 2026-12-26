// Replay agent: reads session transcript and produces boot context for the
// next session, plus an optional memory-promotion proposal pass.
//
// Called by session-end.sh at SessionEnd (detached by replay_worker.py).
// Usage: node replay.mjs <session-id> <cwd>
//
// Two passes:
//   1. Boot-context extraction → stdout (consumed once by boot-inject.sh)
//   2. Memory-promotion → proposals appended to
//      ~/.claude/projects/<slug>/memory/PENDING_MEMORIES.md for human-in-the-
//      loop review by a future session.

import { loadSdk, resolveSdkSpecifier, extractConversation, truncateConversation, isUsageLimitSignal, slugify } from './_lib.mjs';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// SDK location is host-dependent (Homebrew on macOS, npm-global or
// engine-local on Linux). Resolve portably instead of hardcoding a path.
const sdk = resolveSdkSpecifier();
let api;
try {
  api = await loadSdk(sdk);
} catch (error) {
  // A missing optional package disables replay. A broken installed SDK
  // (including missing transitive imports) must still surface as a failure.
  if (sdk === '@anthropic-ai/claude-agent-sdk/sdk.mjs' &&
      error.code === 'ERR_MODULE_NOT_FOUND' &&
      error.message.includes("Cannot find package '@anthropic-ai/claude-agent-sdk'")) {
    process.exit(2);
  }
  throw error;
}
const { getSessionMessages, query } = api;

// Loop breaker: every descendant (SDK-spawned claude child and the hook
// subprocesses IT spawns) inherits this. Memory.Pack hooks exit early when
// set — without it, each SDK child's SessionEnd fired session-end.sh, whose
// substance gate rescued the child (1 turn but ≥25k embedded-transcript
// chars) and spawned a replay-of-the-replay: exponential fan-out ×2 per
// generation (two query() passes below), observed 2026-07-25 burning the
// whole 5h window in Mira. settingSources: [] below is the primary fix;
// this survives an SDK default change.
process.env.MP_REPLAY_CHILD = '1';

// Exit codes:
//   0 = success (delivered or written to stdout)
//   2 = benign no-op (optional SDK absent, no session id, or usage limit)
//   3 = real failure (SDK error, empty messages/transcript, empty result,
//       thrown exception). Empty messages/transcript are REAL failures,
//       not benign: a session only reaches replay.mjs after passing
//       session-end's substance gate, which counted real turns from this
//       same transcript — the SDK seeing nothing means SDK/extraction
//       drift. Exit 2 would delete the error log and carry forward
//       quietly, so the failure would recur invisibly forever.
// session-end.sh reads the exit code to decide whether to surface a synthetic
// error boot-context and the "Replay failed" notification. Always write a
// one-line reason to stderr on every non-success path so /tmp/replay-error.log
// is never mysteriously empty.
const bail = (code, reason) => {
  process.stderr.write(`[replay] ${reason}\n`);
  process.exit(code);
};

const sessionId = process.argv[2];
const cwd = process.argv[3] || process.cwd();
const project = path.basename(cwd);

// Engine root is relocatable; prefer the explicit knob, else self-locate
// (this file physically lives in <root>/hooks/). Keeps the schema pointer
// shown to the promotion agent correct on any host.
const ENGINE_ROOT = process.env.MEMORY_PACK_HOME
  || path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCHEMA_PATH = path.join(ENGINE_ROOT, 'SCHEMA.md');

if (!sessionId) {
  bail(2, 'no session id passed on argv — nothing to replay');
}

// PINNED model, env-overridable. History: a bare 'sonnet' alias floated to
// Sonnet 5 with an SDK update (2026-07-29) and burned 60k-115k OUTPUT tokens
// per pass on adaptive thinking, which Sonnet 5.x runs BY DEFAULT when the
// request omits thinking config. Moved to claude-sonnet-5-5 on 2026-09-30 with
// thinking switched off explicitly in both passes — the default-on behavior
// is what made the pin necessary. NOT {type:'disabled'}: Sonnet 5.5 answers
// that with HTTP 400 (verified live 2026-09-30); 'between_tools' is the value
// the API names for "does not think before responding". If this model is ever
// deprecated the SDK errors → exit 3 → visible "Replay failed" banner (never
// silent amnesia); fix via MP_REPLAY_MODEL or bump the pin. Pinned by
// test_replay_extraction.
const MODEL = process.env.MP_REPLAY_MODEL || 'claude-sonnet-5-5';

// Read previous session messages
const msgs = await getSessionMessages(sessionId, { cwd });
if (!msgs || msgs.length === 0) {
  bail(3, `getSessionMessages returned empty for session ${sessionId} — the session passed the substance gate, so this is SDK/lookup drift, not a benign no-op`);
}

// Extract user/assistant text (shared, isMeta/tool_result-aware — see
// _lib.mjs extractConversation) and bound it so a long session cannot
// blow the prompt past the model context (truncateConversation keeps
// head + tail around an elision marker). Both passes embed the same
// truncated transcript.
const transcript = truncateConversation(extractConversation(msgs));
if (!transcript.trim()) {
  bail(3, `transcript had ${msgs.length} raw messages but no user/assistant text — the substance gate counted real turns, so extraction drift, not a benign no-op`);
}

// ───────────────────────────────────────────────────────────────────────
// Shared context: per-project memory dir + recent-sessions timeline.
// Both passes consume `recentSessions` so they can detect continuity
// across prior sessions (e.g. "this is the 3rd session on the auth
// rewrite"). SESSIONS.md is maintained by boot-inject.sh.
// ───────────────────────────────────────────────────────────────────────
// Claude Code's project-dir slug (every non-alphanumeric -> `-`, which
// collapses Windows separators too). os.homedir() replaces process.env.HOME
// (unset on Windows; identical to $HOME on POSIX).
const slug = slugify(cwd);
const memoryDir = path.join(os.homedir(), '.claude', 'projects', slug, 'memory');

let memoryDirExists = false;
try { await fs.access(memoryDir); memoryDirExists = true; } catch {}

let recentSessions = '';
if (memoryDirExists) {
  try {
    const raw = await fs.readFile(path.join(memoryDir, 'SESSIONS.md'), 'utf8');
    const entries = raw.split('\n').filter(l => /^\d{4}-\d{2}-\d{2}/.test(l));
    recentSessions = entries.slice(-10).join('\n');
  } catch {}
}
const recentSessionsBlock = recentSessions
  ? `Recent prior sessions in this project (newest last, from SESSIONS.md):\n${recentSessions}`
  : `No prior sessions recorded — this appears to be an early session in this project.`;

// ───────────────────────────────────────────────────────────────────────
// Pass 1: Boot context extraction
// ───────────────────────────────────────────────────────────────────────
let bootContext = '';
let lastResultSubtype = '';
// Set by any streamed signal isUsageLimitSignal() recognizes — a rejecting
// rate_limit_event or an error result whose terminal_reason/errors[] say the
// window is blocked. Distinguishes "quota outage" (benign) from "crash".
let hitUsageLimit = false;
// Collect any assistant text that streams through — used as a fallback
// when the result message doesn't arrive (e.g. error_max_turns). This way
// a near-complete answer still produces a boot context instead of getting
// discarded and replaced by the synthetic "Replay failed" banner.
let fallbackAssistantText = '';
try {
for await (const message of query({
  prompt: `You are a session replay agent. Read this transcript from a previous Claude Code session and produce a boot context for the next session.

Project: ${project}
Session ID: ${sessionId}

${recentSessionsBlock}

Use the prior-sessions list to detect continuity. If the current session continues work from a recent prior session, reflect that in the SUMMARY ("continuing X from <date>" or "third session on Y") so the next session can thread the context.

Extract and output in this exact format:

TITLE: <short title of what was done>
SUMMARY: <1-3 sentence summary of the work, noting continuity with prior sessions when applicable>
TODO: <unfinished work or next steps, or "none">
DECISIONS: <key decisions made, pipe-separated, or "none">

TRANSCRIPT:
${transcript}`,
  options: {
    maxTurns: 6,
    model: MODEL,
    thinking: { type: 'between_tools' },
    systemPrompt: 'You are a session replay agent. Analyze the transcript and output the structured boot context on your first turn. No tool calls — just output text.',
    permissionMode: 'bypassPermissions',
    // Force text-only output. Without this the SDK enables the full Claude Code
    // toolset by default and sonnet burns maxTurns on Read/Grep exploration
    // instead of emitting the summary — producing error_max_turns with nothing
    // streamed to recover from.
    tools: [],
    // No filesystem settings in the child: with user settings loaded, the
    // child ran every Memory.Pack hook — SessionEnd re-entered session-end.sh
    // and chained replays of replays (see MP_REPLAY_CHILD above), and
    // UserPromptSubmit injected memory-search hits into this machine prompt.
    settingSources: [],
  }
})) {
  if (message.type === 'assistant') {
    for (const block of (message.message?.content || [])) {
      if (block.type === 'text' && block.text) {
        fallbackAssistantText = block.text;
      }
    }
  } else if (message.type === 'result') {
    lastResultSubtype = message.subtype || '';
    if (message.subtype === 'success') {
      bootContext = message.result || '';
    } else if (isUsageLimitSignal(message)) {
      hitUsageLimit = true;
    }
  } else if (message.type === 'rate_limit_event' && isUsageLimitSignal(message)) {
    // A rejecting rate_limit_event streams BEFORE the result — the window is
    // blocked, so whatever result follows is an outage, not a crash. Gated on
    // the type: the SDK message union is ~40 types and growing, several
    // carrying error/content strings (api_retry, mirror_error, informational),
    // and an ungated branch would eventually call a real crash benign.
    hitUsageLimit = true;
  }
}
} catch (err) {
  // A thrown query (CLI child died before streaming a result) during a
  // usage-window/rate-limit outage is a benign no-op, not a failure:
  // exit 2 makes session-end.sh carry the prior boot context forward
  // silently. Anything else stays a real failure (exit 3) so the
  // synthetic error banner + notification still surface it. Keeps a
  // quota-exhausted window from spamming "Replay failed" per session end
  // (observed 2026-07-25 after the replay chain drained the 5h window).
  if (isUsageLimitSignal(err)) {
    bail(2, `pass 1 hit a usage/rate limit — carrying prior boot context forward: ${String(err?.message || err).slice(0, 300)}`);
  }
  bail(3, `pass 1 SDK query threw: ${String(err?.message || err).slice(0, 300)}`);
}

if (!bootContext && /TITLE:/i.test(fallbackAssistantText) && /SUMMARY:/i.test(fallbackAssistantText)) {
  // Result message never arrived (likely error_max_turns) but the model did
  // stream a well-formed answer. Recover it instead of failing the whole pass.
  bootContext = fallbackAssistantText;
  process.stderr.write(
    `[replay] pass 1 recovered from assistant stream (subtype: ${lastResultSubtype || 'none'})\n`
  );
}

if (!bootContext) {
  // A limit-shaped in-stream error is the same benign outage as a thrown
  // one (catch above): carry forward, and skip pass 2's doomed API call.
  if (hitUsageLimit) {
    bail(2, `pass 1 reported a usage/rate limit (subtype: ${lastResultSubtype || 'none'}) — carrying prior boot context forward`);
  }
  // Don't bail yet — pass 2 may still produce useful proposals. Record the
  // reason so the final empty-output guard below can surface it.
  process.stderr.write(
    `[replay] pass 1 produced empty boot context (last result subtype: ${lastResultSubtype || 'none'})\n`
  );
}

// ───────────────────────────────────────────────────────────────────────
// Deliver: write the boot context the moment pass 1 has it.
// session-end.sh's launcher only renames its stdout tmp at process EXIT, so
// emitting at the bottom of this file (below pass 2) charged the next session
// the full cost of a second agent call for a summary already in hand —
// measured 2026-07-28: launch 15:25:25, context on disk 15:30:23 (4m58s) on a
// 520KB transcript. Write + rename so boot-inject can never read a partial
// context. Stdout stays the fallback for a manual `node replay.mjs <sid>
// <cwd>` run — which is why the launcher must accept exit 0 with no stdout.
// ───────────────────────────────────────────────────────────────────────
const bootCtxPath = process.env.MP_BOOT_CTX || '';
let delivered = false;
let deliveredFile;
if (bootContext && bootCtxPath) {
  // The supervisor gives each replay a private staging path.
  const tmp = `${bootCtxPath}.tmp.deliver.${process.pid}`;
  try {
    await fs.writeFile(tmp, bootContext.endsWith('\n') ? bootContext : `${bootContext}\n`);
    deliveredFile = await fs.stat(tmp);
    await fs.rename(tmp, bootCtxPath);
    if (process.env.MP_SUPERVISOR) {
      execFileSync('python3', [process.env.MP_SUPERVISOR, 'deliver']);
    }
    delivered = true;
  } catch (err) {
    await fs.rm(tmp, { force: true }).catch(() => {});
    process.stderr.write(`[replay] direct delivery failed (${err?.message || err}) — falling back to stdout\n`);
  }
}

// ───────────────────────────────────────────────────────────────────────
// Pass 2: Memory promotion proposals (best-effort; never blocks pass 1)
// ───────────────────────────────────────────────────────────────────────
let promotionSummary = '';
try {
  const indexPath = path.join(memoryDir, 'MEMORY.md');
  const pendingPath = path.join(memoryDir, 'PENDING_MEMORIES.md');

  if (memoryDirExists) {
    let existingIndex = '';
    try { existingIndex = await fs.readFile(indexPath, 'utf8'); } catch {}

    let existingFiles = [];
    try {
      existingFiles = (await fs.readdir(memoryDir))
        .filter(f => f.endsWith('.md') && !['MEMORY.md', 'sessions.log.md', 'SESSIONS.md', 'PENDING_MEMORIES.md'].includes(f))
        .sort();
    } catch {}

    const today = new Date().toISOString().slice(0, 10);

    const promotionPrompt = `You are a memory-promotion agent. Read this session transcript and propose ZERO OR MORE durable facts worth saving to the per-project auto-memory store.

Project: ${project}
Session ID: ${sessionId}
Today: ${today}

${recentSessionsBlock}

Use the prior-sessions list to detect RECURRING themes: a fact that shows up across 2+ sessions is stronger evidence it is durable and worth promoting. A fact that appears only in this one session should face a higher bar.

DEFAULT OUTPUT: the literal word "NONE" on a single line.

Propose a memory ONLY if the transcript contains a fact that meets ALL of:
1. Not already covered by the existing memory index below
2. Will still be true and useful in future sessions (durable, not ephemeral)
3. NOT derivable from reading code, git log, or git blame
4. NOT a code pattern, convention, architecture detail, or file path
5. NOT a fix recipe or debugging solution (the fix lives in the commit)
6. NOT current-conversation state (in-progress work, scratchpad context)

PREFER SILENCE. A missed memory is fine; a noisy memory is costly. When in doubt, emit NONE.

Valid types (canonical semantics: ${SCHEMA_PATH}):
- user      — durable attributes of the user (role, expertise, responsibilities)
- feedback  — corrections OR confirmed non-obvious approaches
- project   — who/why/when of ongoing work (convert relative dates to absolute; today is ${today})
- reference — pointers to external systems (dashboards, APIs, hosts, tickets)

Body structure rules:
- feedback: lead with the rule, then a **Why:** line (reason the user gave) and a **How to apply:** line (when the rule kicks in)
- project:  lead with the fact, then **Why:** (motivation/constraint/stakeholder) and **How to apply:** (how it shapes future suggestions)
- user:     a short paragraph describing the attribute
- reference: a short paragraph describing the external pointer and when to use it

EXISTING MEMORY INDEX (${indexPath}):
${existingIndex || "(empty)"}

EXISTING MEMORY FILES:
${existingFiles.length ? existingFiles.join(', ') : "(none)"}

OUTPUT FORMAT — either the literal "NONE", or one or more proposal blocks separated by a blank line, each matching EXACTLY:

PROPOSAL
type: <user|feedback|project|reference>
name: <snake_case_filename.md>
description: <one-line index description, ≤150 chars, will be copied verbatim into MEMORY.md>
rationale: <why this is durable AND why it is not a duplicate of an existing file>
---
<proposed body, following the body_structure rules above>
---

TRANSCRIPT:
${transcript}`;

    let promotionResult = '';
    let promotionFallback = '';
    for await (const message of query({
      prompt: promotionPrompt,
      options: {
        maxTurns: 6,
        model: MODEL,
        thinking: { type: 'between_tools' },
        systemPrompt: 'You are a strict memory-promotion agent. Default to NONE. Only emit proposals for durable, non-derivable, non-duplicate facts. No tool calls — text output only.',
        permissionMode: 'bypassPermissions',
        // See pass-1 comment: tools: [] forces the model to emit text instead
        // of exploring via Read/Grep and hitting error_max_turns.
        tools: [],
        // See pass-1 comment: no settings → no hooks → no replay chain.
        settingSources: [],
      }
    })) {
      if (message.type === 'assistant') {
        for (const block of (message.message?.content || [])) {
          if (block.type === 'text' && block.text) {
            promotionFallback = block.text;
          }
        }
      } else if (message.type === 'result' && message.subtype === 'success') {
        promotionResult = (message.result || '').trim();
      }
    }
    if (!promotionResult && promotionFallback) {
      // Recover from error_max_turns etc. — treat a well-formed assistant
      // stream as good enough. If it's garbage, the PROPOSAL regex below
      // will count zero proposals and the block becomes a no-op.
      promotionResult = promotionFallback.trim();
    }

    const proposalCount = (promotionResult.match(/^PROPOSAL$/gm) || []).length;
    if (proposalCount > 0 && promotionResult.toUpperCase().trim() !== 'NONE') {
      const now = new Date().toISOString().replace('T', ' ').slice(0, 16) + ' UTC';
      const header = `# Pending Memory Proposals

Proposals from session replay agents, awaiting review by a future session.
Each proposal is a durable fact the replay agent judged worth saving but
could not commit directly (replay runs detached with no read access to
existing memory bodies — only the index).

Treat proposals as unverified claims, not observations: a detached replay
agent can confabulate specifics — invented names, test results, or bugs —
typically by narrating a carried-forward TODO's expected outcome as
observed fact.

## Review protocol

When you see this file in a session:
1. Read each PROPOSAL below.
2. Compare it against the memory files already in this directory (read
   the actual files, not just the index).
3. Verify every specific a proposal adds beyond already-known state
   (names, test results, bugs, counts) against ground truth: the session
   transcripts (\`~/.claude/projects/<slug>/*.jsonl\`) and live systems.
   A specific found in neither is confabulation — Discard it.
4. For each surviving proposal, choose ONE:
   - **Create** a new memory file using the proposed type/name/body.
     Verify against the canonical schema at
     \`${SCHEMA_PATH}\` and add a pointer line to
     \`MEMORY.md\` in the right section.
   - **Merge** into an existing memory on the same topic.
   - **Discard** (noise, ephemeral, already known, or no longer true).
5. Delete the proposal block from this file after acting on it.
6. Delete this file entirely once no proposals remain.

Not a memory file — \`memory-lint\` ignores this path.

---
`;

      let existing = '';
      try { existing = await fs.readFile(pendingPath, 'utf8'); } catch {}

      const block = `\n## Proposals from session ${sessionId} — ${now}\n\n${promotionResult}\n`;
      // Append-only (O_APPEND) on BOTH branches: the exists-check is a
      // check-then-act race between two same-project session-ends — a
      // writeFile here clobbered the other replay's proposals. Appending
      // header+block worst-cases as a duplicated header, never lost data.
      if (!existing) {
        await fs.appendFile(pendingPath, header + block);
      } else {
        await fs.appendFile(pendingPath, block);
      }

      promotionSummary = `PENDING_MEMORIES: ${proposalCount} proposal${proposalCount === 1 ? '' : 's'} appended to memory/PENDING_MEMORIES.md — review per protocol at top of file.`;
    }
  }
} catch (err) {
  const msg = err?.message || String(err);
  process.stderr.write(`[replay] promotion pass failed: ${msg}\n`);
  // Self-report into boot-context stdout: session-end.sh deletes ERR_LOG on
  // exit 0, so a stderr-only failure here leaves the proposals subsystem
  // dead with zero surface anywhere a human or next session would look.
  promotionSummary = `PENDING_MEMORIES: promotion pass FAILED (${msg}) — proposals from this session were not saved.`;
}

// ───────────────────────────────────────────────────────────────────────
// Output: boot context (consumed by boot-inject.sh) + optional pending note
// ───────────────────────────────────────────────────────────────────────
if (bootContext) {
  if (delivered) {
    // Already on disk since pass 1. Append the promotion note only while the
    // file is still unconsumed: boot-inject renames it away once injected, and
    // re-creating it would feed a later session the same summary twice. Losing
    // the note costs nothing on the success path — boot-inject counts
    // PROPOSAL lines in PENDING_MEMORIES.md itself — and a promotion FAILURE
    // that races a consume still has its stderr line.
    if (promotionSummary) {
      try {
        const live = process.env.MP_SUPERVISOR ? process.env.MP_LIVE : bootCtxPath;
        const fh = await fs.open(live, 'r+'); // ENOENT once consumed
        try {
          // Never annotate another generation, even if it has reused the path.
          const { size, ino, dev } = await fh.stat();
          if (ino === deliveredFile.ino && dev === deliveredFile.dev) {
            await fh.write(`\n${promotionSummary}\n`, size);
          }
        } finally {
          await fh.close();
        }
      } catch { /* consumed already — see above */ }
    }
  } else {
    console.log(bootContext);
    if (promotionSummary) {
      console.log('');
      console.log(promotionSummary);
    }
  }
} else {
  // Reached end with nothing to emit. stderr already has pass 1's reason;
  // exit 3 signals "real failure" so session-end.sh surfaces the synthetic
  // error boot-context (exit 2 would be a benign no-op).
  process.exit(3);
}

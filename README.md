# Memory.Pack

A session-continuity + auto-memory engine for [Claude Code](https://claude.com/claude-code).

It wires a set of hooks into Claude Code so that, across sessions, Claude:

- **carries context forward** — a summary of your previous session is replayed
  into the next one (no more starting from zero);
- **remembers durably** — a per-project memory store captures decisions,
  learnings, and project state, and the relevant pieces are auto-recalled by
  full-text relevance at the start of each turn;
- **stays out of the way** — foreign hooks, unrelated `settings.json` keys, and
  any existing statusline are never touched; everything is idempotent and
  reversible.

It is a real `git clone && ./install.sh` application — the installer only
places files and wires `~/.claude/settings.json`; it never patches your shell,
your repos, or Claude Code itself.

---

## Requirements

| Tool | Why |
|------|-----|
| `bash` `git` `python3` `jq` `sqlite3` `node` | preflighted by the installer; install must abort without them |
| Claude Code | the host these hooks run in |

- **macOS and Linux** are supported directly.
- **Windows: use WSL2** — the engine runs unchanged there. A native PowerShell
  port is intentionally not provided.
- Python 3.8+ and the `sqlite3` CLI both need FTS5. The preflight tests both.
  Memory updates use file locks and atomic file exchange on macOS and Linux.
  Use a local filesystem that supports these operations. Any `md5sum`/`md5` works (GNU, BSD, or uutils).

Install the prerequisites if needed:

```sh
# Debian / Ubuntu
sudo apt-get install -y bash git python3 jq sqlite3 nodejs

# macOS (Homebrew)
brew install bash git python jq sqlite node
```

---

## Install

```sh
git clone https://github.com/hophuongnam/memory.pack.git
cd memory.pack
./install.sh
```

Non-interactive (CI / scripted hosts):

```sh
./install.sh --yes
```

That's it. **Open a new Claude Code session** afterward — hooks are read at
session start, so the current session won't have them.

### Options

| Flag | Effect |
|------|--------|
| `--yes`, `-y` | assume yes; no prompts |
| `--prefix DIR` | install the engine to `DIR` (default: `~/.memory-pack`, or `$MEMORY_PACK_HOME`) |
| `--with-sdk` | also install `@anthropic-ai/claude-agent-sdk` engine-local (enables replay — see [Replay](#replay--the-sdk)) |
| `--check` | preflight dependencies only, then exit (no changes) |
| `--doctor` | check installed hooks, links, SDK availability and index freshness without repairing them |
| `--uninstall` | remove Memory.Pack (see [Uninstall](#uninstall)) |
| `--purge` | with `--uninstall`: also delete the engine directory |

### What the installer does (all idempotent, all reversible)

1. Preflights `bash git python3 jq sqlite3 node`.
2. Copies the engine into a dedicated directory and records owned files,
   commands and links in `.memory-pack-install.json`. New installs need an
   empty or absent destination. A legacy install can upgrade in place when
   its engine files and `settings.json` agree on the prefix. Upgrades prune
   only previously recorded engine paths and retain runtime state.
3. Merges the hook registrations from `install/hooks.manifest.json` (the
   canonical list) + `env.MEMORY_PACK_HOME` into
   `~/.claude/settings.json`. Your existing hooks and any unrelated keys are
   left exactly as they were; a one-time pristine backup is written to
   `~/.claude/settings.json.mp-bak`.
4. Symlinks `~/.claude/statusline-command.sh` → the engine's statusline and
   wires `.statusLine` (a pre-existing real statusline of yours is never
   clobbered).
5. Appends a single `SCHEMA.md` pointer line to `~/.claude/CLAUDE.md` (once).
6. Builds a local full-text (SQLite FTS5) index of your memory store.

Re-running `./install.sh` is safe and is also the **upgrade path**:

```sh
cd memory.pack && git pull && ./install.sh
```

---

## After install — what you'll see

- **New sessions** can receive a summary of your previous session when the replay SDK is enabled.
- Claude receives automatic save prompts during longer sessions. Replay can also propose memories for review. The per-project store lives at
  `~/.claude/projects/<project-slug>/memory/`.
- Relevant memories are **auto-surfaced** at the top of a turn when they match
  what you're working on.
- The status line shows Memory.Pack state.

Memories are plain Markdown files with small YAML frontmatter — readable,
grep-able, and yours. The contract (types, frontmatter, lifecycle) is
[`SCHEMA.md`](SCHEMA.md).

---

## Uninstall

```sh
~/.memory-pack/install.sh --uninstall          # or ./install.sh --uninstall from the clone
```

Uninstall removes owned hook commands, links, the schema pointer and engine
settings. It leaves memories in place. For a custom prefix, pass the same
`--prefix DIR` to install, doctor and uninstall. Purge requires a matching
installation receipt and stops if it finds unrelated files in the directory.

Also delete the installed engine directory:

```sh
~/.memory-pack/install.sh --uninstall --purge
```

To also remove the memories, delete `~/.claude/projects/*/memory/` yourself
(the uninstaller never touches your data).

---

## Replay & the SDK

Replay (the "carry context into the next session" feature) uses
`@anthropic-ai/claude-agent-sdk`. If it isn't found, **the engine still works**
— memory writing, recall, full-text search, and the status line are all
unaffected; only replay/boot-context no-ops until the SDK is available.

Enable it any one of these ways:

```sh
./install.sh --with-sdk                          # engine-local install
npm i -g @anthropic-ai/claude-agent-sdk          # global
export CLAUDE_AGENT_SDK=/path/to/sdk.mjs         # point at an existing copy
```

---

## Automatic recall

Search covers all projects by default. Current-project hits get a 1.25×
ranking weight. Set `MEMORY_SEARCH_SCOPE=project` to restrict automatic
hints to the current project. If the hook cannot identify the project in
that mode, it emits nothing. Manual `/memory-search` stays cross-project.

The default BM25 cutoff is −8. In indexes with at most 32 documents,
a match can also qualify by covering at least 80% of query words with
three or more exact matches. Setting `MEMORY_SEARCH_THRESHOLD` disables
that fallback. Run `python3 tests/benchmark_recall.py` for offline results
on two synthetic corpora, including unrelated hits, bytes and latency.

## Diagnostics and recovery

Run `./install.sh --doctor` after installing. This also supports a development
checkout wired directly in `settings.json`. With no prefix override, the doctor
checks the configured engine. A missing optional SDK disables
replay and preserves the last summary. To refresh a stale index, run
`python3 "${MEMORY_PACK_HOME:-$HOME/.memory-pack}/index/index-memories.py"`
with the correct prefix in `MEMORY_PACK_HOME`.

Worker events go to `~/.claude/hook_state/diagnostics.jsonl`. The log keeps
one previous file and rotates at 256 KiB. It records time, component and
event code. A busy index is left intact after bounded retries. A confirmed
corrupt index is replaced only after a complete rebuild and integrity check.
The original Markdown store remains authoritative.

The Stop hooks share per-session `*_transcript.json` checkpoints under
`~/.claude/hook_state/`. They retain counters, token samples, pending tool IDs
and file fingerprints. They expire after seven days and can be removed to
force a fresh scan after manual transcript edits.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `install.sh` aborts on missing deps | install them (see [Requirements](#requirements)); re-run `./install.sh --check` to confirm |
| Hooks don't seem active | open a **new** Claude Code session — hooks load at session start |
| Warning: `claude-agent-sdk NOT found` | expected without the SDK; see [Replay](#replay--the-sdk). Everything except replay still works |
| Host can't reach github (no HTTPS/443) | on a machine with access: `git archive HEAD \| gzip > mp.tgz`, copy it over (e.g. `scp`), `tar -xzf` it, then run `./install.sh` from the extracted tree |
| Did it install correctly? | `./install.sh --doctor` checks the installation, `--check` only checks prerequisites |

---

## Layout

| Path | What |
|------|------|
| `install.sh` | the installer / uninstaller |
| `hooks/` | the hook scripts (the engine proper) |
| `index/` | the FTS5 indexer + search CLI |
| `install/hooks.manifest.json` | canonical list of the hook registrations |
| `statusline-command.sh` | the status line |
| [`SCHEMA.md`](SCHEMA.md) | **the** memory contract: types, frontmatter, lifecycle |
| [`CLAUDE.md`](CLAUDE.md) | engine development & maintenance guide (for contributors) |

After install, the live engine lives at the prefix (default `~/.memory-pack`);
the clone is only needed to install or upgrade.

---

## Notes

- The engine is path- and host-portable: relocate it with `--prefix` or
  `$MEMORY_PACK_HOME`; nothing hard-codes an install path.
- Everything the installer writes is reversible and foreign-safe by design,
  and the install/uninstall round trip is regression-tested.
- This is tooling for Claude Code sessions; it stores summaries and notes you
  (via Claude) choose to keep. Review your memory store like any other notes.

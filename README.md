# Chronicle Vault (`zoth-memory-vault`)

Self-contained local memory workstation consolidating **Hermes Agent** and **AGY (Antigravity)** conversation histories to surface recurring user patterns, AI agent friction, rhetorical hygiene opportunities, and sustainable workflow rules.

## What It Does
- **Read-Only Consolidation**: Safely ingests Hermes (`~/.hermes/state.db`, all `~/.hermes/profiles/*/state.db`, `~/.hermes/webchat/history.jsonl`, `USER.md`, `MEMORY.md`, `SOUL.md`) and AGY (`~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl`, `conversation_summaries.db`, `history.jsonl`) into an isolated SQLite FTS5 database (`data/memory_vault.db`). Source files are never mutated.
- **Respectful Pattern Radar**: Mines concrete, evidence-backed patterns across 4 domains:
  1. **Your Patterns** — course-corrections, repeated standing directives, multi-ask prompt stacking, and high-leverage zero-friction wins.
  2. **AI Agent Friction** — premature "Done" claims, stalling probe chains (6+ consecutive read/probe turns), tool error loops, apology loops, hedging, and wall-of-text bloat.
  3. **Rhetorical Hygiene** — sycophancy openers and marketing/AI-slop adjectives to strip.
  4. **Sustainability** — 24-hour session cadence vs. friction windows (highlighting 00:00–04:59 late-night marathons) and multi-project context switching.
- **Custom Watchlist & Blindspot Phrase Miner**: Define custom phrase or regex detectors across User, AI Agent, or Both roles (live-scanned across 200,000+ messages), plus automatic n-gram mining of your recurring phrases, agent openers, and agent closers.
- **Safe Hermes Memory Sync**: Preview unified diffs before applying promoted rules into `~/.hermes/memories/MEMORY.md`, `USER.md`, or `~/.hermes/SOUL.md` inside clearly fenced `CHRONICLE-VAULT-RULES` blocks with automatic timestamped backups and one-click rollback.
- **Unified FTS5 Conversation Archive**: Sub-50ms full-text search across 200,000+ messages with inline pattern flags, secret redaction (ON by default), and personal reflection notes.
- **Rules & Hygiene Workbench**: Promote any pattern into a standing rule targeting `MEMORY.md`, `USER.md`, `SOUL.md`, or `AGY_RULES`, add custom "Remove X → Shift to Y" entries, and export clean `WORKFLOW_RULES.md`.

## How It Works
- **Storage**: `~/NullAITech/zoth-memory-vault/data/memory_vault.db` (SQLite WAL + FTS5).
- **Server**: Zero-dependency Python 3 `ThreadingHTTPServer` bound strictly to `127.0.0.1:8161` (`http://127.0.0.1:8161`, loopback-only for local privacy).
- **Systemd Daemon**: Managed via `chronicle-vault.service` (`systemctl --user status chronicle-vault.service` / `systemctl --user restart chronicle-vault.service`).
- **Zoth Studio v2 Integration**: Embedded as a live workstation route at `http://127.0.0.1:3000/tools/zoth-memory-vault` backed by the `:8161` API.
- **MCP Server**: Zero-dependency stdio JSON-RPC 2.0 server (`zoth-memory-vault mcp` / `mcp_server.py`) exposing 5 memory, recall, and continuity tools to Hermes and AGY.
- **Frontend**: Editorial Ledger workstation with Obsidian Dark & Editorial Ivory Light modes, 24-hour cadence Canvas chart, split-pane Pattern Radar, Continuity Radar, Playbook, Model Matrix, and full thread reader.

## ZothOS CLI & MCP Commands
```bash
# Start the local web workstation on loopback :8161 (or manage via systemd --user)
zoth-memory-vault serve --port 8161 --host 127.0.0.1
systemctl --user status chronicle-vault.service

# Full read-only ingest from Hermes + AGY, pattern mining, taxonomy, watchlist, and continuity
zoth-memory-vault sync

# Fast incremental sync of sessions modified in the last N hours (default: 24)
zoth-memory-vault sync-recent [--hours 24]

# Re-run pattern mining, taxonomy, watchlist, and continuity without re-ingesting
zoth-memory-vault analyze

# Run zero-dependency JSON-RPC 2.0 MCP server over stdio
zoth-memory-vault mcp

# Print consolidated vault statistics and per-source counts
zoth-memory-vault stats [--json]

# List detected workflow, agent friction, rhetorical, and sustainability patterns
zoth-memory-vault patterns [--category all|user|agent|rhetoric|sustainability] [--json]

# Full-text FTS5 search across consolidated Hermes + AGY conversations
zoth-memory-vault search "still broken" [--source all|hermes|agy] [--limit 20] [--json]

# Auto-connect a topic or prompt to past memories, breakage risks, and parked ideas
zoth-memory-vault recall "zoth-studio" [--project <name>] [--json]

# Detect active Hermes & AGY sessions and emit live continuity briefs
zoth-memory-vault live [--json]

# Lint a draft prompt against history, breakage risks, and clarity rules
zoth-memory-vault preflight "draft prompt text" [--json]

# Mark continuity item(s) as resolved, dismissed, promoted, or open
zoth-memory-vault resolve <id|conversation_id|query> [--status resolved|dismissed|promoted|open] [--type all|unfinished|innovation] [--limit 20] [--json]

# Print weekly workflow coaching digest as Markdown
zoth-memory-vault digest

# Print Golden Prompt Playbook & Post-Mortems
zoth-memory-vault playbook [--json]

# Show Model & Profile Performance Matrix across domains
zoth-memory-vault models [--json]

# Show conversation domain and outcome breakdown
zoth-memory-vault categories [--json]

# Export curated standing rules as Markdown
zoth-memory-vault export-rules > WORKFLOW_RULES.md
```

## Verification
```bash
# End-to-end API, CLI, persistence, and MCP stdio verification (16 checks)
python3 test_vault.py
```

## License & Support
100% free and open-access. Engineered by Neal Frazier Tech ([@1nc0gn30](https://github.com/1nc0gn30)) · [NullAI Platform](https://nullai.tech).

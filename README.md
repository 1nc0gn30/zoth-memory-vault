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
- **Server**: Zero-dependency Python 3 `ThreadingHTTPServer` bound strictly to `127.0.0.1:8160` (loopback-only for personal privacy).
- **Frontend**: Editorial Ledger workstation with Obsidian Dark & Editorial Ivory Light modes, live 24-hour cadence Canvas chart, split-pane Pattern Radar, and full thread reader.

## ZothOS CLI Commands
```bash
# Re-ingest all Hermes + AGY histories and re-run pattern mining
zoth-memory-vault sync

# Print consolidated vault statistics
zoth-memory-vault stats [--json]

# List detected workflow & rhetorical patterns
zoth-memory-vault patterns [--category user|agent|rhetoric|sustainability] [--json]

# Full-text search across all consolidated conversations
zoth-memory-vault search "still broken" [--source hermes|agy] [--json]

# Export curated standing rules as Markdown
zoth-memory-vault export-rules > WORKFLOW_RULES.md

# Start the local web workstation (or manage via systemd --user)
zoth-memory-vault serve --port 8160
systemctl --user status chronicle-vault.service
```

## License & Support
100% free and open-access. Engineered by Neal Frazier Tech ([@1nc0gn30](https://github.com/1nc0gn30)) · [NullAI Platform](https://nullai.tech).

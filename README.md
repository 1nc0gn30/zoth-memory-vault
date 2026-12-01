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
- **Unified FTS5 Conversation Archive**: Sub-50ms full-text search across 200,000+ messages with inline pattern flags, **ingest-time secret redaction** (masking API keys, GitHub/Slack tokens, Bearer headers, and private keys before SQLite & FTS5 storage while preserving `has_secrets=1` telemetry), `0600` SQLite file permissions (`0700` data dir), and personal reflection notes.
- **Rules & Hygiene Workbench**: Promote any pattern into a standing rule targeting `MEMORY.md`, `USER.md`, `SOUL.md`, or `AGY_RULES`, add custom "Remove X → Shift to Y" entries, and export clean `WORKFLOW_RULES.md`.
- **Shareable Archive View Links**: the `Share View` control copies a `?view=<panel>` URL that replays the exact workbench view on open (allowlist-validated, one-shot apply, skips the redundant boot load).

## How It Works
- **Storage**: `~/NullAITech/zoth-memory-vault/data/memory_vault.db` (SQLite WAL + FTS5).
- **Server**: Zero-dependency Python 3 `ThreadingHTTPServer` bound strictly to `127.0.0.1:8161` (`http://127.0.0.1:8161`, loopback-only for local privacy).
- **Systemd Daemon & Timer**: Managed via `chronicle-vault.service` (`:8161`) and the 30-minute incremental sync timer `chronicle-vault-sync.timer` → `chronicle-vault-sync.service`.

## Incremental Sync Timer (`chronicle-vault-sync.timer`)
Packaged identically in `~/.config/systemd/user/` and ZothOS chroot (`etc/systemd/user/`, enabled via `timers.target.wants/chronicle-vault-sync.timer`).

- **Schedule**: Fires `5min` after boot and every `30min` (`Persistent=true`, `RandomizedDelaySec=2min`, `AccuracySec=30s`).
- **Hardening & Bounds**: Runs `/usr/local/bin/zoth-memory-vault sync-recent --hours 24 --lock-file %t/chronicle-vault-sync.lock --json` with `NoNewPrivileges=yes`, `PrivateTmp=yes`, `UMask=0077`, `TimeoutStartSec=120`, `MemoryMax=512M`, `CPUQuota=100%`, `Nice=15`, `IOSchedulingClass=idle`, `KillMode=control-group`, and `SyslogIdentifier=chronicle-vault-sync`.
- **Watermarked Multi-Source Coverage**: Covers `~/.hermes/state.db`, all `~/.hermes/profiles/*/state.db`, `~/.hermes/webchat/history.jsonl`, `~/.gemini/antigravity-cli/brain/*/…/transcript.jsonl`, `~/.gemini/antigravity-cli/history.jsonl`, and `memory_snapshots` (`USER.md`, `MEMORY.md`, `SOUL.md`, `GEMINI.md`). Unchanged sessions/files are skipped via `sync_watermarks` (`0` row-ID churn, incremental FTS5 updates, and targeted friction/categorization/continuity updates).
- **Cross-Process Lock & Privacy**: Uses non-blocking `fcntl.flock` shared across `chronicle-vault-sync.service`, `zoth-memory-vault sync`, and `:8161 POST /api/sync`. Enforces `0700` on `data/`, `0600` on `data/memory_vault.db` (`-wal`/`-shm`), ingest-time secret redaction, symlink rejection, and 32 MiB/file caps.

```bash
# Inspect timer schedule, last run result, CPU, and peak memory
systemctl --user status chronicle-vault-sync.timer chronicle-vault-sync.service
systemctl --user list-timers chronicle-vault-sync.timer

# Enable/start the timer or trigger a manual incremental sync immediately
systemctl --user enable --now chronicle-vault-sync.timer
systemctl --user start chronicle-vault-sync.service

# Stream structured JSON sync logs (SyslogIdentifier=chronicle-vault-sync)
journalctl --user -u chronicle-vault-sync.service -n 50 --no-pager

# Zero-write dry-run preview & health/watermark status check
zoth-memory-vault sync-recent --dry-run --json
zoth-memory-vault sync-recent --status --json

# Idempotent one-time backfill to redact any legacy unredacted secret rows
zoth-memory-vault sync-recent --redact-backfill
```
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

<div align="center">

<h1>Chronicle Vault</h1>

<p>Local SQLite FTS5 memory workstation consolidating Hermes Agent and AGY (Antigravity) histories for pattern radar, continuity recall, and safe rule sync.</p>

<p>
  <img alt="Zero-Dependency Python 3" src="https://img.shields.io/badge/Python_3-Zero_Deps-3776AB?style=flat-square" />
  <img alt="Loopback Server Port 8161" src="https://img.shields.io/badge/Bind-127.0.0.1%3A8161-1F2937?style=flat-square" />
  <img alt="MCP JSON-RPC 2.0" src="https://img.shields.io/badge/MCP-5_Read--Only_Tools-0F766E?style=flat-square" />
  <img alt="MIT License" src="https://img.shields.io/badge/License-MIT-B45309?style=flat-square" />
</p>

</div>

| Bind & Privacy | Storage Engine | Interfaces | Verification |
| :--- | :--- | :--- | :--- |
| `127.0.0.1:8161` loopback-only (`Host` & `Origin` enforced) | SQLite WAL + FTS5 (`0700` dir, `0600` DB, ingest-time secret redaction) | 17 CLI commands · REST API · 5 stdio MCP tools | `pytest tests/` · `python3 test_vault.py` |

## 30-Second Quickstart

```bash
git clone https://github.com/1nc0gn30/zoth-memory-vault.git
cd zoth-memory-vault

# 1. Read-only ingest from Hermes + AGY, pattern mining, taxonomy, watchlist & continuity
python3 cli.py sync

# 2. Start the loopback workstation on http://127.0.0.1:8161 (override via MEMORY_VAULT_PORT)
python3 cli.py serve --port 8161 --host 127.0.0.1

# 3. Optional: preview a 24h watermarked incremental sync or launch the stdio MCP server
python3 cli.py sync-recent --hours 24 --dry-run --json
python3 cli.py mcp
```

> On ZothOS, `zoth-memory-vault` invokes `cli.py`, `chronicle-vault.service` serves `:8161`, and `chronicle-vault-sync.timer` runs incremental syncs every 30 minutes under a shared `fcntl.flock` lock.

## Architecture

```mermaid
flowchart LR
  S1["Hermes state.db, profiles & webchat"] --> ING["Read-Only Ingest (ingest.py / hermes_hook.py)"]
  S2["AGY transcripts, history & summaries"] --> ING
  ING -->|"Secret redaction + flock"| DB[("data/memory_vault.db (SQLite WAL + FTS5)")]
  DB --> ENG["Analysis Engines (analyzer · categorizer · continuity · watchlist · playbook · analytics)"]
  ENG --> WEB["HTTP Server & UI (server.py :8161 + public/)"]
  ENG --> CLI["CLI (cli.py · 17 subcommands)"]
  ENG --> MCP["Stdio MCP (mcp_server.py · 5 tools)"]
  ENG --> SYNC["Fenced Rule Sync (memory_sync.py · diff + backups + rollback)"]
```

## CLI, HTTP API & MCP Reference

### CLI (`python3 cli.py <cmd>` / `zoth-memory-vault <cmd>`)

| Command | Purpose |
| :--- | :--- |
| `serve [--host 127.0.0.1] [--port 8161]` | Start the loopback HTTP API and Editorial Ledger UI (`?view=` deep links, hotkeys `1`–`8`) |
| `sync` / `sync-recent [--hours 24] [--dry-run] [--status] [--redact-backfill]` | Full read-only ingest or watermarked incremental sync with `fcntl.flock` & secret backfill |
| `analyze` / `stats [--json]` / `categories [--json]` | Re-run mining engines, print vault totals, or inspect domain/intent/outcome breakdown |
| `patterns [--category all\|user\|agent\|rhetoric\|sustainability]` | List evidence-backed workflow, agent friction, rhetoric, and sustainability patterns |
| `search <query> [--source all\|hermes\|agy] [--limit 20]` | FTS5 full-text search across consolidated Hermes and AGY threads |
| `recall <query> [--project <slug>]` / `live` / `preflight <draft>` | Connect topics to past threads, inspect active sessions, or lint a prompt before sending |
| `resolve <target> [--status resolved\|dismissed\|promoted\|open]` | Update continuity item status (unfinished work loops and parked innovation ideas) |
| `digest` / `playbook` / `models` / `export-rules` / `mcp` | Output weekly digest, golden prompt playbook, model matrix, Markdown rules, or run stdio MCP |

### HTTP API (`http://127.0.0.1:8161`) & Stdio MCP (`mcp_server.py`)

| Surface | Endpoints / Tools |
| :--- | :--- |
| **Health & Telemetry** | `GET /health`, `GET /api/overview`, `GET /api/sources`, `GET /api/digest`, `GET /api/playbook`, `GET /api/analytics/models` |
| **Archive & Patterns** | `GET /api/conversations`, `GET /api/conversations/<id>`, `POST /api/conversations/<id>/annotations`, `GET/PATCH /api/patterns/<id>`, `POST /api/patterns/<id>/promote` |
| **Watchlist & Rules** | `GET/POST /api/detectors`, `DELETE /api/detectors/<id>`, `GET /api/phrases`, `GET/POST /api/rules`, `PATCH/DELETE /api/rules/<id>`, `GET /api/export/rules` |
| **Continuity & Sync** | `GET /api/continuity/overview`, `GET/POST /api/continuity/recall`, `GET /api/continuity/live`, `POST /api/continuity/preflight`, `POST /api/continuity/resolve`, `POST /api/sync` |
| **Safe Memory Sync** | `GET /api/memory-sync/preview`, `GET /api/memory-sync/backups`, `POST /api/memory-sync/apply`, `POST /api/memory-sync/rollback` (fenced `CHRONICLE-VAULT-RULES` blocks) |
| **MCP Tools (JSON-RPC 2.0)** | `chronicle_recall`, `chronicle_preflight`, `chronicle_search`, `chronicle_patterns`, `chronicle_unfinished` |

## Verification

```bash
# Unit suite (incremental sync, server hardening, archive view links & hotkeys)
python3 -m pytest -q tests/

# End-to-end verification against a live 127.0.0.1:8161 instance (API, CLI & stdio MCP)
python3 test_vault.py
```

<details>
<summary><strong>Repository Structure</strong></summary>

```text
zoth-memory-vault/
├── server.py               # Loopback HTTP API & static file server (127.0.0.1:8161)
├── cli.py                  # 17-command CLI entrypoint (zoth-memory-vault)
├── mcp_server.py           # Zero-dependency stdio JSON-RPC 2.0 MCP server (5 tools)
├── db.py                   # SQLite WAL + FTS5 schema, flock lock, secret redaction, 0600 perms
├── ingest.py               # Read-only full ingest from Hermes + AGY sources
├── hermes_hook.py          # Watermarked incremental sync-recent & systemd timer status reader
├── analyzer.py             # 4-domain pattern radar (user, agent friction, rhetoric, sustainability)
├── categorizer.py          # Conversation domain, intent, and outcome classifier
├── continuity.py           # Recall brief builder, live session detector, prompt preflight linter
├── watchlist.py            # Custom regex/phrase detectors & n-gram phrase miner
├── memory_sync.py          # Fenced CHRONICLE-VAULT-RULES diff preview, apply & rollback
├── digest.py               # Weekly workflow coaching digest & recommended rules seeder
├── playbook.py             # Golden prompt playbook & post-mortem generator
├── analytics.py            # Model & profile performance matrix across domains
├── public/                 # Static workstation UI (index.html, app.js, styles.css, robots.txt, sitemap.xml)
├── tests/                  # Pytest suite (hermes_hook, server_hardening, view_hotkeys, view_links)
├── test_vault.py           # End-to-end live API, CLI & MCP verification script
├── qa_audit.mjs            # Headless UI QA audit script (results in QA_REPORT.md)
├── prompts/                # motion_graphics_showreel.md
└── netlify.toml            # Static publish headers & SPA fallback config
```

</details>

## License & Attribution

Released under the **MIT License** · 100% free and open-access.
Engineered by **Neal Frazier Tech** ([@1nc0gn30](https://github.com/1nc0gn30)) · [NullAI Platform](https://nullai.tech) · [GitHub](https://github.com/1nc0gn30/zoth-memory-vault)
Support: [Buy Us a Coffee](https://buy.stripe.com/3cIfZg27PdKo2D64Ocfw40X) · Solana: `GG2eQbVh8ut1BK6j1A2tz7pSySdLpD38BgyEhGcxdXoK`

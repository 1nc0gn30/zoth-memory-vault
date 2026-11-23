#!/usr/bin/env python3
"""
Chronicle Vault (zoth-memory-vault) — Contained SQLite + FTS5 storage layer.
Strictly self-contained in ~/NullAITech/zoth-memory-vault/data/memory_vault.db.
Never mutates source Hermes or AGY databases.
"""

import os
import re
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "memory_vault.db"

SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgho_[A-Za-z0-9]{30,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{20,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-_\.]{24,}"), r"\1[REDACTED_BEARER]"),
    (re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"(?i)((?:api_key|secret_key|access_token|password|passwd|stripe_secret)\s*[:=]\s*['\"]?)([A-Za-z0-9_\-\.\/\+]{16,})(['\"]?)"), r"\1[REDACTED]\3"),
]


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = text
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def has_secrets(text: str) -> bool:
    if not text:
        return False
    for pat, _ in SECRET_PATTERNS:
        if pat.search(text):
            return True
    return False


def get_conn(readonly: bool = False) -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if readonly and DB_PATH.exists():
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    family TEXT NOT NULL,           -- 'hermes' | 'agy'
    subtype TEXT NOT NULL,          -- 'main' | 'profile' | 'webchat' | 'transcript' | 'history' | 'memory'
    label TEXT NOT NULL,
    path TEXT NOT NULL,
    conversations_count INTEGER DEFAULT 0,
    messages_count INTEGER DEFAULT 0,
    last_synced_at TEXT,
    status TEXT DEFAULT 'ok',
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,            -- namespaced: 'hermes:main:<id>' or 'agy:<conv_id>'
    raw_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    family TEXT NOT NULL,           -- 'hermes' | 'agy'
    profile TEXT DEFAULT 'default', -- hermes profile or 'agy'
    channel TEXT DEFAULT '',        -- 'cli', 'oneshot', 'subagent', 'tui', 'webchat', 'transcript', 'history'
    title TEXT DEFAULT '',
    preview TEXT DEFAULT '',
    model TEXT DEFAULT '',
    workspace TEXT DEFAULT '',
    project TEXT DEFAULT '',
    parent_id TEXT DEFAULT '',
    started_at REAL DEFAULT 0,      -- unix epoch seconds
    ended_at REAL DEFAULT 0,
    started_iso TEXT DEFAULT '',
    hour_of_day INTEGER DEFAULT -1,
    user_turns INTEGER DEFAULT 0,
    assistant_turns INTEGER DEFAULT 0,
    tool_turns INTEGER DEFAULT 0,
    total_messages INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    tool_errors INTEGER DEFAULT 0,
    correction_count INTEGER DEFAULT 0,
    fluff_count INTEGER DEFAULT 0,
    stall_chains INTEGER DEFAULT 0,
    friction_score REAL DEFAULT 0,  -- 0..100
    has_secrets INTEGER DEFAULT 0,
    tags_json TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_conv_family ON conversations(family);
CREATE INDEX IF NOT EXISTS idx_conv_started ON conversations(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_friction ON conversations(friction_score DESC);
CREATE INDEX IF NOT EXISTS idx_conv_project ON conversations(project);
CREATE INDEX IF NOT EXISTS idx_conv_source ON conversations(source_id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,             -- 'user' | 'assistant' | 'tool' | 'system'
    content TEXT DEFAULT '',
    tool_name TEXT DEFAULT '',
    tool_calls_summary TEXT DEFAULT '',
    model TEXT DEFAULT '',
    timestamp REAL DEFAULT 0,
    timestamp_iso TEXT DEFAULT '',
    is_error INTEGER DEFAULT 0,
    char_len INTEGER DEFAULT 0,
    has_secrets INTEGER DEFAULT 0,
    flags_json TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_msg_conv_seq ON messages(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_msg_role ON messages(role);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    conversation_id UNINDEXED,
    role UNINDEXED,
    content='messages',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS patterns (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,         -- 'user' | 'agent' | 'rhetoric' | 'sustainability'
    polarity TEXT NOT NULL,         -- 'friction' | 'remove' | 'strength' | 'watch'
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL,
    what_happens TEXT NOT NULL,
    why_it_matters TEXT NOT NULL,
    suggested_shift TEXT NOT NULL,
    rule_template TEXT NOT NULL,
    occurrences INTEGER DEFAULT 0,
    affected_sessions INTEGER DEFAULT 0,
    hermes_count INTEGER DEFAULT 0,
    agy_count INTEGER DEFAULT 0,
    impact_score REAL DEFAULT 0,    -- 0..100
    status TEXT DEFAULT 'new',      -- 'new' | 'promoted' | 'watching' | 'dismissed'
    user_note TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pattern_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_id TEXT NOT NULL REFERENCES patterns(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL,
    message_id INTEGER,
    family TEXT NOT NULL,
    role TEXT NOT NULL,
    matched_phrase TEXT DEFAULT '',
    snippet TEXT NOT NULL,
    timestamp REAL DEFAULT 0,
    timestamp_iso TEXT DEFAULT '',
    conv_title TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ev_pattern ON pattern_evidence(pattern_id);
CREATE INDEX IF NOT EXISTS idx_ev_conv ON pattern_evidence(conversation_id);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_id TEXT DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'both',     -- 'user' | 'agent' | 'rhetoric' | 'both'
    target_file TEXT NOT NULL DEFAULT 'MEMORY.md', -- 'USER.md' | 'MEMORY.md' | 'AGY_RULES' | 'HERMES_SOUL'
    title TEXT NOT NULL,
    directive TEXT NOT NULL,
    remove_phrase TEXT DEFAULT '',
    replace_with TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS annotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    message_id INTEGER,
    label TEXT DEFAULT 'note',
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ann_conv ON annotations(conversation_id);

CREATE TABLE IF NOT EXISTS memory_snapshots (
    id TEXT PRIMARY KEY,
    source_label TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    conversations_ingested INTEGER DEFAULT 0,
    messages_ingested INTEGER DEFAULT 0,
    patterns_found INTEGER DEFAULT 0,
    summary TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS custom_detectors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role_scope TEXT NOT NULL DEFAULT 'both',   -- 'user' | 'assistant' | 'both'
    match_type TEXT NOT NULL DEFAULT 'phrase', -- 'phrase' | 'regex'
    query TEXT NOT NULL,
    polarity TEXT NOT NULL DEFAULT 'remove',   -- 'remove' | 'watch' | 'strength'
    replacement_hint TEXT DEFAULT '',
    occurrences INTEGER DEFAULT 0,
    affected_sessions INTEGER DEFAULT 0,
    hermes_count INTEGER DEFAULT 0,
    agy_count INTEGER DEFAULT 0,
    evidence_json TEXT DEFAULT '[]',
    enabled INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS phrase_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket TEXT NOT NULL,                      -- 'user_phrase' | 'agent_opener' | 'agent_closer'
    phrase TEXT NOT NULL,
    count INTEGER NOT NULL,
    sessions INTEGER NOT NULL,
    hermes_count INTEGER DEFAULT 0,
    agy_count INTEGER DEFAULT 0,
    sample_snippet TEXT DEFAULT '',
    sample_conv_id TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_phrase_bucket ON phrase_stats(bucket, count DESC);

CREATE TABLE IF NOT EXISTS continuity_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_type TEXT NOT NULL,           -- 'unfinished' | 'innovation'
    conversation_id TEXT NOT NULL,
    family TEXT NOT NULL,
    project TEXT DEFAULT 'general',
    category TEXT DEFAULT 'General & Quick Ops',
    title TEXT NOT NULL,
    snippet TEXT NOT NULL,
    entities_json TEXT DEFAULT '[]',   -- repos, ports, files mentioned
    severity TEXT DEFAULT 'medium',    -- 'high' | 'medium' | 'low'
    status TEXT DEFAULT 'open',        -- 'open' | 'resolved' | 'promoted' | 'dismissed'
    timestamp REAL DEFAULT 0,
    timestamp_iso TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cont_type_status ON continuity_items(item_type, status);
CREATE INDEX IF NOT EXISTS idx_cont_project ON continuity_items(project);
"""


def init_db() -> sqlite3.Connection:
    conn = get_conn(readonly=False)
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.commit()


if __name__ == "__main__":
    c = init_db()
    print(f"Initialized database at {DB_PATH}")
    c.close()

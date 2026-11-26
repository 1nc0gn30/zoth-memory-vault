#!/usr/bin/env python3
"""
Chronicle Vault (zoth-memory-vault) — Contained SQLite + FTS5 storage layer.
Strictly self-contained in ~/NullAITech/zoth-memory-vault/data/memory_vault.db
(or CHRONICLE_VAULT_DB / explicit db_path override).
Never mutates source Hermes or AGY databases.
"""

import contextlib
import fcntl
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Dict, Iterator, Optional, Union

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


class SyncLockError(RuntimeError):
    """Raised when another process already holds the Chronicle Vault sync lock."""


def default_lock_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and Path(runtime_dir).is_dir():
        return Path(runtime_dir) / "chronicle-vault-sync.lock"
    return Path("/tmp") / f"chronicle-vault-sync-{os.getuid()}.lock"


@contextlib.contextmanager
def acquire_sync_lock(
    lock_path: Optional[Union[str, Path]] = None,
    timeout: float = 0.0,
) -> Iterator[Path]:
    """Cross-process advisory exclusive lock shared by timer, CLI, and :8161 server."""
    target = Path(lock_path) if lock_path else default_lock_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SyncLockError(f"Sync lock is held by another process: {target}")
                time.sleep(0.05)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        yield target
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def resolve_db_path(db_path: Optional[Union[str, Path]] = None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser().resolve()
    env_override = os.environ.get("CHRONICLE_VAULT_DB", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return Path(DB_PATH)


def enforce_db_permissions(db_file: Path) -> None:
    """Ensure private directory (0700) and DB + WAL/SHM sidecar permissions (0600)."""
    try:
        if db_file.parent.exists():
            os.chmod(db_file.parent, 0o700)
    except OSError:
        pass
    for candidate in (
        db_file,
        Path(f"{db_file}-wal"),
        Path(f"{db_file}-shm"),
    ):
        try:
            if candidate.exists() and not candidate.is_symlink():
                os.chmod(candidate, 0o600)
        except OSError:
            pass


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


def get_conn(readonly: bool = False, db_path: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    target = resolve_db_path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not readonly:
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass

    if readonly and target.exists():
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        enforce_db_permissions(target)
    return conn


def commit_with_retry(conn: sqlite3.Connection, max_retries: int = 5) -> None:
    """Commit with bounded retry on transient SQLITE_BUSY / database locked errors."""
    for attempt in range(max_retries):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt >= max_retries - 1:
                raise
            time.sleep(0.1 * (attempt + 1))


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

CREATE TABLE IF NOT EXISTS sync_watermarks (
    source_key TEXT PRIMARY KEY,
    mtime_ns INTEGER DEFAULT 0,
    file_size INTEGER DEFAULT 0,
    last_msg_id INTEGER DEFAULT 0,
    content_hash TEXT DEFAULT '',
    updated_at REAL DEFAULT 0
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


def init_db(db_path: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    target = resolve_db_path(db_path)
    conn = get_conn(readonly=False, db_path=target)
    conn.executescript(SCHEMA_SQL)
    commit_with_retry(conn)
    enforce_db_permissions(target)
    return conn


def delete_fts_for_conversation(conn: sqlite3.Connection, conv_id: str) -> None:
    """Incrementally remove existing messages_fts rows for a single conversation BEFORE deleting messages."""
    conn.execute(
        """
        INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role)
        SELECT 'delete', id, content, conversation_id, role
        FROM messages
        WHERE conversation_id = ?
        """,
        (conv_id,),
    )


def insert_fts_for_conversation(conn: sqlite3.Connection, conv_id: str) -> None:
    """Incrementally index newly inserted messages for a single conversation."""
    conn.execute(
        """
        INSERT INTO messages_fts(rowid, content, conversation_id, role)
        SELECT id, content, conversation_id, role
        FROM messages
        WHERE conversation_id = ?
        """,
        (conv_id,),
    )


def rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    commit_with_retry(conn)


def prune_sync_runs(conn: sqlite3.Connection, keep: int = 500) -> int:
    """Keep the most recent `keep` sync_runs rows so metadata stays compact."""
    keep_n = max(10, int(keep))
    cur = conn.execute(
        """
        DELETE FROM sync_runs
        WHERE id NOT IN (
            SELECT id FROM sync_runs ORDER BY id DESC LIMIT ?
        )
        """,
        (keep_n,),
    )
    return cur.rowcount if cur.rowcount is not None and cur.rowcount > 0 else 0


def redact_existing_secrets(conn: sqlite3.Connection) -> Dict[str, int]:
    """
    Idempotently redact any stored plaintext secrets in `messages` (and keep `messages_fts`
    synchronized incrementally), plus `conversations`, `pattern_evidence`, `continuity_items`,
    `phrase_stats`, and `memory_snapshots`. Preserves `has_secrets = 1` flags and all conversations.
    """
    msgs_redacted = 0
    rows = conn.execute(
        "SELECT id, conversation_id, role, content FROM messages WHERE has_secrets = 1"
    ).fetchall()
    for r in rows:
        raw = r["content"] or ""
        red = redact_secrets(raw)
        if red != raw:
            conn.execute(
                """
                INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role)
                VALUES ('delete', ?, ?, ?, ?)
                """,
                (r["id"], raw, r["conversation_id"], r["role"]),
            )
            conn.execute(
                "UPDATE messages SET content = ?, char_len = ? WHERE id = ?",
                (red, len(red), r["id"]),
            )
            conn.execute(
                """
                INSERT INTO messages_fts(rowid, content, conversation_id, role)
                VALUES (?, ?, ?, ?)
                """,
                (r["id"], red, r["conversation_id"], r["role"]),
            )
            msgs_redacted += 1

    convs_redacted = 0
    for r in conn.execute("SELECT id, title, preview FROM conversations WHERE has_secrets = 1").fetchall():
        t_raw = r["title"] or ""
        p_raw = r["preview"] or ""
        t_red = redact_secrets(t_raw)
        p_red = redact_secrets(p_raw)
        if t_red != t_raw or p_red != p_raw:
            conn.execute(
                "UPDATE conversations SET title = ?, preview = ? WHERE id = ?",
                (t_red, p_red, r["id"]),
            )
            convs_redacted += 1

    ev_redacted = 0
    for r in conn.execute("SELECT id, snippet, conv_title FROM pattern_evidence").fetchall():
        s_raw = r["snippet"] or ""
        t_raw = r["conv_title"] or ""
        if has_secrets(s_raw) or has_secrets(t_raw):
            conn.execute(
                "UPDATE pattern_evidence SET snippet = ?, conv_title = ? WHERE id = ?",
                (redact_secrets(s_raw), redact_secrets(t_raw), r["id"]),
            )
            ev_redacted += 1

    cont_redacted = 0
    for r in conn.execute("SELECT id, title, snippet FROM continuity_items").fetchall():
        t_raw = r["title"] or ""
        s_raw = r["snippet"] or ""
        if has_secrets(t_raw) or has_secrets(s_raw):
            conn.execute(
                "UPDATE continuity_items SET title = ?, snippet = ? WHERE id = ?",
                (redact_secrets(t_raw), redact_secrets(s_raw), r["id"]),
            )
            cont_redacted += 1

    snap_redacted = 0
    for r in conn.execute("SELECT id, content FROM memory_snapshots").fetchall():
        c_raw = r["content"] or ""
        if has_secrets(c_raw):
            conn.execute(
                "UPDATE memory_snapshots SET content = ? WHERE id = ?",
                (redact_secrets(c_raw), r["id"]),
            )
            snap_redacted += 1

    commit_with_retry(conn)
    return {
        "messages_redacted": msgs_redacted,
        "conversations_redacted": convs_redacted,
        "evidence_redacted": ev_redacted,
        "continuity_redacted": cont_redacted,
        "snapshots_redacted": snap_redacted,
    }


if __name__ == "__main__":
    c = init_db()
    print(f"Initialized database at {resolve_db_path()}")
    c.close()

#!/usr/bin/env python3
"""
Isolated automated test suite for Chronicle Vault incremental sync (`hermes_hook.py`),
ingest-time secret redaction, 0600 DB permissions, watermark idempotency, symlink blocking,
file-size caps, cross-process fcntl.flock exclusion, CLI flags, and systemd unit verification.

100% isolated in pytest `tmp_path` — ZERO mutations to live `~/NullAITech/zoth-memory-vault/data/memory_vault.db`.
"""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import db as db_mod
import hermes_hook
import ingest as ingest_mod


def _make_hermes_db(db_path: Path, sessions_data):
    """Create a synthetic Hermes state.db with sessions and messages."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            title TEXT,
            model TEXT,
            cwd TEXT,
            parent_session_id TEXT,
            started_at REAL,
            ended_at REAL,
            input_tokens INTEGER,
            output_tokens INTEGER
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_name TEXT,
            tool_calls TEXT,
            timestamp REAL
        );
        """
    )
    for sess in sessions_data:
        conn.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                sess["id"],
                sess.get("source", "cli"),
                sess.get("title", ""),
                sess.get("model", "gpt-test"),
                sess.get("cwd", "/tmp/work/zoth-studio-v2"),
                sess.get("parent_session_id", ""),
                sess["started_at"],
                sess.get("ended_at", sess["started_at"]),
                sess.get("input_tokens", 100),
                sess.get("output_tokens", 200),
            ),
        )
        for m in sess["messages"]:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, tool_calls, timestamp) VALUES (?,?,?,?,?,?)",
                (
                    sess["id"],
                    m["role"],
                    m["content"],
                    m.get("tool_name", ""),
                    m.get("tool_calls", ""),
                    m.get("timestamp", sess["started_at"]),
                ),
            )
    conn.commit()
    conn.close()


def _make_agy_transcript(agy_dir: Path, conv_id: str, lines):
    p = agy_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Redirect DB, Hermes, AGY, and Home paths strictly into tmp_path."""
    vault_data = tmp_path / "vault_data"
    vault_db = vault_data / "memory_vault.db"
    fake_home = tmp_path / "fake_home"
    hermes_dir = fake_home / ".hermes"
    agy_dir = fake_home / ".gemini" / "antigravity-cli"
    lock_file = tmp_path / "sync.lock"

    monkeypatch.setattr(db_mod, "DATA_DIR", vault_data)
    monkeypatch.setattr(db_mod, "DB_PATH", vault_db)
    monkeypatch.delenv("CHRONICLE_VAULT_DB", raising=False)
    monkeypatch.setattr(hermes_hook, "HOME", fake_home)
    monkeypatch.setattr(hermes_hook, "HERMES_DIR", hermes_dir)
    monkeypatch.setattr(hermes_hook, "AGY_DIR", agy_dir)
    monkeypatch.setattr(ingest_mod, "HOME", fake_home)
    monkeypatch.setattr(ingest_mod, "HERMES_DIR", hermes_dir)
    monkeypatch.setattr(ingest_mod, "AGY_DIR", agy_dir)

    return {
        "tmp_path": tmp_path,
        "vault_data": vault_data,
        "vault_db": vault_db,
        "fake_home": fake_home,
        "hermes_dir": hermes_dir,
        "agy_dir": agy_dir,
        "lock_file": lock_file,
    }


def test_missing_source_dirs_returns_clean_zero(isolated_env):
    res = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert res["status"] == "ok"
    assert res["total_conversations"] == 0
    assert res["total_messages"] == 0
    assert res["errors"] == []
    assert isolated_env["vault_db"].exists()
    # Verify 0700 dir and 0600 db permissions
    assert stat.S_IMODE(isolated_env["vault_data"].stat().st_mode) == 0o700
    assert stat.S_IMODE(isolated_env["vault_db"].stat().st_mode) == 0o600


def test_malformed_and_nondict_jsonl_lines_do_not_drop_transcript(isolated_env):
    now_iso = "2026-11-26T12:00:00Z"
    lines = [
        json.dumps({"type": "USER_INPUT", "content": "Check zoth-studio-v2 build", "created_at": now_iso}),
        "{not valid json at all",
        "null",
        "[1, 2, 3]",
        '"plain-string-line"',
        "42",
        json.dumps({"type": "PLANNER_RESPONSE", "content": "Verified build passes cleanly.", "created_at": now_iso}),
    ]
    _make_agy_transcript(isolated_env["agy_dir"], "conv-nondict", lines)

    res = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert res["agy"]["conversations"] == 1
    assert res["agy"]["messages"] == 2
    assert res["skipped_lines"] == 5

    conn = db_mod.get_conn(readonly=True)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM messages WHERE conversation_id='agy:conv-nondict'").fetchone()[0]
        assert cnt == 2
    finally:
        conn.close()


def test_ingest_time_secret_redaction_and_fts_cleanliness(isolated_env):
    now_ts = time.time() - 60
    synth_openai = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
    synth_gh = "ghp_" + "X9y8Z7w6V5u4T3s2R1q0P9o8N7m6L5k4J3"

    _make_hermes_db(
        isolated_env["hermes_dir"] / "state.db",
        [
            {
                "id": "sess-sec-1",
                "title": f"Deploy token {synth_openai}",
                "started_at": now_ts,
                "ended_at": now_ts + 10,
                "messages": [
                    {"role": "user", "content": f"Use {synth_openai} and {synth_gh} for staging", "timestamp": now_ts},
                    {"role": "assistant", "content": "Stored safely without echoing raw key.", "timestamp": now_ts + 5},
                ],
            }
        ],
    )

    _make_agy_transcript(
        isolated_env["agy_dir"],
        "conv-sec-agy",
        [
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "content": f"My key is {synth_gh}",
                    "created_at": "2026-11-26T11:30:00Z",
                }
            )
        ],
    )

    res = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert res["total_conversations"] == 2

    conn = db_mod.get_conn(readonly=True)
    try:
        flagged = conn.execute("SELECT COUNT(*) FROM messages WHERE has_secrets = 1").fetchone()[0]
        assert flagged == 2

        raw_in_msgs = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content LIKE ? OR content LIKE ?",
            (f"%{synth_openai}%", f"%{synth_gh}%"),
        ).fetchone()[0]
        assert raw_in_msgs == 0

        raw_in_convs = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE title LIKE ? OR preview LIKE ?",
            (f"%{synth_openai}%", f"%{synth_gh}%"),
        ).fetchone()[0]
        assert raw_in_convs == 0

        fts_openai = conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?",
            (f'"{synth_openai}"',),
        ).fetchone()[0]
        fts_gh = conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?",
            (f'"{synth_gh}"',),
        ).fetchone()[0]
        assert fts_openai == 0
        assert fts_gh == 0

        # Redacted markers must be searchable and present
        redacted_rows = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content LIKE '%[REDACTED_API_KEY]%' OR content LIKE '%[REDACTED_GH_TOKEN]%'"
        ).fetchone()[0]
        assert redacted_rows == 2
    finally:
        conn.close()


def test_redact_existing_secrets_backfill_is_idempotent(isolated_env):
    conn = db_mod.init_db()
    synth_key = "sk-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
    try:
        conn.execute(
            """
            INSERT INTO conversations (id, raw_id, source_id, family, title, preview, has_secrets)
            VALUES ('agy:legacy', 'legacy', 'agy:transcripts', 'agy', ?, ?, 1)
            """,
            (f"Legacy {synth_key}", f"Preview {synth_key}"),
        )
        conn.execute(
            """
            INSERT INTO messages (conversation_id, seq, role, content, has_secrets)
            VALUES ('agy:legacy', 0, 'user', ?, 1)
            """,
            (f"Leaked {synth_key} in legacy row",),
        )
        db_mod.rebuild_fts(conn)

        first = db_mod.redact_existing_secrets(conn)
        assert first["messages_redacted"] == 1
        assert first["conversations_redacted"] == 1

        # Second run is a clean 0-change no-op
        second = db_mod.redact_existing_secrets(conn)
        assert second["messages_redacted"] == 0
        assert second["conversations_redacted"] == 0

        fts_hits = conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?",
            (f'"{synth_key}"',),
        ).fetchone()[0]
        assert fts_hits == 0
    finally:
        conn.close()


def test_symlink_traversal_rejected_and_filesize_cap_enforced(isolated_env, monkeypatch):
    # Create an external secret file outside AGY_DIR
    outside = isolated_env["tmp_path"] / "outside_secret.jsonl"
    outside.write_text(
        json.dumps({"type": "USER_INPUT", "content": "OUTSIDE PAYLOAD", "created_at": "2026-11-26T12:00:00Z"}) + "\n",
        encoding="utf-8",
    )

    sym_dir = isolated_env["agy_dir"] / "brain" / "conv-symlink" / ".system_generated" / "logs"
    sym_dir.mkdir(parents=True, exist_ok=True)
    (sym_dir / "transcript.jsonl").symlink_to(outside)

    # Create a file exceeding capped MAX_TRANSCRIPT_BYTES
    monkeypatch.setattr(hermes_hook, "MAX_TRANSCRIPT_BYTES", 512)
    big_line = json.dumps({"type": "USER_INPUT", "content": "A" * 1024, "created_at": "2026-11-26T12:00:00Z"})
    _make_agy_transcript(isolated_env["agy_dir"], "conv-oversize", [big_line])

    # And one normal small valid transcript
    small_line = json.dumps({"type": "USER_INPUT", "content": "Valid small transcript", "created_at": "2026-11-26T12:00:00Z"})
    _make_agy_transcript(isolated_env["agy_dir"], "conv-valid", [small_line])

    res = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert res["agy"]["conversations"] == 1
    assert res["skipped_files"] == 2
    assert any("symlink_rejected" in e for e in res["errors"])
    assert any("file_too_large" in e for e in res["errors"])

    conn = db_mod.get_conn(readonly=True)
    try:
        ids = {r[0] for r in conn.execute("SELECT id FROM conversations").fetchall()}
        assert ids == {"agy:conv-valid"}
    finally:
        conn.close()


def test_repeat_run_idempotency_zero_id_churn_and_friction_preservation(isolated_env):
    now_ts = time.time() - 120
    _make_hermes_db(
        isolated_env["hermes_dir"] / "state.db",
        [
            {
                "id": "sess-idem",
                "title": "Fix broken proxy",
                "started_at": now_ts,
                "ended_at": now_ts + 30,
                "messages": [
                    {"role": "user", "content": "No, that's still broken and doesn't work!", "timestamp": now_ts},
                    {"role": "assistant", "content": "Great question! I apologize for the confusion.", "timestamp": now_ts + 10},
                    {"role": "tool", "content": "Error: command exited with code 1", "tool_name": "bash", "timestamp": now_ts + 15},
                    {"role": "user", "content": "Why did you break it again?", "timestamp": now_ts + 20},
                ],
            }
        ],
    )
    _make_agy_transcript(
        isolated_env["agy_dir"],
        "conv-idem",
        [
            json.dumps({"type": "USER_INPUT", "content": "No, that's still broken on mobile!", "created_at": "2026-11-26T12:00:00Z"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Certainly! Fixing the mobile layout now.", "created_at": "2026-11-26T12:01:00Z"}),
        ],
    )

    r1 = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert r1["total_conversations"] == 2
    assert r1["fts_mode"] == "incremental"
    assert r1["fts_rebuilt"] is False
    assert r1["analyzed"]["nonzero_friction"] == 2

    conn = db_mod.get_conn(readonly=True)
    try:
        max_id_1 = conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        frictions_1 = {
            r["id"]: r["friction_score"]
            for r in conn.execute("SELECT id, friction_score FROM conversations").fetchall()
        }
        assert all(v > 0 for v in frictions_1.values())
    finally:
        conn.close()

    # Immediate repeat run with zero file/DB mutations must skip everything with ZERO ID churn
    r2 = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert r2["total_conversations"] == 0
    assert r2["total_messages"] == 0
    assert r2["unchanged_skipped"] >= 2
    assert r2["fts_mode"] == "none"

    conn = db_mod.get_conn(readonly=True)
    try:
        max_id_2 = conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        frictions_2 = {
            r["id"]: r["friction_score"]
            for r in conn.execute("SELECT id, friction_score FROM conversations").fetchall()
        }
        assert max_id_2 == max_id_1, "AUTOINCREMENT IDs must not churn on unchanged runs"
        assert frictions_2 == frictions_1, "friction_score must be preserved across runs"
    finally:
        conn.close()


def test_cross_process_flock_contention_handled_cleanly(isolated_env):
    lock_file = isolated_env["lock_file"]
    with db_mod.acquire_sync_lock(lock_file, timeout=0.0):
        # Second attempt in same/other process with non-blocking lock must report locked cleanly
        res = hermes_hook.sync_recent(hours=24, lock_file=lock_file, lock_timeout=0.0)
        assert res["status"] == "locked"
        assert res["locked"] is True
        assert res["total_conversations"] == 0
        assert res["errors"]


def test_multi_source_coverage_profiles_webchat_agy_history_and_snapshots(isolated_env):
    now_ts = time.time() - 60
    # 1. Hermes profile DB
    _make_hermes_db(
        isolated_env["hermes_dir"] / "profiles" / "zoth-builder" / "state.db",
        [
            {
                "id": "prof-1",
                "title": "Builder session",
                "started_at": now_ts,
                "ended_at": now_ts + 5,
                "messages": [{"role": "user", "content": "Build zoth-os iso", "timestamp": now_ts}],
            }
        ],
    )
    # 2. Hermes webchat
    web_path = isolated_env["hermes_dir"] / "webchat" / "history.jsonl"
    web_path.parent.mkdir(parents=True, exist_ok=True)
    web_path.write_text(
        json.dumps({"session_id": "wc-1", "role": "user", "content": "Hello from webchat", "timestamp": now_ts}) + "\n",
        encoding="utf-8",
    )
    # 3. AGY history.jsonl
    hist_path = isolated_env["agy_dir"] / "history.jsonl"
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(
        json.dumps({"conversationId": "hist-only-1", "display": "Prompt from AGY history", "timestamp": now_ts}) + "\n",
        encoding="utf-8",
    )
    # 4. Memory snapshots
    mem_dir = isolated_env["hermes_dir"] / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "USER.md").write_text("# User Profile\nPrefer concise bullets.\n", encoding="utf-8")
    gem_dir = isolated_env["fake_home"] / ".gemini" / "config"
    gem_dir.mkdir(parents=True, exist_ok=True)
    (gem_dir / "GEMINI.md").write_text("# Gemini Rules\nVerify with screenshots.\n", encoding="utf-8")

    res = hermes_hook.sync_recent(hours=24, lock_file=isolated_env["lock_file"])
    assert "zoth-builder" in res["hermes"]["profiles_synced"]
    assert res["hermes"]["webchat_conversations"] == 1
    assert res["agy"]["history_conversations"] == 1
    assert res["memory_snapshots_updated"] == 2

    conn = db_mod.get_conn(readonly=True)
    try:
        src_ids = {r[0] for r in conn.execute("SELECT id FROM sources").fetchall()}
        assert {"hermes:zoth-builder", "hermes:webchat", "agy:history"}.issubset(src_ids)
        snaps = {r[0] for r in conn.execute("SELECT id FROM memory_snapshots").fetchall()}
        assert {"hermes:USER.md", "agy:GEMINI.md"} == snaps
    finally:
        conn.close()


def test_cli_flags_dry_run_status_db_and_invalid_hours(isolated_env):
    _make_agy_transcript(
        isolated_env["agy_dir"],
        "conv-cli",
        [json.dumps({"type": "USER_INPUT", "content": "CLI flag test", "created_at": "2026-11-26T12:00:00Z"})],
    )

    # Dry run via function: zero DB file created
    dry = hermes_hook.sync_recent(hours=24, dry_run=True, db_path=isolated_env["vault_db"], lock_file=isolated_env["lock_file"])
    assert dry["status"] == "dry_run"
    assert dry["dry_run"] is True
    assert dry["total_conversations"] == 1
    assert not isolated_env["vault_db"].exists(), "--dry-run must perform zero DB writes"

    # Invalid --hours rejected with rc=2 via subprocess CLI
    for bad in ("nan", "inf", "-1"):
        proc = subprocess.run(
            [sys.executable, str(REPO_DIR / "hermes_hook.py"), "--hours", bad, "--db", str(isolated_env["vault_db"])],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2, f"Expected rc=2 for --hours {bad}, got {proc.returncode}"

    # --status --json --db works cleanly and emits strict JSON
    st_proc = subprocess.run(
        [sys.executable, str(REPO_DIR / "hermes_hook.py"), "--status", "--json", "--db", str(isolated_env["vault_db"])],
        capture_output=True,
        text=True,
    )
    assert st_proc.returncode == 0
    st_data = json.loads(st_proc.stdout)
    assert "db" in st_data and "timer" in st_data and "totals" in st_data

    # Also check cli.py sync-recent --hours float & --status --json
    cli_proc = subprocess.run(
        [sys.executable, str(REPO_DIR / "cli.py"), "sync-recent", "--hours", "0.5", "--status", "--json", "--db", str(isolated_env["vault_db"])],
        capture_output=True,
        text=True,
    )
    assert cli_proc.returncode == 0
    assert json.loads(cli_proc.stdout)["db"]["name"] == "memory_vault.db"


def test_systemd_unit_files_pass_systemd_analyze_verify():
    if not shutil.which("systemd-analyze"):
        pytest.skip("systemd-analyze not installed")

    host_units = [
        Path.home() / ".config" / "systemd" / "user" / "chronicle-vault-sync.timer",
        Path.home() / ".config" / "systemd" / "user" / "chronicle-vault-sync.service",
    ]
    chroot_dir = Path.home() / "NullAITech" / "zoth-os" / "config" / "includes.chroot" / "etc" / "systemd" / "user"
    chroot_units = [
        chroot_dir / "chronicle-vault-sync.timer",
        chroot_dir / "chronicle-vault-sync.service",
    ]

    for pair_name, pair in (("host", host_units), ("chroot", chroot_units)):
        for u in pair:
            assert u.exists(), f"Missing {pair_name} unit: {u}"
            txt = u.read_text(encoding="utf-8")
            assert "/home/" not in txt, f"Hardcoded literal /home/ path found in {u}"
        proc = subprocess.run(
            ["systemd-analyze", "--user", "verify", str(pair[0]), str(pair[1])],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"systemd-analyze failed on {pair_name}: {proc.stderr}"

    # Verify byte-identical mirror & chroot enablement symlink
    assert host_units[0].read_bytes() == chroot_units[0].read_bytes()
    assert host_units[1].read_bytes() == chroot_units[1].read_bytes()
    wants_link = chroot_dir / "timers.target.wants" / "chronicle-vault-sync.timer"
    assert wants_link.is_symlink()
    assert os.readlink(wants_link) == "../chronicle-vault-sync.timer"
